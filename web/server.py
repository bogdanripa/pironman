"""The shared static host — serves every app's frontend bundle.

One always-warm container fronts all frontends. It picks the bundle by the
request's Host header (`<app-id><DOMAIN_SUFFIX>` -> /srv/frontends/<app-id>) and
resolves each request with one rule: **a bundle only answers reads, and only for
files it actually has.**

  1. not GET/HEAD                    -> backend (a bundle cannot answer writes)
  2. a file in the bundle            -> serve it ("/" resolves to index.html)
  3. not a file, and no backend      -> nothing has it: see _not_found
  4. not a file, backend exists      -> backend, and its answer stands
  5. backend said 404                -> nothing has it: see _not_found

**A path nobody has is a 404.** If the bundle ships `404.html` that page is
served, with a 404 status. An app whose client-side router owns those paths opts
in (`spa` in the manifest) and gets its entrypoint instead — which is the older
behaviour, and was the default until it became clear what it costs: every typo
answering 200 with the homepage, no app able to show its own 404 page, and a
broken link indistinguishable from a working one.

Step 5 needs the backend to have actually answered. A backend that could not be
reached is a 502, never a fallback — see _proxy.

Nothing is declared anywhere. An OAuth callback, a download link and a
server-rendered page are all just GETs that are not files, so they reach the
backend like any other request. An earlier design intercepted those as
"navigations", served index.html, and then needed a per-app list of exceptions to
undo itself — the exceptions existed only because the heuristic created them.

What remains after step 5 is bounded by the same principle: only a request the
backend has already rejected is reconsidered, and only a caller rendering a page
can be given one. Anything that wanted data keeps the backend's real 404 rather
than being handed HTML.

**An upgrade is always the backend's.** A WebSocket handshake is a GET that no
bundle can answer, so it never touches rules 2-5: it is forwarded to the backend
as an upgrade, or refused with a status. It cannot go through the same code as
everything else — httpx speaks HTTP and an upgraded connection stops being HTTP
once the handshake completes — so it has its own path through this file, from
_ws_proxy downwards, with the same Host, marker-header and wake behaviour.

Backend proxying goes back through Traefik rather than straight to the container,
so service discovery keeps working across redeploys (container names carry a
per-deploy timestamp). The request keeps its **real Host**: an app must not be
able to tell it is behind the static host, or every absolute URL it builds — OAuth
issuer metadata, WWW-Authenticate challenges, redirects — comes out wrong. The
backend's router is told apart from the frontend's by a marker header the static
host adds; see app/routing.py.

That marker also detects a backend that is asleep. Traefik's Docker provider only
sees running containers, so a stopped one has no router at all — the forwarded
request matches the frontend router instead and arrives back here. Rather than
mistaking that for a client-side route and serving index.html (which is what made
a dead backend look like a working site), the static host recognises its own
marker, wakes the app through Sablier's API and retries. The caller waits a few
seconds; nothing shows an interstitial.
"""
import asyncio
import enum
import http
import json
import logging
import math
import os
import re
import socket
import time
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import (FileResponse, JSONResponse, RedirectResponse,
                               Response, StreamingResponse)
from starlette.datastructures import Headers
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import (ConnectionClosed, InvalidStatus,
                                   WebSocketException)

import redirects as redirect_rules

ROOT = Path(os.environ.get("FRONTEND_ROOT", "/srv/frontends"))
DOMAIN_SUFFIX = os.environ.get("DOMAIN_SUFFIX", "-coolify.bogdanripa.com")
PROXY = os.environ.get("TRAEFIK_URL", "http://coolify-proxy")

# Kept in step with app/routing.py, which writes the matching Traefik rule.
BACKEND_HEADER = "x-pironman-backend"
BACKEND_TOKEN = "1"
# Marks the response this server returns when it receives its own forwarded
# request back — i.e. Traefik had no backend router to send it to.
DOWN_HEADER = "x-pironman-backend-down"

# This server's own app id. It hosts other apps' sites, never one of its own, so
# its hostname answers 404 — which is also why its healthcheck is on /_health. A
# bundle left in its directory (a stray test upload) must not change that.
SELF_APP_ID = os.environ.get("STATIC_HOST_APP", "web")

SABLIER_URL = os.environ.get("SABLIER_URL", "http://sablier:10000").rstrip("/")
SABLIER_SESSION_DURATION = os.environ.get("SABLIER_SESSION_DURATION", "5m")
WAKE_TIMEOUT = float(os.environ.get("WAKE_TIMEOUT_SECONDS", "60"))
# After Sablier reports the app ready, Traefik still has to notice the container
# and pass its healthcheck filter. Short retries cover that gap.
#
# FLAT cadence and a deadline, NOT a doubling backoff — and the difference is
# most of a cold wake. What we are waiting on is an edge: the instant Docker
# marks the container healthy and Traefik starts routing to it. That edge lands
# at an arbitrary moment, so the penalty for missing it is the whole of the next
# gap, and a schedule whose gaps grow is guaranteed to be at its worst exactly
# when the edge is latest.
#
# Measured on this box, 2026-08-05, against the doubling schedule (attempts at
# 0.35/0.55/0.95/1.75/3.35/5.35/7.35/9.35s): the app answered on its own
# container IP at 0.76s and Docker marked it healthy at 5.39s — and the 5.35s
# attempt missed that by 40ms, so nothing succeeded until 9.35s. Every cold wake
# measured 10.25-10.41s, and over half of it was spent asleep in here. The
# constancy was the tell: an accumulation varies, a missed slot does not.
#
# A flat 0.25s costs a handful of extra 503s against Traefik — which answers
# them immediately, having no route — and returns within a quarter second of
# whenever readiness actually happens. The budget is a wall-clock deadline
# rather than an attempt count so that tuning the cadence cannot silently change
# how long a genuinely dead backend takes to report itself.
WAKE_RETRY_DELAY = float(os.environ.get("WAKE_RETRY_DELAY_SECONDS", "0.25"))
WAKE_RETRY_BUDGET = float(os.environ.get("WAKE_RETRY_BUDGET_SECONDS", "15"))
# Shorter, for a bare gateway error where "asleep" is a guess rather than a
# marker we recognise. Long enough to cover a wake several times over now that
# Sablier answers in ~0.5s, short enough that an app which genuinely returns 502
# is not held for the full sleeping-app budget before its own error is shown.
GATEWAY_RETRY_BUDGET = float(os.environ.get("GATEWAY_RETRY_BUDGET_SECONDS", "5"))

# uvicorn already configures this one and it goes to stdout, so `apps_logs web`
# shows it without a logging setup of our own.
_log = logging.getLogger("uvicorn.error")

# Hashed build output is safe to cache forever; everything else is not.
# Entry files, in preference order. index.htm is the legacy spelling; supporting
# it costs nothing and avoids a site that looks empty for a puzzling reason.
INDEX_FILES = ("index.html", "index.htm")

# A bundle can ship its own not-found page. Conventional name, no configuration:
# if it is there it is used, and it is served with a 404 status rather than the
# 200 a soft-404 would give.
NOT_FOUND_FILE = "404.html"

_HASHED = re.compile(r"[.-][0-9a-f]{8,}\.[a-z0-9]+$", re.I)
IMMUTABLE = "public, max-age=31536000, immutable"
NO_CACHE = "no-cache"
NO_STORE = "no-store, private"

app = FastAPI(title="pironman-web", docs_url=None, redoc_url=None)


# Custom hostname -> app id, written by paas-api (app/frontends.write_domain_map)
# whenever the routing set changes. Cached on the file's mtime rather than
# re-read per request, and re-read the moment it moves: a domain added to an app
# takes effect here without restarting the static host, which is the whole point
# of the file existing instead of an environment variable.
DOMAIN_MAP = ROOT / ".pironman-domains.json"
_domain_cache: tuple[float, dict] = (-1.0, {})


def _custom_domains() -> dict:
    global _domain_cache
    try:
        mtime = DOMAIN_MAP.stat().st_mtime
    except OSError:
        return {}  # no app has a custom domain yet
    if mtime != _domain_cache[0]:
        try:
            loaded = json.loads(DOMAIN_MAP.read_text())
        except (OSError, ValueError):
            # Mid-write or corrupt. Keep serving the last good map rather than
            # dropping every custom domain to 404 for as long as it takes to be
            # rewritten, and do not cache the bad mtime, so the next request
            # retries.
            return _domain_cache[1]
        _domain_cache = (mtime, loaded if isinstance(loaded, dict) else {})
    return _domain_cache[1]


def _app_id(host: str) -> str | None:
    """Which app owns this Host header, or None.

    Custom domains are consulted FIRST, then the generated hostname is derived by
    stripping DOMAIN_SUFFIX. The order does not actually matter — paas-api
    refuses to register a custom domain ending in DOMAIN_SUFFIX precisely so the
    two sets cannot overlap — but it matches app/analytics.resolve_app, and two
    resolvers that disagree about which app served a request would make the
    traffic figures wrong in a way nothing would flag.
    """
    host = (host or "").split(":")[0].strip().lower()
    aid = _custom_domains().get(host)
    if aid:
        return aid
    if not host.endswith(DOMAIN_SUFFIX):
        return None
    aid = host[: -len(DOMAIN_SUFFIX)]
    return aid if aid and "/" not in aid and "." not in aid else None


MANIFEST = ".pironman.json"


def _manifest(aid: str) -> dict:
    """Per-app config written by paas-api next to the bundle. Absent/broken means
    'static only, no backend', which is the safe reading."""
    try:
        return json.loads((ROOT / aid / MANIFEST).read_text())
    except (OSError, ValueError):
        return {}


def _safe_file(aid: str, path: str) -> Path | None:
    """Resolve a URL path inside the app's bundle, refusing traversal.

    The manifest is platform config that happens to live next to the bundle, not
    part of the site — an app fronted only because it sleeps has nothing else in
    its directory at all. Serving it would publish our routing config on the app's
    own domain.
    """
    base = (ROOT / aid).resolve()
    target = (base / path.lstrip("/")).resolve()
    if not str(target).startswith(str(base)) or target.name == MANIFEST:
        return None
    return target if target.is_file() else None


def _upstream_url(request: Request) -> httpx.URL:
    """Where this forward goes: always the proxy's authority, with the caller's
    path byte-for-byte as they sent it.

    **Built from `raw_path`, never from `request.url.path`**, because ASGI hands
    the path over percent-DECODED and a decoded path cannot be safely
    re-composed. It used to be `httpx.URL(PROXY).join(request.url.path)`, and two
    encodings escaped the path that way:

    - `%2F` at the start decoded to `//`, which RFC 3986 reads as a network-path
      reference — so `join` replaced `coolify-proxy` with whatever the caller put
      there. `/%2Fsablier:10000%2Fhealth` on any fronted app's public hostname
      reached the Sablier controller's admin API on the `coolify` network and
      streamed its answer back, carrying our own marker header (ARCHITECTURE
      §12). An unresolvable one instead burned the full retry budget and
      answered 502 `backend unreachable`, which is how it surfaced.
    - `%3F` decoded to `?`, so `join` read the rest of the path as a query and
      the `copy_with(query=...)` below then dropped it — the backend saw a
      truncated path and never knew.

    Neither is reachable from a raw path: `copy_with(raw_path=...)` never
    re-parses the authority, so the worst a caller can ask for is a path of their
    choosing on *our* backend — which is what reaching the app directly would
    have given them anyway.
    """
    raw = request.scope.get("raw_path") or b""
    # Absent (raw_path is optional in ASGI) or an absolute-form request target,
    # which httpx rejects outright. Re-encoding the decoded path is lossy for a
    # literal `%`, and still cannot move the authority.
    if not raw.startswith(b"/"):
        raw = quote(request.url.path).encode()
    raw = raw.split(b"?", 1)[0]     # uvicorn excludes the query; don't rely on it
    # scope, not `request.url.query`: Starlette composes `request.url` by
    # concatenating the DECODED path with the query string, so a `%3F` in the
    # path lands in the middle of that string and urlsplit hands back everything
    # after it as the query. `/a%3Fb?real=1` read as query `b?real=1`, and since
    # each hop re-read it the junk compounded on every retry.
    query = request.scope.get("query_string") or b""
    return httpx.URL(PROXY).copy_with(
        raw_path=raw + (b"?" + query if query else b""))


async def _send(request: Request, aid: str):
    """One hop to the backend through Traefik. Returns (client, response) with the
    response still streaming, or None if the connection itself failed.

    The Host header is passed through untouched — the app must see the hostname
    the caller used. `content-length` is dropped because httpx recomputes it, and
    a stale one would contradict the body we send.
    """
    url = _upstream_url(request)
    headers = {k: v for k, v in request.headers.items()
               if k.lower() != "content-length"}
    headers[BACKEND_HEADER] = BACKEND_TOKEN
    # httpx would otherwise advertise gzip on its own behalf, and the response is
    # passed through still encoded — so a caller that never asked for compression
    # would be handed a compressed body. Ask for exactly what the caller asked for.
    headers.setdefault("accept-encoding", "identity")

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, read=None), follow_redirects=False)
    req = client.build_request(request.method, url, headers=headers,
                               content=await request.body())
    try:
        return client, await client.send(req, stream=True)
    except httpx.HTTPError as e:
        await client.aclose()
        # Never connected means never sent; anything later may have reached the
        # app. Only _proxy_always_on's rule about re-sending reads this.
        if not isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)):
            request.state.may_have_arrived = True
        return None


def _stream(client: httpx.AsyncClient, r: httpx.Response) -> StreamingResponse:
    """Hand the backend's response straight through as it arrives.

    Streaming rather than buffering: buffering looks fine for JSON and quietly
    breaks anything long-lived — an SSE endpoint (the MCP transport is one) never
    completes, so the caller waits for the timeout instead of receiving events,
    and a large download is held in memory before a byte reaches the client.
    """
    # multi_items(), NEVER dict(r.headers). A response may legitimately repeat a
    # header, and httpx folds repeats into one comma-joined value when you ask
    # for a mapping:
    #
    #     dict(Headers([("set-cookie", "a=1"), ("set-cookie", "b=2")]))
    #     -> {"set-cookie": "a=1, b=2"}
    #
    # For most headers that is lossless. For Set-Cookie it is fatal, and RFC 6265
    # says so outright: a cookie's own value may contain a comma (`Expires=Wed,
    # 09 Jun 2027 ...`), so the browser cannot split the joined string back into
    # two cookies. It takes the whole thing as ONE malformed cookie and drops the
    # rest.
    #
    # This was filed as the cause of a Google sign-in failure on `tasks` on
    # 2026-09-24. It was NOT: the proxy log dates nine failed sign-ins to
    # 19:57:54-20:00:31 and the first success to 20:04:39, right after a tasks
    # backend deploy at 20:01:37 and 7.5 minutes BEFORE this fix reached the box
    # at 20:08:59. Something in the app fixed it. Whether the fold ever affected
    # that callback is unknown and now unprovable.
    #
    # The bug is real regardless, which is why the fix stands: any response that
    # legitimately repeats a header — two Set-Cookie headers, clearing one
    # cookie and setting another — was being corrupted in transit by every
    # fronted app on this box.
    #
    # The pairs are applied to raw_headers below rather than passed as a mapping,
    # because a mapping is exactly the thing that cannot express a repeat.
    drop = {"content-length", "transfer-encoding", "connection", "cache-control"}
    # content-encoding is deliberately NOT dropped. The body is forwarded raw,
    # exactly as it arrived, and Traefik's gzip middleware sits on the backend's
    # router — so removing the header while still sending compressed bytes tells
    # the browser to render a gzip stream as text. That is what an OAuth consent
    # page looked like: a screenful of mojibake. Small responses were unaffected
    # (Traefik only compresses above ~1KB), which is why JSON endpoints and
    # healthchecks looked fine.
    #
    # cache-control is dropped from the backend's set and re-added once below:
    # never let a proxied (potentially per-user) response be cached at the edge.
    passthrough = [(k, v) for k, v in r.headers.multi_items()
                   if k.lower() not in drop]

    async def body():
        try:
            if r.is_stream_consumed:      # _is_proxys_own had to read it
                yield r.content
                return
            async for chunk in r.aiter_raw():
                yield chunk
        finally:
            await r.aclose()
            await client.aclose()

    response = StreamingResponse(body(), status_code=r.status_code)
    # Built empty and filled here: Starlette's `headers=` argument takes a
    # mapping, so passing one would re-introduce the fold this function exists
    # to avoid. raw_headers is the only representation that can carry the same
    # name twice.
    response.raw_headers = (
        [(k.encode("latin-1"), v.encode("latin-1")) for k, v in passthrough]
        + [(b"cache-control", NO_STORE.encode("latin-1"))])
    # So a caller that decides not to use this response can still close what is
    # behind it — see _release.
    response.upstream = (client, r)
    return response


class _Wake(enum.Enum):
    READY = "ready"
    FAILED = "failed"              # a real group did not start, or no Sablier
    NOT_ENROLLED = "not enrolled"  # no such group: the app does not sleep


async def _wake(aid: str) -> _Wake:
    """Ask Sablier to start the app and block until it is ready.

    This is the piece Traefik cannot do for us: its Docker provider only sees
    running containers, so a stopped app has no router and its Sablier middleware
    is not reachable either. Calling Sablier directly closes that gap, and the
    blocking strategy means the caller just waits instead of being shown a page.

    Asked for by **group**, not by name: enrollment tags the container
    `sablier.group=<app-id>` (a stable id), while its actual name is the Coolify
    uuid plus a deploy timestamp and changes every release. `names=` is tried as a
    fallback only in case a container was enrolled by name by hand.

    **A 404 for the group is an answer, not a failure**: Sablier has nothing by
    that name, so the app is always-on and there is nothing to wake. It answers
    `404 Group not found` for that and a 5xx when a group it does have will not
    start (read off the box, Sablier 1.15.0). The name fallback is skipped then:
    `names=<app-id>` made Sablier register, fail to start and later fail to
    expire an instance that never existed, on every 502 of an always-on app.
    """
    base = {"session_duration": SABLIER_SESSION_DURATION,
            "timeout": f"{int(WAKE_TIMEOUT)}s"}
    try:
        async with httpx.AsyncClient(timeout=WAKE_TIMEOUT + 10) as c:
            for key in ("group", "names"):
                r = await c.get(f"{SABLIER_URL}/api/strategies/blocking",
                                params={key: aid, **base})
                if r.status_code == 200:
                    return _Wake.READY
                if key == "group" and r.status_code == 404:
                    return _Wake.NOT_ENROLLED
    except httpx.HTTPError:
        return _Wake.FAILED
    return _Wake.FAILED


def _is_down(r: httpx.Response) -> bool:
    """True when this is our own loop-guard answer coming back — Traefik had no
    backend router, so the request we forwarded returned to us."""
    return r.status_code == 503 and DOWN_HEADER in r.headers


# Traefik's own answer when it HAS a router for the backend but cannot reach a
# healthy container behind it. Not the same shape as _is_down: there the request
# came back to us carrying our marker, here Traefik answers on its own account
# and the reply is indistinguishable from the app's, because it is a plain HTTP
# error with none of our headers on it.
_GATEWAY_ERRORS = frozenset({502, 503, 504})


def _is_gateway_error(r: httpx.Response) -> bool:
    """True when the proxy — not the app — is reporting it could not reach the
    backend.

    This is the gap that let a wakeable app answer a caller with a 502. The
    window exists on every deploy: for a second or two Traefik has the router
    but no healthy server behind it, and it answers 502 itself. That is not our
    marker, so the old check waved it through as if the app had said it, the
    fast path returned it verbatim, and no wake was ever attempted. Measured on
    the box: 502 after 20.0s and 24.6s on the first request following a deploy,
    with a plain retry seconds later succeeding — the platform could have served
    every one of them.

    Deliberately excludes anything carrying DOWN_HEADER, which _is_down already
    owns. A response the app itself generated with one of these codes matches
    too. For an app that sleeps it is retried like the rest, whatever the
    method, and its own error still reaches the caller — see the final send in
    _proxy_wake, which passes through whatever comes back once the budget is
    spent. That re-send is NOT free of risk: a 502 also means "the connection
    broke mid-request", so a POST may be applied twice. For an app that does not
    sleep, _proxy_always_on is stricter.
    """
    return r.status_code in _GATEWAY_ERRORS and DOWN_HEADER not in r.headers


# What Traefik writes when IT fails a request it had a router for: the bare
# status text, and no header but Date and Content-Length — plus `Vary:
# Accept-Encoding` when the caller accepts compression, which the gzip
# middleware on every backend router adds (so: for every browser). Captured from
# the v3.6.25 binary, the version on the box:
#
#     HTTP/1.1 500 Internal Server Error
#     Date: Wed, 23 Dec 2026 01:30:27 GMT
#     Content-Length: 21
#
#     Internal Server Error
#
# The 500 is a server with an empty URL: a deploy's container is on the Docker
# provider's list before it has an IP, so nothing was dialled.
#
# This is the shape on an app that does NOT sleep. The Sablier middleware wraps
# the response and re-enables Go's content sniffing, so the same error from an
# enrolled app arrives as `text/plain; charset=utf-8` and does not match here.
# That is fine: the wake loop and _wake_window cover those, by status alone.
#
# The missing Content-Type is the tell. FastAPI/Starlette, Express and Go's
# http.Error can all send that same body, and every one of them labels it. An
# app can still produce these exact bytes (a bare Node `res.end(...)`), so this
# is strong evidence and not proof — which is why a match never licenses
# re-sending a request that is not idempotent.
_PROXY_ERRORS = {500: b"Internal Server Error", 502: b"Bad Gateway",
                 504: b"Gateway Timeout"}
_PROXY_ERROR_HEADERS = frozenset({"date", "content-length"})
# RFC 9110 9.2.2. Everything else may be applied twice if sent twice.
_IDEMPOTENT = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})


def _proxy_error_shape(status: int, headers) -> bool:
    text = _PROXY_ERRORS.get(status)
    return text is not None \
        and _only_proxy_headers(headers) \
        and any(k.lower() == "content-length" and v == str(len(text))
                for k, v in headers)


def _only_proxy_headers(headers) -> bool:
    return all(k.lower() in _PROXY_ERROR_HEADERS
               or (k.lower(), v.lower()) == ("vary", "accept-encoding")
               for k, v in headers)


async def _is_proxys_own(r: httpx.Response) -> bool:
    """True when this error was written by Traefik, not by the app behind it.

    Reads the body only once the status and headers already match, so an app's
    response is never buffered to find out. HEAD has no body to compare.
    """
    if not _proxy_error_shape(r.status_code, r.headers.multi_items()):
        return False
    if r.request.method == "HEAD":
        return True
    try:
        return await r.aread() == _PROXY_ERRORS[r.status_code]
    except httpx.HTTPError:
        return True                    # cut off mid-error: nothing to relay


# Retried ONLY inside the wake loop, never on the first probe. A 500 is the most
# common legitimate application error, so treating it as "not ready" anywhere
# else would bury real failures behind a retry — but inside the loop we already
# know the backend was asleep, we have already called Sablier, and what comes
# back in that window is Traefik's, not the app's.
#
# Observed on the box 2026-08-05: the retry forward that follows a successful
# wake answered 500 in **1ms** on the app's own router, while ping-pong's log
# showed only `migrations ok` / `listening on 0.0.0.0:80` with no error, and
# Sablier's log was clean. Nothing processed that request; the Traefik service
# was momentarily inconsistent as it was re-created. The next request served
# 200 in 5.26s. Roughly one wake in ten, always the first after a long idle.
_WAKE_TRANSIENT = frozenset({500})

# The same transient, reached from the other side. A wake is per APP, not per
# request: while one request is waking an app, a second request for it can
# arrive, and ITS first probe can land in the moment Traefik re-creates the
# service. That probe then gets the 1ms 500 and — being a first probe — used to
# be passed straight to the caller. Observed 2026-11-13T14:31:47Z on bt-gateway:
# `fe-bt-gateway` 500 in ~20ms with OriginStatus 0, no `wake` line for it, and
# a concurrent `served in` for the same app a second later.
#
# So a first-probe 500 counts as not-ready only while a wake for that app is in
# flight, or within WAKE_GRACE of one finishing. Outside that window a 500 is
# the app's and passes through untouched, which is the rule _WAKE_TRANSIENT
# exists to keep. Inside it a real app 500 is retried on the short budget and
# still reaches the caller once that is spent — the cost of the window.
WAKE_GRACE = float(os.environ.get("WAKE_GRACE_SECONDS", "10"))
# app id -> monotonic time the window closes; math.inf while a wake is open.
_waking: dict[str, float] = {}
# app id -> wakes currently open, so the first of two concurrent wakes to finish
# does not close the window under the other.
_wakes_open: dict[str, int] = {}


def _wake_begin(aid: str) -> None:
    _wakes_open[aid] = _wakes_open.get(aid, 0) + 1
    _waking[aid] = math.inf


def _wake_end(aid: str, grace: bool = True) -> None:
    """`grace=False` when it turned out there was nothing to wake: an always-on
    app has no wake window, and leaving one open would have its next real 500
    retried as if it were Traefik's."""
    n = _wakes_open.get(aid, 1) - 1
    if n > 0:
        _wakes_open[aid] = n
        return
    _wakes_open.pop(aid, None)
    if grace:
        _waking[aid] = time.monotonic() + WAKE_GRACE
    else:
        _waking.pop(aid, None)


def _wake_window(aid: str) -> bool:
    """True while a wake for this app is in flight or has just finished."""
    until = _waking.get(aid)
    if until is None:
        return False
    if time.monotonic() < until:
        return True
    _waking.pop(aid, None)
    return False


def _is_wake_transient(aid: str, status: int) -> bool:
    """A first-probe answer that is Traefik's re-create blip, not the app's."""
    return status in _WAKE_TRANSIENT and _wake_window(aid)


async def _proxy(request: Request, aid: str) -> Response:
    """Forward to the app's backend, waking it first if it turns out to be asleep.

    A sleeping app is not an error to report: the request simply takes a few
    seconds. It is only when waking fails that this gives up, and then it says so
    plainly rather than falling through to the frontend — a dead backend that
    answers with the site's homepage is far harder to notice than a 502.

    **The slow path logs its own breakdown**, because four separate attempts to
    explain a ten-second cold wake from the outside — timing the healthcheck,
    the image, the retry schedule, Sablier's refresh — each produced a confident
    story that the next measurement killed. Every one of them was inferring the
    inside of this function from the outside of it. The stage timings are cheap,
    they only fire when an app was actually asleep, and they answer the question
    directly instead of supporting another guess.
    """
    t0 = time.monotonic()
    sent = await _send(request, aid)
    real = not sent or _is_down(sent[1]) or _is_gateway_error(sent[1])
    if not real and not _is_wake_transient(aid, sent[1].status_code):
        if sent[1].status_code in _WAKE_TRANSIENT \
                and request.method in _IDEMPOTENT \
                and await _is_proxys_own(sent[1]):
            # No wake to explain it, but the bytes are Traefik's: its service
            # for this app is being rebuilt, which every deploy does (PIR-88).
            return await _proxy_always_on(request, aid, t0, sent)
        return _stream(*sent)          # fast path: awake, nothing logged
    if not real:
        # Only the window brought us here: the app answered, so it is up and
        # there is nothing to ask Sablier. Retry, but do NOT open or extend the
        # window — a request that took this path because of the window must not
        # be what keeps it open, or one real wake would let an app that keeps
        # answering 500 have every one of them re-sent for the whole budget,
        # forever (PIR-56 review).
        return await _proxy_wake(request, aid, t0, sent)
    if not sent and request.method not in _IDEMPOTENT \
            and getattr(request.state, "may_have_arrived", False) \
            and await _wake(aid) is _Wake.NOT_ENROLLED:
        return _unreachable(aid)       # may have been applied: not ours to repeat
    _wake_begin(aid)
    grace = True
    try:
        if sent:
            t_wake = time.monotonic()
            woke = await _wake(aid)
            sablier = time.monotonic() - t_wake
            if woke is _Wake.NOT_ENROLLED:
                grace = False
            else:
                return await _proxy_wake(request, aid, t0, sent, woke, sablier)
        else:
            return await _proxy_wake(request, aid, t0, sent)
    finally:
        _wake_end(aid, grace)
    return await _proxy_always_on(request, aid, t0, sent)


def _unreachable(aid: str) -> JSONResponse:
    return JSONResponse({"error": "backend unreachable", "app": aid},
                        status_code=502)


async def _close(sent) -> None:
    if sent:
        await sent[1].aclose()
        await sent[0].aclose()


async def _proxy_always_on(request: Request, aid: str, t0: float,
                           sent) -> Response:
    """The slow path for an app there is nothing to wake: it does not sleep, so
    either it is mid-deploy or the error is its own.

    An error the app wrote is its answer and goes to the caller as it came,
    first time. Only two things are retried, within GATEWAY_RETRY_BUDGET:

    - our own loop guard (no backend router): the request came back to us
      without reaching any app, so any method is safe to repeat;
    - Traefik's own 500/502/504 (_is_proxys_own), for idempotent methods only. A
      502 can be a connection cut mid-request, so a POST may already have been
      applied and its error is passed on instead.

    A dial Traefik gives up on takes 30s (its default dialTimeout) before we see
    the 504, so that request is slow. It is still answered.
    """
    probe = time.monotonic() - t0
    deadline = time.monotonic() + GATEWAY_RETRY_BUDGET
    tries = 0
    while True:
        if sent:
            down = _is_down(sent[1])
            own = not down and await _is_proxys_own(sent[1])
            retry = down or (own and request.method in _IDEMPOTENT)
        else:
            down = own = False
            retry = request.method in _IDEMPOTENT \
                or not getattr(request.state, "may_have_arrived", False)
        if not retry or time.monotonic() >= deadline:
            break
        await _close(sent)
        await asyncio.sleep(WAKE_RETRY_DELAY)
        tries += 1
        sent = await _send(request, aid)

    status = sent[1].status_code if sent else None
    # "always-on", never "wake": the wake lines are counted against the proxy
    # log's 5xx (ARCHITECTURE §11) and nothing was woken here.
    if not sent or down or own:
        _log.warning("always-on %s: %s after %.2fs — probe %.2fs, %d retries",
                     aid, "no route" if down else
                     f"proxy answered {status}" if sent else "UNREACHABLE",
                     time.monotonic() - t0, probe, tries)
    elif tries:
        _log.info("always-on %s: served %s in %.2fs — probe %.2fs, then %d "
                  "retr%s", aid, status, time.monotonic() - t0, probe, tries,
                  "y" if tries == 1 else "ies")
    if not sent:
        return _unreachable(aid)
    if down:
        # Our own marker reply, not the app's: do not relay it. This is the one
        # case where "not running" is true.
        await _close(sent)
        return JSONResponse({"error": "backend is not running", "app": aid},
                            status_code=502)
    return _stream(*sent)


async def _proxy_wake(request: Request, aid: str, t0: float, sent,
                      woke: _Wake | None = None,
                      sablier: float = 0.0) -> Response:
    """_proxy's slow path for an app that sleeps. `woke` is what Sablier said,
    and `sablier` how long it took. None means it was not asked: the probe was
    only the wake transient on an app that is already up, or never connected."""
    probe = time.monotonic() - t0 - sablier
    # A bare gateway error might be a sleeping app OR an app that is genuinely
    # answering 502, and we cannot tell the two apart from the response. So give
    # it the shorter budget: a real wake resolves in well under a second once
    # Sablier returns, while a broken app should surface its own error promptly
    # rather than being retried for the full sleeping-app budget.
    budget = WAKE_RETRY_BUDGET if (sent and _is_down(sent[1])) \
        else GATEWAY_RETRY_BUDGET

    await _close(sent)
    if woke is _Wake.FAILED:
        _log.warning("wake %s: FAILED — probe %.2fs, sablier %.2fs, total "
                     "%.2fs", aid, probe, sablier, time.monotonic() - t0)
        return JSONResponse(
            {"error": "backend is not running and could not be started",
             "app": aid}, status_code=502)

    # Either the connection failed outright or we have just woken the app; give
    # Traefik a moment to pick the container up, then try again — polling at a
    # flat cadence until the budget runs out, so we return as soon after
    # readiness as the cadence allows rather than at the next widening gap.
    deadline = time.monotonic() + budget
    tries = 0
    while time.monotonic() < deadline:
        await asyncio.sleep(WAKE_RETRY_DELAY)
        tries += 1
        sent = await _send(request, aid)
        if sent and not _is_down(sent[1]) and not _is_gateway_error(sent[1]) \
                and sent[1].status_code not in _WAKE_TRANSIENT:
            _log.info("wake %s: served in %.2fs — probe %.2fs, sablier %.2fs, "
                      "then %d retr%s over %.2fs", aid, time.monotonic() - t0,
                      probe, sablier, tries, "y" if tries == 1 else "ies",
                      time.monotonic() - t0 - probe - sablier)
            return _stream(*sent)
        if sent:
            await sent[1].aclose()
            await sent[0].aclose()

    # Budget spent. Ask once more and pass through whatever comes back, so an
    # app that really is answering 502 surfaces ITS error and not an invented
    # one of ours — the failure should read as the app's, because it is. Only a
    # backend we cannot reach at all falls through to our own 502.
    sent = await _send(request, aid)
    if sent:
        _log.warning("wake %s: still failing after %.2fs — probe %.2fs, sablier "
                     "%.2fs, %d retries; passing the backend's %s through", aid,
                     time.monotonic() - t0, probe, sablier, tries,
                     sent[1].status_code)
        return _stream(*sent)

    _log.warning("wake %s: UNREACHABLE after %.2fs — probe %.2fs, sablier "
                 "%.2fs, %d retries", aid, time.monotonic() - t0, probe,
                 sablier, tries)
    return _unreachable(aid)


# ---------------------------------------------------------------------------
# WebSockets
#
# The hop httpx cannot make. Everything above forwards a request and streams a
# reply; an upgrade forwards a request and then stops speaking HTTP, so there is
# a second client here — the `websockets` library — and a second dial.
#
# Three things have to be true for a fronted app to be able to hold sockets at
# all, and each of them is a rule the HTTP path already follows:
#
#  - the handshake carries the caller's **real Host**, so Traefik's backend
#    router matches and the app sees the hostname the caller used;
#  - a refused handshake comes back as the backend's own **HTTP status**, not as
#    a close — `401` tells an agent to re-pair, a close tells it to retry
#    forever;
#  - a **sleeping** app is woken and the handshake retried, rather than failing
#    the caller on a container that was merely stopped.
#
# What is NOT the same as the HTTP path: this is a frame-level relay, two
# WebSocket connections with payloads copied between them, because ASGI gives no
# access to the socket. See _ws_pump for what that costs.
WS_OPEN_TIMEOUT = float(os.environ.get("WS_OPEN_TIMEOUT_SECONDS", "10"))

# Headers the backend leg must not be given from the caller, because the client
# library writes its own and a handshake carrying two of each is rejected. Host
# and User-Agent ARE relayed — through the one mechanism each that cannot
# duplicate them: the dial URI carries the Host (see _ws_target), and
# `user_agent_header=None` stops the library adding a second UA.
_WS_REQUEST_DROP = frozenset({
    "host", "connection", "upgrade", "keep-alive", "te", "trailer",
    "transfer-encoding", "content-length", "sec-websocket-key",
    "sec-websocket-version", "sec-websocket-extensions",
    "sec-websocket-protocol",
})

# The mirror image coming back. A handshake's own headers describe the leg that
# negotiated it, and the caller's leg is a different handshake with a different
# key, extensions and (possibly) subprotocol — relaying them would describe this
# hop's connection to a client that is not on it.
_WS_RESPONSE_DROP = frozenset({
    "connection", "upgrade", "keep-alive", "transfer-encoding",
    "content-length", "sec-websocket-accept", "sec-websocket-extensions",
    "sec-websocket-protocol", "date", "server",
})


class _CallerGone(Exception):
    """The caller's leg closed, so there is nothing left to send back to it."""


def _ws_target(scope) -> str:
    """The dial URI: the caller's own Host and request target, over `ws://`.

    The Host is in the URI rather than in a header for two reasons at once. It
    is the only way to set it without the client library adding a second one,
    and it keeps the rule the HTTP path has: Traefik routes on it, and the app
    must see the hostname the caller used. Nothing resolves this hostname — the
    TCP connection is made to the proxy by _dial_backend — so naming the app's
    public host here costs no lookup and bypasses no routing.

    Built from `raw_path` for the same reason _upstream_url is: ASGI hands the
    path over percent-decoded, and a decoded path cannot be safely re-composed.
    """
    raw = scope.get("raw_path") or b""
    if not raw.startswith(b"/"):
        raw = quote(scope.get("path") or "/").encode()
    raw = raw.split(b"?", 1)[0]
    query = scope.get("query_string") or b""
    target = (raw + (b"?" + query if query else b"")).decode("latin-1")
    return f"ws://{Headers(scope=scope).get('host', '')}{target}"


async def _dial_backend() -> socket.socket:
    """A TCP connection to Traefik, for a dial whose URI names the app's host.

    Resolved and connected here rather than by the client library, which would
    use the URI's hostname — the app's public one, which from inside the box
    either does not resolve or resolves to the public edge and loops back in
    through Cloudflare. Every address the proxy's name resolves to is tried, so
    a v6-first DNS answer does not decide it.
    """
    loop = asyncio.get_running_loop()
    host, port = _proxy_address()
    last: OSError | None = None
    for family, kind, proto, _canon, addr in await loop.getaddrinfo(
            host, port, type=socket.SOCK_STREAM):
        sock = socket.socket(family, kind, proto)
        try:
            sock.setblocking(False)
            await asyncio.wait_for(loop.sock_connect(sock, addr),
                                   WS_OPEN_TIMEOUT)
            return sock
        except (OSError, asyncio.TimeoutError) as e:
            sock.close()
            last = e if isinstance(e, OSError) else OSError(str(e))
    raise last or OSError(f"no address for {host}:{port}")


def _proxy_address() -> tuple[str, int]:
    """Host and port of the proxy, from the same TRAEFIK_URL the HTTP path uses."""
    url = httpx.URL(PROXY)
    return url.host, url.port or (443 if url.scheme == "https" else 80)


async def _ws_dial(scope):
    """One upgrade attempt at the backend, through Traefik.

    Returns `(connection, None)` when the handshake succeeded, `(None, refusal)`
    when the backend answered it with a status, and `(None, None)` when the
    connection itself failed — the same three outcomes _send distinguishes, and
    for the same reason: only the middle one is an answer that may stand.
    """
    headers = Headers(scope=scope)
    forward = [(k, v) for k, v in headers.items()
               if k.lower() not in _WS_REQUEST_DROP]
    forward.append((BACKEND_HEADER, BACKEND_TOKEN))
    offered = [p.strip() for p in
               headers.get("sec-websocket-protocol", "").split(",") if p.strip()]
    # Mirror the caller: asking the backend for compression the caller did not
    # offer would have us inflating frames only to send them out uncompressed.
    deflate = "permessage-deflate" in headers.get("sec-websocket-extensions", "")

    sock = None
    try:
        sock = await _dial_backend()
        conn = await ws_connect(
            _ws_target(scope), sock=sock, additional_headers=forward,
            subprotocols=offered or None,
            compression="deflate" if deflate else None,
            user_agent_header=None, proxy=None, open_timeout=WS_OPEN_TIMEOUT,
            # No keepalive of our own on this leg: uvicorn already pings the
            # caller's leg, and a second timer here would only decide that a
            # busy backend is dead. max_size=None because a frame the app is
            # willing to send is not ours to cap.
            ping_interval=None, max_size=None)
        return conn, None
    except InvalidStatus as e:
        r = e.response
        return None, (r.status_code,
                      [(k, v) for k, v in r.headers.raw_items()
                       if k.lower() not in _WS_RESPONSE_DROP],
                      bytes(r.body or b""))
    except (OSError, asyncio.TimeoutError, WebSocketException, ValueError) as e:
        # ValueError covers a Host the URI parser rejects — it is a header, so
        # the caller chooses it, and an exception here would close the socket
        # with no explanation.
        if sock is not None:
            sock.close()
        _log.info("ws dial %s failed: %s: %s",
                  Headers(scope=scope).get("host", "?"), type(e).__name__, e)
        return None, None


def _ws_is_down(refusal) -> bool:
    """Our own loop-guard answer, relayed back by Traefik: the backend has no
    router, which means its container is not running."""
    return bool(refusal) and refusal[0] == 503 and any(
        k.lower() == DOWN_HEADER for k, _ in refusal[1])


def _ws_is_gateway_error(refusal) -> bool:
    """The proxy, not the app, reporting it could not reach the backend."""
    return bool(refusal) and refusal[0] in _GATEWAY_ERRORS and not _ws_is_down(refusal)


async def _ws_open(scope, aid: str):
    """Open the backend leg, waking the app first if it turns out to be asleep.

    The shape of _proxy, with the same budgets: a refusal that is the app's own
    stands immediately, and only the two that mean "not running" buy a wake and
    a retry.
    """
    t0 = time.monotonic()
    conn, refusal = await _ws_dial(scope)
    if conn is not None:
        return conn, None
    real = refusal is None or _ws_is_down(refusal) \
        or _ws_is_gateway_error(refusal)
    if not real and not _is_wake_transient(aid, refusal[0]):
        if refusal[0] in _WAKE_TRANSIENT and _ws_is_proxys_own(refusal):
            return await _ws_open_always_on(scope, aid, t0, refusal)
        return None, refusal           # the backend answered; its answer stands
    if not real:
        # As in _proxy: the window got us here, so retry without asking Sablier
        # and without opening or extending the window.
        return await _ws_open_wake(scope, aid, t0, refusal)
    _wake_begin(aid)
    grace = True
    try:
        woke = await _wake(aid) if refusal is not None else None
        if woke is not _Wake.NOT_ENROLLED:
            return await _ws_open_wake(scope, aid, t0, refusal, woke)
        grace = False
    finally:
        _wake_end(aid, grace)
    return await _ws_open_always_on(scope, aid, t0, refusal)


def _ws_is_proxys_own(refusal) -> bool:
    """_is_proxys_own, for a refused handshake. _ws_dial has already dropped
    Date and Content-Length, so at most Vary is left on Traefik's own."""
    return refusal[0] in _PROXY_ERRORS and _only_proxy_headers(refusal[1]) \
        and refusal[2] == _PROXY_ERRORS[refusal[0]]


async def _ws_open_always_on(scope, aid: str, t0: float, refusal):
    """_proxy_always_on, for an upgrade. A handshake is a GET, so it is always
    safe to repeat; an app's own refusal still stands first time."""
    deadline = time.monotonic() + GATEWAY_RETRY_BUDGET
    tries = 0
    while (refusal is None or _ws_is_down(refusal)
           or _ws_is_proxys_own(refusal)) and time.monotonic() < deadline:
        await asyncio.sleep(WAKE_RETRY_DELAY)
        tries += 1
        conn, refusal = await _ws_dial(scope)
        if conn is not None:
            _log.info("ws always-on %s: upgraded in %.2fs after %d retr%s", aid,
                      time.monotonic() - t0, tries, "y" if tries == 1 else "ies")
            return conn, None
    if tries:
        _log.warning("ws always-on %s: refused %s after %.2fs and %d retries",
                     aid, refusal and refusal[0], time.monotonic() - t0, tries)
    # Our own marker reply is not the app's to relay; (None, None) is a plain 502.
    return None, None if refusal is None or _ws_is_down(refusal) else refusal


async def _ws_open_wake(scope, aid: str, t0: float, refusal,
                        woke: _Wake | None = None):
    """_ws_open's slow path; `woke` as in _proxy_wake."""
    budget = WAKE_RETRY_BUDGET if _ws_is_down(refusal) else GATEWAY_RETRY_BUDGET
    if woke is _Wake.FAILED:
        _log.warning("ws wake %s: FAILED after %.2fs", aid,
                     time.monotonic() - t0)
        return None, None
    deadline = time.monotonic() + budget
    tries = 0
    while time.monotonic() < deadline:
        await asyncio.sleep(WAKE_RETRY_DELAY)
        tries += 1
        conn, refusal = await _ws_dial(scope)
        if conn is not None:
            _log.info("ws wake %s: upgraded in %.2fs after %d retr%s", aid,
                      time.monotonic() - t0, tries, "y" if tries == 1 else "ies")
            return conn, None
        if refusal is not None and not _ws_is_down(refusal) \
                and not _ws_is_gateway_error(refusal) \
                and refusal[0] not in _WAKE_TRANSIENT:
            return None, refusal
    _log.warning("ws wake %s: still refusing after %.2fs and %d retries", aid,
                 time.monotonic() - t0, tries)
    return None, refusal


async def _ws_refuse(scope, send, status: int, headers, body: bytes) -> None:
    """Answer an upgrade with an HTTP response instead of accepting it.

    A refused upgrade must come back as a **status**, because that is the
    difference between a client that knows what happened and one that does not:
    401 tells a paired agent its token is gone and to pair again, while a close
    tells it to reconnect, which it will then do for ever. ASGI calls this a
    denial response; it needs the `websocket.http.response` extension, which
    uvicorn has, and where it is missing a close is all there is to send.
    """
    if "websocket.http.response" not in (scope.get("extensions") or {}):
        await _ws_close_caller(send, 1011, "")
        return
    try:
        # uvicorn looks the status up in http.HTTPStatus, so a non-standard one
        # (a CDN's 520, say) would raise mid-handshake and drop the connection
        # with no answer at all. Report the hop's own failure instead of
        # inventing a code the caller would read as the app's.
        http.HTTPStatus(status)
    except ValueError:
        _log.warning("ws refusal: backend answered %s, which cannot be relayed",
                     status)
        status, headers, body = 502, [], b'{"error": "backend refused the upgrade"}'
    await send({
        "type": "websocket.http.response.start", "status": status,
        "headers": [(k.encode("latin-1"), v.encode("latin-1"))
                    for k, v in headers]
                   + [(b"cache-control", NO_STORE.encode("latin-1"))],
    })
    await send({"type": "websocket.http.response.body", "body": body})


def _ws_close_code(code: int | None) -> int:
    """A close code that can actually be put on the wire.

    1005 ("no status received") and 1006 ("abnormal closure") are states rather
    than codes — no peer ever sends them, so neither can we. 1005 means the
    backend closed cleanly without a code, which is what 1000 says; 1006 means
    the leg died, which is this hop failing, so 1011.
    """
    if code is None or code == 1005:
        return 1000
    return 1011 if code == 1006 else code


def _ws_reason(reason: str | None) -> str:
    """A close reason is capped at 123 bytes by the protocol, and the cut has to
    be made in bytes rather than characters or a multi-byte one splits."""
    return (reason or "").encode()[:123].decode(errors="ignore")


async def _ws_close_caller(send, code: int, reason: str) -> None:
    """Close the caller's leg, tolerating a caller that has already gone — which
    is the common case, since that is usually why we are closing."""
    try:
        await send({"type": "websocket.close", "code": code, "reason": reason})
    except (RuntimeError, OSError):
        pass


async def _ws_pump(conn, receive, send) -> None:
    """Relay frames until one side closes, then tell the other side why.

    This is a frame-level relay rather than a byte-level tunnel, because ASGI
    hands us a decoded WebSocket and not the socket under it. One consequence is
    worth stating plainly: **ping/pong does not reach end to end.** Each leg's
    library answers the other's pings itself, so an application heartbeat across
    this hop proves the static host is alive and nothing more.

    What covers the gap is uvicorn's own keepalive on the caller's leg (20s
    interval, 20s timeout by default): a caller whose network vanished is
    dropped here within about forty seconds, and that close is relayed onwards —
    so a peer that disappears is still noticed, just by this server rather than
    by the app.
    """
    async def to_backend() -> None:
        while True:
            msg = await receive()
            kind = msg.get("type")
            if kind == "websocket.disconnect":
                raise _CallerGone(msg.get("code"))
            if kind != "websocket.receive":
                continue
            data = msg.get("bytes") if msg.get("text") is None else msg["text"]
            if data is not None:
                await conn.send(data)

    async def to_caller() -> None:
        try:
            async for frame in conn:
                if isinstance(frame, str):
                    await send({"type": "websocket.send", "text": frame})
                else:
                    await send({"type": "websocket.send", "bytes": frame})
        except ConnectionClosed:
            return          # why it closed is on the connection, read below

    legs = [asyncio.create_task(to_backend()), asyncio.create_task(to_caller())]
    done, pending = await asyncio.wait(legs, return_when=asyncio.FIRST_COMPLETED)
    for leg in pending:
        leg.cancel()
    await asyncio.gather(*pending, return_exceptions=True)

    for leg in done:
        exc = leg.exception()
        if isinstance(exc, _CallerGone):
            return      # the caller is gone; closing the backend is all that is left
        if exc is not None and not isinstance(exc, ConnectionClosed):
            _log.warning("ws relay failed: %s: %s", type(exc).__name__, exc)
            await _ws_close_caller(send, 1011, "relay failed")
            return
    # The backend closed, or a send into it failed because it had. Relay its own
    # code and reason: a client that was told 4001 "unpaired" can act on it,
    # where a bare drop only tells it to try again.
    await _ws_close_caller(send, _ws_close_code(conn.close_code),
                           _ws_reason(conn.close_reason))


async def _ws_proxy(scope, receive, send) -> None:
    """A WebSocket upgrade on a fronted app's hostname.

    The refusals come first and they are the same three the HTTP path has, in the
    same order: our own marker coming back (the backend is not running), a host
    that is nobody's app, and an app with no backend to upgrade to. Only then is
    anything dialled.
    """
    headers = Headers(scope=scope)
    # The connect event has to be taken before anything is sent back.
    if (await receive()).get("type") != "websocket.connect":
        return

    if headers.get(BACKEND_HEADER) == BACKEND_TOKEN:
        await _ws_refuse(scope, send, 503, [(DOWN_HEADER, "1"),
                                            ("content-type", "application/json")],
                         b'{"error": "backend has no route"}')
        return

    aid = _app_id(headers.get("host", ""))
    if not aid or aid == SELF_APP_ID or not (ROOT / aid).is_dir():
        await _ws_refuse(scope, send, 404,
                         [("content-type", "application/json")],
                         b'{"error": "no frontend for this host"}')
        return
    if not _manifest(aid).get("has_backend"):
        # A bundle cannot answer an upgrade, and index.html would be a worse
        # answer than none: the client would read a 200 as a working socket.
        await _ws_refuse(scope, send, 404,
                         [("content-type", "application/json")],
                         b'{"error": "no backend"}')
        return

    conn, refusal = await _ws_open(scope, aid)
    if conn is None:
        if refusal is None:
            await _ws_refuse(scope, send, 502,
                             [("content-type", "application/json")],
                             b'{"error": "backend unreachable"}')
        else:
            await _ws_refuse(scope, send, *refusal)
        return

    await send({
        "type": "websocket.accept",
        "subprotocol": conn.subprotocol,
        # Whatever else the backend put on its 101 — a Set-Cookie, an app's own
        # header — belongs to the caller as much as it would on any other
        # response. Only the handshake's own headers are held back.
        "headers": [(k.encode("latin-1"), v.encode("latin-1"))
                    for k, v in conn.response.headers.raw_items()
                    if k.lower() not in _WS_RESPONSE_DROP],
    })
    try:
        await _ws_pump(conn, receive, send)
    finally:
        await conn.close()


class WebSocketProxy:
    """Pure ASGI, and in front of the router rather than a route on it.

    Both halves of that are deliberate. A refused upgrade has to come back as an
    HTTP status (see _ws_refuse), and Starlette's WebSocket wrapper cannot send
    one: before the handshake it permits an accept or a close and nothing else,
    so the backend's 401 would reach the caller as a 403 close with no body.
    And sitting in front of the router keeps an upgrade away from the catch-all
    HTTP route, which claims every path and would answer it as a GET.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "websocket":
            await _ws_proxy(scope, receive, send)
            return
        await self.app(scope, receive, send)


app.add_middleware(WebSocketProxy)


def _serve(f: Path, url_path: str) -> FileResponse:
    if f.name in INDEX_FILES:
        cc = NO_CACHE
    elif _HASHED.search(f.name) or url_path.startswith(("/assets/", "/static/")):
        cc = IMMUTABLE
    else:
        cc = "public, max-age=300"
    return FileResponse(f, headers={"Cache-Control": cc})


@app.get("/_health", include_in_schema=False)
async def health(request: Request):
    """This server's own liveness check, which Coolify calls on localhost.

    It only claims the path when the Host is not a hosted app: an app that
    happens to serve /_health itself must not have it silently answered by the
    platform instead.
    """
    aid = _app_id(request.headers.get("host", ""))
    if aid and (ROOT / aid).is_dir():
        return await resolve(request, "_health")
    return {"ok": True}


def _index_of(aid: str):
    for name in INDEX_FILES:
        f = _safe_file(aid, "/" + name)
        if f:
            return f
    return None


async def _release(resp: Response) -> None:
    """Close the upstream connection behind a proxied response we are discarding.

    A StreamingResponse only closes its upstream when its body is iterated, and
    a response we replace never is — so dropping one silently holds an httpx
    connection open until garbage collection.
    """
    upstream = getattr(resp, "upstream", None)
    if upstream:
        client, r = upstream
        await r.aclose()
        await client.aclose()


async def _not_found(aid: str, mf: dict, request: Request,
                     backend: Response | None = None) -> Response:
    """Answer a path that neither the bundle nor the backend has.

    In order:
      1. the app is a **single-page app** — the path belongs to its client-side
         router, so serve the entrypoint (200: the page really is the app);
      2. the bundle ships **404.html** and the caller is rendering a page — serve
         it, with a 404 status, so the app owns how "not found" looks;
      3. otherwise the backend's own 404 if it answered one, else a plain 404.

    Step 2 is gated on the caller wanting HTML because an API client asking for
    JSON is better served by the backend's real error than by a web page.
    """
    if mf.get("spa"):
        index = _index_of(aid)
        if index:
            if backend is not None:
                await _release(backend)
            return _serve(index, "/")

    if "text/html" in request.headers.get("accept", ""):
        page = _safe_file(aid, "/" + NOT_FOUND_FILE)
        if page:
            if backend is not None:
                await _release(backend)
            return FileResponse(page, status_code=404,
                                headers={"Cache-Control": NO_CACHE})

    if backend is not None:
        return backend
    return JSONResponse({"error": "not found"}, status_code=404)


@app.api_route("/{_path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH",
                                         "DELETE", "OPTIONS"])
async def resolve(request: Request, _path: str = ""):
    aid = _app_id(request.headers.get("host", ""))

    # A request carrying our own marker was forwarded by this server and has come
    # straight back, which means Traefik matched the frontend router instead of
    # the backend's — the backend container is not running. Say exactly that,
    # with a header the forwarding side recognises, and stop: serving a file here
    # would hand the caller the site's homepage in place of the API's answer.
    if request.headers.get(BACKEND_HEADER) == BACKEND_TOKEN:
        return JSONResponse({"error": "backend has no route", "app": aid},
                            status_code=503, headers={DOWN_HEADER: "1"})

    if not aid or aid == SELF_APP_ID or not (ROOT / aid).is_dir():
        return JSONResponse({"error": "no frontend for this host"}, status_code=404)

    mf = _manifest(aid)
    has_backend = bool(mf.get("has_backend"))
    path = request.url.path

    # 0. Redirects come first, so a rule for a path still present in the bundle
    #    (or still served by the backend) actually takes effect — a redirect that
    #    silently loses to an existing file is the confusing case.
    hit = redirect_rules.match(
        mf.get("redirects") or [], path,
        (request.scope.get("query_string") or b"").decode("latin-1"))
    if hit:
        location, status = hit
        return RedirectResponse(location, status_code=status,
                                headers={"Cache-Control": NO_CACHE})

    # 1. Anything that isn't a read belongs to the backend. A bundle only ever
    #    answers GET/HEAD, so there is nothing to check first.
    if request.method not in ("GET", "HEAD"):
        return await _proxy(request, aid) if has_backend else JSONResponse(
            {"error": "no backend"}, status_code=404)

    # 2. A real file in the bundle wins. A directory resolves to its index, the
    #    way any web server serves "/".
    f = _safe_file(aid, path)
    if f is None and path.endswith("/"):
        f = next((x for x in (_safe_file(aid, path + n) for n in INDEX_FILES)
                  if x), None)
    if f:
        return _serve(f, path)

    # 3. Not a file. With no backend there is nobody else to ask, so nothing has
    #    this path — unless the app says its router owns it.
    if not has_backend:
        return await _not_found(aid, mf, request)

    # 4. There is a backend, so it gets the request — and its answer stands.
    #    This is what makes OAuth callbacks, download links and server-rendered
    #    pages work with nothing declared anywhere: they are simply GETs that are
    #    not files, so they reach the backend like everything else.
    resp = await _proxy(request, aid)

    # 5. The backend has also said "no such thing", so nothing has this path.
    #    Its own 404 is the default answer and is what an API client keeps; the
    #    bundle only gets to speak for a page. Status is known as soon as the
    #    backend's headers arrive, so this costs nothing for a streamed response.
    if resp.status_code == 404:
        return await _not_found(aid, mf, request, backend=resp)
    return resp
