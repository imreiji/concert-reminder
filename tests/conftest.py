"""Suite-wide fixtures.

Both exist to decouple tests from ambient state -- one from each other, one
from the developer's own machine.

The first: the scheduler keeps its health cadence in a module-level counter,
and several unrelated test files call `tick()`. Without a reset, whether a
given test's tick lands on a multiple of HEALTH_EVERY_N_TICKS depends on how
many ticks ALL the earlier files happened to run -- so a test that never meant
to touch monitoring can suddenly run the real health evaluation (real
disk_usage, a real marker read, real admin ids, real Notification rows)
against its own session. That is a mystery failure waiting to happen; pin the
counter instead.

The second: `settings` is a pydantic-settings object that reads `.env` at
import, so config values leak in from whatever machine the suite runs on. See
`_pin_shipped_defaults`.
"""

import pytest
import pytest_asyncio


@pytest.fixture(autouse=True)
def _reset_tick_count():
    import app.scheduler.loop as loop_mod

    loop_mod._tick_count = 0
    yield
    loop_mod._tick_count = 0


# Every setting that ships switched OFF and that the owner's `.env` switches
# ON. The value here is the SHIPPED default, not a test-specific one: the
# point is to make the suite see what a fresh checkout sees.
_SHIPPED_OFF_DEFAULTS = {
    "discord_token": "",
    "rehearsal_enabled": False,
    "discovery_enabled": False,
    "triage_enabled": False,
    "round_poll_enabled": False,
    "deepseek_api_key": "",
}


@pytest.fixture(autouse=True)
def _pin_shipped_defaults(monkeypatch):
    """Force the off-by-default subsystems off instead of inheriting `.env`.

    Three places used to assert that `discord_token` "defaults to ''" in
    tests. It does not: `Settings` reads `.env`, and on the owner's machine
    that file holds a real token, so `bot_enabled` was True and any route
    short-circuiting on it instead fell through into live discord.py calls
    (`/me/test-dm` died on `_MissingSentinel.is_set`, since the bot is never
    logged in). CI has no `.env`, so it passed there and failed only locally
    -- the worst shape for a test failure, because the suite disagrees with
    itself depending on who runs it.

    That is a CLASS of bug, not one setting, and pinning only the token left
    the rest of the class live: `TRIAGE_ENABLED=true` in the same `.env` later
    broke `test_triage_button_renders_only_when_enabled`, which asserts the
    button is absent BEFORE switching the flag on, in exactly the same
    passes-in-CI-fails-locally shape. So pin every flag that ships off, and
    the API key beside them -- a blank key is what stops a stray triage path
    from spending the owner's real credit, and `_no_real_network` should not
    be the only thing standing between a test and a paid endpoint.

    Pin them rather than assume them. Tests that need a subsystem ON set it
    themselves, and every current one already does, in both directions;
    test_ops_alerts.py explains why plain attribute assignment works on a
    pydantic model. A test asserting a SHIPPED default must read
    `settings.model_fields[...].default` (the class default, which no `.env`
    can reach), the way test_rehearsal.py does -- never the live attribute.
    """
    from app.config import settings

    for name, shipped in _SHIPPED_OFF_DEFAULTS.items():
        monkeypatch.setattr(settings, name, shipped)


class RealNetworkAttempt(BaseException):
    """A test tried to open a real socket. Always a bug in the test.

    BaseException, not AssertionError, and deliberately: this is not an
    application error and no application `except Exception` may swallow it.
    It shipped as AssertionError first and `sweep_one_tag`'s `except Exception`
    -- which is correct and load-bearing, since a `2026年2月30` page raises
    ValueError from the parse -- duly caught it, turning a test that reached
    the real internet into a quiet "the sweep failed" assertion several frames
    away from the cause. Same category as KeyboardInterrupt and SystemExit:
    control flow that application code has no business handling. `pytest.raises`
    accepts BaseException, so the guard's own tests are unaffected, and nothing
    in production changes -- this class exists only under the test fixture."""


@pytest.fixture(autouse=True)
def _no_real_network(monkeypatch):
    """Make a test that would actually hit the internet FAIL, loudly.

    The suite's protection against reaching ramen.events and eventernote.com
    was, until this fixture, every author remembering to stub the fetch. That
    is the worst shape of test safety: forgetting it does not fail, it
    SUCCEEDS -- on any machine with a working connection -- and fails only on
    an offline laptop or a sandboxed CI runner, i.e. it disagrees with itself
    depending on who runs it, exactly like `_pin_discord_token` above. It also
    silently makes a third party's uptime a dependency of `pytest -q`, and
    sends real traffic to sites this project scrapes by permission.

    The seam is `transport`. Every legitimate test either patches the named
    wrapper (`fetch_actor_events`, `fetch_ramen_html`) or passes an explicit
    `httpx.MockTransport`; only a `transport=None` call constructs a real
    connection pool. So the rule is exactly "no client without a transport",
    which needs no allow-list and stays correct as tests are added.

    Guarded in two places, and the second is NOT a second safety net:

    * `httpx.AsyncClient.__init__` is the CHOKEPOINT, and it alone is what
      makes the guard sound -- `fetching.fetch_html` and `web/auth.py`'s two
      OAuth calls all end there, so nothing routes around it, including code
      written later. Remove the walk below and every network path is still
      blocked.
    * The `fetch_html` walk exists for the MESSAGE. The chokepoint can only say
      "someone built a real client"; this says WHICH fetch went unstubbed, with
      the URL, which is the difference between a one-line fix and a hunt.
      `fetch_html` is re-exported by name into `app.discovery` and
      `app.web.routes.imports` (`from app.fetching import fetch_html`), so
      every module holding a reference is found by walking `sys.modules`
      rather than by keeping a list here that would rot the next time it is
      imported somewhere new. Patching `app.fetching` itself is also what makes
      the walk self-healing: a module imported AFTER this fixture runs binds
      the already-guarded function. `test_network_guard.py` pins the message,
      not just the raise, or this half would be untested by construction.
    """
    import sys

    import httpx

    from app import fetching

    real_init = httpx.AsyncClient.__init__
    real_fetch = fetching.fetch_html

    def guarded_init(self, *args, transport=None, **kwargs):
        if transport is None:
            raise RealNetworkAttempt(
                "a test constructed a real httpx.AsyncClient. Pass "
                "transport=httpx.MockTransport(...), or patch the fetch "
                "wrapper (fetch_actor_events / fetch_ramen_html) instead."
            )
        return real_init(self, *args, transport=transport, **kwargs)

    async def guarded_fetch(url, *, transport=None, **kwargs):
        if transport is None:
            raise RealNetworkAttempt(
                f"a test called fetch_html({url!r}) with no transport, which "
                "would hit the real host. Patch the caller's fetch wrapper, or "
                "pass transport=httpx.MockTransport(...)."
            )
        return await real_fetch(url, transport=transport, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", guarded_init)
    for module in list(sys.modules.values()):
        if getattr(module, "fetch_html", None) is real_fetch:
            monkeypatch.setattr(module, "fetch_html", guarded_fetch)


# ── The web app, built once per worker ───────────────────────────────────
#
# 68 test files build their client with `create_app()`, once per test. The
# call itself is cheap (~5ms) because this FastAPI defers the expensive half:
# `include_router` only records the router, and the per-route work --
# resolving every dependency tree and building a pydantic adapter for every
# parameter, across ~115 routes -- happens on the app's FIRST REQUEST. So each
# of those tests paid for all of it again, to produce an answer that depends
# on nothing a test changes.
#
# Measured in one session on a shared, noisy machine (read the ranges):
#
#     TestClient(create_app()).get("/healthz")   ~250ms  -> ~65ms on a built app
#
# What is shared is the app OBJECT and the route metadata hanging off it.
# What is not: the database (still one fresh in-memory DB per test, wired in
# through `dependency_overrides`, which FastAPI reads per request), the
# TestClient and its cookie jar, and every monkeypatched setting that routes
# read at request time.
#
# Four guards keep that honest, since nothing would report it if it were not:
#
#   * The cache is keyed on the three settings `create_app()` reads at BUILD
#     time (`session_secret`, `base_url`, `rehearsal_enabled`). A test that
#     flips one gets an app built for that value, exactly as before.
#     `test_built_app_reuse.py` fails if `create_app` starts reading a
#     setting nobody has classified, so the key cannot rot silently.
#   * `dependency_overrides` is emptied before the app is handed out and again
#     afterwards, so one test's session never reaches the next.
#   * Only the FIRST `create_app()` call in a test is served from the cache. A
#     test that builds two apps wants two apps.
#   * A test that changes the app itself -- test_error_pages.py registers
#     probe routes on it -- is detected by fingerprint after the test, and that
#     app is thrown away rather than handed to anyone else.


_BUILT_APPS: dict[tuple, tuple] = {}


def _app_build_key() -> tuple:
    from app.config import settings

    return (settings.session_secret, settings.base_url, settings.rehearsal_enabled)


def _app_fingerprint(app) -> tuple:
    """Everything a test could add to an app that a later test would inherit."""
    return (
        tuple(id(route) for route in app.router.routes),
        tuple(id(m) for m in app.user_middleware),
        tuple((key, id(handler)) for key, handler in app.exception_handlers.items()),
        tuple(sorted(app.state._state)),
        len(app.router.on_startup),
        len(app.router.on_shutdown),
    )


@pytest.fixture(autouse=True)
def _reuse_built_app(request, monkeypatch):
    import app.web.app as web_app

    real_create_app = web_app.create_app
    handed_out: list[tuple] = []

    def create_app():
        if handed_out:
            return real_create_app()
        key = _app_build_key()
        if key not in _BUILT_APPS:
            built = real_create_app()
            _BUILT_APPS[key] = (built, _app_fingerprint(built))
        app, _ = _BUILT_APPS[key]
        app.dependency_overrides.clear()
        handed_out.append((key, app))
        return app

    create_app.__wrapped__ = real_create_app
    monkeypatch.setattr(web_app, "create_app", create_app)
    # Test modules bind the name at import (`from app.web.app import
    # create_app`), so the module attribute alone would never be seen.
    if getattr(request.module, "create_app", None) is real_create_app:
        monkeypatch.setattr(request.module, "create_app", create_app)

    yield

    for key, app in handed_out:
        app.dependency_overrides.clear()
        cached = _BUILT_APPS.get(key)
        if cached is not None and cached[0] is app and _app_fingerprint(app) != cached[1]:
            del _BUILT_APPS[key]


# ── The database fixtures ────────────────────────────────────────────────
#
# These replaced 81 byte-identical copies of the same fixture, spread across 79
# test files. Two things came of that duplication, and the second is the reason
# this lives here now rather than being left alone:
#
#   * test_venue_regions.py and test_web.py had quietly dropped the
#     `PRAGMA foreign_keys=ON` listener -- which the testing conventions in
#     CLAUDE.md require BY NAME, because production registers it and cascades
#     silently do not fire without it. A convention enforced by 81 hand-copies
#     is a convention with a 2-in-81 defect rate, and nothing could have
#     reported it: a missing cascade makes a test pass, not fail.
#   * There was nowhere to make a change that applied to all of them --
#     including the one below, which is worth ~50 seconds of every full run.
#
# Isolation semantics are EXACTLY as before: one fresh in-memory database per
# test, disposed after. Nothing is shared between tests. A session-scoped
# engine would be faster still, and was rejected: aiosqlite binds its
# connection to the event loop that created it, pytest-asyncio gives each test
# its own loop, and buying ~30 more seconds by introducing cross-test state and
# loop-affinity hazards into a 2,474-test suite is a bad trade.


def _schema_ddl() -> tuple[str, ...]:
    """`Base.metadata.create_all` compiled ONCE per process instead of per test.

    Nearly all of create_all's per-call cost is work whose answer never changes
    between tests: compiling 29 CREATE TABLEs and 29 CREATE INDEXes from the
    metadata, and (with the default checkfirst=True) asking SQLite whether each
    table already exists -- in a database that was created empty microseconds
    earlier and cannot possibly have any.

    Measured, per schema build in isolation:

        create_all(checkfirst=True)   32.3 ms   <- what all 81 copies did
        create_all(checkfirst=False)  16.7 ms
        precompiled statements        11.7 ms   <- this

    End to end, both figures below are BACK-TO-BACK on one machine, because
    this box's absolute timings drift by >50% across a session and a number
    quoted from an earlier run is worth nothing:

        200 identical tests, old fixture 18.6s  -> shared fixture 10.5s
        full suite, HEAD in a clean worktree 470s -> this tree 405s

    The output is verified identical to create_all's, not assumed to be:
    test_conftest_fixtures.py diffs every resulting sqlite_master row -- name
    AND stored SQL text -- including the expression-based
    `uq_reminder_queue_dedupe`, which is the one object here a naive
    reimplementation would get wrong.
    """
    global _DDL_CACHE
    if _DDL_CACHE is None:
        from sqlalchemy.dialects import sqlite
        from sqlalchemy.schema import CreateIndex, CreateTable

        from app.db.models import Base

        dialect = sqlite.dialect()
        statements: list[str] = []
        # sorted_tables is create_all's own ordering: FK dependencies first.
        for table in Base.metadata.sorted_tables:
            statements.append(str(CreateTable(table).compile(dialect=dialect)))
            for index in table.indexes:
                statements.append(str(CreateIndex(index).compile(dialect=dialect)))
        _DDL_CACHE = tuple(statements)
    return _DDL_CACHE


_DDL_CACHE: tuple[str, ...] | None = None


@pytest_asyncio.fixture()
async def db():
    """A fresh in-memory database; yields an `async_sessionmaker`.

    The dominant shape by far -- ~64 of the copies wanted the MAKER, because a
    web test's `get_session` override opens a new session per request and a
    scheduler test wants one per tick.
    """
    from sqlalchemy import event
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )

    # StaticPool means one connection for the whole engine, so ":memory:" is a
    # single database rather than a new empty one per checkout.
    @event.listens_for(engine.sync_engine, "connect")
    def _fk(dbapi_conn, _record):
        # Production registers this too (db/session.py). SQLite defaults FKs
        # OFF, and without it every ON DELETE CASCADE in the schema silently
        # does nothing -- a deletion test then passes for the wrong reason.
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        for statement in _schema_ddl():
            await conn.exec_driver_sql(statement)

    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture()
async def session(db):
    """One open `AsyncSession` on that database -- what service-layer tests want.

    Derived from `db` rather than building its own engine, so the two fixtures
    cannot drift, and so a test may request BOTH and have them address the same
    database (several web tests seed through `session` and then assert through
    a route that goes via `db`).
    """
    async with db() as s:
        yield s
