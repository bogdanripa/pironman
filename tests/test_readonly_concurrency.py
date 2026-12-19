"""Two db_read_query calls for one app must not collide in the catalog.

Run it directly: `python tests/test_readonly_concurrency.py` (needs the app's
dependencies; `_as_superuser` is stubbed, nothing touches Docker or a database).

On 2026-12-18 `db_read_query` answered 502 `could not prepare the read-only
login for pistio: ERROR: tuple concurrently updated` twice, each time when two
calls for `pistio` arrived milliseconds apart. `ensure_readonly` ran `ALTER
ROLE … WITH PASSWORD` and the GRANTs on every call, so two calls updated the
same pg_authid / pg_namespace row at once and PostgreSQL refused the second.
And because postgres logs the failing STATEMENT, the read-only password landed
in plain text in its log.

These cases pin the three parts of the fix: calls for one database are
serialised, a stored password is never re-set, and a collision that still
happens (with something outside this process) is retried once.
"""
import asyncio
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for k in ("COOLIFY_TOKEN", "COOLIFY_PROJECT", "COOLIFY_SERVER",
          "COOLIFY_DESTINATION", "PAAS_DB_PASSWORD"):
    os.environ.setdefault(k, "x")
os.environ.setdefault("PAAS_DB_HOST", "localhost")

from app import provision  # noqa: E402
from app.routers import query  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {detail}" if detail else ""))
    if not cond:
        fails.append(name)


class Recorder:
    """Stands in for _as_superuser: records every batch, tracks overlap, and
    can be told to fail the next N calls with a given error."""

    def __init__(self, fail_with=None, fail_times=0):
        self.batches = []
        self.active = {}
        self.max_overlap = {}
        self.fail_with = fail_with
        self.fail_times = fail_times

    async def __call__(self, engine, sql, database=None, timeout=30):
        # Key overlap on the app, whichever database the batch targets.
        m = re.search(r'DATABASE "([^"]+)"|getSiblingDB\(\'([^\']+)\'\)', sql)
        app = database or (m.group(1) or m.group(2))
        self.active[app] = self.active.get(app, 0) + 1
        self.max_overlap[app] = max(self.max_overlap.get(app, 0), self.active[app])
        try:
            await asyncio.sleep(0.02)  # long enough for a second call to interleave
            self.batches.append((engine, database, sql))
            if self.fail_times:
                self.fail_times -= 1
                raise provision.ProvisionError(self.fail_with)
            return ""
        finally:
            self.active[app] -= 1


def run(coro):
    return asyncio.run(coro)


def main():
    real = provision._as_superuser
    real_sleep = asyncio.sleep
    try:
        print("[two concurrent calls for one database do not overlap]")
        rec = Recorder()
        provision._as_superuser = rec
        provision._ro_locks.clear()

        async def two():
            return await asyncio.gather(
                provision.ensure_readonly("pistio", "postgres", "stored"),
                provision.ensure_readonly("pistio", "postgres", "stored"))
        out = run(two())
        check("both returned the stored password", out == ["stored", "stored"], str(out))
        check("four batches ran (two per call)", len(rec.batches) == 4, str(len(rec.batches)))
        check("never more than one batch in flight for the app",
              max(rec.max_overlap.values()) == 1, str(rec.max_overlap))
        # Serialised means call A's two batches run back to back, not interleaved.
        dbs = [b[1] for b in rec.batches]
        check("batches ran in call order (role, grants, role, grants)",
              dbs == [None, "pistio", None, "pistio"], str(dbs))

        print("\n[a stored password is never re-set]")
        joined = "\n".join(b[2] for b in rec.batches)
        check("no ALTER ROLE … WITH PASSWORD", "WITH PASSWORD" not in joined)
        check("the password appears only in the CREATE branch",
              all("'stored'" not in b[2] or "CREATE ROLE" in b[2] for b in rec.batches))
        check("grants are still refreshed every call",
              joined.count("GRANT SELECT ON ALL TABLES") == 2)
        check("role attributes still enforced",
              joined.count("NOSUPERUSER NOCREATEDB NOCREATEROLE") == 2
              and joined.count("default_transaction_read_only = on") == 2)

        print("\n[no stored password: one is minted and set]")
        rec = Recorder()
        provision._as_superuser = rec
        pw = run(provision.ensure_readonly("pistio", "postgres", None))
        check("a new password was returned", bool(pw) and pw != "stored")
        check("ALTER ROLE … WITH PASSWORD carries it",
              f"WITH PASSWORD '{pw}'" in rec.batches[0][2])

        print("\n[different databases are not serialised against each other]")
        rec = Recorder()
        provision._as_superuser = rec

        async def two_apps():
            await asyncio.gather(
                provision.ensure_readonly("alpha", "postgres", "a"),
                provision.ensure_readonly("beta", "postgres", "b"))
        run(two_apps())
        dbs = [b[1] for b in rec.batches]
        check("the two apps interleaved", dbs[:2] == [None, None], str(dbs))

        print("\n[mongo: stored password is not re-set]")
        rec = Recorder()
        provision._as_superuser = rec
        run(provision.ensure_readonly("pistio", "mongo", "stored"))
        js = rec.batches[0][2]
        upd = js[js.index("updateUser"):js.index("} else")]
        check("updateUser carries no pwd", "pwd" not in upd, upd.strip())
        run(provision.ensure_readonly("pistio", "mongo", None))
        js = rec.batches[1][2]
        upd = js[js.index("updateUser"):js.index("} else")]
        check("updateUser carries pwd when resetting", "pwd" in upd)

        print("\n[a collision from outside the process is retried once]")
        sleeps = []

        async def fake_sleep(d):
            sleeps.append(d)
            await real_sleep(0)
        provision.asyncio.sleep = fake_sleep
        rec = Recorder(fail_with="ERROR:  tuple concurrently updated", fail_times=1)
        provision._as_superuser = rec
        try:
            run(provision.ensure_readonly("pistio", "postgres", "stored"))
            ok = True
        except provision.ProvisionError as e:
            ok = False
            print("   ", e)
        check("the call succeeded", ok)
        check("the failing batch ran twice", len(rec.batches) == 3, str(len(rec.batches)))
        check("it paused ~200ms first", 0.2 in sleeps, str(sleeps))

        print("\n[a second collision is not retried for ever]")
        rec = Recorder(fail_with="ERROR:  tuple concurrently updated", fail_times=2)
        provision._as_superuser = rec
        try:
            run(provision.ensure_readonly("pistio", "postgres", "stored"))
            raised = False
        except provision.ProvisionError:
            raised = True
        check("raised after one retry", raised and len(rec.batches) == 2)

        print("\n[any other error is not retried]")
        rec = Recorder(fail_with="ERROR:  role does not exist", fail_times=1)
        provision._as_superuser = rec
        try:
            run(provision.ensure_readonly("pistio", "postgres", "stored"))
            raised = False
        except provision.ProvisionError:
            raised = True
        check("raised at once", raised and len(rec.batches) == 1)
    finally:
        provision._as_superuser = real
        provision.asyncio.sleep = real_sleep

    print("\n[query.py heals only a refused login]")
    check("psql auth failure",
          query._auth_failed('psql: error: connection to server on socket '
                             '"/var/run/postgresql/.s.PGSQL.5432" failed: FATAL:  '
                             'password authentication failed for user "pistio_ro"\n'))
    check("mongosh auth failure",
          query._auth_failed("MongoServerError: Authentication failed.\n"))
    check("a result row that mentions it is not",
          not query._auth_failed(" msg\n-----\n password authentication failed\n"))
    check("an ordinary error is not",
          not query._auth_failed('ERROR:  permission denied for table notes\n'))

    print("\n" + ("ALL PASS" if not fails else f"FAILURES: {fails}"))
    return 1 if fails else 0


sys.exit(main())
