-- ccusage prices everything now. See src/cc_insights/ccusage.py and cost.py.
--
-- The price table, the per-event costs and the per-event "could not price"
-- rows were this project's own copy of a pricing engine. ccusage maintains a
-- better one, so what is left here is only what it does not know: which
-- stretch of work each cost belongs to, and the rates a human typed in.
--
-- All three old tables are derived, or rebuilt from a catalog, except the
-- manual rates; those move to `price_override` below.

-- A rate a person set because the catalogs lack a model or their contract
-- differs. Handed to ccusage as a pricing override. US dollars per million
-- tokens, because ccusage prices in dollars. A NULL cache rate follows
-- ccusage's default for the model's family.
CREATE TABLE price_override (
    model               TEXT PRIMARY KEY,
    input_mtok          REAL NOT NULL,
    output_mtok         REAL NOT NULL,
    cache_read_mtok     REAL,
    cache_write_mtok    REAL,
    cache_write_1h_mtok REAL,
    note                TEXT,
    updated_at          INTEGER NOT NULL
);

-- ccusage has no dated overrides, so the newest manual rate per model stays.
-- One without both an input and an output rate is left behind: ccusage would
-- charge nothing for the missing half, and unknown must not look free.
INSERT INTO price_override
    (model, input_mtok, output_mtok, cache_read_mtok, cache_write_mtok,
     cache_write_1h_mtok, note, updated_at)
SELECT p.model, p.input_mtok, p.output_mtok, p.cache_read_mtok, p.cache_write_mtok,
       p.cache_write_1h_mtok, p.note, p.updated_at
FROM model_price p
WHERE p.origin = 'manual' AND p.currency = 'USD'
  AND p.input_mtok IS NOT NULL AND p.output_mtok IS NOT NULL
  AND p.effective_from = (SELECT max(q.effective_from) FROM model_price q
                          WHERE q.model = p.model AND q.origin = 'manual'
                            AND q.currency = 'USD');

DROP TABLE event_unpriced;
DROP TABLE event_cost;
DROP TABLE model_price;

-- What a stretch of work cost: one row per thread, model and local hour, never
-- crossing a span boundary. Derived, and rebuilt by `cci cost`.
--
-- `ts` is the first priced event in the stretch, so it falls inside exactly
-- one span and on one local day, and every filter means the same for money as
-- it does for time.
--
-- Costs are INTEGER nano-dollars, so SUM() is exact. The five components add
-- up to what ccusage charged for the stretch.
CREATE TABLE usage_cost (
    session_id          TEXT NOT NULL REFERENCES session(id),
    thread_id           TEXT NOT NULL REFERENCES thread(id),
    ts                  INTEGER NOT NULL,
    -- '' when nothing in the thread said which model ran.
    model               TEXT NOT NULL,
    events              INTEGER NOT NULL,
    -- Events that named no model and took it from earlier in their thread.
    attributed          INTEGER NOT NULL DEFAULT 0,
    tokens              INTEGER NOT NULL,
    -- NULL when priced. Otherwise why the tokens are unknown, not free:
    --   no_model   nothing in the thread said which model ran
    --   no_rate    ccusage has no price for the model
    unpriced            TEXT,
    -- 1 when ccusage took the price from the closest paid listing.
    estimated           INTEGER NOT NULL DEFAULT 0,
    input_nano          INTEGER NOT NULL DEFAULT 0,
    output_nano         INTEGER NOT NULL DEFAULT 0,
    cache_read_nano     INTEGER NOT NULL DEFAULT 0,
    cache_write_nano    INTEGER NOT NULL DEFAULT 0,
    cache_write_1h_nano INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (thread_id, ts, model)
);

CREATE INDEX idx_usage_cost_session ON usage_cost (session_id);
