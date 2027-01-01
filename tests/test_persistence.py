import sqlite3
import time
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from database.journal import Journal
from services.persistent_logan import PersistentLogan
from test_logan import FakeExecutor, LoganGoldMapper, LoganGoldService, MT5Executor, mt5, SELL

NOW = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "data" / "test.db"
        self.ex = FakeExecutor()
        self.ex.account.server = "sim"
        self.ex.account.login = 123
        self.ex.tick = Mock(bid=3989, ask=3989.1, time=time.time())
        self.journal = None
        self.addCleanup(self.close)
        self.restart()

    def close(self):
        if self.journal:
            self.journal.close()
            self.journal = None

    def restart(self):
        self.close()
        self.journal = Journal(self.path, "sim", 123, 42, 202611)
        self.db = self.journal.db
        self.strategy = LoganGoldService(42, LoganGoldMapper(), self.ex)
        self.strategy.logger = Mock()
        self.runtime = PersistentLogan(self.strategy, self.journal)
        self.runtime.reconcile(startup=True)

    def send(self, mid, text, edited=None):
        self.runtime.handle_message(text, edited is not None, message_id=mid, edited_at=edited)

    def signal(self):
        self.send(10, "GOLD SELL YA")
        self.send(11, SELL)

    def test_create_and_reopen(self):
        self.signal()
        self.restart()
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0], 3)
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.strategy.ya_id, 10)
        self.assertEqual(self.strategy.block_id, 11)
        self.assertEqual(self.strategy.planned, {"Logan B", "Logan C"})
        self.assertEqual(len(self.journal.tickets()), 3)
        self.assertEqual(self.db.execute("SELECT balance FROM account_snapshots").fetchone()[0], 1000)

    def test_revision_history(self):
        self.signal()
        revised = SELL.replace("4005", "4007")
        self.send(11, revised, NOW)
        self.restart()
        self.send(11, revised, NOW)
        self.send(11, SELL, NOW - timedelta(seconds=1))
        self.assertEqual(self.ex.positions[1].sl, 4007)
        self.assertEqual(self.strategy.last_edit, NOW)
        rows = self.db.execute("SELECT body,status FROM message_versions WHERE message_id=11 ORDER BY id")
        self.assertEqual([tuple(r) for r in rows],
                         [(SELL, "processed"), (revised, "processed"), (SELL, "stale")])
        self.assertEqual(len(self.ex.sent), 3)

    def test_restart_before_parameters(self):
        self.send(10, "GOLD SELL YA")
        with self.assertLogs("services.persistent_logan", level="CRITICAL"):
            self.restart()
        self.send(11, SELL)
        self.assertEqual(len(self.ex.pending), 2)

    def test_restart_after_be(self):
        self.signal()
        self.ex.tick = Mock(bid=3980, ask=3980.1)
        self.send(12, "TP 2 HIT")
        self.restart()
        self.send(11, SELL + " TP 3960", NOW)
        self.assertTrue(self.strategy.at_be)
        self.assertAlmostEqual(self.ex.positions[1].sl, 3988.8)
        self.assertFalse(self.ex.pending)

    def test_fill_and_close_offline(self):
        self.signal()
        self.ex.positions[2] = self.ex.pending.pop(2)
        self.ex.positions[2].type = 1
        self.ex.pending.clear()
        self.restart()
        self.send(11, SELL.replace("3980", "3979"), NOW)
        self.assertEqual(self.ex.positions[2].tp, 3979)
        self.assertEqual(len(self.ex.sent), 3)
        self.assertEqual(len(self.journal.tickets()), 2)

    def test_flat_and_duplicate_after_restart(self):
        self.signal()
        self.ex.positions.clear()
        self.ex.pending.clear()
        self.restart()
        self.send(10, "GOLD SELL YA")
        self.assertFalse(self.ex.positions)
        self.assertIsNone(self.journal.latest())
        self.send(13, "GOLD SELL YA")
        self.assertEqual(self.strategy.ya_id, 13)
        self.send(11, SELL, NOW)
        self.assertFalse(self.ex.pending)

    def test_disconnect_is_not_empty(self):
        self.signal()
        with patch.object(self.ex, "get_positions", return_value=None):
            with self.assertRaises(RuntimeError):
                self.send(12, "Cerrar todo")
        self.assertEqual(self.journal.latest()["ya_id"], 10)
        self.assertEqual(len(self.ex.positions), 1)
        self.restart()
        self.assertEqual(self.strategy.ya_id, 10)

    def test_crash_after_send(self):
        with patch.object(self.journal, "snapshot", side_effect=sqlite3.OperationalError):
            with self.assertRaises(sqlite3.OperationalError):
                self.send(10, "GOLD SELL YA")
        with self.assertRaises(RuntimeError):
            self.restart()
        self.assertEqual(len(self.ex.sent), 1)
        self.ex.positions.clear()
        with self.assertLogs("services.persistent_logan", level="ERROR"):
            self.restart()
        self.send(10, "GOLD SELL YA")
        self.assertEqual(len(self.ex.sent), 1)

    def test_unrecognized_ticket(self):
        self.signal()
        self.ex.positions[1].ticket = 999
        with self.assertRaises(RuntimeError):
            self.restart()
        self.assertEqual(len(self.ex.sent), 3)

    def test_wrong_account(self):
        self.signal()
        self.close()
        with self.assertRaises(RuntimeError):
            Journal(self.path, "sim", 999, 42, 202611)

    def test_unknown_schema(self):
        self.db.execute("PRAGMA user_version=999")
        with self.assertRaises(RuntimeError):
            self.restart()

    def test_interrupted_while_open(self):
        self.signal()
        version = self.journal.receive(12, False, "", "Cerrar todo")
        self.journal.mark(version, "processing")
        with self.assertRaises(RuntimeError):
            self.restart()
        self.assertEqual(len(self.ex.positions), 1)

    def test_abrupt_process_exit_with_uncommitted_snapshot(self):
        self.close()
        script = """
import os, sys
from database.journal import Journal
j = Journal(sys.argv[1], 'sim', 123, 42, 202611)
version = j.receive(10, False, '', 'GOLD SELL YA')
j.mark(version, 'processing')
j.db.execute("UPDATE message_versions SET status='processed' WHERE id=?", (version,))
os._exit(23)
"""
        result = subprocess.run([sys.executable, "-B", "-S", "-c", script, str(self.path)],
                                cwd=Path(__file__).resolve().parents[1], timeout=15)
        self.assertEqual(result.returncode, 23)
        with self.assertLogs("services.persistent_logan", level="ERROR"):
            self.restart()
        self.send(10, "GOLD SELL YA")
        self.assertEqual(self.db.execute("SELECT status FROM message_versions").fetchone()[0],
                         "uncertain")
        self.assertFalse(self.ex.sent)
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_request_trace_and_timeout(self):
        version = self.journal.receive(10, False, "", "GOLD SELL YA")
        request = dict(action=1, comment="Logan YA", price=3989, volume=.03)
        reply = Mock(order=77, deal=88, retcode=10009)
        self.assertIs(self.journal.submit(version, request, lambda _: reply), reply)
        with self.assertRaises(RuntimeError):
            self.journal.submit(version, request, lambda _: None)
        rows = self.db.execute("SELECT result_order,result_deal,retcode FROM broker_requests ORDER BY id")
        self.assertEqual([tuple(row) for row in rows], [(77,88,10009), (None,None,None)])

    def test_migrate_existing_database(self):
        self.signal()
        self.db.execute("DROP TABLE broker_requests")
        self.db.execute("PRAGMA user_version=1")
        self.restart()
        self.assertEqual(self.journal.latest()["block_id"], 11)
        self.assertEqual(self.db.execute("SELECT count(*) FROM broker_requests").fetchone()[0], 0)

    def test_adapter_integration_without_terminal(self):
        adapter = MT5Executor(123, "", "sim")
        self.ex.account.trade_mode = 0
        self.ex.account.margin_mode = 2
        for method in ("get_account_info", "get_positions", "get_pending_orders",
                       "get_symbol_info", "get_tick"):
            setattr(adapter, method, getattr(self.ex, method))
        self.strategy.executor = adapter

        def simulate(request):
            self.assertIsNotNone(self.journal.interrupted())
            fields = request.copy()
            fields["order_type"] = fields.pop("type")
            self.ex.send_order(**fields, is_market=True)
            return Mock(retcode=10009, order=1, deal=11)

        with patch.dict(vars(mt5), TRADE_ACTION_DEAL=1, ORDER_TIME_GTC=0, ORDER_FILLING_IOC=1,
                        TRADE_RETCODE_DONE=10009, order_send=simulate):
            self.send(10, "GOLD SELL YA")
        self.assertIsNone(adapter.request_handler)
        self.assertEqual(self.journal.tickets(), {(1, "Logan YA")})
        self.assertEqual(self.db.execute("SELECT result_deal FROM broker_requests").fetchone()[0], 11)
