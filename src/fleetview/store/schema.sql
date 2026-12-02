-- FleetView event store (PROJECT_PLAN.md §4.1).
--
-- TIER 1 lives here: structured, append-only, ~75 events/s at peak, replayable.
--
-- TIER 2 DOES NOT. Raw terminal bytes are 50-500 KB/min per agent -- a 15-agent
-- day is multiple gigabytes -- and §4.1 names row-per-chunk in SQLite as *the*
-- scaling mistake this schema invites. The bytes go to flat append-only files;
-- the database stores only where to find them. There is deliberately no BLOB
-- column anywhere in this file, and a test asserts that.

CREATE TABLE IF NOT EXISTS events (
    id                TEXT    PRIMARY KEY,   -- UUIDv7: sorts by creation time
    run_id            TEXT    NOT NULL,
    sequence          INTEGER NOT NULL,      -- monotonic per run, writer-assigned
    timestamp         TEXT    NOT NULL,      -- ISO-8601 UTC, microsecond precision
    trace_id          TEXT    NOT NULL,      -- W3C Trace Context, 32 hex
    span_id           TEXT    NOT NULL,      -- W3C Trace Context, 16 hex
    parent_span_id    TEXT,
    agent_id          TEXT,
    channel           TEXT    NOT NULL,      -- hook | terminal | transcript | daemon
    event_type        TEXT    NOT NULL,
    payload           TEXT    NOT NULL,      -- JSON
    provider_metadata TEXT,                  -- JSON, namespaced raw

    -- Ordering is a correctness property, not a convenience: replay rebuilds
    -- every projection from this log, so a duplicated sequence within a run
    -- would make the rebuild ambiguous.
    UNIQUE (run_id, sequence)
);

CREATE INDEX IF NOT EXISTS idx_events_run_sequence ON events (run_id, sequence);
CREATE INDEX IF NOT EXISTS idx_events_agent_time   ON events (agent_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_events_type         ON events (event_type);

-- TIER 2 index. {path, byte_offset, length} and nothing else.
-- "offset" is a reserved word in SQL, hence byte_offset.
CREATE TABLE IF NOT EXISTS terminal_chunks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id    TEXT    NOT NULL,
    path        TEXT    NOT NULL,   -- flat file on disk, written by tmux pipe-pane
    byte_offset INTEGER NOT NULL,
    length      INTEGER NOT NULL,
    created_at  TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_terminal_chunks_agent ON terminal_chunks (agent_id, id);

-- The inter-agent mailbox (§5.5: MD's FIPA-lite speech acts + CAO's
-- orchestration type). Written only through store/mailbox.py, on its own
-- connection at synchronous=FULL: a message marked delivered must not evaporate.
--
-- A new *table* under CREATE TABLE IF NOT EXISTS is safe on an existing store
-- with no migration system; a new *column* on an existing table would not be.
-- That is why delivered_at and status are here from the first version.
--
-- `from`/`to` are SQL keywords, hence sender/recipient.
CREATE TABLE IF NOT EXISTS messages (
    id             TEXT    PRIMARY KEY,      -- re-seeing an id is a no-op (§5.5)
    conversation   TEXT    NOT NULL,
    in_reply_to    TEXT,
    sender         TEXT    NOT NULL,
    recipient      TEXT    NOT NULL,
    act            TEXT    NOT NULL CHECK (act IN
                       ('request','inform','propose','query','agree','refuse','done')),
    orchestration  TEXT    NOT NULL CHECK (orchestration IN ('send_message','handoff','assign')),
    subject        TEXT    NOT NULL DEFAULT '',
    body           TEXT    NOT NULL,
    hops           INTEGER NOT NULL DEFAULT 0,
    requires_reply INTEGER NOT NULL DEFAULT 0,
    needs_human    INTEGER NOT NULL DEFAULT 0,
    -- queued -> delivering -> delivered -> acknowledged
    -- escalated:   past the hop cap or addressed to `human`; never delivered
    -- unconfirmed: typed into the pane but no UserPromptSubmit carried it;
    --              never re-sent automatically (Phase 0 F2)
    status         TEXT    NOT NULL CHECK (status IN
                       ('queued','delivering','delivered','acknowledged','escalated','unconfirmed')),
    created_at     TEXT    NOT NULL,
    delivered_at   TEXT
);

CREATE INDEX IF NOT EXISTS idx_messages_recipient_status
    ON messages (recipient, status, created_at, id);
