"""What the recorded usage would have cost, priced by ccusage.

`ccusage.py` runs the engine. This module decides what to ask it and stores
the answers in `usage_cost`: one row per thread, model and local hour, cut
at span boundaries. That is the coarsest row that still answers every filter the
dashboard has, because each one lies inside a single span and on a single day.
Like `span`, the table is cleared and rebuilt whole and never edited.

**Cost is a list price, not a bill.** Nothing in the logs knows what the user
paid. A subscription bills a flat fee however many tokens run through it. The
number is what the same traffic would have cost at published API rates: useful
for comparing projects, models and months, wrong on an invoice. Every surface
that prints it has to say so.

**A model with no price is unknown, not free.** Its row carries a reason in
`unpriced` and no money, so every total can say what it could not see.

**Codex records usage on events that name no model.** The model is on other
events in the same thread, so each thread is walked in time order carrying the
last model seen forward. `attributed` counts the events priced that way.

**The component split is proportional.** ccusage reports one cost per model.
The split into input, output and cache comes from that model's rates on that
day, scaled so the parts add up to ccusage's figure. It is exact except for
requests past a long-context threshold, where the total is still exact and the
split assumes every component got dearer by the same factor.
"""

from __future__ import annotations

import sqlite3
import time
from bisect import bisect_right
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

from cc_insights import ccusage, db

#: Integer nano-dollars per dollar, so SUM() over the table is exact.
NANO = 1_000_000_000

#: ccusage prices in US dollars.
CURRENCY = "USD"

#: In the order every report prints them. `cache_write` is a five-minute cache
#: write and `cache_write_1h` a one-hour one, which costs more.
COMPONENTS = ("input", "output", "cache_read", "cache_write", "cache_write_1h")

NO_MODEL = "no_model"
NO_RATE = "no_rate"

#: SQL for one row's whole cost. The one place the components are added up.
TOTAL_NANO = "(" + " + ".join(f"{c}_nano" for c in COMPONENTS) + ")"

_DAY_MS = 86_400_000

#: Tokens used to look up a rate: enough to be exact, far below any
#: long-context threshold.
_PROBE_TOKENS = 1_000

#: Ids per `IN (...)` list, matching derive.py.
_ID_CHUNK = 400


@dataclass(slots=True)
class CostResult:
    events: int = 0
    attributed: int = 0
    total_nano: int = 0
    by_component: dict[str, int] = field(default_factory=dict)
    by_model: dict[str, int] = field(default_factory=dict)
    #: model -> tokens ccusage has no price for.
    unpriced: dict[str, int] = field(default_factory=dict)
    #: Events, and their tokens, in threads that never named a model.
    unknown_model_events: int = 0
    unknown_model_tokens: int = 0
    #: Models ccusage priced from the closest paid listing.
    estimated: set[str] = field(default_factory=set)
    #: Cache-write tokens priced at the five-minute rate because their source
    #: never recorded a lifetime.
    assumed_5m_tokens: int = 0
    duration_s: float = 0.0

    @property
    def total(self) -> float:
        return self.total_nano / NANO


@dataclass(slots=True)
class _Row:
    """One `usage_cost` row in the making."""

    session_id: str
    thread_id: str
    ts: int
    model: str
    attributed: int = 0
    requests: list[ccusage.Request] = field(default_factory=list)

    @property
    def tokens(self) -> int:
        return sum(r.tokens for r in self.requests)

    @property
    def day(self) -> int:
        return self.ts // _DAY_MS

    def component_tokens(self) -> dict[str, int]:
        long = sum(r.cache_write_1h or 0 for r in self.requests)
        return {
            "input": sum(r.input for r in self.requests),
            "output": sum(r.output for r in self.requests),
            "cache_read": sum(r.cache_read for r in self.requests),
            "cache_write": sum(r.cache_write for r in self.requests) - long,
            "cache_write_1h": long,
        }


# --------------------------------------------------------- reading events --


def _chunks(values: Sequence[str]) -> Iterable[Sequence[str]]:
    for i in range(0, len(values), _ID_CHUNK):
        yield values[i : i + _ID_CHUNK]


def _scoped(
    conn: sqlite3.Connection, sql: str, scope: Sequence[str] | None
) -> Iterator[sqlite3.Row]:
    """Run `sql`, whose `{scope}` is a condition on session_id."""
    if scope is None:
        yield from conn.execute(sql.format(scope="1 = 1"))
        return
    for chunk in _chunks(scope):
        marks = ",".join("?" * len(chunk))
        yield from conn.execute(sql.format(scope=f"session_id IN ({marks})"), tuple(chunk))


def _collect(conn: sqlite3.Connection, scope: Sequence[str] | None) -> list[_Row]:
    """Every token-bearing event, gathered into rows.

    Events that only name a model are read too: that is what lets a later one
    in the same thread be priced.
    """
    spans: dict[str, list[int]] = {}
    for span in _scoped(conn, "SELECT thread_id, started_at FROM span WHERE {scope}"
                              " ORDER BY thread_id, started_at", scope):
        spans.setdefault(span["thread_id"], []).append(span["started_at"])

    rows: dict[tuple, _Row] = {}
    thread: str | None = None
    carried: str | None = None
    for e in _scoped(conn, """
            SELECT session_id, thread_id, ts, model, input_tokens, output_tokens,
                   cache_read_tokens, cache_write_tokens, cache_write_1h_tokens
            FROM event
            WHERE {scope} AND (model IS NOT NULL
               OR input_tokens IS NOT NULL OR output_tokens IS NOT NULL
               OR cache_read_tokens IS NOT NULL OR cache_write_tokens IS NOT NULL)
            ORDER BY thread_id, ts, ordinal, id""", scope):
        if e["thread_id"] != thread:
            thread, carried = e["thread_id"], None
        carried = e["model"] or carried

        written = max(0, e["cache_write_tokens"] or 0)
        long = e["cache_write_1h_tokens"]
        request = ccusage.Request(
            ts=e["ts"],
            input=max(0, e["input_tokens"] or 0),
            output=max(0, e["output_tokens"] or 0),
            cache_read=max(0, e["cache_read_tokens"] or 0),
            cache_write=written,
            # A source cannot write more for an hour than it wrote in all.
            cache_write_1h=None if long is None else max(0, min(long, written)),
        )
        if not request.tokens:
            continue
        model = carried or ""
        # Spans of one thread never overlap, so the last one to start before
        # the event is the only one that can hold it.
        span_no = bisect_right(spans.get(thread, ()), e["ts"])
        # The local hour, not the UTC one: where the offset is not a whole hour
        # a UTC hour can straddle midnight. The UTC day too, because that is
        # the day ccusage picks a rate by.
        key = (thread, span_no, time.localtime(e["ts"] / 1000)[:4], e["ts"] // _DAY_MS, model)
        row = rows.get(key)
        if row is None:
            row = rows[key] = _Row(e["session_id"], thread, e["ts"], model)
        row.requests.append(request)
        row.attributed += bool(model and e["model"] is None)
    return list(rows.values())


# ---------------------------------------------------------------- pricing --


def _probe(model: str, component: str, ts: int) -> ccusage.Bucket:
    """A bucket whose price is the model's rate for one component."""
    n = _PROBE_TOKENS
    fields = {
        "cache_write": {"cache_write": n, "cache_write_1h": 0},
        "cache_write_1h": {"cache_write": n, "cache_write_1h": n},
    }.get(component, {component: n})
    return ccusage.Bucket(model, [ccusage.Request(ts=ts, **fields)])


def _split(total: int, weights: Mapping[str, float]) -> dict[str, int]:
    """`total` divided by weight, adding up to `total` exactly."""
    whole = sum(weights.values())
    if total <= 0 or whole <= 0:
        return {}
    parts = {c: int(total * w / whole) for c, w in weights.items()}
    largest = max(weights, key=lambda c: weights[c])
    parts[largest] += total - sum(parts.values())
    return parts


def _price(
    conn: sqlite3.Connection, config_dir: Path, scope: Sequence[str] | None
) -> tuple[CostResult, list[tuple]]:
    """What the events in scope cost, and the `usage_cost` rows that say so."""
    rows = _collect(conn, scope)

    named = [r for r in rows if r.model]
    days = sorted({(r.model, r.day) for r in named})
    probes = [(model, day, c) for model, day in days for c in COMPONENTS]
    prices = ccusage.price(
        [ccusage.Bucket(r.model, r.requests) for r in named]
        + [_probe(model, c, day * _DAY_MS + _DAY_MS // 2) for model, day, c in probes],
        config_dir=config_dir, overrides=_ccusage_overrides(conn),
    )
    price_of = {id(r): p for r, p in zip(named, prices)}
    rates = {probe: p.usd for probe, p in zip(probes, prices[len(named):])}

    result = CostResult()
    records = []
    for r in rows:
        price = price_of.get(id(r))
        tokens = r.component_tokens()
        reason, parts = None, {}
        if price is None:
            reason = NO_MODEL
            result.unknown_model_events += len(r.requests)
            result.unknown_model_tokens += r.tokens
        elif not price.known:
            reason = NO_RATE
            result.unpriced[r.model] = result.unpriced.get(r.model, 0) + r.tokens
        else:
            total = round(price.usd * NANO)
            parts = _split(total, {
                c: n * rates[r.model, r.day, c] for c, n in tokens.items() if n})
            result.events += len(r.requests)
            result.attributed += r.attributed
            result.total_nano += total
            result.by_model[r.model] = result.by_model.get(r.model, 0) + total
            result.assumed_5m_tokens += sum(
                q.cache_write for q in r.requests if q.cache_write_1h is None)
            if price.estimated:
                result.estimated.add(r.model)
            for c, n in parts.items():
                result.by_component[c] = result.by_component.get(c, 0) + n
        records.append((
            r.session_id, r.thread_id, r.ts, r.model, len(r.requests), r.attributed,
            r.tokens, reason, int(bool(price and price.estimated)),
            *(parts.get(c, 0) for c in COMPONENTS),
        ))
    return result, records


def derive_costs(
    conn: sqlite3.Connection, config_dir: Path, *, session_ids: Sequence[str] | None = None
) -> CostResult:
    """Rebuild `usage_cost`. Returns what was and was not priced.

    With `session_ids`, only those sessions are priced again and the result
    describes them alone. That is what `cci watch` does after each ingest.

    Run it after `derive`: rows are cut at span boundaries. Raises
    `CcusageError` before touching the table, so the last good costs stay.
    """
    scope = list(dict.fromkeys(session_ids)) if session_ids is not None else None
    started = time.perf_counter()
    ccusage.binary_path(config_dir)     # download, if needed, before locking
    # The lock is taken before the events are read. Otherwise a run that
    # started earlier and finished later would replace newer costs with its
    # older picture.
    conn.execute("BEGIN IMMEDIATE")
    try:
        result, records = _price(conn, config_dir, scope)
        if scope is None:
            conn.execute("DELETE FROM usage_cost")
        else:
            for chunk in _chunks(scope):
                marks = ",".join("?" * len(chunk))
                conn.execute(f"DELETE FROM usage_cost WHERE session_id IN ({marks})", tuple(chunk))
        conn.executemany(
            f"INSERT INTO usage_cost (session_id, thread_id, ts, model, events, attributed,"
            f" tokens, unpriced, estimated, {', '.join(f'{c}_nano' for c in COMPONENTS)})"
            f" VALUES ({', '.join('?' * (9 + len(COMPONENTS)))})", records)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    result.duration_s = time.perf_counter() - started
    return result


def total(conn: sqlite3.Connection) -> float:
    """The whole database's cost in dollars, as last derived."""
    return (conn.execute(f"SELECT coalesce(sum({TOTAL_NANO}), 0) FROM usage_cost")
            .fetchone()[0]) / NANO


def rate_card(conn: sqlite3.Connection, config_dir: Path) -> dict[str, dict[str, float] | None]:
    """Today's dollars per million tokens, for every model that used tokens.

    None for a model ccusage has no price for. Base rates: a request past a
    long-context threshold costs more.
    """
    models = [r[0] for r in conn.execute(
        "SELECT DISTINCT model FROM usage_cost WHERE model <> '' ORDER BY model")]
    asked = [(m, c) for m in models for c in COMPONENTS]
    prices = ccusage.price([_probe(m, c, db.now_ms()) for m, c in asked],
                           config_dir=config_dir, overrides=_ccusage_overrides(conn))
    card: dict[str, dict[str, float] | None] = {}
    for (model, component), p in zip(asked, prices):
        if not p.known:
            card[model] = None
        else:
            rates = card.setdefault(model, {})
            rates[component] = round(p.usd * 1_000_000 / _PROBE_TOKENS, 6)
    return card


# -------------------------------------------------------------- overrides --

#: Our component -> ccusage's `pricingOverrides` field, in dollars per token.
_OVERRIDE_FIELD = {
    "input": "inputCostPerToken",
    "output": "outputCostPerToken",
    "cache_read": "cacheReadInputTokenCost",
    "cache_write": "cacheCreationInputTokenCost",
    "cache_write_1h": "cacheCreationInputTokenCostAbove1hr",
}


def _ccusage_overrides(conn: sqlite3.Connection) -> dict[str, dict[str, float]]:
    return {
        row["model"]: {
            name: row[f"{c}_mtok"] / 1_000_000
            for c, name in _OVERRIDE_FIELD.items() if row[f"{c}_mtok"] is not None
        }
        for row in overrides(conn)
    }


def overrides(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The rates a person set, by model."""
    return conn.execute("SELECT * FROM price_override ORDER BY model").fetchall()


def set_override(
    conn: sqlite3.Connection, model: str, rates: Mapping[str, float | None],
    note: str | None = None,
) -> None:
    """Set a model's rates, in dollars per million tokens, by component.

    Replaces an earlier override. It is the price at every context size. A
    cache rate left out follows ccusage's default for the model's family.
    """
    conn.execute(
        f"INSERT OR REPLACE INTO price_override (model, note, updated_at,"
        f" {', '.join(f'{c}_mtok' for c in COMPONENTS)})"
        f" VALUES (?, ?, ?, {', '.join('?' * len(COMPONENTS))})",
        (model, note, db.now_ms(), *(rates.get(c) for c in COMPONENTS)))


def clear_override(conn: sqlite3.Connection, model: str) -> bool:
    return conn.execute("DELETE FROM price_override WHERE model = ?", (model,)).rowcount > 0


__all__ = [
    "COMPONENTS", "CURRENCY", "CostResult", "NANO", "NO_MODEL", "NO_RATE", "TOTAL_NANO",
    "clear_override", "derive_costs", "overrides", "rate_card", "set_override", "total",
]
