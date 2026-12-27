CREATE TABLE identity (
    id INTEGER PRIMARY KEY CHECK(id=1),
    server TEXT NOT NULL, login INTEGER NOT NULL, channel INTEGER NOT NULL,
    magic INTEGER NOT NULL, symbol TEXT NOT NULL
);

CREATE TABLE message_versions (
    id INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL,
    edited INTEGER NOT NULL,
    revision TEXT NOT NULL,
    body TEXT NOT NULL,
    received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    status TEXT NOT NULL,
    UNIQUE(message_id, edited, revision, body)
);
CREATE UNIQUE INDEX one_original ON message_versions(message_id) WHERE edited=0;
CREATE UNIQUE INDEX one_processing ON message_versions(status) WHERE status='processing';

CREATE TABLE trade_signals (
    ya_id INTEGER PRIMARY KEY,
    block_id INTEGER,
    state TEXT NOT NULL,
    active INTEGER NOT NULL,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX one_active ON trade_signals(active) WHERE active=1;

CREATE TABLE trade_events (
    id INTEGER PRIMARY KEY,
    version_id INTEGER REFERENCES message_versions(id),
    ya_id INTEGER REFERENCES trade_signals(ya_id),
    kind TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX events_by_signal ON trade_events(ya_id, id);

CREATE TABLE trade_orders (
    event_id INTEGER NOT NULL REFERENCES trade_events(id),
    ticket INTEGER NOT NULL,
    leg TEXT NOT NULL,
    kind TEXT NOT NULL,
    side INTEGER NOT NULL,
    volume REAL NOT NULL,
    price REAL NOT NULL,
    sl REAL NOT NULL,
    tp REAL NOT NULL,
    PRIMARY KEY(event_id, ticket, kind)
);

CREATE TABLE account_snapshots (
    event_id INTEGER PRIMARY KEY REFERENCES trade_events(id),
    balance REAL NOT NULL, currency TEXT NOT NULL, equity REAL, margin_free REAL
);
