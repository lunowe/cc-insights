import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

from cc_insights import ccusage, db, scheduler


@pytest.fixture(scope="session", autouse=True)
def ccusage_binary():
    """The real, pinned ccusage, downloaded once for the whole run.

    Costs are ccusage's answer, so a stand-in would only test itself. It is
    kept between runs. Without network access the variable points at nothing,
    so no test waits for a download, and the tests that need costs skip.
    """
    if os.environ.get(ccusage.BINARY_ENV):
        yield Path(os.environ[ccusage.BINARY_ENV])
        return
    try:
        path = ccusage.binary_path(Path(tempfile.gettempdir()) / "cc-insights-tests")
    except ccusage.CcusageError:
        path = None
    os.environ[ccusage.BINARY_ENV] = str(path or "/nonexistent/ccusage")
    yield path
    del os.environ[ccusage.BINARY_ENV]


@pytest.fixture
def needs_ccusage(ccusage_binary):
    if ccusage_binary is None:
        pytest.skip("ccusage could not be downloaded")


@pytest.fixture(autouse=True)
def _no_real_crontab(monkeypatch):
    """No test reaches the developer's or the CI runner's real crontab.

    `crontab -` replaces the whole table, so a test that wrote through the
    real binary would delete somebody's jobs. Tests that exercise the cron
    backend opt in with the `crontab` fixture in test_scheduler.py, which
    points this at a fake backed by a file in tmp_path.
    """
    monkeypatch.setattr(scheduler, "_crontab_bin", lambda: None)


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "test.db")
    db.migrate(c)
    yield c
    c.close()
