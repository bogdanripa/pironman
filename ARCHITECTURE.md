# Pironman — Raspberry Pi PaaS architecture

This document describes the self-hosted platform that `paas-api` (this repo, aka
**pironman** / the "Prionman" MCP server) controls. It doubles as memory for
future work and as a replication guide for anyone wanting to build the same thing
on their own hardware.

The short version: a **Raspberry Pi 5 at home runs [Coolify](https://coolify.io)
as a mini-Heroku**. Each app is a Docker container with an automatic HTTPS URL.
`paas-api` is a thin FastAPI control plane on top of Coolify that also exposes
every operation as an **MCP server**, so an LLM (Claude, via a claude.ai
connector) can deploy and operate the whole box conversationally. Traffic enters
through Cloudflare → Traefik, apps scale to zero when idle (Sablier), deploys are
automated end to end (CI pushes an image; the box notices and redeploys
itself), and
traffic analytics are harvested automatically from the shared proxy log.

---

## 1. Hardware & host

- **Raspberry Pi 5**, `linux/arm64`. This is the single most important
  constraint: **every image must be built for arm64** or it pulls fine and then
  dies with an exec-format error.
- Raspberry Pi OS. One disk (SD/SSD) — disk is the real capacity ceiling, not
  RAM or CPU.
- Docker Engine, with the Docker socket (`/var/run/docker.sock`) as the universal
  control surface — Coolify, Traefik, Sablier and `paas-api` all drive Docker
  through it.

> **Gotcha — `docker stats` shows 0 RAM.** Raspberry Pi OS ships with the kernel
> **memory cgroup controller disabled**, so Docker cannot report per-container
> memory (CPU still works). Fix once: add `cgroup_enable=memory cgroup_memory=1`
> to the single line in `/boot/firmware/cmdline.txt` and reboot.

### Where things live on the host

| Path | What |
|---|---|
| **`/opt/paas/`** | **This repository, cloned on the Pi.** The working copy on the box. |
| `/opt/paas/app/cronmatch.py` | Imported directly by `paas-cron-dispatch` via `sys.path` |
| `/usr/local/bin/pdb` | Database provisioning helper, also bind-mounted into `paas-api` |
| `/usr/local/bin/paas-cron-dispatch` | Host cron dispatcher (every minute) |
| `/usr/local/bin/paas-watchdog` | Host liveness watchdog (every 5 minutes) |
| `/var/lib/paas-watchdog/state.json` | Watchdog's edge-trigger state |
| `/var/log/paas-cron.log`, `/var/log/paas-watchdog.log` | Their output. The cron log gets a line only when a job actually fires, so with no enabled crons it stops growing entirely — its mtime is a measure of cron activity, never of dispatcher liveness (use `task_heartbeat`). The watchdog writes every pass, so its tail *is* current. |
| `/usr/local/bin/docker-destroy-log` | Records every container **destroy** event (§9) |
| `/etc/systemd/system/docker-destroy-log.service` | Runs it, `Restart=always`, enabled at boot |
| `/var/log/docker-destroy.log` | Its output — rotated weekly, kept 8 weeks |

`/opt/paas` is the path to reach for from `host_run_script` (§5b): it is where a
`git pull` happens, where the host-side scripts are copied *from*, and the only
place on the box where this code exists as files rather than as a built image.

That distinction matters and is easy to get wrong. The host scripts are
**copied** to `/usr/local/bin`, not run from the clone — so editing
`/opt/paas/paas-cron-dispatch` changes nothing until it is copied over, and a
`git pull` alone never updates them:

```sh
cd /opt/paas && git pull
sudo cp paas-cron-dispatch paas-watchdog /usr/local/bin/
```

The clone is owned by **`admin:admin`**, and no `safe.directory` exception is
configured, so *every* git command there fails for root — not just `fetch` over
its SSH remote, but a read-only `git -C /opt/paas log` too (`fatal: detected
dubious ownership`). `host_run_script` is root, so run git there as the owner:
`su -s /bin/sh -c 'git -C /opt/paas pull' admin`. Plain file reads (`md5sum`,
`cat`) are unaffected.

Which is why **`md5sum /usr/local/bin/paas-* ` against `/opt/paas` cannot answer
"are the host scripts current"** on its own. It compares two things that drift
together: the clone is itself a checkout that nobody has to update, and it is
routinely behind `origin/main` (on 2026-08-24 it sat at `ef5c5dc` while main was
at `3f5648a`). Equal md5s there mean only "the copy step was run since the last
pull". Compare the installed scripts against a **fresh checkout of `main`**, or
confirm `git log <clone-HEAD>..origin/main -- paas-cron-dispatch paas-watchdog`
is empty, before concluding there is no drift.

`paas-api` itself is the opposite: it runs from a **built image**, so the clone
is not what serves requests and editing files there has no effect on the running
control plane. Only CI and a redeploy change that.

---

## 2. The stack, top to bottom

```mermaid
flowchart TD
    U[User / bot] -->|HTTPS| CF[Cloudflare edge]
    CF -->|HTTP, real IP in CF-Connecting-Ip| TR[Traefik v3.6 · coolify-proxy]
    TR -->|route by Host| WEB[web · static host]
    WEB -->|bundle| U
    WEB -->|not a file: forward + marker header| TR
    WEB -->|wake if stopped| SB[Sablier]
    SB -.->|start container on demand| APP
    TR -->|route by Host + marker| APP[App container :80]
    subgraph Coolify control
      CO[coolify] --- CDB[(coolify-db · Postgres)]
      CO --- CR[(coolify-redis)]
      CO --- RT[coolify-realtime]
      CO --- SEN[coolify-sentinel]
    end
    CO -->|creates/deploys containers, writes Traefik labels| APP
    API[paas-api · pironman MCP] -->|REST| CO
    API -->|docker.sock| TR
    API -->|docker exec| DBs[(per-app Postgres / Mongo)]
    APP --> DBs
    CLAUDE[Claude connector] -->|MCP /mcp| API
```

**Request path:** Cloudflare terminates TLS and forwards HTTP to Traefik
(`coolify-proxy`). Because we're behind Cloudflare, the **real client IP is in the
`CF-Connecting-Ip` header**, not the socket. Traefik routes by `Host` to the app
container on **port 80** — or, for an app with a frontend or one that sleeps, to
the **static host**, which serves the bundle and forwards the rest (§9b). A
sleeping app is started by the static host calling Sablier directly (§9c), not by
the Traefik plugin: the plugin cannot help, because Traefik has no route to a
stopped container in the first place. The caller waits a few seconds; there is no
"starting" page.

**Control path:** Coolify owns the lifecycle (create/deploy/delete containers,
generate Traefik labels, provision databases). `paas-api` is a facade over
Coolify's REST API plus direct Docker/DB access via the mounted socket.

---

## 3. Containers on the box

| Container | Role |
|---|---|
| `coolify` | The Coolify app (orchestrator + UI/API) |
| `coolify-db` | Coolify's own Postgres |
| `coolify-redis` | Coolify queue/cache |
| `coolify-realtime` | Websockets for the UI |
| `coolify-sentinel` | Coolify host metrics agent |
| `coolify-proxy` | **Traefik v3.6** — the edge proxy, with the Sablier plugin |
| *(a `<uuid>-<timestamp>` container)* | `sablierapp/sablier` — scale-to-zero controller (:10000). **No container is named `sablier`**: it is itself a Coolify application, so it carries a uuid+timestamp name like any app and `--filter name=sablier` finds nothing. **Find it by image.** The `sablier` in `sablierUrl=http://sablier:10000` is a Docker **network alias**, not a container name. It has a Coolify `applications` row but no `apps` row — Coolify-managed, not platform-managed |
| `<uuid>-<timestamp>` | An **app** container. The name is the Coolify resource uuid + a deploy timestamp, so **it changes on every deploy** — unless the app has consistent naming on (below), when it is the bare uuid |
| `api` (`paas-api`) | **This control plane.** Also an app, but self-managing |

App container names look like `khmhpu3k4rd7a6vwzfq3t922-151340268225`. The stable
identity is the **uuid prefix** (`coolify_uuid` in the `apps` table); the suffix
changes each redeploy — a fact that matters for anything that references a
container by name (see the Sablier gotcha in §9).

**The suffix is not guaranteed.** Coolify's `generateApplicationContainerName()`
returns the bare uuid when the app has
`application_settings.is_consistent_container_name_enabled`, and uuid+timestamp
otherwise. Both forms exist on this box. Match on the **uuid prefix**, never on
the presence of a suffix — and never assume the prefix identifies exactly *one*
container, because **turning that flag on mid-life orphans the container that was
running at the time** (§12).

Renaming them is not an option: Coolify manages containers by that name and would
regenerate it on the next deploy. Instead they are made *resolvable* — the
Coolify application is named after the app id at creation, and every custom-label
write stamps `pironman.app=<app-id>` on the container. `tools/papps` uses those
to list containers by app name, state and restart policy.

---

## 4. Networking & domains

- Every app is published at **`https://<app-id>-coolify.bogdanripa.com`**
  (`DOMAIN_SUFFIX = -coolify.bogdanripa.com`). Wildcard DNS + Cloudflare, so
  creating an app needs no DNS/cert/proxy step.
- **App ids become hostnames**: lowercase, alphanumeric + hyphens, one flat
  label, fixed at creation.
- Coolify stores app origins as `http://…` (not https): Cloudflare terminates
  TLS at the edge, and https here would make Traefik redirect-loop.
- **Apps must listen on port 80 on BOTH IP families** — not 3000/8080 (→ 502).
  Two clients connect from opposite directions, so each wrong bind fails
  differently:
  - **IPv4-only (`0.0.0.0`)** — the in-container healthcheck hits `localhost`,
    which resolves to `::1` first, is refused, and Coolify rolls the deploy back
    even though the app serves fine externally.
  - **IPv6-only** — the healthcheck passes and the container reports *healthy*,
    but Traefik connects to the container's IPv4 address, is refused, and every
    request 502s. The nastier failure: healthy container, dead site.

  Node's `listen(80, '::')` is dual-stack. **Python's is not** — asyncio sets
  `IPV6_V6ONLY`, so `uvicorn --host ::` listens on IPv6 only. Bind it explicitly:
  `socket.create_server(("::", 80), family=AF_INET6, dualstack_ipv6=True)` and
  pass the fd to uvicorn (see `web/run.py`). Port 80 is privileged → run as root.
  Verify from *outside* the container; `localhost` will lie to you.

### 4a. How traffic reaches the box — two paths, not one

> **Which path a custom domain takes is per domain, set in Cloudflare, and can
> change within a day — measure it.** `pistioapp.com` was on the port-forward
> (every client leg from a public address) until 2026-12-22T17Z, when it switched
> to the tunnel; from 18:00Z every one of its client legs carried the gateway
> `fddf:6e69:23a7::1`. `gepetel.com` moved the same way between 2026-09 and
> 2026-12-10, and `mustered.dev` is on the tunnel too. So as of 2026-12-23 **no
> custom domain is known to use the port-forward, and an outage check has no
> independent second route**: every hostname failing together does not separate a
> dead tunnel from a dead box. The tunnel runs in token mode, so its hostname list
> cannot be read from the box; the `ClientHost` split is the only evidence.
>
> **The public IPv4 is dynamic**: `5.12.126.43` (2026-09), `5.12.127.86`
> (2026-12-10), `5.12.125.23` (2026-12-22). Read it with `curl api.ipify.org` on
> the box. A port-forwarded domain is only up while its DNS record follows that
> address. `ripa-setrarului.go.ro` does follow it (it matched the first and the
> last of those; `go.ro` is served by the ISP's nameservers, `ns5.rcs-rds.ro`).
> The text below is the 2026-09 state, kept for the measurements.

**The box has no public address.** `wlan0` is `192.168.86.250/24` behind a home
router and its only global IPv6 is a ULA (`fdf1:…`); the public `5.12.126.43` is
the router's, and is what the box reports as its own egress IP. So nothing
reaches Traefik directly, and there are exactly two ways in — which matters
because **they present different source addresses to the access log**:

| | path | `ClientHost` at Traefik |
|---|---|---|
| `*-coolify.bogdanripa.com` | **Cloudflare Tunnel**: `cloudflared.service` on the host (`tunnel run --token-file /etc/cloudflared/token`) dials `[::1]:80`, which the ip6tables `DOCKER` chain skips (`-A OUTPUT ! -d ::1/128`), so `docker-proxy` relays it in userland and rewrites the source | the bridge **gateway**, `fddf:6e69:23a7::1` |
| a **custom domain** | Cloudflare edge → the public IPv4 → the router → the box's `:80` → ip4tables `DNAT`, which preserves the source | the real **Cloudflare edge IP** (`104.23.…`, `141.101.…`) |

Observed 2026-09-19 as a live socket chain — `cloudflared` pid 929
`[::1]:57082 → [::1]:80`, then `docker-proxy` pid 2749
`[fddf:6e69:23a7::1]:42542 → [fddf:6e69:23a7::b]:80` — and corroborated over 24h
of access log: **no** `-coolify` row carried a Cloudflare address (464 `web`, 252
gateway, 48 `10.0.1.1`) and **none** of `gepetel.com`'s 1,094 client legs carried
the gateway. A clean split, so the two paths do not mix. The custom-domain hop
through the router is inferred from the DNAT rule and the absence of any other
route in; it was not observed at the router itself.

Three consequences. A custom domain's availability rests on a **port-forward the
tunnel does not use**, so the two can fail independently and a tunnel outage
would leave custom domains up (and the reverse). `Cf-Connecting-Ip` does **not**
tell the paths apart — it was present on 255/255 gateway-sourced `-coolify` rows
as well as on all 2,300 `gepetel.com` rows. And the §10 client-leg discriminator
is scoped to the tunnel path only; see there.

**Which makes the pair the two-route test for "is the origin gone", and the two
routes do not answer in the same words.** From outside, a dead tunnel and a dead
box look identical on `*-coolify` alone; the custom domain is the independent
second look, because it shares no mechanism with the tunnel past the Cloudflare
edge. Measured 2026-09-21T23:02Z, when both were down at once:

| route | what Cloudflare answers | what it means |
|---|---|---|
| tunnel (`*-coolify`, `www`) | `530`, body `error code: 1033` | no tunnel is registered for the zone |
| port-forward (custom domain) | `522`, body `error code: 522` | the edge could not TCP-connect to the public IP |

Both carry `server: cloudflare` and a `cf-ray`, so the edge is answering rather
than something synthesising the error, and both reproduce on plain `:80`, so
neither is TLS. **Do not key an outage check on the string `1033` or `530`** —
that is the tunnel path's dialect only, and the second route reporting `522`
will read as "does not match" rather than as the confirmation it is. Key on
"this host did not reach the origin" and read `%{http_code}` per host.

What the pair still cannot tell you is *where*: `1033` + `522` together is
box-down, router-down and home-link-down alike, since all three sever both paths
at once. Narrowing it needs something on the box's side of the router, and this
session has nothing there — 2026-09-21 ended at "the origin is unreachable by
both routes", and the cause was not established from outside.

### 4b. Custom domains

An app can answer on hostnames of its own **in addition to** the generated one
(`apps_domain_add` / `apps_domain_remove` / `apps_domains_list`, stored in
`apps.custom_domains text[]`). The generated host is never replaced: CI's
`/refresh` hook, the cron dispatcher, the wake handshake and every internal
caller use it, and a rename would break all of them at once and silently.

Four things have to agree, and all four are written by
`routing.sync_frontend_routes`:

| | what carries the hostname | what happens without it |
|---|---|---|
| static host | `fe-<id>` router rule, `Host(gen, custom…)` | the catchall 503s it — and that is also what a *sleeping* app looks like, since `web` is what holds its route while the container is stopped |
| the app's own container | its router rule, same host list, plus the marker header (§9b) | `web` forwards it with the marker, nothing matches, and it comes back as `web`'s own "backend has no route" 503 |
| `web`'s app-id resolution | `/srv/frontends/.pironman-domains.json` | a 404 from the right machine with the route, DNS and container all healthy |
| analytics | `apps.custom_domains`, read per pass into a host→app map | the traffic is dropped entirely: `resolve_app` strips `DOMAIN_SUFFIX` and a custom host has none |

**One host per `Host()`, joined with `||`, and parenthesised.** Traefik v3 takes
exactly one parameter per matcher; `Host(`a`, `b`)` is the v2 spelling and
v3.6.24 answers `unexpected number of parameters; got 2, expected one of [1]`.
A rejected rule is not a degraded rule — Traefik drops that router and keeps
every other one, so the app answers nobody while the box looks healthy. Measured
2026-09-12: the first custom domain took `gepetel` off the air for 110s
(09:40:41–09:42:30) while `api-coolify` served 200 and `wa-gateway` kept being
fronted normally, both confirmed in the same access-log window. The parentheses
matter separately, because `&&` binds tighter than `||`: unparenthesised,
`Host(gen) || Host(custom) && Header(marker)` is *valid* and means
`Host(gen) || (Host(custom) && Header(marker))`, which un-scopes the generated
host — a failure that parses. `tests/test_traefik_rules.py` runs the generated
rules through a throwaway `traefik:v3.6` and asserts which router answers, which
is the only oracle that catches either.

**The host list is ours, not Coolify's.** Coolify emits one router per domain
(`http-{loop}-{uuid}`), so it *looks* as though setting `domains` there would do
the job. It would not: this Coolify version has no
`is_container_label_readonly_enabled` column at all — only `custom_labels` — and
it nonetheless treats a stored `custom_labels` block as final. Measured
2026-09-12: `gepetel`'s container, recreated that morning by an ordinary CI
deploy, still carried the marker and had *lost* the `PathPrefix(`/`)` Coolify
generates for every unscoped app. So for any app the platform has ever scoped,
adding a domain in Coolify produces no router at all. `routing.scoped()` /
`unscoped()` rewrite the rule's `Host(...)` term wholesale instead — which is
also why adding and removing a domain are the same code path, and why
`_hosts_of()` reads the list from the registry rather than trusting a caller to
pass it.

**Validation refuses anything ending in `DOMAIN_SUFFIX`**, and that is a
security rule, not tidiness. Every resolver here checks the custom map *before*
stripping the suffix, so a custom domain of `<other-app>-coolify.bogdanripa.com`
would capture that app's routing and its traffic figures at once.

**DNS and TLS are the caller's.** The wildcard covers only `*.bogdanripa.com`, so
a custom domain needs a record, and it has to be an **A record to the box's
public IP**, proxied — for a subdomain as much as for an apex. A proxied CNAME to
`<something>-coolify.bogdanripa.com` does not work, and fails in the way that is
hardest to attribute: that target is itself a proxied Cloudflare record, so the
request is handed to the `bogdanripa.com` edge still carrying the custom
hostname, that zone does not serve it, and Cloudflare answers 404 from inside.
Nothing reaches the origin, so the box's access log holds no row for it at all —
which is the check that tells this apart from a routing fault here (a request
Cloudflare forwarded carries `Cf-Connecting-Ip`; one it answered itself never
appears). Measured 2026-09-12 on `gepetel.com`, whose zone carried exactly that
CNAME. **The A-record fix has since landed and is confirmed working**: on
2026-09-19 `gepetel.com` served 2,300 access-log rows, every one carrying
`Cf-Connecting-Ip` — so the requests now arrive — and 112 of them `200` on
`fe-gepetel`. The rest were `404`s the app itself returned to WordPress scanners
(`/wp-admin/install.php`, `/wp-json/batch/v1`), not a routing fault. Note this
path bypasses the tunnel entirely (§4a). TLS is terminated by
Cloudflare — the origin serves plain HTTP on :80 and has no certificate (:443
answers with Traefik's default self-signed one), so a proxied domain needs SSL
mode **Flexible**. Pointed straight at the box with nothing in front, it works on
`http://` and not on `https://`.

---

## 5. The control plane (`paas-api` / pironman)

A FastAPI app (this repo) that:

1. **Wraps Coolify** (`app/coolify.py`) — create/delete/get app, set image, set
   env, deploy, set healthcheck.
2. **Exposes everything as MCP** (`fastapi-mcp`, mounted at `/mcp`) so the
   claude.ai connector can call each operation as a tool. Tool name = FastAPI
   `operation_id`; description = summary + docstring.
3. **Talks to Docker directly** via the mounted socket for things Coolify doesn't
   expose — container logs/stats, image digest checks, `docker exec` into
   database containers, and (`host_run_script`, §5b) a root shell on the host.
4. Runs **background loops**: hourly auto-update sweep, ~2 min analytics
   ingestion, ~2.5 min alert check.

It runs *as one of its own apps* (`api`), which is why it can redeploy itself
(§8) — the recursive part of the design.

### MCP transport gotchas (hard-won)

`fastapi-mcp` 0.4.0's defaults don't work with the claude.ai connector proxy.
`app/main.py` patches the SDK session manager to force:

- **`stateless=True`** — the control plane redeploys *itself* constantly, and MCP
  sessions live in memory; any stateful session dies on redeploy and every later
  call fails with "Invalid content from server". Stateless makes each tool call
  self-contained.
- **`json_response=False`** — answer as SSE (`text/event-stream`), which the
  connector proxy expects.
- The middleware that promotes `?key=` → `Authorization` header is **pure ASGI**,
  not Starlette `BaseHTTPMiddleware`, because the latter buffers/mangles the SSE
  stream and the proxy then rejects it.
- Server `version` is a real semver and the long description lives in
  `instructions` — the connector chokes if the whole description blob lands in
  `serverInfo.version`.
- Tools are annotated read-only / write / destructive (`ToolAnnotations`). This
  groups them in the connector UI, but its load-bearing effect is that **the
  connector's approval gate keys on it**: a `destructiveHint=True` tool prompts
  before every call, so in an unattended Routine it blocks the run outright.
  The annotation set is therefore an autonomy policy, not a label — `_READONLY`
  must list every GET-backed tool, and anything genuinely needed by a scheduled
  run must stay out of `_DESTRUCTIVE`. See README "Running a routine unattended".

### The control plane can say what went wrong (fixed 2026-09-24)

Two gaps, both of which made a real failure unreadable.

**Nothing configured logging.** No `basicConfig`, no `dictConfig`, no
`setLevel` anywhere in `app/`. uvicorn's own defaults touch only the `uvicorn*`
loggers, so the root logger kept zero handlers and its default WARNING level.
WARNING and above still surfaced through Python's `lastResort` handler — which
is why `_swallow`'s `log.exception` and the analytics warnings were always
visible — but **every INFO line was discarded**. `analytics: counted N lines`
has never once been printed, in a loop that has run every two minutes for
months, so "the log is quiet" could not distinguish a healthy pass from a
truncating one. `_configure_logging()` now gives the root logger a handler at
INFO; `PAAS_LOG_LEVEL` overrides it.

**An exception inside a tool call reached nobody.** fastapi-mcp invokes routes
in-process over an ASGI transport rather than through uvicorn, so the protocol
layer that normally prints "Exception in ASGI application" never runs. A raising
route produced a bare 500 with no traceback and no access-log line; the entire
trace on the box was `ERROR:fastapi_mcp.server:Error calling <tool>. Status
code: 500.` That is why `apps_detach_db`'s failure had to be diagnosed by
reading the code and reproducing the Coolify call by hand. There is an
`@app.exception_handler(Exception)` now that logs the traceback and returns a
body naming where to look.

### Two rules for the control plane's own logs

**The connector key must never reach a log line.** claude.ai connectors cannot
send an `Authorization` header, so the key rides in the `/mcp` query string —
and uvicorn logs the full path, which put a working **admin** key in plaintext in
this container's log, where `apps_logs api` hands it to anyone who asks. A
`logging.Filter` on `uvicorn.access` redacts `key=` at the record, so it covers
every path rather than the ones someone remembered to sanitise.

**A background loop must never fail silently.** The loops swallow exceptions on
purpose — a bad analytics pass cannot be allowed to take the control plane with
it — but a bare `pass` makes a broken ingester indistinguishable from a quiet
one. That is exactly how "last accessed" read `never` for apps in daily use with
nothing anywhere to say why. They log the traceback (`main._swallow`), which
uvicorn captures, so `apps_logs api` shows it — and the healthcheck's own
successful access-log lines are filtered out, or the 10-second cadence would push
that traceback out of `--tail` within about two minutes.

**INFO is on, for every library too.** `_configure_logging()` (`app/main.py`,
2026-09-24) gives the root logger a handler at INFO; `PAAS_LOG_LEVEL` overrides
it. Before that every INFO line was discarded, so `analytics: counted N lines`
never printed. Now its absence is evidence again, though `task_heartbeat`
(`platform_tasks_health`) stays the first place to ask whether a loop achieved
something.

The side effect: third-party loggers inherit the level, and `httpx` logs each
request's **full URL** at INFO. Telegram's API carries the bot token in the URL
path, so every alert wrote the token to the api log in plaintext (13 lines between
2026-12-19 and 12-22, found 2026-12-23). `RedactKeyFilter` does not help: it is
attached to `uvicorn.access` and matches only `key=`. Until PIR-86 is deployed,
treat api log output as containing a credential and do not paste it anywhere.

**A recycle must outlive the container it recycles.** The two rules above both
end in `apps_logs api`, and that reader has a blind spot: a Coolify deploy builds
a **new** container, so the control plane's stdout is destroyed by precisely the
event most worth reading about. `api` was silently enrolled in scale-to-zero one
morning and thereafter slept five minutes after every request, unable to wake
itself; reconstructing why took a container log that later restarts had already
rotated away, the proxy access log, and `docker inspect` of the labels.

So every recycle the platform *decides on* is written to `platform_events` in
Postgres before it happens — `app/events.py`, read with `platform_events`. It is
the same argument as `task_heartbeat`: the reader that matters is outside the
process, and here outside the container too. `coolify.deploy()` requires
`app_id` and `reason` as keyword arguments, which is the enforcement — the only
path that recycles a container cannot be called without saying why, so a new
caller cannot recycle anonymously by forgetting. Reasons are prose for a stranger
weeks later ("the digest behind X moved", "enrolled in sablier — it will now
sleep when idle"), not function names.

The limit is worth knowing: a container stopped by **Sablier** is not ours and
does not appear. What appears is the decision upstream of it — the label write
that enrolled the app — which is what the morning above actually needed.

### 5b. Getting out of the container (`host_run_script`)

The control plane is a container, so a host-level shell is not a `subprocess` —
it has to be built out of the only surface it has, the mounted Docker socket.
`app/hostexec.py` runs a throwaway `--privileged --pid=host` container and
`nsenter`s into PID 1's mount/UTS/IPC/net/PID namespaces, which lands `sh` in the
host's own namespaces — the Pi's filesystem, network and process table, as root.
The helper container carries the `nsenter` binary and contributes nothing else,
which is why it defaults to paas-api's **own image** (already on the box, so no
pull; `HOST_EXEC_IMAGE` overrides).

**That default makes the tool visible to itself, and it looks like a fault.**
Any `docker ps` run *through* `host_run_script` sees a second container on
`ghcr.io/bogdanripa/paas-api:sha-<x>` — `pironman-host-<12 hex>`, always
`Up Less than a second (health: starting)`, `--privileged --pid=host`, no
labels, `--rm`. It is the call doing the looking. Two independent checks read it
as a real problem: a duplicate-container check keyed on **image** counts two
(§9's wa-gateway trap is keyed on the uuid prefix and is unaffected), and the
random name plus the sub-second uptime make consecutive polls look like the
control plane crash-looping. Discount any `pironman-host-*` row; the real api is
the `<uuid>-<timestamp>` one running `uvicorn`.

Three things there are easy to get wrong, and were:

- **`env -i`.** nsenter passes the *caller's* environment through, so without it
  a script's `env` prints this control plane's `COOLIFY_TOKEN` and
  `PAAS_DB_PASSWORD`, and inherits a PATH with no host sbin dirs.
- **`cd /` inside the shell, not `nsenter --wd=/`.** nsenter opens that directory
  before entering the mount namespace, so `--wd=/` lands the script in the
  *container's* root — the one place it must not be.
- **Two timeouts.** The host-side `timeout` bounds the script and lets the helper
  exit cleanly; an outer wait force-removes the container when it does not, since
  killing the `docker run` client leaves the container running.

This is the platform's escape hatch, not its front door: `apps_logs`, `apps_stats`
and `db_run_script` cover their ground better, and this is a root shell on the
machine all of them run on. It is admin-key-only (deploy keys are confined to
their three deploy routes by `require_key`) and tagged destructive so the
connector prompts.

### Auth

`api_keys` table (sha256 only). Two kinds:

- **Admin keys** (`app_id` NULL) — full access; the bootstrap key and the
  connector `?key=` are these.
- **Deploy keys** (`app_id` set) — scoped to one app, may only
  `PUT /apps/<id>/code`. Handed out freely as an app's CI secret; a leak can only
  redeploy that one app to an already-published image.

**How to send it, in order of preference.** `Authorization: Bearer <key>` is the
real mechanism — `require_key` reads that header and nothing else. Use it for
every client that can set headers, which is every CI job, every curl and every
MCP client that supports header auth, including against `/mcp`.

`?key=<key>` on the URL exists for one reason: **claude.ai custom connectors
cannot set an Authorization header.** `PromoteKeyMiddleware` (`app/main.py`)
rewrites such a request's scope into the bearer header before anything else sees
it, so it is the same code path from `require_key` onwards — not a second
authentication scheme, just a second way to carry the same token.

Prefer the header, because the query string leaks in ways the header does not: a
URL ends up in logs, in referrers, in a connector's saved configuration and in
screenshots. This box has already had a working **admin** key land in the access
log in plaintext that way, which is why `RedactKeyFilter` exists — it strips
`?key=` from uvicorn's access lines, and it is a mitigation, not a fix. Use a
dedicated key for any connector URL so it can be revoked on its own.

Without either, a tool call answers `401 missing bearer token` — which is what
an MCP client with no auth configured will see on its first call.

---

## 6. Databases

- **`_paas` registry** — a Postgres database (created out-of-band with
  `pdb create _paas`) holding `paas-api`'s own tables: `apps`, `api_keys`,
  `shared_env`, `app_env`, `crons`, and the analytics/alerts rollups. The Postgres
  **host is resolved live** (`pdb host --engine postgres`) because Coolify
  recreates DB containers and the name changes.
- **Per-app databases** — provisioned on request via the host **`pdb`** script
  (mounted read-only into `paas-api` and invoked over the Docker socket). One
  shared Postgres container and one shared Mongo container back all app DBs; each
  app gets its own database + user. The connection string is injected as
  **`DATABASE_URL`** into the app on every deploy (recomposed each time — never
  hardcode it). `db_run_script` / `db_size` reach an app DB by
  `docker exec`-ing `psql`/`mongosh` into the shared engine container.

> `api` shows no DB size in `apps_stats` because it has **no attached app
> database** — it uses `_paas`, which lives outside the per-app attach model, so
> its `apps` row has no `db_engine`.

### Two logins per app: the owner, and a read-only one

Each app's database has its own owner role (`<app>`) created at provisioning,
and — lazily, the first time `db_read_query` is used — a second login
`<app>_ro` holding SELECT and nothing else. Its password lives in
`apps.db_ro_password`; its grants are re-applied on every call, which is what
keeps tables created since the role was made readable.

The split exists so the reading an autonomous agent does constantly does not
require the tool that can also drop a table: `db_run_script` stays
`destructiveHint` and gateable, `db_read_query` is `readOnlyHint`. Both are
POSTs, so the HTTP method cannot tell them apart — the annotation override in
`app/main.py` is what does, and `tests/test_mcp_annotations.py` pins it.

**The grants are the security boundary, and nothing else is.** The role also
has `default_transaction_read_only = on`, which is worth having but is not a
wall: `SET default_transaction_read_only = off` is a USERSET GUC and simply
succeeds, and because `provision.run_script` pipes the script to psql on stdin,
each statement runs in its own implicit transaction — so the setting applies to
everything after it. Verified failing exactly that way on 2026-09-24. Verified
holding, in the same run: with the read-only default disabled, INSERT, UPDATE,
DELETE and a DELETE hidden inside a CTE all answered `permission denied`, DROP
answered `must be owner`, CREATE TABLE answered `permission denied for schema
public`, and the data was unchanged afterwards.

Note also what the per-app split does NOT buy: any app's role can CONNECT to
another app's database and read `pg_tables`, because Postgres catalogs are
world-readable. Data is unreachable (`permission denied` on every table) and so
is creating anything, but table *names* leak across apps. That is a property of
Postgres, not of this platform's grants.

### Self-migrating schema

`app/db.py` holds a `_SCHEMA` of `CREATE TABLE IF NOT EXISTS` /
`ALTER TABLE … ADD COLUMN IF NOT EXISTS` run at every startup — so a new feature
(env vars, analytics, alerts) needs **no manual SQL on the Pi**.

It does **not** cover everything in `_paas`. `apps`, `crons` and `api_keys`
predate this codebase and were created by hand; `_SCHEMA` only bolts columns onto
them (`api_keys.app_id`, the auto-update and Sablier columns on `apps`) and never
creates them. So this box's `crons` carries a constraint the repo does not
define: `crons_app_id_fkey FOREIGN KEY (app_id) REFERENCES apps(id) ON DELETE
CASCADE` — the **only** foreign key in the whole database (`pg_constraint`,
2026-09-03), which is why deleting an app takes its cron rows with it and why an
orphaned cron row cannot exist here. `_SCHEMA`'s own comment declines to rely on
FKs ("its constraints are not guaranteed here") and cleans `app_env` explicitly
on delete instead — correct, and the reason to keep that habit: a box rebuilt
from this repo alone would have no such cascade.

---

## 6b. Internal services (`rag`)

An **internal app** is reachable from other containers on this box and from
nowhere else. Coolify derives an application's Traefik labels from its domain, so
an app with no domain gets no router, no certificate and no public hostname.

**Creating it without a domain is not enough, and assuming otherwise shipped a
publicly reachable service.** Given no `domains` field, Coolify assigns
`<uuid>.<server-ip>.sslip.io` and generates a full router for it. `rag` came up
answering `http://5mrrbblh3fk7kutcs5bgcwed.5.12.126.43.sslip.io/healthz` with
`200` from the open internet — an unauthenticated service with a URL fetcher, on
the machine that hosts the platform. The domain has to be **cleared explicitly
after creation** (`coolify.clear_domain`), and the proof is the container's
label set: zero `traefik.*` labels, the same as the Postgres container. A database is
unreachable from outside for exactly this reason, and `docker inspect` on the
Postgres container shows the same thing: `coolify.managed=true` and zero
`traefik.*` labels.

Everything on the box shares one Docker network (`coolify`), and each container
carries its uuid as a network alias, so an internal service always answers at
`http://<coolify_uuid>:80`. Where Coolify accepts one it also gets a **friendly
alias** — `applications.custom_network_aliases`, a JSON array Coolify
regenerates into the compose on every deploy — so `rag` answers at
`http://rag:80`. That is the same mechanism that makes the Sablier controller
reachable as `sablier`, which is a network alias and not a container name (§9).
The alias is recorded in `apps.internal_alias` only once Coolify confirms it.
Two details cost a deploy to find: the API wants `custom_network_aliases` as a
**string** and 422s a list ("The custom network aliases field must be a string"),
then stores it as a JSON array — what goes in and what comes back are different
shapes. And the uuid fallback is **not** reliable: a container's network aliases
are its container *name*, which is `<uuid>-<timestamp>` unless the app has a
consistent container name, so `http://<uuid>:80` does not resolve for most apps.
The friendly alias is the address, not a convenience.

Databases cannot have one: `custom_network_aliases` exists on `applications`
only, not on `standalone_postgresqls` or `standalone_mongodbs`, so `DATABASE_URL`
keeps composing a uuid host. A `docker network connect --alias` would attach to
the container rather than the resource, and so would vanish on a rebuild —
precisely the event that makes the uuid inconvenient.

The address is injected into every app's environment on each deploy as
`<ID>_URL` (so `rag` becomes `RAG_URL`), the same contract as `DATABASE_URL`,
composed fresh each time. It is injected *after* the user's own variables, so a
variable of the same name cannot shadow it into pointing somewhere else.

**Internal apps never sleep.** Scale-to-zero is driven by the Sablier middleware
on a Traefik router; with no router there is nothing to hold the request or
start the container, so a sleeping internal app would simply refuse the
connection. `apply_image` therefore sets `sleep_when_idle = false` when it
creates one, and `routing.py` excludes internal apps from both the fronted and
defronted label passes — they have no route to write or to scope.

**An internal app that stores anything needs a persistent volume, and Coolify's
API is fussy about how you ask.** Without one the container writes to its own
layer, so every redeploy silently discards the data while the service comes back
healthy. Add it before anyone relies on it:

    POST /api/v1/applications/<uuid>/storages
         {"type": "persistent", "name": "rag-data",
          "mount_path": "/data", "host_path": "/data/pironman/rag"}

`type` is required and is `persistent` or `file` — nothing else; `bind` and
`volume` both come back "The selected type is invalid", and omitting it comes
back "This field is required". `name` is required for `persistent`. Create the
host directory first, then redeploy, then check `docker inspect` for the bind
mount: the `local_persistent_volumes` row existing is not the same as the mount
existing. Proven by ingesting a document, redeploying, and querying it back.

### `rag` — document retrieval

Clients POST a document and get a 16-character id; queries name the ids they
hold. Storage is SQLite (FTS5 + int8 vectors) on a persistent volume at
`/data/pironman/rag -> /data`; retrieval is BM25 and cosine fused by Reciprocal
Rank Fusion. There is no ANN index and there does not need to be — measured on
this box, brute-force cosine scores 2,000 chunks in 0.12 ms and 20,000 in
1.76 ms, and a query only ever reads the chunks of the documents it names.

Embeddings are static (Model2Vec `potion-base-8M`, baked into the image): 0.18 ms
per chunk, 0.12 s to load, 30 MB, 256 dims, no torch. A transformer would cost
10-30 ms per chunk and dominate both the image and every cold start.

Four design points, all of them guarding the failure this repo keeps meeting —
something that reports success while serving the wrong thing:

- **The id is the whole credential**, so it never travels in a URL. This
  platform's edge proxy logs full request lines into a log analytics ingests,
  and an app's secret key has already been read out of it (§10). Status and
  delete are POSTs carrying ids in the body, where REST would put them in a path.
- **Truncation is reported by `/query`, not only at ingest.** Large documents are
  indexed to a page/token limit; the caller querying is usually not the uploader
  and has never seen the ingest status, so without this a question about page 150
  of a 200-page contract gets a confident, well-ranked, wrong answer.
- **Ingest fails loudly.** A scanned PDF with no text layer, an empty extraction,
  or a Google sign-in page returned instead of a document all end at
  `status: failed` with a reason, never at `ready` with nothing indexed.
- **Ingest is asynchronous** because the edge cuts at 100 s (§9c). A caller who
  receives a 524 for work that actually succeeded retries, and content-hash dedup
  would then hand them a second id for the same document.

Storage is content-addressed but the capability is not: identical bytes are
stored, chunked and embedded once against a refcount, while every upload mints
its own random id. "Same hash, same id" would hand the second uploader a live
capability belonging to the first. Originals are dropped once extracted — only
the compressed text and the vectors persist, so the ingress limit bounds a
transient buffer rather than a storage commitment, and keeping the *full* text
rather than just the indexed portion means raising a limit later re-indexes what
the client already sent.

## 7. Environment variables

Two scopes, both stored in `_paas` and injected on deploy:

- **Shared** (`shared_env`, tools `env_*`) — account-wide, applied to every app.
  Single-owner box, so cross-cutting secrets (e.g. an OpenAI key) live here.
- **App-specific** (`app_env`, tools `apps_env_*`) — one app; overrides a shared
  var of the same name.

Effective env = shared, overlaid by app-specific, plus platform-managed
`DATABASE_URL`. Setting/removing a var redeploys the affected app(s). Values are
**write-only** — listings show a masked preview only.

---

## 8. Deploy pipeline

Apps deploy with one repository secret, `PAAS_KEY`, which the platform installs
itself:

```mermaid
flowchart LR
    DEV[git push to main] --> GH[GitHub Actions]
    GH -->|build linux/arm64| IMG[image]
    IMG -->|push :latest + :sha| GHCR[ghcr.io]
    GH -->|curl POST /apps/ID/refresh · Bearer PAAS_KEY| API[paas-api]
    API -->|202 Accepted · deploy id| GH
    API -->|docker pull + inspect digest| GHCR
    API -->|digest changed → set_image + deploy| CO[Coolify]
    CO --> APP[new container]
    API -->|verify_deploy → deploys table| DB[(_paas)]
    GH -->|poll GET /apps/ID/refresh?deploy=| DB
```

1. CI builds an **arm64** image, pushes to `ghcr.io` tagged `:latest` (+ `:sha`).
2. CI calls `POST /apps/<id>/refresh` with the app's scoped `PAAS_KEY`. That
   answers **202 Accepted** with a deploy id and does the work off-request.
3. `paas-api` pulls the watched tag through the host Docker daemon, and **only if
   the image digest actually moved** re-points Coolify at the new image and
   redeploys. Also runs **hourly** regardless.
4. CI polls `GET /apps/<id>/refresh?deploy=<id>` for the verdict.

Deploys are **verified**: Coolify rolls a failed deploy back silently, leaving
the previous container serving while every signal reports success, so
`autoupdate.verify_deploy` confirms the container was actually replaced and came
up healthy. `/code` returns 502 when it was not. `/refresh` cannot answer inline
— that verification is bounded at 150s and Cloudflare cuts the request at ~100s,
which on 2026-08-23 turned two correct `502`s into `524`s — so it records the
result in the `deploys` table and CI reads it back from `GET
/apps/<id>/refresh`, going red on `state: failed`. The hourly sweep and a failed
`/refresh` both alert on Telegram. The control plane is exempt — it cannot watch
its own replacement.

Polling the app's health endpoint is **not** a substitute for that verdict: a
rollback leaves the previous container serving, so the app answers healthily
while running the code from before the deploy. The workflow does both — the
verdict catches a rollback, the health check catches an app that starts, reports
healthy and still serves errors.

An app's environment variables can be set before it has a container;
`apps_env_set` stages them and `apply_image` syncs them into Coolify ahead of
the first deploy. Without that, an app that reads config at import cannot boot
the container you would need in order to configure it.

`/refresh` accepts no caller-supplied image — it only makes the box re-check the
tag it already watches — so the key is defence in depth rather than the only thing
standing between a caller and an arbitrary deploy. `apps_deploy_workflow`
returns the exact GitHub Actions YAML + Dockerfile rules to wire this up. A
private-registry digest check needs one server-side credential
(`GHCR_USER`/`GHCR_TOKEN`) — one platform credential, not a per-app secret.

`api` itself is the exception: it deploys via the **authenticated**
`apps_update_code` path with a scoped deploy key, and is opted out of
auto-update, so a self-deploy is deliberate.

---

### Two deploys of one app must not overlap

Coolify's deploy call is asynchronous, so two overlapping calls for one app do
not queue — the second starts against a config the first is still changing, and
which container survives is a coin toss. This is not hypothetical: an app whose CI
ships a frontend and a backend runs both jobs at once, and the frontend upload
can itself rewrite routing labels and redeploy.

**The overlap window has a signature in the proxy log.** While two containers of
one app are both up, Traefik sees the same router name defined twice and logs
`Router defined multiple times with different configurations`, naming both
container-scoped configs under one `routerName=http-0-<uuid>`. On 2026-08-22
`snake` was deployed three times inside four minutes (17:09:17, 17:11:15,
17:12:13, all `finished`) and the proxy logged exactly that at 17:11:22 for
`lcu72…-170917451537` and `lcu72…-171115817234`; by 17:12 one container
remained and the error stopped. So a *transient* pair around a deploy resolves
itself — it is the pair that persists (the `wa-gateway` case in CLAUDE.md, two
healthy containers splitting one router's traffic indefinitely) that is the
fault. Grep the proxy log for this string when traffic to one app looks like it
is hitting two different builds.

There is exactly one control-plane process, so an in-process lock is enough
(`app/locks.py`). Two scopes: `app_lock(id)` at every API entry point that
redeploys one app, and `ROUTING_LOCK` inside the route sync, which touches the
shared static host and therefore every app at once. Locks are taken only at the
outermost layer, and `ROUTING_LOCK` → `app_lock(web)` is the only nesting, always
in that order — asyncio locks are not reentrant, and a deploy path that deadlocks
is worse than one that races.

**CI needs the same guarantee one level up.** Every run pushes the same `:latest`
tag, so two overlapping runs race and the one that *finishes* last wins,
regardless of which commit is newer, and a quick follow-up commit can land first
and then be undone by its predecessor. Every workflow this repo ships or
scaffolds carries a `concurrency` group with `cancel-in-progress`.

**And the lock does not cover the gap that actually bit.** `app_lock` serialises
*this platform* against itself; it cannot serialise this platform against
Coolify, whose deploy is asynchronous and which **will answer `200 OK` to a
deploy it then drops**. It refuses to start a second `ApplicationDeploymentJob`
for an app while one is running, and says nothing about refusing.

An app's **first** backend deploy asks twice, inside one lock and necessarily so:
`apply_image` deploys the image, and only then does a container exist whose
labels `apply_backend_labels` can read and rewrite — so the marker condition and
the Sablier enrollment need a second deploy. On 2026-09-25 `ping-pong` made those
two calls at `07:50:25.530` and `07:50:38.750`, thirteen seconds apart, both
`200 OK`. Coolify ran **one** job (RUNNING 07:50:26, DONE 07:50:46); the second
request produced no queue row and no job. The container's own
`com.docker.compose.project.config_files` names the first deployment's uuid,
which is how you tell after the fact which deploy a container came from.

The labels therefore sat in Coolify's stored `custom_labels` — where they still
read correctly, which is what makes this so hard to see — while the container
kept the bare `Host(...) && PathPrefix(`/`)`. That rule is **longer** than the
static host's `Host(...)`, so Traefik's rule-length tiebreak gave the backend
every browser request and a fronted app served its API at `/` instead of its
site. Four honest success signals covered it: Coolify's 200, `verify_deploy`'s
`verified: True` (it watches the **container**, which really was up and healthy
while Coolify had another 11s of work), `_maybe_enroll_sablier` returning True,
and `sablier_enrolled` being written true.

`routing._confirm_labels_landed` closes it, and not by asking Coolify whether it
is busy — that is the same trust that failed. It reads the **container** until it
carries what was written, and asks again if it does not (`LABEL_WINDOW` 90s,
`LABEL_ATTEMPTS` 3), logging at ERROR if it never does. The check is a **subset**
test, because Coolify adds labels of its own every deploy and an equality test
would never match and would redeploy for ever. It runs as a background task:
`_sync` is awaited inside the frontend-upload request, which is documented to
take about a second.

Before this, the only thing that repaired it was the hourly route sweep — so the
exposure was up to an hour of a production app serving the wrong content, with
nothing anywhere reporting a fault.

### Ask the user's question, not the platform's

Two multi-hour outages, both found by a person rather than an alert:

* **2026-09-28** — a false-negative healthcheck rollback deleted smartbill-mcp's
  container, ten times across ten hours. The app is scale-to-zero, so "no
  container" read as "asleep"; it is low-traffic, so there were no 5xx. Silence.
* **2026-11-02** — the box rebooted, Traefik started before the network was
  ready, failed to download its Sablier plugin, and carried on without it. Every
  router referencing `plugin.sablier` was rejected as an invalid middleware, so
  every scale-to-zero app was unreachable. Containers: up, healthy, correct
  labels, Sablier running. Silence again.

The second is the one that matters, because the fix written for the first — does
a container exist? — **passed cleanly throughout it.** Every internal signal was
green while nothing served. Fixing the specific cause twice would have left a
third shape to be found by a person.

The common property is that no check asked the user's question: *does a request
to the public URL come back?* The 5xx rate was supposed to cover it and
structurally cannot — 5xx only exist if somebody is making requests, so a quiet
app with a dead route emits no evidence at all. The quieter the app, the longer
it stays broken, which is exactly backwards.

`app/probe.py` adds two checks of deliberately different kinds:

**Router health**, every tick, reading Traefik's own `/api/http/routers`. A
router Traefik will not serve is reported with its reason. Wakes nothing, costs
nothing, and catches a family — bad middleware, missing service, a plugin that
did not load — within minutes. Read from Traefik rather than scraped from its
logs: it is Traefik's own account of what it will serve, and it does not change
wording between versions. An unreadable API returns `None` and is reported as
`unreadable`, never as healthy.

**A synthetic fetch of the public URL**, once a day per app. The only
*cause-independent* check here: it cannot say why, only that a real request did
not come back — the one thing both outages had in common and the one thing
nothing measured. Any HTTP response means the edge reached the app, so 401/403/
404 pass; only 502/503/504 and transport failures count as unreachable, which is
precisely what both produced (pironman-web's "backend has no route" is a 503).

**It also probes internal apps, which can never pass** (PIR-87). `rag` has no
router by design (§6b), so its public name answers `catchall` `503` every day at
~09:00Z and `alert_state.alerted_unreachable` stays true for it. That pair of
`python-httpx` `503`s is this probe, not an outside caller.

Three details that are load-bearing:

* **The probe hour is a hash of the app id**, not a per-tick dice roll. Rolling
  `rand(24) == hour` gives roughly-daily with skipped days and occasional
  doubles, and a skipped day is a day of blindness. A hash gives each app exactly
  one slot and keeps it, spread across the estate so the whole box is not woken
  at once.
* **Two attempts before alerting.** A once-a-day check that pages on a single
  dropped connection is a check people learn to ignore.
* **The probe is skipped only when Traefik is KNOWN broken**, never when its API
  is merely unreadable. Gating the independent check on an internal one being
  readable would recreate the blind spot it exists to fill — which it did, in a
  first draft of this code.

**Healing the plugin, since preventing it is not available.** Traefik fetches
its plugins at startup, and on a reboot it can beat the network and fail the
download — then run on without the plugin for ever, because nothing retries.
The obvious prevention is to persist `/plugins-storage` on a volume. That does
not survive: Coolify owns the proxy's compose file and regenerates it from
`servers.proxy->last_saved_proxy_configuration` in its own database, reverting
the edit within seconds. Editing that column instead is surgery on Coolify's
internals, and a mistake there takes down every route on the box.

So the platform detects and heals rather than prevents. `/plugins-storage/sources`
is populated exactly when a plugin loaded and empty when it did not — a fact,
with no log wording or API shape to track, and needing no proxy change at all.
On a definite "empty", the proxy is restarted automatically and a message sent.
The restart is safe precisely because the condition is total: every scale-to-zero
app is already failing every request, so there is nothing left to interrupt. It
is rate-limited to once every 30 minutes so a proxy that returns still broken is
not restarted in a loop, and it acts ONLY on a definite failure — "cannot tell"
(docker unreachable) neither heals nor passes, because healing on it would
restart the proxy over a transient hiccup and passing on it would restore the
silence this exists to end.

The probe costs one wake per app per day. That is the price of the check being
real, and it is the trade this platform chose after two outages where the cheap
checks all passed.

### Build natively on arm64 — never emulate it

The box is arm64, and these workflows used to build `linux/arm64` on an x86
runner via `docker/setup-qemu-action`. That runs **every** dependency install and
compile step under emulation, which is what turned a ~90-second image build into
15-30 minutes, with the spread coming from the runner rather than from anything
in the change being built. It was quoted as normal in three places — this file,
the scaffolded workflow and `apps_deploy_workflow`'s output — which is how a
fixable config problem became an accepted fact that nobody re-examined.

`runs-on: ubuntu-24.04-arm` builds natively and QEMU comes out entirely. GitHub's
arm64 hosted runners are **free for public repositories**; a private repo needs a
paid plan, and without one the job waits for a runner that never arrives. That
failure looks like a hang rather than an error, so the scaffolded workflow says
so in a comment and names the fallback (`ubuntu-latest` plus re-adding
`setup-qemu-action`).

Layer caching (`cache-from`/`cache-to: type=gha`) went in at the same time: there
was none, so nothing carried between runs and dependency installs repeated in
full on every push even when the lockfile had not moved.

Build time still varies with image size, so do not size a polling loop off a
figure quoted here — watch the run, or time the app's first build and use that.

### The deploy trigger is always `main`, never the branch being worked on

`apps_deploy_workflow` used to take a `branches` parameter, with advice to pass
"the branch actually being worked on" so a feature-branch push wouldn't look
like a silently-missing CI run. That advice is what put two apps into
production running whatever a stale feature branch happened to build:
`ping-pong`'s workflow ended up wired to `[main, 'claude/**']` and `snake`'s to
one specific named branch left over from a finished PR — both from a session
scaffolding CI mid-feature and never widening the trigger back. Neither needed
a PR or a merge to main after that: any future push to that branch redeployed
the live app straight from the branch tip. Found 2026-09-23 by cross-checking
every deployed app's live `.github/workflows/deploy.yml` against `main`-only —
12 of 14 were already `[main]`; `pacman` and `revolut-mcp` were unverified
(a GitHub code-search indexing gap, not evidence either way).

Coolify's own `applications.git_branch` column is not the lever here and reads
`main` for every app regardless — these apps deploy from a prebuilt GHCR image
via `/refresh`, not from Coolify building a git branch, so that column is a
Coolify placeholder with no effect. The only thing on this whole platform that
decides which branch deploys is the `on: push: branches:` trigger baked into
the app repo's own workflow file by `apps_deploy_workflow`.

Fixed 2026-09-23: `apps_deploy_workflow` no longer takes a `branches`
parameter — the generated workflow always triggers on `main` only, with no way
to widen it short of hand-editing the file (which the tool's own docs already
warn against for other reasons). A workflow that looks "missing" on a feature
branch is doing its job; merge to main to ship instead of repointing the
trigger. This closes the class of bug for every *newly scaffolded* workflow;
`ping-pong` and `snake` still need their existing repo workflow files fixed by
hand (out of this session's GitHub access, scoped to this repo only), and
`pacman`/`revolut-mcp` still need checking directly.

---

## 9. Scale-to-zero (Sablier)

Idle apps are stopped and started on demand by **Sablier**, integrated as a
**Traefik plugin** (`experimental.plugins.sablier` in the proxy's static config)
plus the `sablier` container (Docker provider, watching `/var/run/docker.sock`).
A request for a sleeping app hits the Sablier middleware, which starts the
container (using its Coolify healthcheck to tell "started" from "ready") and
serves a brief waiting page.

**Enrollment is the fragile part, and the cause of a real outage-of-absence we
hit:** an app is enrolled by attaching the Sablier middleware to its Traefik
router. If that enrollment lives anywhere Coolify regenerates — the default
router labels, or a hand-edited file under `/data/coolify/proxy/dynamic/` —
then **the next deploy wipes it and the app silently stops sleeping** (stays
"Up" forever with zero traffic). Because container names carry a deploy
timestamp, enrolling by container **name** breaks on every redeploy for the same
reason.

**Durable design (implemented in `app/sablier.py`):** `paas-api` reads the app
container's **current labels straight off the running container** (Coolify's
complete generated set — nothing to reconstruct), adds `sablier.enable=true` +
`sablier.group=<app-id>` and a Sablier plugin middleware keyed on the **stable
app id** (not the volatile container name), prepends that middleware to every
Traefik router chain, and writes the whole set back as Coolify **read-only custom
labels** (`is_container_label_readonly_enabled`) so Coolify stops regenerating
them and the enrollment survives every redeploy.

**On host reboot:** nothing special is needed. Coolify creates app containers
with `restart: unless-stopped` (only Coolify's own containers use `always`), so
Docker leaves a container Sablier deliberately stopped alone and restarts the
ones that were running. Sleeping apps come back asleep and wake on their first
request. `apps_get` reports the live policy in `backend.runtime.restart_policy`
if it ever needs checking.

**One write, not two.** The enrollment and the static host's marker condition
(§9b) both live in the same label set, and both are read-modify-writes against the
container's *live* labels. A Coolify deploy is asynchronous, so a second write
moments after the first still reads the OLD container and silently reverts it —
which would leave an app routed but not sleeping, or sleeping but not routed, with
nothing to say so. `routing.apply_backend_labels` is the single place that
computes and writes both.

**Drift is repaired, not assumed away.** Because this Coolify build rejects the
read-only flag, a regeneration can drop the enrollment while `sablier_enrolled`
stays true in the database — the app just quietly stops sleeping. The hourly sweep
runs `sablier.reconcile`, which compares the database's belief against the
container's actual labels and re-applies.

### A deleted container is fatal — a *stopped* one is fine

This is the distinction the whole feature turns on, and getting it wrong cost a
nine-hour outage nobody noticed.

Sablier discovers an app through the `sablier.group` label, and that label lives
**on the container**. Stop the container and everything still works: Sablier's
Docker provider lists stopped containers, finds the group, and starts it on the
next request. **Delete the container and the group has no members at all** — the
wake request 404s (`Group not found`), the name-based fallback 500s
(`No such container: <app>`), and every request to the app is 502/503 **for ever**.
Only a deploy recreates a container, so nothing short of one recovers the app.

**What was deleting them: Coolify's forced Docker cleanup.** `DockerCleanupJob`
runs `docker container prune` with four negative filters, intending "spare proxies
*or* databases *or* applications *or* services":

```
docker container prune -f --filter "label=coolify.managed=true" \
  --filter "label!=coolify.proxy=true"       --filter "label!=coolify.type=database" \
  --filter "label!=coolify.type=application" --filter "label!=coolify.type=service"
```

Docker **ANDs** them. `matchLabels` spares a container only when *every* `label!`
pair matches, and nothing can be `coolify.type=database` **and** `=application`
**and** `=service` at once. The exclusion therefore never fires and **every stopped
`coolify.managed=true` container is deleted.** Prune only touches stopped
containers, and the only apps ever stopped are the sleeping ones — which is exactly
why both enrolled apps died and `api`/`web` never did.

> **`force_docker_cleanup` must stay `false` on this box.** With it true the job
> bypasses the disk threshold and runs unconditionally (nightly, `0 0 * * *`),
> deleting every slept container. False still cleans up at
> `docker_cleanup_threshold` (80%), and the disk sits at 3% of 470GB. Turning it
> back on in the Coolify UI silently re-arms this. It is an upstream Coolify bug,
> not a misconfiguration here.

**Two layers stand behind that**, because the trigger is upstream and the next one
may not be the prune:

- **Recovery.** `sablier.reconcile` checks container **existence before labels** —
  `_current_labels` returns `{}` when there is no container, so the old
  `if not labels: continue` skipped precisely the case that cannot fix itself. A
  missing container is redeployed, with re-enrollment left to the next pass since
  those labels are read off a container that does not exist yet. It runs at
  paas-api **startup as well as hourly**: the hourly loop sleeps *first*, and a
  control plane that redeploys more often than hourly restarts that timer every
  time, so a repair left behind it would never run at all.
- **Forensics.** Docker keeps no event history — its stream is in-memory and rolls
  over in minutes, so a container that vanishes overnight leaves nothing to read
  the next morning. `docker-destroy-log.service` (§1) appends every destroy event
  to `/var/log/docker-destroy.log`, turning reconstruction-by-inference into one
  `grep`.

### New deploys start asleep

`sleep_when_idle` used to be quietly untrue until an app's first request. Sablier
only stops instances it holds a **session** for, and sessions are created by
requests arriving through its middleware — **never by a deploy**. An app deployed
but not yet called therefore had nothing to expire and stayed up for ever.

`autoupdate.sleep_after_deploy` stops it once the deploy is confirmed good. Three
guards, each blocking a distinct way this could strand an app:

- **After verification, never before.** `verify_deploy` is what distinguishes a
  good deploy from Coolify's silent rollback, and it can only tell them apart while
  the container runs. `check_and_update` therefore sleeps only when `verify=True`.
- **Not when enrollment just ran** — that write queues a redeploy of its own, which
  would start the container straight back up.
- **Only when the app is actually enrolled.** Enrollment is what makes an app
  wakeable; stopping an unenrolled one leaves nothing able to start it again.

- **Default: every app sleeps** when idle (`apps.sleep_when_idle`, default true).
- **`api` is hard-excluded** (`SABLIER_EXCLUDE`) — it runs the ingester,
  auto-update sweep and alert loop and must never sleep.
- **`apps_sablier`** toggles it per app (reads base labels → enroll/unenroll →
  redeploy). Requires the app to have deployed once (so its labels exist).
- **`SABLIER_AUTO_ENROLL`** (default off, **`true` on this box**) makes new/updated
  apps enroll automatically after deploy, once verified. Config: `SABLIER_URL` (how
  Traefik reaches Sablier), `SABLIER_SESSION_DURATION`, `SABLIER_STRATEGY`.
- **Scale-to-zero is not offered at creation.** `apps_create` has no
  `sleep_when_idle` field — the column defaults true and `apply_image` sets it
  explicitly when a backend first appears — so every app made through the MCP tools
  sleeps. `apps_update sleep_when_idle=false` is the deliberate opt-out afterwards,
  and it is how an app is marked always-on alongside the `SABLIER_EXCLUDE` set.
- **Un-fronting an app must un-scope its backend, and that is an active write.**
  A backend-only app — no bundle, no redirects — is in `_FRONTED` for exactly one
  reason: `sleep_when_idle = true`. So `apps_update sleep_when_idle=false` on such
  an app is *also* an un-fronting, and the static host drops its router for that
  hostname. `scoped()` had no inverse, and every label write is a
  read-modify-write of the container's **live** labels — so skipping `scoped()`
  did not remove a marker already written, it only declined to add it again. The
  app was left with a router demanding `X-Pironman-Backend` from a static host
  that no longer forwards to it: reachable by nobody, while `docker ps` reports
  healthy and the container answers 200 on its own container IP. `unscoped()` is
  that inverse, and `_sync` walks `_DEFRONTED` — deployed backends the static host
  does not hold — to repair any that already drifted.

  This is the same hazard as the ordering rule above, one step later in the
  lifecycle: getting a backend safely *onto* the marker is not enough if nothing
  ever takes it back off. Anything that changes what `is_fronted()` returns has to
  end in a matching label write, never in an omission.

> Verify enrollment on one app (`apps_sablier <app> true`) — confirm it sleeps
> when idle and wakes on request — **before** flipping `SABLIER_AUTO_ENROLL` on,
> since a wrong `SABLIER_URL` would break routing for every enrolled app. With it
> on, a not-yet-enrolled app's first deploy redeploys twice: once for the code, once
> for the enrollment labels.

---

## 9b. Frontends (static bundles + shared host)

An app can be a **backend** (docker image), a **static frontend** (a zip of built
assets), or **both** — they share one hostname.

Frontends are not containers. A CI job builds the assets, zips them and `PUT`s
them to `/apps/<id>/frontend`; `paas-api` unpacks the zip into a shared volume
(atomic staging + directory swap, so no half-written site) and the **shared static
host** (`web/`, an always-warm app, Sablier-excluded) serves them. A frontend
deploy is ~1 second and restarts nothing.

**Request resolution — one rule, nothing to configure:** a bundle answers only
reads, and only for files it actually has.

1. not GET/HEAD → backend (a bundle cannot answer writes)
2. a file in the bundle → serve it (`/` resolves to `index.html`/`index.htm`)
3. not a file, no backend → nothing has it (below)
4. not a file, backend exists → **backend, and its answer stands**
5. backend said 404 → nothing has it (below)

**A path nobody has is a 404.** If the bundle ships a `404.html` it is served,
with a 404 status, so an app owns how "not found" looks; a caller asking for JSON
keeps the backend's real error instead. An app whose **client-side router** owns
those paths opts in with `apps_update spa=true` and gets `index.html` back — no
redeploy, it is a manifest flag. That was the default once, and the cost was
steep: every typo answered 200 with the homepage, no app could show its own 404
page, and a broken link was indistinguishable from a working one.

OAuth callbacks, download links and server-rendered pages need no declaration:
they are simply GETs the bundle does not have, so they reach the backend like
anything else. An earlier design intercepted them as "navigations", served
`index.html`, and needed a per-app exception list to undo itself — the exceptions
existed only because the heuristic created them. Step 5 is the one heuristic
left and it is bounded: it can only act on a request the backend has already
rejected, so `fetch`/XHR keeps the backend's real 404 instead of being handed
HTML. Cost: one round trip before a client-side deep link falls back.

**WebSocket upgrades reach the backend too** (added 2026-10-12). An upgrade is a
GET no bundle can answer, so it skips rules 2-5 entirely and is either forwarded
to the backend as an upgrade or refused with a status. It cannot go through the
same code as everything else: `httpx` speaks HTTP, and an upgraded connection
stops being HTTP once the handshake completes. So `web/server.py` runs a second
client (`websockets`) on its own path through the file, keeping the three
properties the HTTP path has — the caller's **real Host** in the handshake (which
is what Traefik's backend router matches), the **marker header**, and a
**Sablier wake** with the same budgets when the app turns out to be asleep.

Two details are load-bearing:

* **A refused handshake comes back as the backend's own HTTP status, never as a
  close.** `401` tells a paired client its credential is gone; a close tells it
  to reconnect, which it then does for ever. ASGI calls this a denial response;
  it is the reason the proxy is pure ASGI middleware in front of the router
  rather than a route on it, since Starlette's `WebSocket` permits only an accept
  or a close before the handshake.
* **It is a frame relay, not a byte tunnel** — ASGI hands over a decoded
  WebSocket, not the socket under it — so **ping/pong does not reach end to
  end**: each leg's library answers the other's pings itself. An application
  heartbeat across this hop proves the static host is alive and nothing more.
  What covers the gap is uvicorn's own keepalive on the caller's leg (20s/20s by
  default): a caller whose network vanished is dropped here within ~40s and that
  close is relayed onward.

Before this, an upgrade on a fronted app's hostname was answered **403 with no
body** — uvicorn's answer to an ASGI app that closes a WebSocket before
accepting, which is what Starlette does for a path with no WebSocket route. So
no app behind the static host could hold a socket, and the symptom named nothing:
the app's own log stayed empty, because the handshake never reached it. Found via
Gepetel's paired-computer agent (GEP-30).

> **Test an upgrade with `curl --http1.1`.** Over HTTP/2 — which curl and the
> browser prefer, and which Cloudflare speaks to the edge — `Connection` and
> `Upgrade` are not headers that exist, so the request is forwarded as a plain
> GET and the answer is whatever the app says about that path. On this box that
> was `404` from Gepetel's Express, which looks like a routing fault and is not
> one. An earlier diagnosis in this session cited that 404; the real pre-change
> answer is the 403 above, and the conclusion it supported was right for the
> wrong reason.

*Verified live 2026-10-12, two ways.* Through the public edge, an upgrade to
`wss://gepetel.com/device/ws` with a bad bearer token now answers `401` — the
device hub's own refusal, relayed with the static host's `cache-control` on it,
where the same request answered a bodyless `403` before. And straight at the
static host's container with `Host: gepetel.com`, the same `401`, with
`"WebSocket /device/ws" 401` in its log (an unknown host logs `404`). A completed
`101` with frames flowing is covered by `web/tests/test_server.py` against the
fake-Traefik topology; in production it happens the first time a Mac pairs.

**Redirects** (`apps.redirects`, `web/redirects.py`) are evaluated ahead of all
of the above — ordered, first match wins, `*` → `:splat` and `:name` segment
placeholders, 301/302/307/308, query string preserved, path or absolute-URL
targets. They need no redeploy, and an app with redirects but no bundle is routed
through the static host so they work for backend-only apps too.

**Everything in the bundle is public, and for a `kind='both'` repo that is a
decision, not a detail.** The bundle is served on the app's own hostname, so a
file swept into it is published — and a published source file has no symptom.
The site works; nothing 404s; nothing is logged.

The no-build packaging step used to zip the whole checkout minus `.git`,
`.github`, `.gitignore` and `README.md`. That is right for a repository that is
only a site and wrong for every repo where the site shares a root with the
service that serves it. On 2026-09-25 `ping-pong` was serving `200 OK` on
`/server.js`, `/package.json`, `/Dockerfile`, `/.dockerignore`,
`/migrations/001_leaderboard.sql` and `/specs/PIN-13.md`, from a workflow this
platform generated.

Three things changed in `app/routers/scaffold.py`, in order of preference:

1. **`publish_dir`.** A directory holding only the site answers the question the
   root cannot — which of these files *are* the site. Detected
   (`dist`, `build`, `public`, `static`, `site`, `www`) or passed to
   `apps_deploy_workflow`.
2. **An allowlist of web-asset extensions** (`-i`) for the root case, not a
   denylist of plumbing. The two are not equally wrong when incomplete: a gap in
   an allowlist 404s one asset, which whoever caused it sees at once; a gap in a
   denylist publishes source and is silent. Fail closed when a miss means
   disclosure.
3. **Root scripts the site never references** are dropped, worked out from the
   repo at generation time — root `.js`/`.json` reachable from no root HTML page
   (one hop of module imports included). `ping-pong`'s `server.js` goes,
   `game-controls.js` stays. Name-matching would not do: `index.js` and
   `main.js` are as often a site's entry point as a server's.

Two mechanical traps in the generated shell, both measured rather than reasoned
about (`tests/test_frontend_bundle.py` runs the step for real):

* **every pattern must be single-quoted.** An unquoted `*.css` is expanded by
  the *shell* before zip sees it, and then matches only root-level files. With a
  `style.css` in the root, the unquoted form silently dropped `assets/app.css`
  and `assets/img/paddle.png`; with nothing matching at the root the shell
  leaves the pattern literal and it works, so this passes a careless test.
* **every wrapped line must carry its continuation**, or the exclude list is a
  separate command the shell tries to run.

The step ends with `unzip -l`, so every run prints what it published.

Because it is same-origin, the frontend calls its API with a relative path: no
CORS, no API base URL, no cookie-domain juggling.

**Routing — the static host is the front door.** `app/routing.py` derives one
Traefik router per fronted app from the database and writes them onto the **static
host's** Coolify custom labels, so the app's Host resolves to `web`. An app is
fronted when it has a bundle, or redirect rules, or **a backend that sleeps** (see
§9c). It re-syncs after every frontend deploy, after an app is deleted, at startup
and hourly, and is a no-op when unchanged (a frontend deploy must stay a
one-second file swap, not a restart of the shared host).

An app that has both a frontend and a backend would then have two routers on one
hostname. They are told apart by a **marker header** (`X-Pironman-Backend`) that
only the static host sends: the backend's own router rule gains
`&& Header(...)` plus an explicit priority, so a browser matches the frontend
router and a forwarded request matches the backend's. The app therefore keeps its
**real hostname end to end**.

> That last point is not cosmetic. An earlier design renamed the backend's router
> to `Host: <app-id>.internal`. Traefik rewrites `X-Forwarded-Host` on that hop,
> so the backend computed its own public origin as `https://<app-id>.internal` and
> emitted it in OAuth discovery metadata, `WWW-Authenticate` challenges and
> redirects — none of which resolve. An app must not be able to tell it is behind
> the static host.

The order of the two writes is deliberate: the static host's routers first, then
the backends are scoped, and only after the static host has verifiably come back
up. Scoping a backend is what stops it answering its hostname unconditionally, so
doing it first — or into a host still restarting — leaves the app answering
nowhere. Reversed, the worst case is that both routers match, the backend's longer
rule wins, and the app serves exactly as it did before.

> Coolify here rejects the readonly-labels flag (`422 … field is not allowed`),
> so the routers are written **unprotected** — a Coolify label regeneration can
> drop them. The startup and hourly re-syncs put them back, since the label set is
> derived from the database.

*Verified end to end:* frontend-only app created with no image → files published
→ route created automatically → served over HTTPS.

## 9c. Waking a sleeping app

**Traefik's Docker provider only sees running containers.** When Sablier stops
one, its router disappears — and so does the Sablier middleware that was supposed
to wake it. The only route to a sleeping app exists exactly when the app does not
need it. Requests 404, nothing starts the container, and because "stopped" is also
what a healthy idle app looks like, nothing reports it: an app can be dead for
days and read as working-as-designed.

That is why every sleeping app is fronted by the static host, which never sleeps
(hard-excluded in `sablier.excluded`, not merely by config). The route always
exists because it lives on a container that is always up.

The static host forwards to the backend through Traefik, with the marker header
and the app's real Host. If the backend is stopped, Traefik has no router for it,
so the forwarded request matches the *frontend* router and arrives back at the
static host. It recognises its own marker, answers `503` + `X-Pironman-Backend-Down`,
and the forwarding side reads that as "asleep": it calls **Sablier's blocking API
directly** (`GET /api/strategies/blocking?group=<app-id>`), which starts the
container and returns when it is ready, then retries. Sablier's own Docker
provider lists stopped containers, so it can always find the group — it is only
Traefik that cannot.

By **group**, not by name: enrollment tags the container `sablier.group=<app-id>`,
a stable id, while its actual name is the Coolify uuid plus a deploy timestamp.
`?names=<app-id>` returns `500 … No such container` — verified on the box. The caller sees one slow request; there is no interstitial.

All of that holds only while the container **exists**. Sablier lists stopped
containers, so a slept one is always findable; a *deleted* one leaves the group
empty and the same request 404s `Group not found` and then 500s on the name
fallback — the two error shapes together are the signature of a deleted container,
not a sleeping one (§9). Verified end to end on the box: `docker stop` →
`Exited (137)`, request through the public host → `200`, container `Up`.

### What a cold wake costs, and where the cost actually is

**Sablier's blocking call is the whole of it.** Measured 2026-08-05 with the
stage timings `_proxy` now logs: `probe 0.05s, sablier 10.02s, then 1 retry over
0.27s`. The app itself answered on its own container IP at **0.76s** — so the
container, the healthcheck and the retry loop were never the constraint, and
four separate attempts to explain the ten seconds from the outside (healthcheck
interval, a stale image, the retry schedule, Traefik's health filter) were each
disproved by the next measurement. **Read the wake log line before theorising;
it is there precisely because inference kept losing to it.**

Sablier only re-checks readiness on a fixed tick —
`--strategy.blocking.default-refresh-frequency`, **default 5s**. The container
goes healthy at ~5.13s, a tenth of a second *after* the 5s tick, so the answer
waits for the 10s tick. That is why the total was a near-constant 10.25-10.4s
across every configuration tried: it is two ticks, not an accumulation.

The box therefore sets **`SABLIER_STRATEGY_BLOCKING_DEFAULT_REFRESH_FREQUENCY=250ms`**
as an environment variable on the Sablier *Coolify app*, which takes a cold wake
from ~10.3s to **~5.5s** (measured over 11 consecutive cold wakes across
ping-pong and smartbill-mcp). Two things about how it is set:

- It must be an **env var**. Coolify's `start_command` is ignored for a
  registry-image app — set it and the container still comes up `Cmd=["start"]`.
- Restarting Sablier runs its `--provider.auto-stop-on-startup` (default true),
  which stops every enrolled app that Sablier did not itself start. They wake on
  the next request, but expect a brief blip on every Sablier redeploy.

**The remaining ~5.3s is Docker's `--health-start-interval`** (default 5s),
which schedules the *first* health probe; `interval` governs only later ones.
Coolify exposes no column for it, `health_check_start_period=0` is silently
floored back to 10s, and `--no-healthcheck` in `custom_docker_run_options` is
regenerated away.

That last one is not a quirk, it is the design: Coolify converts
`custom_docker_run_options` with `convertDockerRunToCompose()`, which allowlists
fifteen flags — `--cap-add --cap-drop --security-opt --sysctl --device --init
--ulimit --privileged --ip --ip6 --shm-size --dns --gpus --hostname
--entrypoint` — and **silently drops** everything else, `--health-*` included
(`bootstrap/helpers/docker.php`). `ApplicationDeploymentJob.php` emits
`test/interval/timeout/retries/start_period` and never `start_interval`. So no
amount of Coolify configuration can set it, and a flag that vanishes without an
error is exactly the failure mode this repo is built against — check the
container, not the request that "succeeded".

**The one place it CAN be set is the image's own `HEALTHCHECK`**, which takes
`--start-interval` (Docker 25+). Coolify's configured check overrides the
image's `test` and timings — but not this field, which it never writes, so the
image's value survives and applies with Coolify's check fully enabled. That is
the whole difference between a five-second wake and a sub-second one, and it
costs nothing else. Measured on the real `ping-pong` image, same env, same
Sablier, the only difference being that one flag:

| ping-pong image | Sablier blocking call |
|---|---|
| as published (`StartInterval` unset → Docker's 5s) | 5.27s, 5.27s, 5.27s |
| rebuilt with `--start-interval=250ms` | **0.52s, 0.52s, 0.52s** |

**End to end through the public URL, that is a ~0.8s cold wake** — measured,
not extrapolated. The full arc on this box is **10.3s → 5.5s → 0.8s**:
Sablier's refresh tick, then Docker's health start-interval.

**Adding the flag to the image is the whole change — Coolify's own healthcheck
stays ENABLED.** Its compose healthcheck sets `test`, `interval`, `timeout`,
`retries` and `start_period` and never `start_interval`, and Docker keeps the
image's value for a field the override does not mention. A container therefore
runs Coolify's test *and* the image's 250ms start-interval at once; bt-gateway
with `health_check_enabled = true` shows exactly that. Measured across all three
sleeping apps, with the check enabled throughout:

| app | before | after |
|---|---|---|
| ping-pong | 10.3s | 0.77-1.04s |
| bt-gateway | ~5.5s | 1.39-2.98s |
| smartbill-mcp | ~5.5s | 1.01-3.27s |

Disabling the check was tried and is **worse**: bt-gateway then served 2 of 6
cold wakes as `500` with its own log clean — a faster wake spends more of itself
inside the window where Traefik's Sablier plugin answers on its own account —
against 6/6 with it enabled. It would also stop Coolify rolling a bad deploy
back, because `custom_healthcheck_found` is never true for a registry image
(§12).

Note what the log does *not* say afterwards. A fast wake produces **no**
`wake …: served` line at all, because with no Coolify healthcheck the container
is routable almost at once, the static host's first probe succeeds, and
`_proxy` returns on the fast path — Traefik's own Sablier middleware did the
waiting. Absence of the line is the signature of the fast path working, not of
the wake path being skipped.

**And read the `sablier` sub-timing before believing a wake failed.** `wake <id>:
still failing after Ns — … passing the backend's 502 through` does **not** mean
the app could not be started. `_proxy` cannot tell a sleeping app from one that
genuinely answers `502` (only the `503` + down-marker shape is unambiguous), so a
bare gateway error takes the same path on a guess, with the shorter
`GATEWAY_RETRY_BUDGET` (5s, vs 15s) — and the warning then reports a *live*
backend's own error, correctly passed through. **The discriminator is the
`sablier` stage: ~0.02s means Sablier found the instance already running and
started nothing**, against 0.77–1.78s for a real cold start on this box.
Verified 2026-08-18: two `wake bt-gateway: still failing … 10 retries; passing
the backend's 502 through` warnings, both `sablier 0.02s`/`0.03s`; Sablier logged
`instance is ready` 1.4ms after the dispatch; and the container's own log for the
same seconds shows it up and answering `502 UPSTREAM_UNAVAILABLE` from its
third-party upstream (`HTTP 400`), with `200` on the same path 3s later. The
platform did nothing wrong and there was nothing to fix — an audit that stops at
the warning text reports a wake fault that did not happen.

The scaffold emits `--start-interval=250ms` on the HEALTHCHECK line it
recommends (§5b), so a new app gets this for free with no platform-side step at
all. The one thing it cannot help with: an image built before that line still
carries Docker's 5s default, and the flag can only be set *in the image* — so
every pre-existing app needs a rebuild to gain it, which is exactly how
`bt-gateway`, `smartbill-mcp` and `wa-gateway` got it.

The one thing the static host must never do here is fall through to `index.html`.
An unreachable backend that answers with the site's homepage looks like a working
site — that is precisely how the failure above stayed invisible. It is a 502.

**Proxying rules the static host cannot break:**
- **Never strip `content-encoding`.** The body is forwarded exactly as it
  arrived, and both Traefik and Cloudflare compress. Dropping the header while
  passing the compressed bytes tells the browser to render a gzip stream as text
  — which is what an OAuth consent page looked like. Only responses over ~1KB are
  compressed, so JSON endpoints and healthchecks looked fine throughout.
- **Ask only for what the caller asked for.** The forwarded request advertises
  the caller's own `Accept-Encoding` (`identity` if it sent none), or httpx would
  request gzip on its own behalf and hand a compressed body to a client that
  cannot decode one.
- **Release a response you discard.** A `StreamingResponse` closes its upstream
  only when its body is iterated, so replacing a proxied response without
  `_release`-ing it holds an httpx connection open until garbage collection.

**CDN caching** is defended in layers, because a mis-cached API response is the
one failure that really hurts:
- **whitelist** at Cloudflare — cache only immutable asset paths, bypass
  everything else (a blacklist fails open; a whitelist fails closed);
- the static host sends **`Cache-Control: no-store, private`** on every proxied
  response, so a bad rule still can't cache an API reply;
- non-GET methods and `Set-Cookie` responses are never cached anyway;
- never enable Cloudflare **"Cache Everything"** — it overrides origin headers and
  is the classic cause of leaked API responses.

Verify with `CF-Cache-Status`: `DYNAMIC`/`BYPASS` on API paths, `HIT` on assets.

**One key for both halves:** the backend `/refresh` trigger and the frontend
upload both authenticate with the app's **scoped deploy key** (`PAAS_KEY`), which
can only deploy that one app. Because the key is that narrow, `/refresh` also
accepts the image CI just built — and on an app's **first** deploy that image is
what creates the Coolify application and its container. `apps_create` registers a
bare id on purpose (only the pipeline knows what the app runs), so without this
an app could be registered and then never deploy.

## 10. Analytics & observability

All cross-app analytics come from the **one place every app's traffic already
flows through: the Traefik access log** — nothing is installed per app.

- Traefik is configured to write a **JSON access log** and keep the
  `User-Agent` and `Cf-Connecting-Ip` headers (one-time proxy flags).
- `paas-api` tails the `coolify-proxy` container log over the Docker socket on a
  ~2 min loop (`app/analytics.py`), turning each request into a **cookieless
  visitor** = `sha256(salt | ip | user-agent)` — the app id is deliberately *not*
  in the hash, so one person across two apps is one visitor. Ingestion is
  idempotent via a `StartUTC` cursor.
- **The read window is capped and the exit code is checked** (`MAX_WINDOW`, 1h).
  Without both, one failed pass is permanent: `_docker` reports a timeout by
  *returning* `(124, "docker timed out")`, and discarding that code leaves a
  string with no JSON in it — indistinguishable from a quiet log. Zero lines
  counted, no error, cursor pinned, and the next pass asks for a larger window,
  which fails more easily. Every analytic on the box froze for twelve hours that
  way.
- **A pass that reads its full `--tail` window can lose lines, and nothing
  detects it.** `_read_since` reads `--tail MAX_LINES` (5000) every ~120s. If
  more than `MAX_LINES` lines arrive between two passes, the tail hands back only
  the **newest** `MAX_LINES`; the overflow is older than those but still *newer
  than the cursor*, is never seen, and the cursor advances past it — so those
  requests are dropped from the rollups permanently. Every truncation diagnostic
  in `ingest_once` lives in the `else` of `if seen:`, i.e. it runs only when a
  pass counted **nothing**; an overrun pass counts plenty and takes the `if`,
  whose `counted N lines` is an INFO line that **nothing ever prints** (§5, "Two
  rules for the control plane's own logs") — so a truncating pass and a healthy
  one leave the same trace in `apps_logs api`: none. The guard that does exist
  tests
  `newest_line < cursor` — the read returning the *start* of the log — which is
  a different fault and cannot fire here.
  The ceiling is reachable: on **2026-08-25T02:03:24Z** a single 120s window
  carried **3,654** lines, 1.8× `MAX_LINES`, from one scanner (3,652 requests
  from `87.120.104.29` behind a forged Googlebot UA) against the bare IP
  `5.12.126.43`. `_read_since`'s own docstring calls `MAX_LINES` "generous"
  because "the whole log is currently 2333 lines" — that arithmetic is stale;
  what matters is arrivals between passes, and it has been exceeded.
  **Not established:** whether any hosted-app line was actually lost then. Those
  particular lines belong to no app of ours, and an exact rollup-vs-log
  reconciliation is not available for fronted apps while `_internal_leg` is
  running on its partial router-name fallback (the `X-Pironman-Backend=keep`
  proxy flag was still absent on 2026-08-31 — §9b, README one-time setup).
  **Raised to 5000 on 2026-09-01**, which clears that burst with margin — and
  the margin is being used. On **2026-09-03** two more scanner bursts hit the
  same bare IP, **3,401** lines in the 120s window at `18:14Z` and **3,300** at
  `12:14Z` (from `94.154.46.250` and `94.154.46.243`), against a 24h median
  window of well under 60. Both are ~68% of the ceiling and both would have
  truncated at the old 2000. So this is not a one-off from August: single-source
  scans of a few thousand requests in two minutes are a recurring load here, and
  `MAX_LINES` is the only thing standing between them and silent data loss. It
  cannot go much higher: `--tail` has a ceiling as well as a floor, and the two
  faults are opposite. Re-measured the same day, `--tail` 4000/5000/6000 each
  returned exactly what was asked with the current newest line, while
  `--tail 7000` returned **4001** lines — fewer than 6000 did — and the newest
  4000 of the 6000- and 8000-line reads differ by md5. 7000 is where the read
  first reaches back past the 73.4h outage gap, so this is the same
  gap-seeking failure that broke `docker logs --since` (§12), in the other
  direction. The cliff is **not fixed**: it sits at "lines available since the
  most recent gap", so after a fresh outage it starts low and climbs. Re-measure
  that ladder before raising `MAX_LINES` again.
  Still **not** done: nothing warns when a pass reads a full window whose oldest
  line is newer than the cursor, so an overrun stays silent — the guard is an
  open call.
- **A reboot freezes the cursor completely, for hours, and the traffic in that
  window is then skipped forever.** This is the `--tail` gap cliff above, but
  arriving from the other side and with far worse consequences, and it is not
  theoretical: it happened on **2026-09-16**.
  The mechanism is the cliff plus the cursor. A reboot puts a fresh gap in the
  proxy's log stream, and `_read_since` asks for `--tail MAX_LINES`
  unconditionally. Immediately after the gap there are only a few hundred lines
  newer than it, so a 5000-line request reaches straight past it and comes back
  with a window that ends *before* the gap — every line in it older than the
  cursor. `horizon` starts at the cursor and can only rise, `newest` never
  moves, so `mark == cursor` and **the cursor is not written at all**. The next
  pass does the same thing. It repeats until roughly `MAX_LINES` lines have
  accumulated since the gap, at which point `--tail` stops over-reaching, the
  read finally returns the recent window, and the cursor jumps from where it
  froze to the newest line in that window — **skipping everything in between
  that the read never covered**.
  On 2026-09-16 the box lost power at 07:01:03Z and the cursor froze at
  `06:59:45` for **7h41m**, until `14:40:52`. The whole time the ingest logged
  `analytics: cursor was N minutes behind; catching up from the last 5000 log
  lines` every pass — **200 of them**, with N climbing 62 → 461 in steps of
  exactly 2, the pass interval, which is the tell that the cursor is pinned
  rather than merely lagging. That warning is **informational only**: it does
  not change the read, and `_read_since` has no catch-up path to take.
  **`platform_tasks_health` said `analytics_ingest` was healthy throughout**,
  because the loop kept completing on time — a pass that counts nothing still
  completes.
  The loss is real and was confirmed three ways. `auditzel` is the clean case:
  single-leg, no custom domain, 72 rows that day, of which **70 fall before the
  freeze (04:43–05:00) and exactly 2 inside it (14:01:47Z)**. `analytics_perf`
  holds **70**, and `analytics_last_seen` is frozen at **05:00:05** while the
  cursor sits at 23:19 — so those two requests were stepped over, not delayed.
  `dashboard`'s single request that day was also inside the window and is absent
  from both tables entirely. In total **484 `-coolify` rows, 184 of them client
  legs**, plus the `gepetel.com` custom-domain rows, are permanently missing.
  For `api` the day reconciles exactly once the window is excluded: 116 rows =
  19 inside the freeze (**5 of its 11 `4xx` and its only `5xx`**) + 96 countable
  + 1 pending, against `analytics_perf`'s 93 / 6 / 0 where 96 / 6 / 0 was due —
  the `4xx` and `5xx` columns match to the row. That missing `5xx` is why
  `err_server` read **0** for a day the proxy log holds a real `500`: §11 and
  §12 lean on `err_server` as the independent route for "did the api serve a
  5xx", and after any reboot it is not one.
  **Not fixed.** The narrow repair is to stop asking `--tail` for more lines
  than exist since the last gap; the honest one is for the cursor to refuse to
  advance across a window it could not read contiguously. Either needs care,
  because `analytics_perf` accumulates with `+ EXCLUDED`, so a re-read that
  double-counts inflates the rollups permanently and cannot be cleanly undone.
  Until then: **after a reboot, treat every rollup as incomplete until the
  warnings stop**, and count from the proxy log instead.
  Do **not** reach for the tempting alternative explanation. Traefik does stamp
  `StartUTC` at a request's start and write the line at its completion, so the
  log genuinely is not sorted by the field the cursor keys on (4,623 of 22,989
  rows out of order on 2026-09-16), and `rec["start"] <= cursor` genuinely would
  drop a line written late. That story was built first here, on the correlation
  that `api` — the one app with long requests, MCP being a streaming transport,
  dur p90 24.0s that day — was also the app visibly losing rows. The correlation
  was **confounded**: 09-16 was the reboot day too, and once the freeze window
  is excluded the residual is ~2 requests and **zero** error rows. The
  in-flight path remains reachable in code and unquantified; it was not what
  happened.
  One trap when reconciling: `sorted(glob(...json.log*))` puts the **current**
  file before `.log.1`, so rows read that way are not in chronological order and
  any running-max computed over them is meaningless. Sort by `StartUTC`.
- **The stall test asks whether OUR lines were counted, never how old the cursor
  is.** The cursor advances to the newest line the read reached
  (`max(newest, horizon)`), and `horizon` moves on *any* stamped line — including
  bot traffic to hostnames this platform does not own. So cursor age measures how
  long the **box was idle**, which on a personal box is hours overnight, and a
  single scanner hit is enough to make "nothing is newer than the cursor" false
  while the pass is perfectly caught up. The test that survives is therefore
  whether every hosted-app line in the window had **already been counted**
  (`tally["app"] == tally["old"]`). What remains after that is reachable only
  with `app == 0` — a window holding no hosted-app traffic at all, which is the
  shape that means the log lost `RequestHost` or the domain suffix changed, and
  `_diagnose` names it. Four separate attempts have now keyed this alarm on
  cursor age and been withdrawn; see §12.
- Rollups in `_paas`: `analytics_visits` (per app/visitor/day, with an `is_bot`
  flag), `analytics_first_seen` (cohorts), `analytics_perf` (requests / 4xx /
  5xx / summed latency), `analytics_latency` (additive histogram → p50/p95
  without storing raw samples), `analytics_agents` (top raw user-agent strings),
  `analytics_last_seen` (each app's last request, to the second — the other
  rollups are day-keyed and cannot say how long an app has been idle).
  The two an audit queries most do not have the column names you would guess:
  `analytics_perf` is keyed `(app_id, day)` — a `date`, not a timestamp bucket —
  with `requests, err_client, err_server, dur_ms_sum`, and `analytics_state` is a
  two-column `k`/`v` text table holding the single row `accesslog_cursor`.
- **A fronted app's request is logged twice, and only the client's leg counts.**
  The static host forwards to the backend through the proxy (§9b), so one
  exchange produces at least two access-log lines, all carrying the app's real
  Host. `analytics._internal_leg` drops the static host's own hops. Before it
  did, every fronted app's request count was roughly doubled, its latency
  histogram was padded with 1ms inner hops, and a cold wake charged it 7–9
  server errors that no client ever saw.
  - **The exact discriminator is the marker header** `X-Pironman-Backend`, which
    `_send` stamps on every hop it makes — first probe, every retry — and which
    nothing else sends. Traefik logs a request header only if told to keep it, so
    this needs the proxy flag in README's one-time host setup.
  - Without that flag the **router name is a partial fallback**, and the shape of
    what it misses is the whole point. A forward normally lands on the app's own
    router (whose rule requires the marker) and is caught. But while the
    container is stopped that router does not exist, so the forward matches the
    *frontend* router and returns to the static host, which answers `503` + the
    down marker — the same internal request, logged under `fe-<id>`, and
    indistinguishable there from a client's. **Both shapes were observed within
    ten minutes on 2026-08-05:** one wake left seven `500`s on the backend router
    (caught), the next left five `503`s on the frontend router (not). A single
    measurement of a wake will show you one shape and let you believe it is the
    only one — as it did here, until the second wake.
  - `ClientHost` would separate them — it is the static host's container IP — and
    is not usable: it changes on every redeploy of `web` and Docker recycles it.
    `web`'s address that morning belonged to `wa-gateway` by the afternoon, so
    keying on it would silently drop another app's real traffic.
  - An app **nothing** fronts (`api`) is reached directly, so its backend-router
    lines are real traffic: the fallback is keyed on the fronted set
    (`routing.fronted_ids`), never on the router name alone. A line with no
    `RouterName` is counted — a missing field must over-count visibly rather than
    zero an app silently.
- **So a sleeping app's error rate still has a floor** until the marker header is
  captured: **exactly one** phantom 5xx per wake — the `fe-<id>` `503`, the only
  shape the fallback cannot see. Measured 2026-08-12 with the fallback live and
  the header still absent: 31 wakes across `bt-gateway`, `revolut-mcp` and
  `smartbill-mcp` produced 31 counted server errors (9 / 6 / 16), while 151
  backend-router `500`s from the same wakes were correctly dropped. Reading
  `apps_stats` `server_error_pct` or the dashboard without knowing this invites
  chasing an outage that never happened — those three read 13–20% over 7 days
  with **zero** client-visible 5xx. It also feeds `alerts.check_once`, thresholded
  (`ALERT_5XX_THRESHOLD`, 5) against the increase since the previous ~2.5 min tick.
  - **To settle "is this rate real?" in one pass**, reconcile the two sides:
    `analytics_perf.err_server` for the day against the count of `fe-<id>` 5xx
    lines in the proxy log whose `ClientHost` is the static host's own address
    (`docker inspect` `web` for it *now* — it drifts, which is why the ingester
    cannot key on it, but a one-off audit resolves it first and then it is exact).
    Equal, app for app, means every recorded server error was internal — but only
    when the day held no real client-visible 5xx; the general form is
    `err_server == wakes + client-visible 5xx` (see the wake-log bullet). On
    2026-08-12 they matched exactly. An anatomy of one wake, for what to expect:
    client → `fe-` router; the forward → `503` (counted, phantom); Sablier starts
    the container; N−1 retries → `500` on the backend router (dropped); the Nth
    → the app's own answer, which the client gets. N is not fixed — it ran 5–10
    on 2026-08-27 (207 retries over 31 wakes) — so never expect a constant
    backend-`500`-per-wake ratio; only the `fe-` `503` is one-per-wake.
  - **`web`'s own wake log is a third, independent route, and it closes both
    sides arithmetically.** Each `INFO: wake <id>: served in … then N retries`
    line in the static host's log is one wake, and every retry is one forward and
    therefore one logged proxy response — the last of which succeeds. So for each
    app, over any window: `fe-<id>` 5xx == wake lines == `analytics_perf.err_server`,
    and backend-router (`http-0-<uuid>@docker`) 5xx == Σretries − wakes. This needs
    neither `web`'s address nor the trailing `?`, so the *arithmetic* survives a
    redeploy inside the window and the query-string case both — but the *evidence*
    does not, see the truncation bullet below. Verified 2026-08-27 across the three
    sleeping apps that woke — `smartbill-mcp` 24 wakes / 168 retries, `bt-gateway`
    4 / 23, `revolut-mcp` 3 / 16 — giving 24·4·3 `fe-` 5xx (matching `err_server`
    app for app) and 144·19·13 backend `500`s, every figure exact. Two independent
    partitions of the same day already agreed there were **zero** client-visible
    5xx; this was the third.
    - **A wake that fails is still a wake, and it logs a different sentence —
      there are three shapes, not two.** `served in` is only the success shape; a
      wake the retry budget runs out on
      logs `WARNING: wake <id>: still failing after Xs — probe …, sablier …, N
      retries; passing the backend's <code> through`, and it emits a `fe-<id>` 5xx
      like any other. So count **all** shapes, or the identity above breaks
      by exactly the number of failed wakes.
      The third is `WARNING: wake <id>: UNREACHABLE after Xs — probe …, sablier
      …, N retries`, logged when *every* hop failed at the connection level so
      `_send` never got a response at all. It is the odd one out twice over:
      `sablier` reads `0.00s` because the Sablier call is inside `if sent:` and so
      never ran, and it is the only shape that leaves **no internal-leg row** —
      the forward never reached Traefik, so the proxy log holds the client's
      `fe-<id>` `502` and nothing else. A reconciliation that expects an internal
      row per wake will read it as a phantom deficit. Observed 3× on 2026-09-20,
      all `gepetel`, all the `%2F` URL-composition bug in §12; measured then at
      `5.17–5.30s` with 15–19 retries, which is `GATEWAY_RETRY_BUDGET` (5s) at
      `WAKE_RETRY_DELAY` (0.25s), not the 15s sleeping-app budget — `_send`
      returning `None` fails the `sent and _is_down(...)` test, so the short
      budget applies. Verified 2026-09-09 on `bt-gateway`:
      25 `served in` + 4 `still failing` = **29**, matching 29 `fe-` 5xx exactly,
      while counting only `served in` gives 25 and leaves four phantom 5xx looking
      unexplained. That same day showed the `err_server` term the two earlier
      verifications could not: `bt-gateway` `err_server` **33** = 29 wakes + **4**
      client-visible `502`s (the four failed wakes, `sablier 0.01–0.04s` — the
      backend was already up and answering `502` on its own account, §9c).
      `revolut-mcp` closed exactly too (5 = 5 = 5, 0 client-visible).
      - **But a failed wake's `fe-` row is not a `503`, and it is not on the
        internal leg** — so the §11 client-vs-internal partition splits the two
        wake shapes into *different buckets*, and `fe-<id>` 5xx must be counted
        across **both** legs or the identity breaks again, by the same number of
        failed wakes it was just fixed for. A **served** wake's `fe-` 5xx is
        Sablier's own blocking `503`, emitted while `web` holds the request, so it
        carries `ClientHost ==` `web`'s address (internal leg). A **failed** wake's
        `fe-` row is the backend's code handed back to the caller, so it carries
        the passed-through status (`502`, not `503`) *and* `ClientHost ==` the
        gateway — it **is** the client-visible 5xx, not a second event beside one.
        Measured 2026-09-17: `bt-gateway` 1 `served in` + 3 `still failing` = 4
        wake lines, and its 4 `fe-` 5xx were 1 internal `503` + 3 client `502` on
        `/api/v1/orders?statuses=OPEN` (same app serving `200` 16s later, §9c).
        Bucketing only the internal leg gives **1** against 4 wake lines and reads
        exactly like a 3-row phantom deficit. Whole-night tally, both legs:
        `fe-` 5xx **21** == 18 `served in` + 3 `still failing`, and per-app
        `analytics_perf.err_server` matched app for app (`bt-gateway` 4,
        `smartbill-mcp` 13, `snake` 3, `revolut-mcp` 1) — `smartbill-mcp` exact,
        no residual that night.
        **Caveat, unresolved:** on that reading `err_server == fe-` 5xx `==` wake
        lines, and adding a separate `+ client-visible 5xx` term double-counts the
        failed wakes (it would predict `bt-gateway` 7, the box said 4). The
        2026-09-09 figure above (33 = 29 + 4) is therefore not reproduced, and
        that day's log is long rotated away, so which of the two forms is general
        is **not established**. Count `fe-` 5xx over both legs — that is the term
        measured directly both times — and treat the `+ client-visible` form as
        applying only when the client-visible 5xx are *not* themselves `fe-` rows.
      `smartbill-mcp` was **off by one** over 00:00–23:00Z — 45 `fe-` 5xx against
      44 wake lines — cause not established; treat a small residual as noise, not
      as a reconciled figure (it has since been 0, 1 and 2 — see below).
      - **The residual is confined to `smartbill-mcp` and it recurs**, so do not
        spend a run re-deriving it. Third occurrence 2026-09-13, and the shape
        narrows it: over a rolling 24h the *other* three sleeping apps that woke
        closed **exactly on both halves** — `bt-gateway` 6 wakes / 36 retries
        (6 `fe-` 503s, 30 backend `500`s), `revolut-mcp` 7 / 41 (7, 34),
        `snake` 9 / 61 (9, 52) — while `smartbill-mcp` (32 wakes / 219 retries)
        read **33** `fe-` 503s against 32 wake lines *and* **186** backend `500`s
        against a predicted 187. One extra frontend 503 and one missing backend
        500, in the same window, in opposite directions. That rules out the two
        explanations the earlier entries reached for: there were **zero**
        `still failing` lines, so it is not a failed-wake undercount, and `web`
        had been up 37h with `RestartCount` 0 and its log's first line well before
        the cut, so it is not the truncation artefact below. What remains is one
        wake's worth of frontend 503 with no wake line — mechanism still not
        established. **The `+1 fe` / `−1 be` pairing is the unit**, and it is
        what recurs; it was tempting to read it as a race firing about once per
        ~30 wakes, since `smartbill-mcp` is by far the most-woken app here, but
        **the measured series now contradicts that** and the rate reading should
        not be reached for again. Five nights, each a rolling 24h reconciled on
        all four arms:

        | night | `smartbill-mcp` wakes | residual (`fe` / `be`) |
        |---|---|---|
        | 2026-09-09 | 44 | +1 / −1 |
        | 2026-09-13 | 32 | +1 / −1 |
        | 2026-09-14 | 19 | 0 |
        | 2026-09-15 | 16 | **+2 / −2** |
        | 2026-09-19 | 23 | **+2 / −2** |

        The largest residual yet fell on the **fewest** wakes, so it does not
        scale with wake count and 09-14's clean night is not "below the
        threshold" — it is just a night it did not happen. What survives is
        narrower and firmer: the anomaly comes in whole `+1 fe` / `−1 be` units
        (09-15 was that unit twice over, exactly), it is `smartbill-mcp`-only
        across all four nights, and its mechanism is **unestablished**. On
        09-15 the other three closed exactly — `bt-gateway` 5 wakes / 22 retries
        (5, 17), `revolut-mcp` 4 / 19 (4, 15), `snake` 6 / 46 (6, 40) — with
        `analytics_perf.err_server` matching the `fe-` column app for app
        (5 / 4 / 18 / 6, `smartbill-mcp` included, so `err_server` tracks the
        frontend leg and inherits the same +2) and **zero** client-visible 5xx
        across 1,174 app rows; 09-14 was `bt-gateway` 9/53/44 and `revolut-mcp`
        8/47/39, equally exact; 09-19 was `snake` 2 wakes / 18 retries (2, 16),
        `revolut-mcp` 2 / 13 (2, 11) and `bt-gateway` 2 / 12 (2, 10) — all three
        exact on both arms — against `smartbill-mcp` 23 / 158 reading 25 `fe-`
        and 133 backend `500`s for a predicted 23 and 135. Practically: a
        `smartbill-mcp` reconciliation
        that closes exactly is **not** evidence that something changed, and a
        small residual is still not a fault — only one that appears on another
        app, or that grows beyond a couple of units, is new information.
    - **The wake log reaches back only to `web`'s last `StartedAt`, so a redeploy
      inside the window silently truncates one whole side of the identity.** Wake
      lines exist *only* in the static host's container log, and Coolify
      **recreates** that container on deploy rather than restarting it — the
      previous container is removed and Docker deletes its json-file log with it,
      so the older wake lines are not merely out of reach, they are gone. Verified
      2026-09-10: `web` was recreated at `11:31:03Z` (`Created` == `StartedAt`,
      `RestartCount` 0, corroborated by the `web` / `finished` row at `11:30:48`
      in coolify-db `application_deployment_queues`); `docker logs --since 24h`
      returned **39** wake lines and the log's first line was uvicorn's own
      `Started server process [1]`, with nothing before it; and
      `/var/lib/docker/containers` held **23** log dirs against **23** containers,
      exactly one of them `web`'s current one — no orphan survives a removal.
      Reconciled over the nominal 24h the identity therefore reads as a **4×
      deficit** — 153 internal-leg `503`s (`smartbill-mcp` 70, `revolut-mcp` 46,
      `bt-gateway` 37) against 39 available wake lines — and every one of those
      114 "unexplained" phantom 5xx is an artefact of the log window. Matched to
      `11:31:03Z`–`23:03Z` instead it closes: `revolut-mcp` 9/9 and `bt-gateway`
      10/10 exact, `smartbill-mcp` 23 `fe-` against 20 wake lines (residual 3,
      cause not established — the same kind of small residual as the 2026-09-09
      off-by-one). **Read `web`'s `StartedAt` first and clamp the reconciliation
      window to it**, exactly as for its address; a deficit that scales with how
      far the window predates the redeploy is this, not a fault. The `ClientHost`
      gateway partition is unaffected — it reads the proxy's log, which rotates
      but is not destroyed.
    - **Partitioning on `RouterName` needs no address at all**, and agreed with the
      `ClientHost` partition app-for-app on 2026-09-09. Take the client legs off
      first (`ClientHost` == the `coolify` network's gateway, §11), *then* split
      what is left: `RouterName` starting `fe-` is the phantom, `http-0-<uuid>@docker`
      is a retry. The order matters — a client leg carries the `fe-` router too, so
      testing `fe-` first counts real client-visible 5xx as phantom.
  - **Take that address from `GlobalIPv6Address`, not `IPAddress`.** The `coolify`
    network is dual-stack and the static host's forwards arrive over **IPv6**, so
    matching `ClientHost` against `web`'s IPv4 — which is what `docker inspect
    --format '{{.IPAddress}}'` hands you — matches **zero** lines and reports every
    phantom 5xx as client-visible. Measured 2026-08-23 on `gepetel`: keyed on
    `10.0.1.13`, 0 of 147 5xx were internal; keyed on `fddf:6e69:23a7::d`, 121 were.
    Same trap as rag's SSRF guard, which is why that checks both families
    (§6b) — this box's private network is as much `fddf:6e69:23a7::/48` as
    `10.0.1.0/24`.
  - **Three `ClientHost` values are worth recognising on sight**, all verified on
    2026-08-23: `::d` — whatever `web` currently holds — is the static host's own
    forward; `::1` is the network gateway, so **every external client** arrives
    from it (`Cf-Connecting-Ip` carries the real one); `10.0.1.1` is the host
    itself, which in practice means `paas-cron-dispatch` calling `127.0.0.1`.
    A remembered address does not merely go stale, it gets **reassigned**: on
    2026-09-04 `web` held `fddf:6e69:23a7::10` and `::d` — the address this
    section's own 2026-08-23 measurement names — belonged to **`rag`**. Resolve
    the whole container→address map at audit time from `docker network inspect
    coolify` (`.Containers[].IPv6Address`), never from a literal copied out of
    these notes.
  - **`web`'s address changes on every redeploy, so one audit window holds two
    of them.** Resolving it once with `docker inspect` and keying the whole window
    on that value is only right back to `web`'s last `StartedAt`; everything older
    carries the *previous* address and falls out of the match as if it were
    external. Measured 2026-08-25 on `gepetel`: `web` was recreated at
    `13:24:05`, its last forward from `fddf:6e69:23a7::d` landed at `13:24:08` and
    its first from `::f` at `13:24:15` — so of 272 static-host forwards that day,
    215 came from the address `docker inspect` no longer reports. Keyed on `::f`
    alone, 128 of the day's 132 `gepetel` 5xx would have read client-visible; the
    truth is 1 (a single `fe-` `500` from the gateway). **Take `StartedAt` before
    the address**, and if it falls inside the window, resolve the older address
    from the log itself rather than assuming one.
  - **Identify the client leg, not the forward leg — key on the gateway.**
    Everything above chases a moving target: `web`'s address drifts on redeploy,
    and the `?` below is one-directional. The client leg has neither problem.
    `fddf:6e69:23a7::1` is a property of the `coolify` **network**, not of any
    container (`docker network inspect coolify` → `IPAM.Config[].Gateway`), so it
    survives every redeploy; take it from there and never from a container. So:
    `ClientHost == ::1` **is** the client leg, and everything else on an
    `-coolify` host is internal (`web`'s forward, or `10.0.1.1` for the
    dispatcher). Verified 2026-08-26 over 1034 `-coolify` rows: a positive match
    on `::1` and an exclusion of {`web`, `10.0.1.1`} selected the **same 369
    rows**, and 0 of those 369 carried a trailing `?`.
    - **But that key is scoped to the `-coolify` hosts, because it is really the
      *tunnel's* address (§4a) — on a custom domain it inverts.** A custom
      domain does not come through `cloudflared`; it arrives by IPv4 DNAT, which
      preserves the source, so its client legs carry the **Cloudflare edge IP**
      and never the gateway. Keyed on `== ::1` a custom domain therefore reads as
      **100% internal traffic and zero client-visible 5xx**, which is the failure
      shape this whole section exists to avoid. Measured 2026-09-19: all 1,094
      `fe-gepetel` client legs on `gepetel.com` carried `104.23.…`/`141.101.…`
      and 0 carried the gateway, while the same day's `-coolify` rows carried no
      Cloudflare address at all. **The general key is the complement, and it
      covers both paths**: build the container→address map from `docker network
      inspect coolify` and call a row a client leg when its `ClientHost` is *not*
      in that map and is not `10.0.1.1`. On `-coolify` hosts that selects exactly
      what `== ::1` does; on a custom domain it is the only one of the two that
      works. This only became reachable once a custom domain started arriving at
      all — before the 2026-09-12 A-record fix (§4b) none did.
    - **The complement inherits the redeploy problem two bullets up, and it fails
      in the dangerous direction — it *invents* client-visible 5xx.** The map is
      read *now*; `web`'s forwards in the window carry whatever address it held
      *then*. An address `web` has since released that no container has since
      taken is in neither the map nor `{10.0.1.1}`, so the complement scores every
      one of its forwards as a client leg. Measured 2026-09-23, when `web` was
      redeployed three times inside one 24h window (`application_deployment_queues`
      512/514/516 at `14:32:35`, `14:33:25`, `14:37:31`): it held `::9` until
      `14:32:30`, `::16` from `14:33:31` to `14:33:40`, `::18` at `14:33:42`, and
      `::a` from `14:43:02` on. `::16`/`::18` belong to nothing today, so the
      complement moved their **31** forwards into the client bucket and reported
      **45** client-visible 5xx against a true **14**. The same window shows the
      other half of it: `::9` is now held by **`wa-gateway`** (started `15:39:11`),
      so those rows bin as internal — correct verdict, wrong container — and any
      per-app attribution taken from the map's *name* is silently wrong.
    - **Resolve `web`'s addresses from the log instead, by router name.** A
      forward's defining property is in the row itself: the backend routers
      `http-0-<uuid>@docker` match on
      ``Host(`…`) && Header(`X-Pironman-Backend`, `1`)``, and only `_send` stamps
      that header (`app/routing.py:62`, asserted in `tests/test_traefik_rules.py`).
      So **any `ClientHost` seen on an `http-0-*` router is the static host**, for
      as long as it appears — no `docker inspect`, no `StartedAt`, no address map,
      and it enumerates *every* address `web` held in the window rather than the
      one it holds now. Build that set in a first pass, treat it as internal in a
      second, and the complement is exact again. Verified 2026-09-23 two ways:
      `::16` and `::18` each drew a `200` on `http-0-ugfngj1r9vsz3uvxc8yzhiym`
      while `::9` forwarded to nine different apps' backend routers, and each
      address's first and last row falls inside the bracketing Coolify deployment
      row. Note this rescues attribution as well as the partition — the set is
      "was `web` at the time", which is the question being asked.
  - **Restrict to `-coolify` hosts *before* counting anything, or the number is
    mostly scanners.** Most 5xx the proxy logs belong to no app at all: an
    unrouted host matches `catchall@file`, which has no `ServiceName` and answers
    `503`. On 2026-09-01 that was **1,373 of 1,636** 5xx in 24h — 84% of the
    day's server errors, and 43% of every access line — against the bare IP
    `5.12.126.43` (755) and a forged `Host:` of
    `<md5>.<md5>.traefik.default` (618), Traefik's own default-rule domain used
    as a fingerprinting probe. One source sent 1,237 of them, rotating forged
    bot user-agents (GrokBot, Applebot, ClaudeBot) across `/.env`,
    `/.aws/credentials` and `169.254.169.254` SSRF paths. None of it reaches an
    app, none of it is counted by the ingester, and none of it is a fault — but a
    "5xx in the proxy log" count taken without the host filter reads as a
    platform-wide catastrophe. Filter on `-coolify.bogdanripa.com` in the
    `RequestHost`; the discriminator for what you dropped is
    `RouterName == catchall@file` with `ServiceName` absent.
  - **A third shape looks like an app and is not: a real hostname for this
    box's address that no app owns.** `ripa-setrarului.go.ro` is a name in the
    ISP's `go.ro` zone that follows the Pi's changing public IP (§4a) — and drew **286** `catchall@file` `503`s on
    2026-09-07, 20% of that day's 1,418 non-app 5xx, almost all from one scanner
    (`/wp-login.php`, `/.git/config`, `/wp-admin/`). It is not an app whose route
    broke, confirmed two ways: no `applications` or `service_applications` row in
    coolify-db carries that fqdn, and no container label mentions it. Unlike the
    bare IP and the md5 `traefik.default` host, a plausible hostname invites
    exactly the wrong reading, so settle it on the registry rather than on how
    the name looks. The `-coolify` host filter already excludes it; this is why
    the filter is a positive match on the suffix and not a blocklist of junk.
  - **A bare trailing `?` proves a forward; its absence proves nothing — and on
    this box two apps trip that daily.** The static host re-issues the path with a
    query separator appended, so a bare trailing `?` appears on static-host
    forwards and nothing else (243/243 on 2026-08-25, 0/143 of client and
    dispatcher legs; the 2026-08-23 note's "261/261" overstated it). But a forward
    of a request that *already* carried a query string keeps that query instead.
    That is not a footnote here: `bt-gateway` (`/api/v1/orders?statuses=OPEN`) and
    `gepetel` (its `/cron/` calls) route with query strings as a matter of course,
    so **124 forwards** — 66 and 58 — were unmarked on 2026-08-26 alone. An audit
    keyed on `?` read 71 client-visible 5xx that day; keyed on the gateway, the
    true figure was **5**, all `bt-gateway`. A 14× overcount, reproducible nightly.
    Use the `?` only to confirm a leg is internal, never to conclude one is not.
  - **A `502` on the `fe-<id>` router is the shape that IS client-visible** — the
    static host answering a client after its forward failed — and it is counted,
    correctly. Do not fold it in with the phantom `503`. Of `gepetel`'s 70 counted
    server errors that day, 45 were phantom `fe-` `503`s and 25 were real `fe-`
    `502`s, all 25 inside the 10:58–11:07 window of four failed Coolify deploys
    (queue rows 390/393/395/397) and none after the deploy that succeeded at 11:10.
    Bound the window before reading a day's total as a live fault.
  - **That threshold fired on 2026-08-05, and the cause was a latency fix.** The
    wake loop had just moved to a flat 0.25s retry cadence and to retrying `500`
    inside the loop (`web/server.py`) — right for latency, but every attempt is a
    forward and every forward is a logged response, so one cold wake went from
    ~1 counted 5xx to **7–9**. `smartbill-mcp` alerted on a wake that served its
    client `200` in 3.2s. A faster wake must not be a louder one. **The fallback
    shipped in the same commit closed that particular hole**: the extra forwards
    all land on the backend router and are dropped, so retry-schedule changes no
    longer move the counted rate — only the one `fe-` `503` per wake survives, and
    that is why the threshold has not fired since. Verified 2026-08-12, deltas of
    1 against a threshold of 5.
- **Read-only MCP tools:** `analytics_overview` (uniques, hits, DAU/WAU/MAU,
  humans-vs-bots, per-app breakdown), `analytics_timeseries`, `analytics_cohorts`,
  `analytics_agents`, `analytics_recent` (live tail of raw requests), and
  `apps_stats` (per-app running state, live CPU/RAM, disk, DB size, error rate,
  p50/p95, last accessed, plus host CPU/RAM/disk headroom).
- A human dashboard runs as its own **frontend-only app** at
  `dashboard-coolify.bogdanripa.com` (`dashboard/` in this repo) — the platform
  dogfooding its own frontend feature: no image, no container, served by the
  static host and cached at the CDN. It reads the control plane cross-origin,
  which `app/cors.py` allows for the read-only analytics/stats paths only, and
  never for `/mcp`. It was kept off the control plane's hostname on purpose:
  routing `api` through the static host would put the control plane's
  availability behind another app.

**Analytics rows outlive the apps they describe.** They are keyed by the app id
seen in the access log and nothing deletes them when an app is deleted, so every
app that ever served a request is still in `analytics_visits`, `_perf`, `_agents`,
`_latency` and `_first_seen`. That is correct for a *report* — dropping the rows
would misstate history — but wrong for *navigation*: the dashboard's app filter was
built from `/analytics/overview`'s `per_app` and so offered long-deleted apps whose
only possible result is their own old traffic. It reads `/stats/apps` instead, which
comes from the `apps` table. The per-app traffic table still renders everything
analytics holds.

`analytics_last_seen` is **not** an exception to that, though this file used to say
it was. It is written from the same access-log app ids and nothing deletes its rows
either, so it accumulates deleted apps exactly like the others — this box carries
`pingpong` and `analytics`, neither of which has had an `apps` row for days. It is
therefore no more a list of live apps than `analytics_visits` is; the `apps` table is
the only answer to "does this app exist". What `analytics_last_seen` *is* good for is
the question the day-keyed rollups cannot answer at all: how long an app has been
idle, to the second.

---

## 11. Alerting

`app/alerts.py` runs a background loop that messages **Telegram** when an app goes
**down**, **recovers**, throws **new 5xx** errors, or **stays awake with nothing
asking for it**. A consecutive-failure
debounce keeps rolling redeploys from looking like outages. Configure with
`TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`; unset, the loop is a no-op.
`alerts_test` confirms delivery.

**The 5xx path is a sleeping app's only cover.** Such an app is never reported
down, because being stopped is the feature working — so if it fails to wake or
crashes on start, the errors its requests produce are the one thing that says so.
That check spent its whole life nested in a branch requiring an app to both sleep
*and* have been alerted down, which meant it had never fired for anything. Treat
it as load-bearing.

**Scale-to-zero silently not happening.** Sablier occasionally loses an
instance's expiry timer. The container then sits awake indefinitely, and the next
request that arrives re-arms the timer, which fires normally — so it
self-corrects, and the apps it strands are exactly the sparse-traffic ones that
have no next request for hours. Measured 2026-08-18: `bt-gateway` woken
2026-08-17T09:13:29, no expiry logged, 10 proxy hits (all within 3s of the wake)
and then nothing for 21 hours; a request at 06:18:08 was answered `ready` in
**1.3ms** — already running — and the re-armed session expired correctly at
06:24:44, one second before the app logged its own `SIGTERM`. Over that 48h
window: `bt-gateway` 9 dispatches / 6 expiries, `revolut-mcp` 10/9,
`smartbill-mcp` 50/49, with one deficit each explained by a session open at the
time — so roughly **2 lost expiries in 69 dispatches**. Not a Sablier restart
(uptime 13 days, `RestartCount 0`), and not app-specific.

Nothing reported it, because nothing was *wrong* in the terms anything measured:
`apps_stats` said `running`, `paas-watchdog` said ok, and both were telling the
truth. The loop now flags an app that `sleep_when_idle` **and** `sablier_enrolled`
**and** has a running container **and** has been idle longer than
`STUCK_AWAKE_AFTER` (six session durations, floor 30 min). It clears silently: the
fault self-corrects often enough that a recovery message would fire about as often
as the alert.

**Idle is measured from the later of `last_seen` and the container's own
`StartedAt`, and the second half is not optional.** The first version measured
from `last_seen` alone and paged on every wake: a just-woken app has an ancient
`last_seen` by definition, and the ingest that would refresh it runs up to two
minutes behind. `bt-gateway` and `revolut-mcp` were both flagged within a minute
of waking at 2026-08-19T06:06:26 — "awake but has served nothing for 21.6h" —
after a completely legitimate 21.7h *asleep*, which their own logs show as
`SIGTERM` at 08-18 08:25:23 and `server.listening` at 06:06:27. No margin could
have covered it: the staleness is the whole sleep, not the lag. A container up
for three minutes cannot have been stuck awake for hours, whatever `last_seen`
says.

Two deliberate blind spots. A `last_seen` of NULL is left alone — there is no age
to measure and the alternative is alerting on every freshly created app. And
`last_seen` is *edge* traffic, so for an app with a frontend, bundle hits keep it
fresh while the backend gets nothing; the check errs toward silence, which is the
right direction for a pager.

**For a sleeping app, check existence — never state.** A sleeping app is *supposed*
to be stopped, so "is it running" says nothing and alerting on it would fire every
idle night. Whether it still **has a container** says everything (§9). Every reader
of that state now makes the distinction:

| Reported | Means | Response |
|---|---|---|
| `asleep` | container exists, stopped | healthy — the next request wakes it |
| `missing` | **no container at all** | cannot wake; needs a redeploy |

- `paas-watchdog` no longer skips sleeping apps: it checks them with
  `docker ps -a` and reports a missing container within 5 minutes. Deliberately
  **not** `restartable` — there is nothing to `docker start`, and retrying that
  every five minutes would just fail forever.
- **The watchdog's universe is the `apps` table, so the platform's own
  infrastructure containers are outside it.** `ALWAYS_ON` is
  `{API_APP, STATIC_HOST_APP}` — `api` and `web`, nothing else — and the
  `health == "unhealthy"` branch only ever runs inside the loop over `apps`
  rows. `coolify`, `coolify-db`, `coolify-redis`, `coolify-realtime`,
  `coolify-proxy` and the Sablier controller have no `apps` row, so **no
  amount of them being down or unhealthy will make the watchdog say anything**.
  On 2026-08-31 `coolify` sat `unhealthy` with a `FailingStreak` of 74 while
  `paas-watchdog --dry-run` printed `ok — all always-on apps running, all
  background work current`, and `platform_tasks_health` was equally clean
  (it watches the api's own loops, not other containers). Both were telling
  the truth about what they measure. Checking those containers is the nightly
  audit's job (§1e of the routine) and there is no automated alarm behind it.
- `alert_state` rows are keyed by app id and nothing deletes them when an app is
  deleted (`space-invaders` still had a row from 2026-07-31, still there on
  2026-08-21). Harmless — `alerts.py` does `SELECT * FROM alert_state` but reads
  the result as a **lookup keyed off the `apps` list**, so a row with no `apps`
  row is loaded and never acted on; its `updated_at` stays frozen while every
  live app's is rewritten each tick, which is how to tell one at a glance. Still
  state that only grows, the same caveat as the analytics rollups in §10.
- `stats.app_runtime` falls back to `docker ps -a` rather than inferring from the
  running-only `docker stats`; `stats.app_resources` does the same, reusing the
  `ps -a` listing it already fetches for disk sizes, so the list view costs no
  extra Docker call.

Reporting a deleted app as `asleep — the next request wakes it` is what let the
outage in §9 run for nine hours unseen: an app fronted by the static host still
answers `200` on `/` while its backend is unreachable, so there was no external
symptom and the platform's own status agreed with it.

---

## 12. Hard-won lessons (checklist)

- **arm64 only** — an amd64 image pulls then dies with exec-format error.
- **Listen on `:80` bound to `::`**, run as root — anything else 502s or fails
  the localhost healthcheck and gets rolled back.
- **Real client IP is `CF-Connecting-Ip`** — behind Cloudflare the socket IP is
  the edge, not the user.
- **Enable the memory cgroup** or `docker stats` reports 0 RAM.
- **Anything Coolify generates, Coolify regenerates** — Sablier enrollment (and
  any custom route label) must live in Coolify `custom_labels`, keyed on the
  stable app id, not in a hand-edited file or a container-name reference.
- **Traefik's own log is NOT JSON, so grepping it for `"level":"error"` finds
  nothing on a proxy that is full of errors.** `--accesslog.format=json` sets
  the format of the *access* log only; there is no `--log.format=json` in the
  proxy's `Args`, so Traefik's application lines are ANSI-coloured plain text
  (`\x1b[31mERR\x1b[0m …`). A nightly check keyed on `level=error` or
  `"level":"error"` returned **0** against a window holding 8 real `ERR` lines
  on 2026-08-31. Strip ANSI and match ` ERR `/` WRN `, and separate the access
  lines by the *unquoted* token `StartUTC` — see the next bullet for why the
  quoted form matches nothing.
- **In the json-file logs on disk the inner JSON is backslash-escaped, so a
  grep anchored on `"StartUTC"` matches zero lines** — and zero lines is
  indistinguishable from a quiet day. The docker json-file driver wraps each
  line as `{"log":"…","stream":…,"time":…}` and escapes every quote inside
  `log`, so the bytes on disk read `StartUTC\":`, never `"StartUTC":`. Measured
  2026-09-04 on `coolify-proxy`'s current file: `grep -c '"StartUTC"'` → **0**,
  `grep -cF '\"StartUTC\"'` → **3267**, bare `grep -c StartUTC` → **3267**, with
  `od -c` confirming the `\` before the closing quote. The §11 client-leg
  partition keyed that way reported **0 in-window rows and 0 client-visible
  5xx** for a day that in fact held 1,198 `-coolify` rows and 227 5xx — a clean,
  plausible all-clear built on no data at all. The same trap bites the ERR/WRN
  recipe above from the other side: a `grep -v '"StartUTC"'` filter excludes
  **nothing**, so that check is only ever correct because access lines happen
  not to contain ` ERR `. Parse the wrapper instead (read each line as JSON,
  then `json.loads` its `log` field); if you must grep, use the bare token or
  `grep -F` on the escaped form.
- **A reboot freezes the analytics cursor for hours and the traffic in that
  window is lost, while every health check reports fine.** `--tail MAX_LINES`
  over-reaches the fresh gap and returns a window older than the cursor, so the
  cursor is never written; it stays pinned until ~`MAX_LINES` lines accumulate
  after the gap, then jumps past everything the reads never covered. Signature:
  `analytics: cursor was N minutes behind; catching up from the last 5000 log
  lines` repeating with N rising by exactly the pass interval — pinned, not
  lagging — while `platform_tasks_health` shows `analytics_ingest` healthy,
  because a pass that counts nothing still completes on time. On 2026-09-16 the
  07:01:03Z power loss pinned it at `06:59:45` for **7h41m** and 200 such
  warnings; **484 `-coolify` rows (184 client legs) are permanently missing**,
  including `api`'s only `5xx` that day — which is why `err_server` read `0`
  against a proxy log holding a real `500`. After any reboot, treat the rollups
  as incomplete until the warnings stop and count from the proxy log. Full
  measurement, the three-way confirmation, and the plausible-but-wrong
  explanation to avoid: §10.
- **If Traefik starts without a working Docker socket, every sleeping app
  hard-503s and it is not Sablier's fault.** Signature, from the aborted first
  boot after the 2026-08-31 power restore: `Plugins are disabled because an
  error has occurred … unable to set up plugins` (09:04:48Z), then
  `invalid middleware "sablier-<app>@docker" configuration` for each enrolled
  app (09:17:14–09:17:17Z), then `Failed to list containers for docker: Get
  http://%2Fvar%2Frun%2Fdocker.so…` (09:22:08Z). With the plugin never
  initialised, every `sablier-<app>` middleware reference is invalid and Traefik
  fails the route outright — so the app cannot be woken at all and the `503`s
  are **client-visible**, not the internal-leg phantoms of §9c. That produced 40
  of that day's 41 client-visible 5xx (503/502, ~15s each, on `bt-gateway`,
  `revolut-mcp`, `smartbill-mcp`), and the box then rebooted at 09:22:58Z.
  (That reboot was originally called unclean because `dmesg` showed `EXT4-fs
  orphan cleanup`; that line appears on clean boots too — see the reboot-forensics
  entry below — so how the first boot ended is **unestablished**, and nothing
  here depends on it.)
  Zero proxy `ERR` lines and normal Sablier dispatch/ready/expire cycles
  afterwards. **Intermittent and not reproduced:** the second boot came up
  clean, and the start ordering of Traefik against dockerd was inferred from
  these messages, not observed. When sleeping apps 503 en masse, read the proxy's
  own log for `Plugins are disabled` before suspecting Sablier or the apps;
  recreating the proxy is what reloads the plugin.
- **MCP must be stateless + SSE** for the claude.ai connector, and the key-promote
  middleware must be pure ASGI.
- **Deploys go through CI, never hand-built images** — hand builds won't be arm64
  and won't reproduce; the box watches the registry itself.
- **The `api` control plane is special** — no auto-update, no scale-to-zero,
  authenticated self-deploy only.
- **Traefik's Docker provider only sees running containers** — a stopped app has
  no router, so anything that must survive the app being stopped (a wake path
  above all) has to live on a container that stays up.
- **Traefik's wake-window `500` belongs to the app, not the request** — while
  Traefik re-creates a woken app's service it answers `500` in ~1ms with
  `OriginStatus 0` (`_WAKE_TRANSIENT`, §9c). The wake loop always retried it, but
  a *second* request whose **first** probe landed in that window was passed
  straight through, because a first-probe `500` is normally the app's own.
  **Signature:** a `fe-<app>` `500` of ~20ms with **no** `wake` line for it in
  `web`'s log, beside a concurrent `wake <app>: served in …` for the same app
  (bt-gateway, 2026-11-13T14:31:47Z — the day's only client-visible 5xx). Fixed
  2026-11-14 (`web/server.py`): `_waking` holds each app's wake window — open
  while a wake is in flight and for `WAKE_GRACE` (10s) after — and only inside it
  is a first-probe `500` treated as not-ready, on the short gateway budget, for
  HTTP and WebSocket alike. Outside it a `500` still passes through untouched.
  Only a **real** wake reason (no connection, the down marker, a gateway error)
  opens or extends the window; a request that is in the slow path *because of*
  the window is retried without calling Sablier and without touching it. Without
  that rule the window keeps itself open: an app answering real `500`s every few
  seconds never leaves it after one wake, and every `500` is re-sent for the
  whole budget, `POST`s included.
- **An always-on fronted app returned errors during its own deploy, and none of
  them were the app's** (PIR-88). On 2026-12-22/23 `pistio` had 17
  backend-router 5xx — `500` in ~0ms, `504` after 30s, a few `502` — every one
  with `OriginStatus 0` and every one between the start and finish of a `pistio`
  row in `application_deployment_queues`. The wake window above does not cover
  them: it never opens for an app that does not sleep. **What tells Traefik's
  error from the app's is the bytes**: Traefik writes the bare status text with
  only `Date`, `Content-Length` and (from the gzip middleware, when the caller
  accepts compression) `Vary: Accept-Encoding` — and **no `Content-Type`**, which
  every common framework sends. `_is_proxys_own` (`web/server.py`) keys on that.
  It holds only for an app that does not sleep: the Sablier middleware wraps the
  response and brings `Content-Type: text/plain; charset=utf-8` back (seen live
  on `bt-gateway`, 2026-12-23), so do not test the shape on a sleeping app.
  The `500` itself is a server with an **empty URL** — with
  `allowEmptyServices=true` a container that has no IP yet still yields one —
  and `url: ""` in a file provider reproduces it exactly, `OriginStatus 0` too.
  A bare Node `res.end("Internal Server Error")` is byte-identical, so a match is
  strong evidence, not proof: only idempotent methods are re-sent on it. **A
  `POST` caught in a deploy therefore still gets Traefik's error**, on purpose.
  If a Traefik upgrade changes those bytes, the retry silently stops; re-capture
  them (any router whose server refuses connections, with and without
  `Accept-Encoding: gzip`). **Signature of a remaining one:** `OriginStatus 0` on
  an `http-0-*` router of an app with `sleep_when_idle = false`, and an
  `always-on <id>: …` line in `web`'s log.
- **A `504` in a deploy takes 30s because that is Traefik's default
  `dialTimeout`** — it is dialling an address nothing answers on. The static host
  retries it once it arrives (`GET`s only) but cannot make it arrive sooner. It
  is a `serversTransport` setting: definable in the watched file-provider
  directory and named by a label on each app, so no proxy restart. Measured on a
  local v3.6.25: `dialTimeout: 2s` turned the 30.0s `504` into 2.0s. **Not done**,
  because a label naming a transport Traefik has not loaded drops the router —
  the app answers `404` until the file appears.
- **`wake <id>: FAILED` used to be logged for an always-on app that answered 502
  itself** (PIR-88). The static host asks Sablier about any 502/503/504; an
  unenrolled app has no group, and that was read as a failed wake, so the caller
  got our `backend is not running and could not be started` in place of the app's
  real response (`gepetel`, 2026-12-22T21:34Z, 12 times while it was up). Sablier's
  `404` for the group now means "does not sleep": the app's own error is passed on
  first time, unchanged. The line now means a real group failed to start or
  Sablier did not answer. Sablier still logs `Group not found` for each such
  request; that is the question being asked, not drift.
- **Stopped and deleted are different states, and the platform must never conflate
  them** — a slept container wakes, a deleted one can only be redeployed. Anything
  that answers "is this app OK" by looking at `docker ps` sees the same thing for
  both. Ask `docker ps -a` (§9, §11).
- **`docker container prune`'s `label!=` filters are ANDed, not ORed** — a spare
  list of mutually exclusive labels excludes nothing at all. Coolify's forced
  cleanup deletes every stopped app container because of it; keep
  `force_docker_cleanup` false. Assume nothing about filter semantics: this one
  survived two confident wrong diagnoses and was settled only by creating a
  labelled throwaway container and running the exact command against it.
- **The host keeps no record of why it rebooted, and `EXT4-fs orphan cleanup` is
  not the discriminator.** Nothing on this box survives a reboot to say what
  caused it: `last` is **not installed** (`/var/log/wtmp` exists but there is no
  tool to read it), `rsyslog` is `inactive` and there is no `/var/log/syslog`,
  and although `/var/log/journal` exists it is **empty** — the journal actually
  lives in `/run/log/journal/<machine-id>` on tmpfs, so `journalctl --list-boots`
  only ever lists boot 0 and the previous boot's shutdown is gone. (`Storage` is
  unset in `journald.conf`, i.e. `auto`, and there are no drop-ins, so why the
  flush to `/var` never happens is **unproven**.) `dmesg` is no help either:
  `EXT4-fs (nvme0n1p2): orphan cleanup on readonly fs` appears on **clean** boots
  too — it was present on the 2026-09-08T07:53:22Z boot, which followed a
  demonstrably orderly stop — so it does not corroborate a power loss.
  **What does survive is the containers' own json-file logs**, which are on disk
  and predate the reboot; read the last minutes before boot there:
  - *Clean stop* — the `_paas` postgres logs `received fast shutdown request` …
    `database system is shut down`, and on the way back
    `database system was shut down at <that timestamp>`; the api's uvicorn logs
    the full `Shutting down` / `Application shutdown complete` /
    `Finished server process` sequence. Both were present at 07:50:50Z on
    2026-09-08, 2m32s before the boot — dockerd was stopped in an orderly way,
    i.e. a deliberate reboot.
  - *Power loss* — the logs simply stop mid-stream with no shutdown sequence,
    postgres comes back with `database system was not properly shut down;
    automatic recovery in progress`, and the damage of the next entry shows up.
  Corroborate with `vcgencmd get_throttled` (`0x0` = no undervoltage **this
  boot**, so it cannot speak to a pre-reboot brownout), `systemctl --failed`, and
  `find /var/log -size 0`.
- **A hard power loss can leave a file present, correctly named and zero bytes,
  and the program that reads it will not say so.** After the 2026-08-28 outage
  `coolify` came back `running (unhealthy)`: `bootstrap/cache/config.php`,
  `events.php` and `routes-v7.php` were all **0 bytes** (ext4 lost the data
  blocks of a write that was never flushed). PHP's `require` on a 0-byte file
  returns **`int(1)`**,
  not an array, so Laravel could not bootstrap *before it had configured its
  logger*. Every symptom was therefore blank: `/api/health` returned **500 with
  an empty body**, `php artisan` exited **255 printing nothing at all**, and
  `storage/logs/laravel.log` had **no entry** — its newest line was from three
  days earlier, which reads exactly like a container that has simply been idle.
  **Signature: a service that 500s with no body, a CLI that exits non-zero with
  no output, and a silent log — check `find <cache dir> -type f -size 0` before
  anything else.** The fix is to delete the empty caches (they regenerate; the
  app then reads config from source) — no restart needed. Do not read a stale
  log tail as "nothing happened": here it meant the logger never came up.
  **This one also self-cleared, which is worth knowing before spending a night on
  it: `bootstrap/cache` is on no bind mount** — `docker inspect coolify` shows
  mounts only for `storage/app/*` and `.env` — so it lives in the container's own
  filesystem and any **recreate** regenerates it. All four `coolify-*` containers
  were recreated at 2026-09-01T00:00:47–53 (`Created` == `StartedAt`,
  `RestartCount` 0), and by 09-01 the cache files were non-zero and stamped
  `00:00`, `/api/health` answered **200**, and the health check read `healthy`
  with `FailingStreak` 0. It was **not** a version upgrade — the image was still
  `4.3.14`, pulled 08-28 — and nothing on the host did it: the crontab holds only
  the three `paas-*` jobs and no systemd timer touches Coolify.
  **The trigger is Coolify's own auto-update, and it fires nightly** (settled
  2026-09-05, three routes): `instance_settings` reads
  `is_auto_update_enabled = t`, `auto_update_frequency = '0 0 * * *'`,
  `update_check_frequency = '0 * * * *'`; the container's clock is **UTC**
  (`date` == `date -u`, no `TZ` set) and its log shows `CheckForUpdatesJob` at
  exactly `:00` of all 24 hours, so those crons fire on UTC; and on 2026-09-05
  all four `coolify-*` containers were again recreated at **00:00:44–50 UTC**
  (`Created` == `StartedAt`, `RestartCount` 0, the current log's first line at
  `00:00:50`), carrying `4.3.14 → 4.3.17`.
  **But the job firing is not the same as a recreate, and only the firing is
  nightly** (corrected 2026-09-06, two routes). At `00:00:05` that morning the
  container's own scheduler log shows `UpdateCoolifyJob` RUNNING → DONE in
  **376ms**, and no container was replaced: all four still read
  `Created` == `StartedAt` == `2026-09-05T00:00:44–50`, `RestartCount` 0, when
  checked at 23:0x. The running image was already `4.3.17`, the newest
  `coollabsio/coolify` tag on the box (`docker images`: `4.3.17` pulled 09-04,
  `4.3.16` 09-03), so there was nothing to move to and the job was a sub-second
  no-op. So a recreate marks the **last version bump**, not last midnight, and a
  `coolify-*` container several days old is normal too — read the version, and
  do not treat "not recreated last night" as the scheduler being dead. What
  remains unexplained is 09-01, which recreated on an unchanged `4.3.14`; one
  no-op night does not account for it, and no mechanism for it has been
  established.
  The job covers only those four: `coolify-proxy` and
  `coolify-sentinel` are untouched by it (created 2026-07-30 and 08-31), which is
  why waiting for a nightly recreate will never apply the missing
  `X-Pironman-Backend=keep` proxy flag (§9b).
  What is established about the damage itself is that it survived **four days**
  (08-28 → 09-01) and then cleared without intervention. So an `unhealthy`
  Coolify seen by a nightly audit may be gone by the next one — re-check before
  escalating, and delete the empty caches if it is still there, rather than
  waiting on a recreate that may not come.
- **A leftover container from an earlier deploy silently splits an app's
  traffic.** Coolify writes the Traefik router *onto the container*, so a
  leftover carries the same router name, the same rule and the same service as
  the current one. Traefik merges them into one service with two servers and
  round-robins: half the requests run the older image. Every other signal reports
  success — both containers are healthy, `apps_stats` names one of them, the app
  answers 200.
  **Signature: `docker ps` shows two names sharing the app's uuid prefix, and the
  proxy access log shows one `ServiceName` alternating between two `ServiceAddr`
  values.** That log check is the confirmation, because the labels alone only
  show intent.
  Observed cause here: `is_consistent_container_name_enabled` turned on
  mid-life. The name changes from `<uuid>-<timestamp>` to a bare `<uuid>`, and
  Coolify's `stop_running_container()` takes a *different branch* in that mode —
  it shuts down only `$this->container_name`, skipping the branch that
  enumerates and stops the app's other containers. So the container running at
  the moment of the flip is never stopped by any later deploy. Only the flip
  orphans one; deploys after it replace the bare-named container normally.
  Remedy is `docker stop <leftover>` — Traefik's Docker provider ignores
  non-running containers, so the router drops to one server at once.
  `paas-watchdog` and `apps_stats.duplicate_containers` now report it.
- **Instrument the disappearance, not just the symptom** — Docker's event stream is
  in-memory and rolls over in minutes, so "what deleted this overnight" is
  unanswerable after the fact. `docker-destroy-log.service` exists because the
  first investigation had to be reconstructed by inference.
- **An alarm keyed on "how long since X happened" measures idleness, not
  failure** — the analytics stall warning has now been written **four** times
  against cursor *age* and withdrawn four times, because on a box that is quiet
  all night an old cursor is the normal state and not evidence of anything. Each
  rewrite narrowed the condition and each still fired against a demonstrably
  healthy ingester — 26 warnings in 24h on the pass that finally settled it,
  against rollups that matched the proxy log request-for-request. The guards that
  failed all shared one shape: they asked whether anything at all was newer than
  the cursor, and a single scanner hit on the bare IP makes that false while the
  pass is perfectly caught up. Key the alarm on the thing that would actually be
  broken — here, whether **our own** lines went uncounted — not on elapsed time
  since the last success, and not on activity that belongs to nobody. A false
  alarm is not harmless: it is what teaches the reader to skip the one channel
  that will eventually carry a real failure.
- **A background repair behind a long `sleep` may never run** — the auto-update
  loop sleeps an hour *before* its first pass and the timer restarts on every
  redeploy of the control plane, which redeploys more often than that. Anything
  that must actually happen goes ahead of the sleep, not inside the loop.
- **Never let a failure be answered with something that looks like success** —
  an SPA fallback in place of an unreachable backend, a compressed body labelled
  as text, an internal hostname in otherwise valid metadata, a background loop
  swallowing its own exception. Every long debugging session here started with a
  green signal.
- **…and never let success be answered with something that looks like a failure.**
  The inverse costs less per incident and far more over time, because it trains
  whoever reads the log to skim past the warning that will one day be real. The
  analytics ingester warned *"nothing counted and the cursor is 38 minutes
  behind"* ~30 times a day while its rollups matched the proxy log
  request-for-request. `behind` is `now - cursor`, and the cursor advances to the
  newest line of **any** kind — scanner hits on the bare IP included — so after a
  quiet stretch it measures time since the last request, not time since ingestion
  last worked. The "caught up" test meant to stop that asked whether *anything*
  was newer than the cursor, which one bot hit makes false; the right question is
  whether every **hosted-app** line was already counted.
  **Signature: the warning's own tally has `app == old`** — every app line in the
  window was already ingested, so nothing was missed. Before believing any such
  warning, diff the two sources: `analytics_perf` for today against a per-host
  count from the proxy log. They agreeing exactly is what proved this one
  cosmetic. Take that per-host count from the **log files**, not from
  `docker logs --since` — see the next bullet.
- **`docker logs --since` can silently return a truncated slice, and the audit
  must not count from it.** On 2026-08-31 `docker logs --since 24h coolify-proxy`
  returned 899 JSON lines whose earliest was exactly the current
  `-json.log`'s first line (`2026-08-31T11:28:35.875Z`), omitting the 2,990
  in-window lines still held in `-json.log.1`. `--since 24h`, `48h` and `72h`
  all returned that same 899; `--since 168h` returned 14,178 and a bare
  `docker logs` 16,216 — and a `--since` landing *before* the log's 73.4h
  outage gap (Aug 28 07:38 → Aug 31 09:00) read `.log.1` correctly. So
  rotation-crossing works in general and only `since` values at or after that
  gap broke; **the mechanism is unproven**. Docker 29.6.2, driver `json-file`,
  `max-size 10m max-file 3` — so **the log is capped at 30 MB, not at a time**: on
  2026-12-23 that held only 16.5h (24,475 lines, 15,197 of them `pistioapp.com`),
  and a "24h" count from it silently missed the first 7.5h. Compare the oldest
  line's time with the window, and cover the rest from `analytics_perf`, which is
  per day and survives rotation. Two smaller traps in the same flag: a bare
  timestamp is interpreted in the **host's local time** (UTC+3 here —
  `--since 2026-08-26T00:00:00` first returned `2026-08-25T21:00:01Z`), and
  nothing in the output says lines were dropped — a truncated log reads exactly
  like a quiet one, which is this checklist's whole theme. Keyed on that command
  the §11 client-leg partition reported **0** client-visible 5xx for the day
  when the files said **41**. Read
  `/var/lib/docker/containers/<id>/*-json.log*` directly and filter on the inner
  `StartUTC`. Ingestion is not exposed to this one: `_read_since` deliberately
  uses a bounded `--tail` and never `--since`, for a related Docker log-reading
  failure measured on 2026-08-01 (its docstring has the numbers). It has the
  *other* exposure instead — the full-window `--tail` overrun in §10.
- **`ERROR` + `Traceback` in the api's own log is usually the MCP SDK saying
  goodbye** — `ERROR:mcp.server.streamable_http:Error in message router` ending
  in `anyio.ClosedResourceError` (from `streamable_http.py:831`) is the
  streamable-HTTP transport's teardown race when a client drops its session,
  and it prints a full traceback at ERROR every time. On 2026-09-02 there were
  **29** in 24h, and every one was immediately preceded by that client's
  `POST /mcp … 400 Bad Request` — 29 of 29, no exceptions — with normal
  `200`/`202` traffic resuming after. It is *not* a request that failed
  server-side: the api served **0** 5xx that day by two independent routes,
  its own uvicorn log (`200`×77, `202`×22, `400`×35, no 5xx) and
  `analytics_perf` (`api` `err_server = 0`), and `api-coolify.bogdanripa.com`
  appears nowhere in the proxy log's 5xx set. So the rate tracks how many MCP
  clients disconnected, nothing else. Before treating a burst as a fault, check
  the preceding line for the paired `400` and confirm the 5xx count is zero;
  a real api fault shows up as 5xx in both of those places, not only as a
  traceback.
- **A percent-decoded path is not a URL component — re-composing one moved the
  static host's upstream to whatever the caller named.** ASGI hands `scope["path"]`
  over already decoded, and `_send` built the forward with
  `httpx.URL(PROXY).join(request.url.path)`. So `/%2Fsablier:10000%2Fhealth`
  decoded to `//sablier:10000/health`, which RFC 3986 reads as a **network-path
  reference** — `join` keeps the scheme and *replaces the authority*, dropping
  `coolify-proxy` entirely. Every fronted app's public hostname was therefore an
  open SSRF onto anything the static host can reach (the Sablier controller's
  admin API, `coolify`, `coolify-db`, any app's container), with our own
  `X-Pironman-Backend` marker attached and the reply streamed back to the caller.
  Proven four ways on 2026-09-20: `httpx.URL("http://coolify-proxy").join("//sablier:10000/x")`
  → `host='sablier' port=10000` inside the *running* web container; a live
  `curl -H 'Host: gepetel.com' --path-as-is http://127.0.0.1/%2Fsablier:10000%2Fhealth`
  → `200 OK`, byte-identical to a direct `GET http://10.0.1.6:10000/health`, while
  gepetel's own `/health` returns an Express 404 page; and `web/tests/test_server.py`
  reaching a deliberately planted rogue server. The **signature in the wild is the
  failure case, not the success**: a host that does not resolve makes every hop
  raise, so the whole `GATEWAY_RETRY_BUDGET` is spent on a name the caller invented
  and the client gets `502 {"error":"backend unreachable"}` — three of those on
  2026-09-20 at `05:13:12Z`, a scanner probing `/%2F.env`,
  `/%2Fbackend%2F.env`, `/%2F.aws%2Fcredentials` on `gepetel.com` (§11's third
  wake shape). Two smaller bugs came from the same root: `%3F` in the path decoded
  to `?`, so `join` read the rest of the path as a query and the following
  `copy_with(query=…)` dropped it; and `request.url.query` is itself polluted,
  because Starlette composes `request.url` by concatenating the **decoded** path
  with the query string, so `urlsplit` hands back everything after that injected
  `?` as the query — `/a%3Fb?real=1` read as `b?real=1`, compounding once per hop
  (`c?c?c?q=1` after three). Forward from `scope["raw_path"]` and
  `scope["query_string"]` via `copy_with(raw_path=…)`, which never re-parses the
  authority; `join` on anything client-supplied is the bug.
- **A shell "on the host" from inside a container inherits the container** —
  nsenter passes the caller's environment through and resolves `--wd` *before*
  the namespace switch, so a host shell needs `env -i` and a `cd /` run inside
  the shell, or it reads the container's secrets from the container's root (§5b).
- **Two writes to one label set is one write too many** — each is a
  read-modify-write against the live container, and a Coolify deploy is
  asynchronous, so the second reads the pre-deploy container and reverts the
  first.
- **The database records intent; the box records fact, and they drift** — an app
  row says `sleep_when_idle`, the container says whether it is stopped; the row
  says `sablier_enrolled`, the labels say whether the middleware is attached;
  `apps.image` says a tag, the running container says a digest. Every one of
  those pairs has been observed disagreeing. Diagnose from the box, not from the
  table, and treat the table as a claim to be checked. The same goes for reading
  the source: it describes what *should* happen on a fresh box, which is not the
  same as what this one is doing. See `CLAUDE.md` for the working rule and a
  table of the assumptions that turned out to be wrong.

**Checking it in isolation.** `web/tests/test_server.py` stands the real static
host up against a fake Traefik and a fake Sablier and drives the paths that have
actually broken: a woken backend, a dead one (which must 502, not quietly serve
the homepage), the 404 / `404.html` / `spa` fork, compressed passthrough and SSE
streaming. `deploy-web.yml` runs it before building the image. It also stands up a
**rogue server on its own port that no forward may ever reach**, which is how the
`%2F` SSRF above is held closed — asserting the status code alone would not have
caught it, because the hijacked forward returned a perfectly ordinary `200`. Note
the fake Traefik has to relay the **raw** request target and the query string: it
used to re-compose them from the decoded path, which flattened `%2F`/`%3F` and
dropped the query one hop before the code under test, and no test could see either
bug through it.

**Checking it from outside.** `.github/workflows/verify.yml` (workflow_dispatch)
asserts these against the live box as a real client sees them: the static host
404s its own hostname, a frontend-only app serves its bundle and its deep links,
a frontend+backend app serves the bundle at `/` while its backend answers on the
same public hostname, no discovery metadata names an unreachable host, a proxied
body decodes, and `/mcp` is answered by the app rather than by the homepage. Run
it after any routing, proxy or Sablier change — none of those failures show up in
a status code.

---

## 13. Replicating this from scratch

1. **Hardware:** Raspberry Pi 5, arm64 OS, Docker. Enable the memory cgroup
   (`/boot/firmware/cmdline.txt`).
2. **Coolify:** install it; create one project + server + destination. Note the
   project/server/destination uuids.
3. **DNS/TLS:** point a wildcard `*-coolify.<your-domain>` at the box through
   Cloudflare (proxied). Coolify's Traefik gets certs via Let's Encrypt / CF.
4. **Edge proxy:** the Traefik `coolify-proxy`. Turn on the JSON **access log**
   keeping `User-Agent` + `Cf-Connecting-Ip` (for analytics), and load the
   **Sablier plugin** for scale-to-zero.
5. **Sablier:** run `sablierapp/sablier` with the Docker provider.
6. **Databases:** a shared Postgres and (optionally) Mongo container; a host
   `pdb` script to create/drop/host per-app databases. Create the `_paas`
   registry DB.
7. **Control plane:** deploy this repo as an app (`api`), mounting the Docker
   socket and `pdb`. Set the env in `.env.example` (Coolify uuids, `PAAS_DB_*`,
   `DOMAIN_SUFFIX`, optional `GHCR_*`, `GITHUB_TOKEN`, `TELEGRAM_*`,
   `ANALYTICS_*`). Bootstrap one admin key.
8. **Connect Claude:** add a claude.ai custom connector pointing at
   `https://api-<suffix>/mcp?key=<admin-key>`. Set read-only tools to
   always-allow.
9. **Ship apps:** for each new app, `apps_create`, then drop the
   `apps_deploy_workflow` output into its repo. Push to main → CI builds arm64,
   pushes to ghcr, calls `/refresh`, the box redeploys itself. No secrets.

---

*Kept as living memory. When the platform's behavior changes, update this file in
the same PR.*
