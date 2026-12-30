"""Costs, priced by the real ccusage.

Rates are set by hand wherever a number is asserted, so a vendor changing a
price cannot fail these. What is under test is this side of the seam: which
usage reaches ccusage, how the answer is stored, and that nothing unpriced
passes for free.
"""

import base64
import hashlib
import io
import sqlite3
import tarfile
import time
from datetime import datetime
from http.client import IncompleteRead

import pytest

from cc_insights import ccusage, cost, db, derive

#: The top of a local hour, wherever the tests run.
T0 = int(datetime.fromtimestamp(1_780_002_000).replace(minute=0).timestamp() * 1000)

RATES = {"input": 1.0, "output": 10.0, "cache_read": 0.1, "cache_write": 2.0,
         "cache_write_1h": 4.0}


@pytest.fixture
def seeded(needs_ccusage, conn: sqlite3.Connection) -> sqlite3.Connection:
    conn.execute("INSERT INTO host (host_id, hostname, first_seen, last_seen)"
                 " VALUES ('h', 'H', 0, 0)")
    for sid, source in (("s1", "claude_code"), ("s2", "codex")):
        conn.execute("INSERT INTO session (id, native_id, source, host_id, started_at,"
                     " ended_at) VALUES (?, ?, ?, 'h', 0, 0)", (sid, f"n-{sid}", source))
    for tid, sid in (("t1", "s1"), ("t2", "s1"), ("t3", "s2")):
        conn.execute("INSERT INTO thread (id, native_id, session_id, started_at, ended_at)"
                     " VALUES (?, ?, ?, 0, 0)", (tid, f"n-{tid}", sid))
    cost.set_override(conn, "known", RATES)
    return conn


def event(conn, thread, ts, *, model=None, i=None, o=None, cr=None, cw=None, long=None):
    n = conn.execute("SELECT count(*) FROM event").fetchone()[0]
    conn.execute(
        "INSERT INTO event (id, session_id, thread_id, native_event_id, ts, ordinal, kind,"
        " model, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,"
        " cache_write_1h_tokens) VALUES (?, ?, ?, ?, ?, ?, 'assistant', ?, ?, ?, ?, ?, ?)",
        (f"e{n}", {"t3": "s2"}.get(thread, "s1"), thread, f"n{n}", ts, n, model,
         i, o, cr, cw, long))


def rows(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM usage_cost ORDER BY thread_id, ts, model")]


def test_every_component_is_priced_at_its_own_rate(seeded, tmp_path):
    event(seeded, "t1", T0, model="known", i=1_000, o=2_000, cr=30_000, cw=5_000, long=4_000)
    r = cost.derive_costs(seeded, tmp_path)
    (row,) = rows(seeded)
    assert {c: row[f"{c}_nano"] for c in cost.COMPONENTS} == {
        "input": 1_000_000, "output": 20_000_000, "cache_read": 3_000_000,
        "cache_write": 2_000_000, "cache_write_1h": 16_000_000}
    assert r.total_nano == sum(r.by_component.values()) == 42_000_000
    assert cost.total(seeded) == pytest.approx(0.042)


def test_a_cache_write_of_unknown_lifetime_is_priced_short_and_counted(seeded, tmp_path):
    event(seeded, "t1", T0, model="known", cw=1_000)
    r = cost.derive_costs(seeded, tmp_path)
    assert r.total_nano == 2_000_000 and r.assumed_5m_tokens == 1_000


def test_a_model_without_a_price_is_unknown_not_free(seeded, tmp_path):
    event(seeded, "t1", T0, model="known", i=1_000)
    event(seeded, "t2", T0, model="nobody-sells-this", i=500, o=5)
    r = cost.derive_costs(seeded, tmp_path)
    assert r.unpriced == {"nobody-sells-this": 505} and r.events == 1
    assert [(x["model"], x["unpriced"], x["tokens"]) for x in rows(seeded)] == [
        ("known", None, 1_000), ("nobody-sells-this", cost.NO_RATE, 505)]


def test_a_model_is_carried_forward_within_its_thread_only(seeded, tmp_path):
    event(seeded, "t2", T0, i=7)                    # before anything named a model
    event(seeded, "t3", T0, model="known")          # names it, spends nothing
    event(seeded, "t3", T0 + 1, i=1_000)
    r = cost.derive_costs(seeded, tmp_path)
    assert (r.events, r.attributed, r.unknown_model_events) == (1, 1, 1)
    assert [(x["thread_id"], x["model"], x["unpriced"]) for x in rows(seeded)] == [
        ("t2", "", cost.NO_MODEL), ("t3", "known", None)]


def test_rows_never_cross_a_span_or_an_hour(seeded, tmp_path):
    """Every row has to fall in one span and on one day, or a date filter
    would move time and money by different amounts."""
    for minutes in (0, 1, 30, 31, 59, 61):
        event(seeded, "t1", T0 + minutes * 60_000, model="known", i=1_000)
    derive.derive(seeded, idle_threshold_s=300)
    cost.derive_costs(seeded, tmp_path)
    assert [((x["ts"] - T0) // 60_000, x["events"]) for x in rows(seeded)] == [
        (0, 2), (30, 2), (59, 1), (61, 1)]


def test_repricing_a_scope_leaves_other_sessions_alone(seeded, tmp_path):
    event(seeded, "t1", T0, model="known", i=1_000)
    event(seeded, "t3", T0, model="known", i=1_000)
    cost.derive_costs(seeded, tmp_path)
    cost.set_override(seeded, "known", {**RATES, "input": 5.0})
    cost.derive_costs(seeded, tmp_path, session_ids=["s2"])
    assert [x["input_nano"] for x in rows(seeded)] == [1_000_000, 5_000_000]
    cost.derive_costs(seeded, tmp_path)
    cost.derive_costs(seeded, tmp_path)             # twice is the same as once
    assert [x["input_nano"] for x in rows(seeded)] == [5_000_000, 5_000_000]


def test_a_failing_ccusage_keeps_the_last_costs(seeded, tmp_path, monkeypatch):
    event(seeded, "t1", T0, model="known", i=1_000)
    cost.derive_costs(seeded, tmp_path)
    before = rows(seeded)
    monkeypatch.setenv(ccusage.BINARY_ENV, str(tmp_path / "missing"))
    with pytest.raises(ccusage.CcusageError):
        cost.derive_costs(seeded, tmp_path)
    assert rows(seeded) == before


def test_nothing_can_write_between_reading_the_events_and_storing_costs(
    seeded, tmp_path, monkeypatch
):
    """Otherwise a slow run stores costs older than another run already did."""
    event(seeded, "t1", T0, model="known", i=1_000)
    other = sqlite3.connect(tmp_path / "test.db", timeout=0, isolation_level=None)
    real = ccusage.price

    def price(*args, **kwargs):
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("BEGIN IMMEDIATE")
        return real(*args, **kwargs)

    monkeypatch.setattr(ccusage, "price", price)
    assert cost.derive_costs(seeded, tmp_path).events == 1
    other.close()


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs tzset")
def test_a_row_never_crosses_midnight_where_the_offset_is_half_an_hour(
    seeded, tmp_path, monkeypatch
):
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    time.tzset()
    try:
        midnight = int(datetime(2026, 6, 2).timestamp() * 1000)
        event(seeded, "t1", midnight - 60_000, model="known", i=1_000)
        event(seeded, "t1", midnight + 60_000, model="known", i=1_000)
        cost.derive_costs(seeded, tmp_path)
        assert [x["ts"] - midnight for x in rows(seeded)] == [-60_000, 60_000]
    finally:
        monkeypatch.undo()
        time.tzset()


def test_a_published_price_needs_no_override(seeded, tmp_path):
    event(seeded, "t1", T0, model="claude-opus-4-8", i=1_000)
    assert cost.derive_costs(seeded, tmp_path).total_nano == 5_000_000


# --- installing the binary ----------------------------------------------


def _release(monkeypatch, content: bytes, integrity: str | None = None) -> None:
    """A registry that serves one archive holding `content` as the binary."""
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        info = tarfile.TarInfo("package/bin/ccusage")
        info.size = len(content)
        tar.addfile(info, io.BytesIO(content))
    digest = "sha512-" + base64.b64encode(hashlib.sha512(archive.getvalue()).digest()).decode()
    release = ccusage.Release("99.0.0", {"linux-x64": {
        "url": "https://example.invalid/c.tgz", "integrity": integrity or digest}})
    monkeypatch.delenv(ccusage.BINARY_ENV, raising=False)
    monkeypatch.setattr(ccusage, "_target", lambda: "linux-x64")
    monkeypatch.setattr(ccusage, "_fetch", lambda url: archive.getvalue())
    monkeypatch.setattr(ccusage, "current_release", lambda config_dir: release)


def test_the_download_is_installed_once_it_matches_its_checksum(tmp_path, monkeypatch):
    _release(monkeypatch, b"#!/bin/sh\n")
    path = ccusage.binary_path(tmp_path)
    assert path.read_bytes() == b"#!/bin/sh\n" and path.stat().st_mode & 0o111
    monkeypatch.setattr(ccusage, "_fetch", lambda url: pytest.fail("downloaded twice"))
    assert ccusage.binary_path(tmp_path) == path


def test_a_download_with_the_wrong_checksum_is_refused(tmp_path, monkeypatch):
    _release(monkeypatch, b"#!/bin/sh\n", integrity="sha512-AAAA")
    with pytest.raises(ccusage.CcusageError, match="checksum"):
        ccusage.binary_path(tmp_path)
    assert not list(tmp_path.rglob("ccusage*/**/ccusage"))


def test_a_download_that_breaks_off_is_an_error_callers_expect(tmp_path, monkeypatch):
    """Not an exception that ends `cci watch`."""
    def broken(self, url, timeout):
        raise IncompleteRead(b"")

    monkeypatch.delenv(ccusage.BINARY_ENV, raising=False)
    monkeypatch.setattr("urllib.request.OpenerDirector.open", broken)
    with pytest.raises(ccusage.CcusageError):
        ccusage.binary_path(tmp_path)


def test_an_update_that_cannot_price_is_not_adopted(tmp_path, monkeypatch):
    monkeypatch.delenv(ccusage.BINARY_ENV, raising=False)
    before = ccusage.current_release(tmp_path)
    monkeypatch.setattr(ccusage, "latest_release", lambda: ccusage.Release("99.0.0", {}))
    monkeypatch.setattr(ccusage, "_install", lambda release, config_dir: tmp_path / "broken")
    with pytest.raises(ccusage.CcusageError, match="does not work here"):
        ccusage.update(tmp_path)
    # Runs, but charges a one-hour cache write like a short one.
    monkeypatch.setattr(ccusage, "_run", lambda binary, buckets, overrides: [
        ccusage.Price(usd=1.0) for _ in buckets])
    with pytest.raises(ccusage.CcusageError, match="every kind of token"):
        ccusage.update(tmp_path)
    assert ccusage.current_release(tmp_path) == before


def test_a_report_in_another_shape_is_an_error_callers_expect():
    bucket = ccusage.Bucket("known", [ccusage.Request(ts=T0, input=1)])
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(ccusage, "_report", lambda *a: [{"sessionId": "0", "tokens": 1}])
        with pytest.raises(ccusage.CcusageError, match="unexpected report"):
            ccusage._run(ccusage.PINNED_PATH, [bucket], {})


# --- the migration ------------------------------------------------------


def test_manual_rates_survive_the_move_to_ccusage(tmp_path):
    conn = db.connect(tmp_path / "old.db")
    db.migrate(conn, only_through=6)
    for model, since, rate, origin in (("mine", 0, 1.0, "manual"), ("mine", 9, 2.0, "manual"),
                                       ("theirs", 0, 3.0, "litellm")):
        conn.execute("INSERT INTO model_price (model, effective_from, input_mtok, output_mtok,"
                     " origin, updated_at) VALUES (?, ?, ?, 5.0, ?, 0)",
                     (model, since, rate, origin))
    # Half a rate would make the other half free.
    conn.execute("INSERT INTO model_price (model, effective_from, output_mtok, origin,"
                 " updated_at) VALUES ('half', 0, 3.0, 'manual', 0)")
    db.migrate(conn)
    assert [(r["model"], r["input_mtok"]) for r in cost.overrides(conn)] == [("mine", 2.0)]
    conn.close()
