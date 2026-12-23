"""The Telegram bot token must never reach the api log.

Run it directly: `python tests/test_log_redaction.py` (no network, Docker or
database).

Telegram carries the token in the URL path and httpx logs full URLs at INFO, so
turning INFO on (2026-09-24) put the token in `apps_logs api`. Logging is set up
here the way production does it: uvicorn's config first, then `app.main`. The
requests are real httpx ones over a mock transport, so httpx's own logging runs.
"""
import asyncio
import io
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for k in ("COOLIFY_TOKEN", "COOLIFY_PROJECT", "COOLIFY_SERVER",
          "COOLIFY_DESTINATION", "PAAS_DB_PASSWORD"):
    os.environ.setdefault(k, "x")
os.environ.setdefault("PAAS_DB_HOST", "localhost")
os.environ.pop("PAAS_LOG_LEVEL", None)

import httpx  # noqa: E402
import uvicorn  # noqa: E402

uvicorn.Config("app.main:app")      # configures logging, as the CLI does
import app.main  # noqa: E402,F401

SECRET = "ABC"
URL = f"https://api.telegram.org/bot123:{SECRET}/sendMessage"
OTHER = "https://coolify.example/api/v1/applications/abc123/envs"


def capture(logger_name, fn) -> str:
    """Run fn with the named logger's real handlers writing to a buffer."""
    buf = io.StringIO()
    handlers = logging.getLogger(logger_name).handlers
    assert handlers, f"logger {logger_name!r} has no handler to test"
    old = [h.setStream(buf) for h in handlers]
    try:
        fn()
    finally:
        for h, stream in zip(handlers, old):
            h.setStream(stream)
    return buf.getvalue()


def post(url, handler=lambda request: httpx.Response(200)):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await c.post(url)
    return asyncio.run(go())


def log_failure(logger_name):
    try:
        post(URL, lambda request: httpx.Response(500)).raise_for_status()
    except httpx.HTTPStatusError:
        logging.getLogger(logger_name).exception("send failed")


def main() -> int:
    failures = 0

    def check(name, ok, out):
        nonlocal failures
        failures += not ok
        print(("ok   " if ok else "FAIL ") + name + ("" if ok else f"\n{out}"))

    out = capture(None, lambda: post(URL))
    check("the httpx line is logged", "INFO:httpx:HTTP Request: POST" in out
          and "/sendMessage" in out and "200 OK" in out, out)
    check("without the token", f"123:{SECRET}" not in out, out)

    out = capture(None, lambda: post(OTHER))
    check("other httpx lines are untouched", OTHER in out, out)

    out = capture(None, lambda: log_failure("pironman"))
    check("a traceback is logged", "Traceback" in out
          and "HTTPStatusError" in out, out)
    check("without the token", f"123:{SECRET}" not in out, out)

    # uvicorn.error propagates to `uvicorn`, whose handler is not the root's.
    out = capture("uvicorn", lambda: log_failure("uvicorn.error"))
    check("a uvicorn traceback is logged", "HTTPStatusError" in out, out)
    check("without the token", f"123:{SECRET}" not in out, out)

    # uvicorn's access formatter reads record.args, so wrapping must not break it.
    out = capture("uvicorn.access", lambda: logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "1.2.3.4:5", "GET", "/apps?key=hunter2", "1.1", 200))
    check("access lines still render, key redacted",
          "/apps?key=<redacted>" in out and "200" in out, out)

    print(f"\n{failures} failure(s)" if failures else "\nall passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
