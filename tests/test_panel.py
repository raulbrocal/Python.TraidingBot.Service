import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as Row
from unittest.mock import Mock, patch

import panel


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 1, 12, tzinfo=timezone.utc)

    def test_calendar_boundaries_and_fees(self):
        def deal(days, symbol="XAUUSD", kind=0):
            return Row(time=self.now.timestamp()-86400*days, symbol=symbol, type=kind,
                       profit=12, swap=-1, commission=-.75, fee=-.25)
        self.assertEqual(panel.pnl([deal(0),deal(3),deal(6),deal(0,"EURUSD"),deal(0,kind=2)],
                                   self.now), [10,20,10])

    def test_no_database_creation(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"missing.db"
            with self.assertRaises(sqlite3.OperationalError):
                panel.history(path, timezone.utc)
            self.assertFalse(path.exists())

    def test_journal_metadata_only(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"test.db"
            db=sqlite3.connect(path)
            for sql in sorted((panel.ROOT/"database/migrations").glob("*.sql")):
                db.executescript(sql.read_text(encoding="utf-8-sig"))
            db.execute("INSERT INTO message_versions(message_id,edited,revision,body,status) VALUES(7,1,'','PRIVATE','blocked')")
            db.commit()
            db.close()
            before = path.read_bytes()
            rows, alerts=panel.history(path, timezone.utc)
            self.assertEqual(rows[0][1],7)
            self.assertTrue(alerts)
            self.assertNotIn("PRIVATE",repr((rows,alerts)))
            self.assertEqual(path.read_bytes(),before)

    def api(self):
        api=Mock(ACCOUNT_TRADE_MODE_DEMO=0)
        api.terminal_info.return_value=Row(connected=True, path=str(Path(panel.TERMINAL).parent),trade_allowed=True)
        api.account_info.return_value=Row(trade_mode=0,server="FTMO",company="FTMO",currency="EUR",
                                          balance=10000,equity=9999,margin_free=9900,login=1)
        api.positions_get.return_value=()
        api.orders_get.return_value=()
        api.history_deals_get.return_value=()
        api.symbol_info_tick.return_value=None
        return api

    def test_real_account_hidden(self):
        api=self.api()
        api.account_info.return_value.trade_mode=2
        model={"issues":[]}
        panel.broker(api,model,self.now)
        api.positions_get.assert_not_called()
        api.history_deals_get.assert_not_called()
        self.assertNotIn("balance",model)
        api.shutdown.assert_called_once()

    def test_stale_price_hidden(self):
        api=self.api()
        api.symbol_info_tick.return_value=Row(time=1)
        model={"issues":[]}
        panel.broker(api,model,self.now)
        self.assertNotIn("price",model)
        self.assertIn("balance",model)
        api.order_send.assert_not_called()
        self.assertEqual(model["positions"],[])

    def test_unavailable_not_zero(self):
        api=self.api()
        api.history_deals_get.return_value=None
        api.orders_get.return_value=None
        model={"issues":[]}
        panel.broker(api,model,self.now)
        self.assertNotIn("returns",model)
        self.assertNotIn("orders",model)

    def test_no_terminal_no_connection(self):
        with patch("panel.system_state",return_value=dict(bot=False,task="Disabled",terminal=False)), \
             patch("panel.ZoneInfo",return_value=timezone.utc),patch("panel.broker") as broker, \
             tempfile.TemporaryDirectory() as folder,patch("panel.ROOT",Path(folder)),patch("panel.OPS",Path(folder)):
            panel.collect()
            broker.assert_not_called()
