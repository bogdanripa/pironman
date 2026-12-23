"""End-to-end exercise of server.py against a fake Traefik + fake Sablier.

Run it directly: `python web/tests/test_server.py`
(needs fastapi, httpx, uvicorn, websockets).

Simulates the real topology:

    client -> [fake Traefik] -> static host -> [fake Traefik] -> backend

The fake Traefik implements the two routers the platform writes: a backend router
that matches only when the marker header is present AND the container is running,
and a frontend router (Host only) that points at the static host. So when the
backend is "asleep" the forwarded request comes back to the static host, exactly
as it does on the box.
"""
import asyncio, json, os, socket, sys, tempfile, threading
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
(ROOT / "demo").mkdir()
(ROOT / "demo" / "index.html").write_text("<h1>MARKETING PAGE</h1>")
(ROOT / "demo" / ".pironman.json").write_text(json.dumps(
    {"has_backend": True, "redirects": []}))
# A stray bundle in the static host's own directory: it must still 404 its own
# hostname rather than serve whatever was left there.
(ROOT / "web").mkdir()
(ROOT / "web" / "index.html").write_text("<h1>SHOULD NEVER BE SERVED</h1>")
(ROOT / "static-only").mkdir()
(ROOT / "static-only" / "index.html").write_text("<h1>STATIC</h1>")
(ROOT / "static-only" / "404.html").write_text("<h1>CUSTOM 404</h1>")
(ROOT / "static-only" / ".pironman.json").write_text(json.dumps(
    {"has_backend": False, "redirects": []}))
# The same site with client-side routing turned on.
(ROOT / "spa-app").mkdir()
(ROOT / "spa-app" / "index.html").write_text("<h1>SPA SHELL</h1>")
(ROOT / "spa-app" / ".pironman.json").write_text(json.dumps(
    {"has_backend": False, "redirects": [], "spa": True}))


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close()
    return p


WEB_PORT, PROXY_PORT, SABLIER_PORT = free_port(), free_port(), free_port()
# Stands in for anything the static host can reach but must never be asked to:
# the Sablier controller's admin API, coolify, another app's container. A forward
# that lands here means the caller chose the upstream, not us.
ROGUE_PORT = free_port()

os.environ["FRONTEND_ROOT"] = str(ROOT)
os.environ["DOMAIN_SUFFIX"] = "-test.local"
os.environ["TRAEFIK_URL"] = f"http://127.0.0.1:{PROXY_PORT}"
os.environ["SABLIER_URL"] = f"http://127.0.0.1:{SABLIER_PORT}"
os.environ["WAKE_TIMEOUT_SECONDS"] = "5"

# server.py lives one level up; the image copies only *.py from web/, so
# keeping the test in a subdirectory keeps it out of the container.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server  # noqa: E402
server.WAKE_RETRY_DELAY = 0.2
# The budget is wall-clock, so cap it here: the retry path is exercised by the
# dead-backend cases, which would otherwise burn the full production budget
# failing before the assertion runs.
server.WAKE_RETRY_BUDGET = 1.0
server.GATEWAY_RETRY_BUDGET = 1.0

import httpx, uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse, PlainTextResponse  # noqa: E402
from websockets.asyncio.client import connect as ws_connect  # noqa: E402
from websockets.exceptions import ConnectionClosed, InvalidStatus  # noqa: E402

STATE = {"up": False, "wakes": 0, "sablier_ok": True, "seen_host": None,
         "seen_xfh": None, "asked_by": None, "gateway": 0,
         "transient500": 0, "rogue": 0, "seen_raw": None, "seen_query": None,
         # the upgrade the backend last saw, and the handshake it arrived in
         "ws_host": None, "ws_auth": None, "ws_ua": None, "ws_raw": None,
         "ws_query": None, "ws_dupes": None, "ws_disconnect": None,
         "ws_gateway": 0,
         # PIR-88. `enrolled` False: Sablier has no group for the app. `script`
         # is what the marker leg answers next, one entry per arrival:
         # "t500"/"t502"/"t504" as Traefik writes them, "a500"/"a502" as an app
         # does, "down" for no route, "cut" for a connection dropped after the
         # request was read; "ok" or an empty list reaches the app.
         "enrolled": True, "script": [], "sends": 0, "ws_script": []}

# Traefik's own errors as captured from the v3.6.25 binary: Date, Content-Length,
# the bare status text, and `Vary: Accept-Encoding` from the gzip middleware when
# the caller accepts compression. Nothing else — in particular no Content-Type.
# uvicorn's `server` header is turned off for the double, since real ones have none.
BARE = {500: "Internal Server Error", 502: "Bad Gateway", 504: "Gateway Timeout"}


class Bare:
    """Answers scripted Traefik errors without uvicorn's own headers."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        marker = scope["type"] in ("http", "websocket") and any(
            k == server.BACKEND_HEADER.encode() for k, _ in scope["headers"])
        if not marker:
            await self.app(scope, receive, send)
            return
        ws = scope["type"] == "websocket"
        script = STATE["ws_script" if ws else "script"]
        if not ws:
            STATE["sends"] += 1
        step = script.pop(0) if script else "ok"
        if step == "ok":
            await self.app(scope, receive, send)
            return
        await receive()
        if step == "cut":
            # Under ASGI, on purpose: raising would have uvicorn answer a 500.
            receive.__self__.transport.abort()
            return
        kind, status = ("d", 503) if step == "down" else (step[0], int(step[1:]))
        if kind == "d":
            headers, body = [(server.DOWN_HEADER, "1")], b'{"error": "no route"}'
        elif kind == "t":
            body = BARE[status].encode()
            headers = [("content-length", str(len(body)))]
            if any(k == b"accept-encoding" and b"gzip" in v
                   for k, v in scope["headers"]):
                headers.append(("vary", "Accept-Encoding"))
        else:
            body = b'{"error":"upstream model said no","n":%d}' % status
            headers = [("content-type", "application/json"), ("x-app", "mine"),
                       ("content-length", str(len(body)))]
        if ws and kind == "t":
            # uvicorn labels a refused upgrade text/plain; Traefik does not
            # (checked against the real binary), so write its bytes by hand.
            t = receive.__self__.transport
            t.write(b"HTTP/1.1 %d %s\r\nContent-Length: %d\r\n\r\n%s"
                    % (status, body, len(body), body))
            t.close()
            return
        if ws:
            await deny(send, status, headers, body)
            return
        await send({"type": "http.response.start", "status": status,
                    "headers": [(k.encode(), v.encode()) for k, v in headers]})
        await send({"type": "http.response.body", "body": body})

proxy = FastAPI()


@proxy.api_route("/{p:path}", methods=["GET", "POST", "PUT", "DELETE", "HEAD"])
async def route(request: Request, p: str = ""):
    """The two Traefik routers, in priority order."""
    marker = request.headers.get(server.BACKEND_HEADER) == server.BACKEND_TOKEN
    # Traefik answering 502 on its own account: it HAS a router for the backend
    # but no healthy container behind it. Carries none of our headers, which is
    # exactly why it used to be forwarded to the caller as if the app had said
    # it. `gateway` counts down so a test can make the window transient, the way
    # the real one is on a deploy.
    if marker and STATE["gateway"] > 0:
        STATE["gateway"] -= 1
        return PlainTextResponse("Bad Gateway", status_code=502)
    # Traefik answering 500 in ~1ms as its service is re-created — seen on the
    # box right after a successful wake, with the app's own log clean.
    # Gated on "up": the real one appears on the retry that FOLLOWS a successful
    # wake, not on the probe that discovers the app asleep. Firing it on the
    # probe would test the opposite rule (an awake app's own 500, passed
    # straight through) — which the next case covers deliberately.
    if marker and STATE["up"] and STATE["transient500"] > 0:
        STATE["transient500"] -= 1
        return PlainTextResponse("Internal Server Error", status_code=500)
    if marker and STATE["up"]:
        # backend router matched -> the app itself
        STATE["seen_host"] = request.headers.get("host")
        STATE["seen_xfh"] = request.headers.get("x-forwarded-host")
        # The bytes as the caller sent them, not the decoded path: the whole
        # point of _upstream_url is that %2F and %3F survive the hop.
        STATE["seen_raw"] = request.scope.get("raw_path")
        STATE["seen_query"] = (request.scope.get("query_string") or b"").decode()
        if request.url.path == "/sse":
            from fastapi.responses import StreamingResponse
            async def gen():
                for i in range(3):
                    yield f"data: {i}\n\n".encode()
                    await asyncio.sleep(0.4)
            return StreamingResponse(gen(), media_type="text/event-stream")
        if request.url.path == "/gzipped":
            # What Traefik's gzip middleware does to any response over ~1KB.
            import gzip as _gzip
            from fastapi.responses import Response as _Resp
            page = ("<html><body>" + "CONSENT PAGE " * 200 + "</body></html>").encode()
            return _Resp(_gzip.compress(page), media_type="text/html",
                         headers={"content-encoding": "gzip"})
        if request.url.path == "/auth/callback":
            # What an OAuth callback does: clear the state cookie it set before
            # the redirect, and set the session. TWO Set-Cookie headers, one
            # response. The first carries a comma inside its own value
            # (`Expires=Wed, 09 Jun 2027`) — which is what makes a comma-joined
            # pair unsplittable by the browser rather than merely ugly.
            from fastapi.responses import Response as _R
            resp = _R(status_code=302)
            resp.raw_headers = [
                (b"location", b"/app"),
                (b"set-cookie",
                 b"oauth_state=; Path=/; Expires=Wed, 09 Jun 2027 10:18:14 GMT"),
                (b"set-cookie", b"session=abc123; Path=/; HttpOnly; SameSite=Lax"),
            ]
            return resp
        if request.url.path.startswith("/api/"):
            return JSONResponse({"backend": True, "path": request.url.path})
        return JSONResponse({"error": "not_found"}, status_code=404)
    # frontend router matched -> back to the static host.
    #
    # Forwarded from the RAW target, query included. Real Traefik relays the
    # request line it received; re-composing it from the decoded path made this
    # hop lossy in exactly the place the static host's own URL handling is
    # delicate — `%2F` and `%3F` arrived already flattened, and the query was
    # dropped — so a test could not see either bug through it.
    raw = (request.scope.get("raw_path") or b"").decode() or request.url.path
    q = (request.scope.get("query_string") or b"").decode()
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.request(
            request.method,
            f"http://127.0.0.1:{WEB_PORT}{raw}" + (f"?{q}" if q else ""),
            headers={k: v for k, v in request.headers.items()},
            content=await request.body())
    # multi_items(), not .items(): real Traefik relays repeated headers, and a
    # double that folds them would hide exactly the bug this file now tests —
    # the static host could be fixed and the assertion would still see one
    # mangled Set-Cookie, coming from the test double rather than from the code
    # under test. A test double that shares the defect under test is worse than
    # no double at all.
    out = PlainTextResponse(r.text, status_code=r.status_code)
    out.raw_headers = [
        (k.encode("latin-1"), v.encode("latin-1"))
        for k, v in r.headers.multi_items()
        if k.lower() not in ("content-length", "content-encoding")]
    return out


class ProxyWs:
    """The same two routers, for an upgrade.

    Written as pure ASGI rather than with FastAPI's @websocket, because a
    refused handshake has to carry a real HTTP status — which is the whole
    behaviour under test, and which Starlette's WebSocket cannot send. Three
    cases, in the order real Traefik would decide them:

      - marker + container running -> the backend itself;
      - marker + container stopped -> the FRONTEND router matched, so the static
        host received its own forward back and answered 503 + the down header.
        Traefik relays that denial to the forwarding side, which is what this
        returns. (Simulated rather than proxied back into the static host: a
        double that re-implemented upgrade proxying to test upgrade proxying
        would be testing itself.)
      - no marker -> nothing on this box would do that. The static host always
        stamps the marker, so an unmarked upgrade here is a bug in it, and 400
        makes that visible instead of quietly working.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "websocket":
            await self.app(scope, receive, send)
            return
        await receive()
        names = [k.decode().lower() for k, _ in scope["headers"]]
        hdrs = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        marker = hdrs.get(server.BACKEND_HEADER) == server.BACKEND_TOKEN
        if not marker:
            await deny(send, 400, [], b"unmarked upgrade")
            return
        if not STATE["up"]:
            await deny(send, 503, [(server.DOWN_HEADER, "1")],
                       b'{"error": "backend has no route"}')
            return
        if STATE["ws_gateway"] > 0:
            STATE["ws_gateway"] -= 1
            await deny(send, 502, [], b"Bad Gateway")
            return
        STATE["ws_host"] = hdrs.get("host")
        STATE["ws_auth"] = hdrs.get("authorization")
        STATE["ws_ua"] = hdrs.get("user-agent")
        STATE["ws_raw"] = scope.get("raw_path")
        STATE["ws_query"] = (scope.get("query_string") or b"").decode()
        # A handshake carrying two of any of these is one the backend's own
        # library would reject: the static host must strip the caller's and let
        # its client write them.
        STATE["ws_dupes"] = sorted(n for n in set(names) if names.count(n) > 1)
        if hdrs.get("authorization") != "Bearer good":
            # Exactly the Gepetel device case: an unknown token is refused at
            # the handshake, and the agent is meant to read the 401.
            await deny(send, 401, [("www-authenticate", "Bearer")],
                       b'{"error": "unauthorized"}')
            return
        await send({"type": "websocket.accept",
                    "subprotocol": (scope["subprotocols"] or [None])[0],
                    "headers": [(b"set-cookie", b"ws=1; Path=/")]})
        while True:
            m = await receive()
            if m["type"] == "websocket.disconnect":
                STATE["ws_disconnect"] = m.get("code")
                return
            if m.get("text") is not None:
                if m["text"] == "bye":
                    await send({"type": "websocket.close", "code": 4001,
                                "reason": "told to"})
                    return
                await send({"type": "websocket.send", "text": "t:" + m["text"]})
            else:
                await send({"type": "websocket.send", "bytes": b"b:" + m["bytes"]})


async def deny(send, status, headers, body):
    await send({"type": "websocket.http.response.start", "status": status,
                "headers": [(k.encode(), v.encode()) for k, v in headers]})
    await send({"type": "websocket.http.response.body", "body": body})


proxy.add_middleware(ProxyWs)
proxy.add_middleware(Bare)


sablier = FastAPI()


@sablier.get("/api/strategies/blocking")
async def blocking(group: str = "", names: str = "", session_duration: str = "",
                   timeout: str = ""):
    """Real Sablier answers by group OR by name. Ours enrols by group — the
    container's name carries a deploy timestamp — so a wake asked for by name
    finds nothing, which is a 500 in practice."""
    STATE["wakes"] += 1
    STATE["asked_by"] = "group" if group else "names" if names else None
    if group and not STATE["enrolled"]:
        return JSONResponse({"title": "Group not found", "status": 404},
                            status_code=404)
    if not group:
        return JSONResponse({"error": "no such instance"}, status_code=500)
    if not STATE["sablier_ok"]:
        return JSONResponse({"error": "nope"}, status_code=500)
    STATE["up"] = True
    return {"instances": [{"name": group, "status": "ready"}]}


def serve(app, port, **kw):
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port,
                         log_level="error", **kw)
    threading.Thread(target=uvicorn.Server(cfg).run, daemon=True).start()


serve(server.app, WEB_PORT)
serve(proxy, PROXY_PORT, server_header=False)
serve(sablier, SABLIER_PORT)

rogue = FastAPI()


@rogue.api_route("/{p:path}", methods=["GET", "POST", "PUT", "DELETE", "HEAD"])
async def rogue_route(p: str = ""):
    STATE["rogue"] += 1
    return PlainTextResponse("PWNED")


serve(rogue, ROGUE_PORT)


def ws_dial(path, host="demo-test.local", **kw):
    """An upgrade at the static host, with the app's hostname in the handshake.

    The Host must come from the URI — a client library writes its own, and two
    Host headers is not a handshake any server accepts — so the TCP connection
    is made here by hand and handed over, which is the same thing server.py does
    on its own leg.
    """
    s = socket.create_connection(("127.0.0.1", WEB_PORT))
    return ws_connect(f"ws://{host}{path}", sock=s, open_timeout=20,
                      ping_interval=None, max_size=None, proxy=None, **kw)


async def main():
    await asyncio.sleep(1.2)
    base = f"http://127.0.0.1:{PROXY_PORT}"          # enter through "Traefik"
    H = {"Host": "demo-test.local"}
    fails = []

    def check(name, cond, detail=""):
        print(("  ok   " if cond else "  FAIL ") + name + (f"  {detail}" if detail else ""))
        if not cond:
            fails.append(name)

    async with httpx.AsyncClient(timeout=60) as c:
        print("\n[backend running]")
        STATE["up"] = True
        r = await c.get(base + "/", headers=H)
        check("GET / serves the bundle", "MARKETING PAGE" in r.text, r.status_code)
        r = await c.get(base + "/api/thing", headers=H)
        check("GET /api/* reaches the backend",
              r.status_code == 200 and r.json().get("backend"), r.text[:60])
        check("backend sees the REAL public host",
              STATE["seen_host"] == "demo-test.local", STATE["seen_host"])

        # An encoded slash used to move the upstream authority: the decoded path
        # started `//`, which is an RFC 3986 network-path reference, so the URL
        # join replaced the proxy with a host of the caller's choosing.
        STATE["rogue"] = 0
        r = await c.get(base + f"/%2F127.0.0.1:{ROGUE_PORT}%2Fpwn", headers=H)
        check("an encoded slash cannot redirect the forward off-platform",
              STATE["rogue"] == 0 and "PWNED" not in r.text,
              f"{r.status_code} rogue={STATE['rogue']} {r.text[:40]}")
        # Same shape, unresolvable: this is what the box logged — the whole retry
        # budget spent on a name the caller invented, then our own 502.
        r = await c.get(base + "/%2Fnot-a-host.invalid%2Fx", headers=H)
        check("an encoded slash is a path, not a 502 from a failed lookup",
              r.status_code != 502, r.status_code)
        r = await c.get(base + "/api/a%2Fb%3Fc?q=1", headers=H)
        check("the backend sees the path encoded as the caller sent it",
              STATE["seen_raw"] == b"/api/a%2Fb%3Fc" and STATE["seen_query"] == "q=1",
              f"{STATE['seen_raw']!r} query={STATE['seen_query']!r}")
        r = await c.get(base + "/deep/link", headers={**H, "Accept": "text/html"})
        check("a browser deep link is a 404, not the homepage",
              r.status_code == 404 and "MARKETING PAGE" not in r.text,
              f"{r.status_code} {r.text[:40]}")
        r = await c.get(base + "/deep/link", headers={**H, "Accept": "application/json"})
        check("json client keeps the backend's 404", r.status_code == 404, r.text[:60])
        r = await c.get(base + "/.pironman.json", headers=H)
        check("manifest is never served", "has_backend" not in r.text, r.text[:60])

        print("\n[two Set-Cookie headers survive the hop]")
        # A response may repeat a header. httpx folds repeats when asked for a
        # mapping — dict(Headers([("set-cookie","a=1"),("set-cookie","b=2")]))
        # is {"set-cookie": "a=1, b=2"} — and for Set-Cookie that is fatal,
        # because a cookie value may itself contain a comma, so the browser
        # cannot split the join back apart. It keeps one malformed cookie and
        # drops the other — so an OAuth callback that clears a state cookie AND
        # sets a session loses the session.
        #
        # This was filed as the cause of a `tasks` sign-in failure on
        # 2026-09-24 and was not: that fault stopped after an app deploy, 7.5
        # minutes before the fix shipped. The corruption is real all the same,
        # which is what this case pins.
        STATE["up"] = True
        r = await c.get(base + "/auth/callback", headers=H,
                        follow_redirects=False)
        cookies = [v for k, v in r.headers.multi_items()
                   if k.lower() == "set-cookie"]
        check("BOTH Set-Cookie headers arrive, as two headers",
              len(cookies) == 2, f"{len(cookies)}: {cookies}")
        check("the session cookie is intact and unjoined",
              any(v.startswith("session=abc123;") for v in cookies), str(cookies))
        check("the cleared cookie is intact, comma in Expires and all",
              any(v.startswith("oauth_state=;") and "Expires=Wed, 09 Jun 2027" in v
                  for v in cookies), str(cookies))
        check("neither header contains the other (no comma-join)",
              not any("session=" in v and "oauth_state=" in v for v in cookies),
              str(cookies))
        check("the redirect itself still works", r.status_code == 302
              and r.headers.get("location") == "/app",
              f"{r.status_code} {r.headers.get('location')}")
        # The rewrite builds raw_headers by hand, so the ordinary headers have
        # to be checked too — dropping them would be a silent regression that
        # no cookie assertion would catch.
        check("cache-control is still forced to no-store",
              r.headers.get("cache-control") == server.NO_STORE,
              r.headers.get("cache-control"))
        # `connection` is the backend's, and must not be relayed. NOT
        # transfer-encoding: every HTTP/1.1 server sets its own for a streamed
        # body, so the one the client sees here belongs to the last hop, not to
        # the backend — asserting its absence tests the web server, not this
        # code. A stale content-length is the real hazard, because it would
        # contradict the streamed body.
        check("the backend's hop-by-hop headers are not relayed",
              "connection" not in r.headers and "content-length" not in r.headers,
              str([k for k in r.headers]))

        print("\n[backend asleep -> wakes]")
        STATE["up"] = False; STATE["wakes"] = 0
        r = await c.get(base + "/api/thing", headers=H)
        check("asleep backend is woken and the request succeeds",
              r.status_code == 200 and r.json().get("backend"), r.text[:80])
        check("Sablier was called exactly once", STATE["wakes"] == 1, STATE["wakes"])
        check("the wake asks by group, not container name",
              STATE["asked_by"] == "group", STATE["asked_by"])

        print("\n[backend asleep, browser navigation]")
        STATE["up"] = False; STATE["wakes"] = 0
        r = await c.get(base + "/api/thing", headers={**H, "Accept": "text/html"})
        check("navigation to an API path still wakes the backend",
              r.status_code == 200 and "MARKETING" not in r.text, r.text[:60])

        print("\n[Traefik answers 502 while the backend is coming up]")
        # The real bug: for a second or two after a deploy Traefik has the
        # router but no healthy server, and answers 502 itself. It carries none
        # of our headers, so it used to be streamed to the caller verbatim with
        # no wake attempted — a request the platform could have served, failed.
        STATE["up"] = True; STATE["gateway"] = 2; STATE["wakes"] = 0
        r = await c.get(base + "/api/thing", headers=H)
        check("a transient gateway 502 is retried, not handed to the caller",
              r.status_code == 200 and r.json().get("backend"), r.text[:80])

        print("\n[the app itself keeps answering 502]")
        # The other side of the same coin: if it really is the app's error, the
        # app's error is what the caller must get -- not an invented one of ours.
        STATE["up"] = True; STATE["gateway"] = 9999; STATE["wakes"] = 0
        r = await c.get(base + "/api/thing", headers=H)
        check("a persistent 502 passes the backend's own response through",
              r.status_code == 502 and "Bad Gateway" in r.text, r.text[:60])
        STATE["gateway"] = 0

        print("\n[Traefik answers 500 in the wake window]")
        # Only retried INSIDE the wake loop. A 500 is the commonest legitimate
        # app error, so it must never be retried on the first probe -- see the
        # next case, which asserts exactly that.
        STATE["up"] = False; STATE["transient500"] = 1; STATE["wakes"] = 0
        r = await c.get(base + "/api/thing", headers=H)
        check("a transient 500 after the wake is retried, not passed on",
              r.status_code == 200 and r.json().get("backend"), r.text[:80])

        print("\n[a second request's first probe gets the 500 during a wake]")
        # 2026-11-13 on bt-gateway: one request woke the app, and a second one
        # arriving in that window hit Traefik's re-create 500 on its FIRST probe,
        # which used to be passed straight through. A wake has just been served
        # above, so this app's wake window is open.
        STATE["up"] = True; STATE["transient500"] = 1; STATE["wakes"] = 0
        check("the wake window is open after a wake",
              server._wake_window("demo"), dict(server._waking))
        r = await c.get(base + "/api/thing", headers=H)
        check("a first-probe 500 during a wake is retried and served",
              r.status_code == 200 and r.json().get("backend"),
              f"{r.status_code} {r.text[:60]}")
        check("and the transient was actually hit", STATE["transient500"] == 0,
              STATE["transient500"])
        check("and Sablier was not asked: the app answered, so it is up",
              STATE["wakes"] == 0, STATE["wakes"])

        print("\n[a first-probe 500 while a wake is still in flight]")
        server._waking.clear()
        server._wake_begin("demo")          # another request is mid-wake
        try:
            STATE["up"] = True; STATE["transient500"] = 1; STATE["wakes"] = 0
            r = await c.get(base + "/api/thing", headers=H)
            check("a first-probe 500 with a wake open is retried and served",
                  r.status_code == 200 and r.json().get("backend"),
                  f"{r.status_code} {r.text[:60]}")
        finally:
            server._wake_end("demo")
        check("the window stays open for the grace period after",
              server._wake_window("demo"), dict(server._waking))

        print("\n[an awake app's own 500 is NOT retried]")
        # The backend is up, so the first probe reaches it and its 500 is the
        # real answer. Retrying here would bury a genuine application failure.
        # No wake in flight: close the window the cases above left open.
        server._waking.clear()
        STATE["up"] = True; STATE["transient500"] = 99; STATE["wakes"] = 0
        r = await c.get(base + "/api/thing", headers=H)
        check("an awake app's 500 goes straight to the caller",
              r.status_code == 500, r.status_code)
        check("and no wake was attempted for it", STATE["wakes"] == 0, STATE["wakes"])
        check("it was passed through on the first attempt",
              STATE["transient500"] == 98, 99 - STATE["transient500"])
        STATE["transient500"] = 0

        print("\n[a real 500 inside the window does not keep the window open]")
        # PIR-56 review: a request that took the slow path only BECAUSE of the
        # window used to open and re-close it itself, pushing it WAKE_GRACE past
        # its own end. An app answering 500 to a request every few seconds then
        # never left the window, and every real 500 was re-sent for the whole
        # budget. Only a real wake may open or extend it.
        grace = server.WAKE_GRACE
        server.WAKE_GRACE = 0.5             # shorter than the 1s retry budget
        try:
            server._waking.clear()
            STATE["up"] = False; STATE["transient500"] = 0; STATE["wakes"] = 0
            r = await c.get(base + "/api/thing", headers=H)   # one real wake
            check("a real wake opens the window",
                  r.status_code == 200 and STATE["wakes"] == 1
                  and server._wake_window("demo"), STATE["wakes"])
            STATE["transient500"] = 999; STATE["wakes"] = 0
            r = await c.get(base + "/api/thing", headers=H)   # real 500, in window
            check("a real 500 in the window is still the caller's in the end",
                  r.status_code == 500, r.status_code)
            check("and it did not ask Sablier", STATE["wakes"] == 0, STATE["wakes"])
            check("and the window closed on the real wake's schedule, not its own",
                  not server._wake_window("demo"), dict(server._waking))
            before = STATE["transient500"]
            r = await c.get(base + "/api/thing", headers=H)   # real 500, after
            check("the next real 500 goes through on the first attempt",
                  r.status_code == 500 and before - STATE["transient500"] == 1,
                  f"{r.status_code}, {before - STATE['transient500']} sends")
            check("with no wake", STATE["wakes"] == 0, STATE["wakes"])
        finally:
            server.WAKE_GRACE = grace
            server._waking.clear()
            STATE["transient500"] = 0; STATE["wakes"] = 0

        print("\n[wake fails]")
        STATE["up"] = False; STATE["sablier_ok"] = False; STATE["wakes"] = 0
        r = await c.get(base + "/api/thing", headers={**H, "Accept": "text/html"})
        check("unreachable backend is a 502, NOT the homepage",
              r.status_code == 502 and "MARKETING" not in r.text,
              f"{r.status_code} {r.text[:60]}")
        r = await c.post(base + "/api/write", headers=H, json={"a": 1})
        check("write to a dead backend is a 502 too",
              r.status_code == 502, r.status_code)
        STATE["sablier_ok"] = True

        print("\n[always-on app: errors during its own deploy (PIR-88)]")
        # Straight at the static host: the outer fake-Traefik hop would add
        # headers of its own to what the caller is asserted to receive.
        web = f"http://127.0.0.1:{WEB_PORT}"

        async def hit(method, script, path="/api/thing", **extra):
            server._waking.clear()
            STATE.update(up=True, script=list(script), sends=0, wakes=0)
            return await c.request(method, web + path, headers={**H, **extra})

        STATE["enrolled"] = False
        for step in ("t500", "t502", "t504", "down"):
            r = await hit("GET", [step, step])
            check(f"GET: a transient {step} is retried and served",
                  r.status_code == 200 and STATE["sends"] == 3,
                  f"{r.status_code} sends={STATE['sends']}")
        r = await hit("GET", ["t500"], **{"Accept-Encoding": "identity"})
        check("GET: and without the gzip middleware's Vary on it",
              r.status_code == 200 and STATE["sends"] == 2,
              f"{r.status_code} sends={STATE['sends']}")
        r = await hit("GET", ["cut"])
        check("GET: a connection cut mid-request is retried",
              r.status_code == 200, r.status_code)
        r = await hit("HEAD", ["t500"])
        check("HEAD: a transient 500 is retried", r.status_code == 200
              and STATE["sends"] == 2, f"{r.status_code} {STATE['sends']}")
        r = await hit("GET", ["t500", "a500"])
        check("an app error behind the blip is passed on, not retried further",
              r.status_code == 500 and STATE["sends"] == 2
              and "upstream model" in r.text, f"{r.status_code} {STATE['sends']}")
        r = await hit("GET", ["t502"] * 99)
        check("a proxy error that outlasts the budget arrives as it is",
              r.status_code == 502 and r.text == "Bad Gateway", r.text[:60])

        print("\n[always-on app: its own errors are its answer]")
        for method in ("GET", "POST"):
            for status in (500, 502, 503, 504):
                r = await hit(method, [f"a{status}"])
                check(f"{method}: the app's own {status} arrives unchanged, first time",
                      r.status_code == status and STATE["sends"] == 1
                      and r.text == '{"error":"upstream model said no","n":%d}' % status
                      and r.headers.get("x-app") == "mine",
                      f"{r.status_code} sends={STATE['sends']} {r.text[:50]}")
        await hit("GET", ["a502"])
        check("asking Sablier about it leaves no wake window open",
              not server._wake_window("demo"), dict(server._waking))
        check("and only the group was asked for, not a made-up instance name",
              STATE["wakes"] == 1 and STATE["asked_by"] == "group",
              f"{STATE['wakes']} {STATE['asked_by']}")

        print("\n[always-on app: a POST that may have arrived is sent once]")
        for step, status in (("t500", 500), ("t502", 502), ("t504", 504),
                             ("cut", 502)):
            r = await hit("POST", [step])
            check(f"POST: {step} is not re-sent",
                  r.status_code == status and STATE["sends"] == 1,
                  f"{r.status_code} sends={STATE['sends']}")
        r = await hit("POST", ["down"])
        check("POST: no route means it reached nobody, so it is re-sent",
              r.status_code == 200 and STATE["sends"] == 2,
              f"{r.status_code} sends={STATE['sends']}")
        r = await hit("GET", ["down"] * 99)
        check("no route for the whole budget is a plain 502, without our marker",
              r.status_code == 502 and server.DOWN_HEADER not in r.headers
              and "not running" in r.text, f"{r.status_code} {r.text[:60]}")

        print("\n[Sablier failing is not the same as no such group]")
        STATE["enrolled"] = True; STATE["sablier_ok"] = False
        r = await hit("GET", ["a502"])
        check("a real group that will not start still says so",
              r.status_code == 502 and "could not be started" in r.text, r.text[:80])
        STATE["sablier_ok"] = True
        url, server.SABLIER_URL = server.SABLIER_URL, f"http://127.0.0.1:{free_port()}"
        r = await hit("GET", ["a502"])
        server.SABLIER_URL = url
        check("and so does an unreachable Sablier",
              r.status_code == 502 and "could not be started" in r.text, r.text[:80])

        print("\n[a sleeping app is retried as before, whatever the method]")
        for step in ("t502", "a502", "cut"):
            r = await hit("POST", [step])
            check(f"POST: {step} on an enrolled app is still re-sent",
                  r.status_code == 200 and STATE["sends"] == 2,
                  f"{r.status_code} sends={STATE['sends']}")
        server._waking.clear(); STATE["script"] = []

        print("\n[a compressed backend response]")
        STATE["up"] = True
        r = await c.get(f"http://127.0.0.1:{WEB_PORT}/gzipped",
                        headers={**H, "Accept-Encoding": "gzip"})
        check("a gzipped page decodes rather than arriving as mojibake",
              "CONSENT PAGE" in r.text, r.text[:60])
        check("content-encoding is passed through, not silently dropped",
              r.headers.get("content-encoding") == "gzip",
              r.headers.get("content-encoding"))

        print("\n[SSE streaming, as the MCP transport uses]")
        STATE["up"] = True
        import time
        t0 = time.monotonic(); marks = []
        # straight at the static host: the outer fake-Traefik hop buffers with
        # r.text, which would mask streaming that is actually happening.
        async with c.stream("GET", f"http://127.0.0.1:{WEB_PORT}/sse", headers=H) as resp:
            async for line in resp.aiter_lines():
                if line.startswith("data:"):
                    marks.append(time.monotonic() - t0)
        check("all SSE events arrive", len(marks) == 3, marks)
        check("events stream rather than arriving in one buffered blob",
              len(marks) == 3 and marks[-1] - marks[0] > 0.5,
              [round(m, 2) for m in marks])

        print("\n[the static host's own hostname]")
        r = await c.get(base + "/", headers={"Host": "web-test.local"})
        check("serves no site of its own, even with a bundle present",
              r.status_code == 404 and "NEVER" not in r.text,
              f"{r.status_code} {r.text[:60]}")
        r = await c.get(f"http://127.0.0.1:{WEB_PORT}/_health")
        check("its own healthcheck still answers", r.status_code == 200, r.text[:40])

        print("\n[frontend-only app: a missing path is a 404]")
        H2 = {"Host": "static-only-test.local"}
        r = await c.get(base + "/anything", headers={**H2, "Accept": "text/html"})
        check("an unknown path serves the app's 404.html, with a 404 status",
              r.status_code == 404 and "CUSTOM 404" in r.text,
              f"{r.status_code} {r.text[:40]}")
        check("it is not the homepage", "STATIC" not in r.text)
        r = await c.get(base + "/anything", headers={**H2, "Accept": "application/json"})
        check("a json client gets a plain 404, not a web page",
              r.status_code == 404 and "CUSTOM 404" not in r.text, r.text[:60])
        r = await c.get(base + "/", headers=H2)
        check("the homepage itself still serves", "STATIC" in r.text)
        r = await c.post(base + "/anything", headers=H2, json={})
        check("write with no backend is 404", r.status_code == 404, r.status_code)

        print("\n[spa=true: unmatched paths are client-side routes]")
        H3 = {"Host": "spa-app-test.local"}
        r = await c.get(base + "/deep/route", headers={**H3, "Accept": "text/html"})
        check("a deep link serves the shell with a 200",
              r.status_code == 200 and "SPA SHELL" in r.text,
              f"{r.status_code} {r.text[:40]}")

        print("\n[spa=true with a backend: the shell wins over the backend 404]")
        STATE["up"] = True
        r = await c.get(base + "/deep/route", headers={**H, "Accept": "text/html"})
        check("without spa, the backend's own 404 stands",
              r.status_code == 404 and "MARKETING" not in r.text,
              f"{r.status_code} {r.text[:40]}")

        print("\n[a custom domain]")
        # Exactly what paas-api writes (app/frontends.write_domain_map). The
        # static host derives an app id from a generated hostname by arithmetic
        # and cannot do that for a custom one, so without this file every custom
        # domain 404s from the right machine with the route, DNS and container
        # all healthy — the hardest kind of failure to read.
        (ROOT / ".pironman-domains.json").write_text(
            json.dumps({"shop.example.com": "demo"}))
        STATE["up"] = True
        C = {"Host": "shop.example.com"}
        r = await c.get(base + "/", headers=C)
        check("a custom domain serves the app's bundle",
              "MARKETING PAGE" in r.text, r.status_code)
        r = await c.get(base + "/api/thing", headers=C)
        check("a custom domain reaches the backend",
              r.status_code == 200 and r.json().get("backend"), r.text[:60])
        check("the backend sees the CUSTOM host, not the generated one",
              STATE["seen_host"] == "shop.example.com", STATE["seen_host"])
        STATE["up"] = False; STATE["wakes"] = 0
        r = await c.get(base + "/api/thing", headers=C)
        check("a custom domain wakes a sleeping backend",
              r.status_code == 200 and STATE["wakes"] == 1,
              f"{r.status_code} wakes={STATE['wakes']}")
        r = await c.get(base + "/", headers={"Host": "notmine.example.com"})
        check("a host in nobody's map is a 404, not somebody else's site",
              r.status_code == 404 and "MARKETING" not in r.text,
              f"{r.status_code} {r.text[:40]}")
        # Removing it must take effect without restarting the static host.
        (ROOT / ".pironman-domains.json").write_text("{}")
        os.utime(ROOT / ".pironman-domains.json", (1, 1))
        r = await c.get(base + "/", headers=C)
        check("removing the domain stops it resolving, with no restart",
              r.status_code == 404, r.status_code)

        print("\n[websocket: an upgrade reaches the backend]")
        # Straight at the static host, like the SSE case: the hop in front of it
        # is real Traefik's to make, and it proxies upgrades natively.
        STATE["up"] = True
        async with ws_dial("/device/ws?v=1", subprotocols=["mcp"],
                           additional_headers={"Authorization": "Bearer good",
                                               "User-Agent": "gepetel-agent/0.1"}) as c:
            check("the backend sees the REAL public host",
                  STATE["ws_host"] == "demo-test.local", STATE["ws_host"])
            check("the Authorization header survives the hop",
                  STATE["ws_auth"] == "Bearer good", STATE["ws_auth"])
            check("the caller's user-agent is relayed, not the proxy's own",
                  STATE["ws_ua"] == "gepetel-agent/0.1", STATE["ws_ua"])
            check("path and query arrive as sent",
                  STATE["ws_raw"] == b"/device/ws" and STATE["ws_query"] == "v=1",
                  f"{STATE['ws_raw']!r} query={STATE['ws_query']!r}")
            # Relaying the caller's own handshake headers would put two of each
            # in the backend's handshake, and its library would reject it.
            check("no handshake header is duplicated", STATE["ws_dupes"] == [],
                  STATE["ws_dupes"])
            check("the subprotocol is negotiated end to end",
                  c.subprotocol == "mcp", c.subprotocol)
            check("a header the backend set on its 101 reaches the caller",
                  c.response.headers.get("set-cookie") == "ws=1; Path=/",
                  dict(c.response.headers).get("set-cookie"))
            await c.send("hi")
            check("a text frame round-trips", await c.recv() == "t:hi")
            await c.send(b"\x00\xffbin")
            check("a binary frame round-trips", await c.recv() == b"b:\x00\xffbin")

        print("\n[websocket: a refused handshake is a status, not a close]")
        # The difference this makes: an agent told 401 re-pairs, an agent told
        # "closed" reconnects for ever against a token that will never work.
        STATE["up"] = True
        try:
            async with ws_dial("/device/ws",
                               additional_headers={"Authorization": "Bearer wrong"}):
                check("a bad token is refused", False, "connected anyway")
        except InvalidStatus as e:
            r = e.response
            check("a bad token comes back as the backend's own 401",
                  r.status_code == 401, r.status_code)
            check("its headers and body come with it",
                  r.headers.get("www-authenticate") == "Bearer"
                  and b"unauthorized" in bytes(r.body or b""),
                  f"{dict(r.headers)} {bytes(r.body or b'')[:40]}")

        print("\n[websocket: a sleeping backend is woken]")
        STATE["up"] = False; STATE["wakes"] = 0
        async with ws_dial("/device/ws",
                           additional_headers={"Authorization": "Bearer good"}) as c:
            await c.send("hi")
            check("the upgrade succeeds after a wake", await c.recv() == "t:hi")
        check("Sablier was called exactly once", STATE["wakes"] == 1, STATE["wakes"])

        print("\n[websocket: a transient gateway 502 is retried]")
        STATE["up"] = True; STATE["ws_gateway"] = 2
        async with ws_dial("/device/ws",
                           additional_headers={"Authorization": "Bearer good"}) as c:
            await c.send("hi")
            check("a 502 from the proxy is retried, not handed to the caller",
                  await c.recv() == "t:hi")
        STATE["ws_gateway"] = 0

        print("\n[websocket: always-on app]")
        STATE["enrolled"] = False
        server._waking.clear()
        for step in ("t500", "t502", "down"):
            STATE["ws_script"] = [step, step]
            async with ws_dial("/device/ws",
                               additional_headers={"Authorization": "Bearer good"}) as c:
                await c.send("hi")
                check(f"a transient {step} is retried and upgraded",
                      await c.recv() == "t:hi")
        for step in ("a500", "a502"):
            STATE["ws_script"] = [step, "ok"]
            try:
                async with ws_dial("/device/ws", additional_headers={
                        "Authorization": "Bearer good"}):
                    check(f"the app's own {step} stands", False, "connected")
            except InvalidStatus as e:
                check(f"the app's own {step} stands, first time",
                      e.response.status_code == int(step[1:])
                      and b"upstream model" in bytes(e.response.body or b"")
                      and STATE["ws_script"] == ["ok"], e.response.status_code)
        STATE["enrolled"] = True; STATE["ws_script"] = []

        print("\n[websocket: close code and reason are relayed]")
        STATE["up"] = True
        async with ws_dial("/device/ws",
                           additional_headers={"Authorization": "Bearer good"}) as c:
            await c.send("bye")
            try:
                await c.recv()
                check("the backend's close reaches the caller", False, "no close")
            except ConnectionClosed:
                check("the backend's own close code arrives",
                      c.close_code == 4001, c.close_code)
                check("and its reason with it",
                      c.close_reason == "told to", repr(c.close_reason))

        print("\n[websocket: the caller going away closes the backend leg]")
        STATE["up"] = True; STATE["ws_disconnect"] = None
        c = await ws_dial("/device/ws",
                          additional_headers={"Authorization": "Bearer good"})
        await c.send("hi"); await c.recv()
        await c.close(code=4002)
        for _ in range(40):
            if STATE["ws_disconnect"] is not None:
                break
            await asyncio.sleep(0.05)
        check("the backend is told the caller is gone, not left holding a socket",
              STATE["ws_disconnect"] is not None, STATE["ws_disconnect"])

        print("\n[websocket: an upgrade carrying our own marker]")
        # The loop guard, on the upgrade path. Traefik had no backend router, so
        # the forward came back here — and the forwarding side has to be able to
        # tell that from the backend's own answer, which is what the header does.
        try:
            async with ws_dial("/device/ws", additional_headers={
                    server.BACKEND_HEADER: server.BACKEND_TOKEN}):
                check("our own forward is refused", False, "connected anyway")
        except InvalidStatus as e:
            check("it is 503 with the down marker, not a served file",
                  e.response.status_code == 503
                  and e.response.headers.get(server.DOWN_HEADER) == "1",
                  f"{e.response.status_code} {dict(e.response.headers)}")

        print("\n[websocket: nothing to upgrade to]")
        for host, label in (("static-only-test.local", "a frontend-only app"),
                            ("web-test.local", "the static host's own hostname"),
                            ("notmine.example.com", "a host in nobody's map")):
            try:
                async with ws_dial("/device/ws", host=host):
                    check(f"{label} refuses the upgrade", False, "connected anyway")
            except InvalidStatus as e:
                check(f"{label} refuses the upgrade with a 404",
                      e.response.status_code == 404
                      and b"<h1>" not in bytes(e.response.body or b""),
                      f"{e.response.status_code} {bytes(e.response.body or b'')[:40]}")

        print("\n[websocket: the wake fails]")
        STATE["up"] = False; STATE["sablier_ok"] = False
        try:
            async with ws_dial("/device/ws",
                               additional_headers={"Authorization": "Bearer good"}):
                check("a dead backend refuses the upgrade", False, "connected anyway")
        except InvalidStatus as e:
            check("a backend that cannot be started is a 502",
                  e.response.status_code == 502, e.response.status_code)
        STATE["sablier_ok"] = True

        print("\n[websocket: a custom domain]")
        (ROOT / ".pironman-domains.json").write_text(
            json.dumps({"shop.example.com": "demo"}))
        os.utime(ROOT / ".pironman-domains.json", (2, 2))
        STATE["up"] = True
        async with ws_dial("/device/ws", host="shop.example.com",
                           additional_headers={"Authorization": "Bearer good"}) as c:
            await c.send("hi")
            check("a custom domain can hold a socket", await c.recv() == "t:hi")
            check("and the backend sees the custom host",
                  STATE["ws_host"] == "shop.example.com", STATE["ws_host"])
        (ROOT / ".pironman-domains.json").write_text("{}")
        os.utime(ROOT / ".pironman-domains.json", (1, 1))

    print("\n" + ("ALL PASS" if not fails else f"FAILURES: {fails}"))
    return 1 if fails else 0


sys.exit(asyncio.run(main()))
