"""Local SQLite journal. One file belongs to one broker account and channel."""
import json
import sqlite3
from pathlib import Path


DEFAULT_DB = Path(__file__).resolve().parents[1] / "data" / "trading_bot.db"


class Journal:
    def __init__(self, path, server, login, channel, magic):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.key = (server, int(login), channel, magic, "XAUUSD")
        try:
            self.db.execute("PRAGMA locking_mode=EXCLUSIVE")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA synchronous=FULL")
            self._migrate()
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO identity VALUES(1,?,?,?,?,?)", self.key)
                row = self.db.execute("SELECT * FROM identity").fetchone()
                if tuple(row)[1:] != self.key:
                    raise RuntimeError("Base de datos de otra cuenta, canal o estrategia")
        except Exception:
            self.close()
            raise

    def _migrate(self):
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        scripts = sorted(Path(__file__).with_name("migrations").glob("*.sql"))
        if not scripts or version > len(scripts):
            raise RuntimeError("Esquema SQLite incompatible")
        for number, script in enumerate(scripts, 1):
            if int(script.stem) != number:
                raise RuntimeError("Secuencia incorrecta de migraciones")
            if number > version:
                sql = script.read_text(encoding="utf8")
                self.db.executescript(f"""BEGIN IMMEDIATE;
{sql}
PRAGMA user_version={number};
COMMIT;""")

    def close(self):
        self.db.close()

    def receive(self, message_id, edited, revision, body):
        with self.db:
            row = self.db.execute(
                "INSERT INTO message_versions(message_id,edited,revision,body,status) "
                "VALUES(?,?,?,?,'received') ON CONFLICT DO NOTHING",
                (message_id, edited, revision, body))
            if not row.rowcount:
                return None
            return row.lastrowid

    def mark(self, version, status):
        with self.db:
            self.db.execute("UPDATE message_versions SET status=? WHERE id=?", (status, version))

    def latest(self):
        row = self.db.execute("SELECT state FROM trade_signals WHERE active=1").fetchone()
        return json.loads(row[0]) if row else None

    def tickets(self):
        return {(r["ticket"], r["leg"]) for r in self.db.execute(
            "SELECT ticket,leg FROM trade_orders WHERE event_id=(SELECT MAX(id) FROM trade_events)")}

    def snapshot(self, state, orders, account, kind, version=None):
        """Store the strategy and observed broker state in the same commit."""
        with self.db:
            ya_id = state["ya_id"]
            if ya_id is not None:
                self.db.execute(
                    "INSERT INTO trade_signals(ya_id,block_id,state,active) VALUES(?,?,?,?) "
                    "ON CONFLICT(ya_id) DO UPDATE SET block_id=excluded.block_id, "
                    "state=excluded.state, active=excluded.active, updated_at=CURRENT_TIMESTAMP",
                    (ya_id, state["block_id"], json.dumps(state), bool(orders)))
            event = self.db.execute(
                "INSERT INTO trade_events(version_id,ya_id,kind) VALUES(?,?,?)",
                (version, ya_id, kind)).lastrowid
            self.db.executemany("INSERT INTO trade_orders VALUES(?,?,?,?,?,?,?,?,?)",
                                ((event, *order) for order in orders))
            self.db.execute("INSERT INTO account_snapshots VALUES(?,?,?,?,?)",
                            (event, account.balance, account.currency,
                             getattr(account, "equity", None), getattr(account, "margin_free", None)))
            if version is not None:
                self.db.execute("UPDATE message_versions SET status='processed' WHERE id=?", (version,))

    def interrupted(self):
        return self.db.execute(
            "SELECT id FROM message_versions WHERE status='processing'").fetchone()

    def archive_interrupted(self):
        with self.db:
            self.db.execute("UPDATE message_versions SET status='uncertain' WHERE status='processing'")
            self.db.execute("UPDATE message_versions SET status='skipped' WHERE status='received'")

    def stale(self, message_id, edited, revision):
        if edited:
            return self.db.execute(
                "SELECT 1 FROM message_versions WHERE message_id=? AND edited AND revision>? LIMIT 1",
                (message_id, revision)).fetchone() is not None
        return self.db.execute(
            "SELECT 1 FROM message_versions WHERE message_id>? OR (message_id=? AND edited) LIMIT 1",
            (message_id, message_id)).fetchone() is not None

    def submit(self, version, request, send):
        """Persist the request before MT5. A missing reply is never a successful execution."""
        with self.db:
            row = self.db.execute(
                "INSERT INTO broker_requests(version_id,action,ticket,leg,price,volume,sl,tp) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (version, request["action"], request.get("position", request.get("order")),
                 request.get("comment"), request.get("price"), request.get("volume"),
                 request.get("sl"), request.get("tp")))
        result = send(request)
        if result is None:
            raise RuntimeError("MT5 sin respuesta, resultado pendiente de verificar")
        with self.db:
            self.db.execute(
                "UPDATE broker_requests SET retcode=?, result_order=?, result_deal=? WHERE id=?",
                (result.retcode, result.order, result.deal, row.lastrowid))
        return result
