"""The shared built app (`conftest._reuse_built_app`) must not leak between tests.

That fixture hands most web tests the same FastAPI object, because building
its route table costs more than the test it is built for. Sharing is only
sound while the guards hold, and a broken guard would not fail anything on its
own: a leaked override or a stale app makes some OTHER test pass or fail for
the wrong reason, on whichever worker happened to run them in that order.
"""

import inspect
import re

from conftest import _BUILT_APPS, _app_build_key, _app_fingerprint

import app.web.app as web_app
from app.config import settings
from app.db.session import get_session

# Read while `create_app()` runs: these ARE the cache key.
BUILD_TIME = {"session_secret", "base_url", "rehearsal_enabled"}
# Read inside route closures, per request: a monkeypatch reaches them anyway.
REQUEST_TIME = {"bot_enabled", "default_timezone"}


def test_every_setting_create_app_reads_is_classified():
    """Survives: `create_app` growing a build-time `settings.x` the key ignores.

    Two tests wanting different values of it would then share one app, and
    the second would get the first one's. Adding a name here is a decision:
    BUILD_TIME means it must also join `_app_build_key`.
    """
    source = inspect.getsource(web_app.create_app.__wrapped__)
    read = set(re.findall(r"\bsettings\.(\w+)", source))

    assert read == BUILD_TIME | REQUEST_TIME, (
        f"create_app now reads {sorted(read - BUILD_TIME - REQUEST_TIME)} "
        f"(or stopped reading {sorted((BUILD_TIME | REQUEST_TIME) - read)}). "
        "Classify it above, and if it is read at build time add it to "
        "conftest._app_build_key."
    )
    assert len(_app_build_key()) == len(BUILD_TIME)


def test_the_first_app_is_shared_and_arrives_with_no_overrides():
    app = web_app.create_app()

    assert _BUILT_APPS[_app_build_key()][0] is app
    assert app.dependency_overrides == {}


def test_a_second_app_in_one_test_is_a_separate_object():
    first = web_app.create_app()
    first.dependency_overrides[get_session] = lambda: None
    second = web_app.create_app()

    assert second is not first
    assert second.dependency_overrides == {}


def test_a_build_time_setting_selects_a_different_app(monkeypatch):
    plain_key = _app_build_key()
    monkeypatch.setattr(settings, "rehearsal_enabled", not settings.rehearsal_enabled)

    assert _app_build_key() != plain_key
    app = web_app.create_app()
    assert _BUILT_APPS[_app_build_key()][0] is app
    assert plain_key not in _BUILT_APPS or _BUILT_APPS[plain_key][0] is not app


def test_adding_a_route_changes_the_fingerprint():
    """The teardown drops a shared app whose fingerprint moved; this pins that
    the commonest mutation -- a probe route, as test_error_pages.py adds --
    does move it."""
    app = web_app.create_app.__wrapped__()
    before = _app_fingerprint(app)

    @app.get("/probe-for-the-fingerprint")
    async def probe():
        return {}

    assert _app_fingerprint(app) != before
