CREATE TABLE IF NOT EXISTS runs (
    run_id       TEXT PRIMARY KEY,
    parent_id    TEXT REFERENCES runs(run_id),
    fork_step    TEXT,
    fork_seq     INTEGER,
    title        TEXT NOT NULL,
    spec         TEXT NOT NULL,
    created_ms   INTEGER NOT NULL,
    updated_ms   INTEGER NOT NULL,
    status       TEXT NOT NULL,
    head_seq     INTEGER NOT NULL,
    head_hash    TEXT NOT NULL,
    state        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    seq_id        INTEGER PRIMARY KEY,
    run_id        TEXT NOT NULL REFERENCES runs(run_id),
    kind          TEXT NOT NULL,
    step          TEXT,
    at_ms         INTEGER NOT NULL,
    duration_ms   REAL NOT NULL CHECK(duration_ms >= 0),
    input_tokens  INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_nano     INTEGER NOT NULL,
    baseline_nano INTEGER NOT NULL,
    saved_tokens  INTEGER NOT NULL,
    payload       TEXT NOT NULL,
    state_hash    TEXT NOT NULL,
    prev_hash     TEXT NOT NULL,
    event_hash    TEXT NOT NULL
);

-- Memory images are deduplicated at the event boundary. The seq_id of the
-- producing event is part of its run's projection, including for a fork.
CREATE TABLE IF NOT EXISTS memory_images (
    seq_id INTEGER PRIMARY KEY REFERENCES events(seq_id),
    image  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkpoints (
    seq_id INTEGER PRIMARY KEY REFERENCES events(seq_id),
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    step   TEXT NOT NULL,
    state  TEXT NOT NULL,
    UNIQUE (run_id, step)
);

CREATE INDEX IF NOT EXISTS events_run_seq ON events(run_id, seq_id);
CREATE INDEX IF NOT EXISTS runs_head ON runs(head_seq DESC);
CREATE INDEX IF NOT EXISTS runs_status ON runs(status, head_seq);
CREATE UNIQUE INDEX IF NOT EXISTS single_receipt ON events(run_id, step, kind)
    WHERE kind IN ('step.started', 'tool.completed', 'llm.completed', 'step.completed');

-- Materialized from the same transaction as each intent, fence and receipt.
-- Token values are committed global event sequence numbers. Never reset the
-- journal independently of a downstream ledger that still trusts its tokens.
CREATE TABLE IF NOT EXISTS side_effect_outbox (
    run_id          TEXT NOT NULL REFERENCES runs(run_id),
    step            TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    policy          TEXT NOT NULL CHECK(policy IN ('idempotent','queryable','non_idempotent')),
    request_hash    TEXT NOT NULL,
    fencing_token   INTEGER NOT NULL REFERENCES events(seq_id),
    phase           TEXT NOT NULL CHECK(phase IN
        ('INTENT_PREPARED','RECONCILING','AMBIGUOUS_SIDE_EFFECT',
         'COMMITTED','COMPENSATED','NOT_APPLIED')),
    attempt         INTEGER NOT NULL CHECK(attempt > 0),
    updated_seq     INTEGER NOT NULL REFERENCES events(seq_id),
    receipt_seq     INTEGER REFERENCES events(seq_id),
    PRIMARY KEY(run_id, step),
    CHECK((phase = 'COMMITTED') = (receipt_seq IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS outbox_queue ON side_effect_outbox(phase, updated_seq);
