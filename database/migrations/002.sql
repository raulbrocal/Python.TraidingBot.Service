CREATE TABLE broker_requests (
    id INTEGER PRIMARY KEY,
    version_id INTEGER NOT NULL REFERENCES message_versions(id),
    action INTEGER NOT NULL,
    ticket INTEGER,
    leg TEXT,
    price REAL,
    volume REAL,
    sl REAL,
    tp REAL,
    submitted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    retcode INTEGER,
    result_order INTEGER,
    result_deal INTEGER
);
CREATE INDEX requests_by_version ON broker_requests(version_id);
