import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as Record
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo
import test_persistence
from services.session_hours import Closing, Hours, decision


class SessionTests(unittest.TestCase):
    def setUp(self):
        # Windows: -S excludes tzdata from sys.path. Load only the timezone file.
        path = Path(sys.executable).parents[1] / "Lib/site-packages/tzdata/zoneinfo/Europe/Madrid"
        if path.exists():
            with path.open("rb") as f:
                zone = ZoneInfo.from_file(f)
            with patch("services.session_hours.ZoneInfo", return_value=zone):
                self.hours = Hours({})
        else:
            self.hours = Hours({})
        self.p = Record(price_open=4500, profit=1, sl=0, tp=0, type=0, volume=.03)
        self.info = Record(trade_tick_size=.01, spread=10, point=.01, digits=2,
                           trade_stops_level=0, trade_freeze_level=0)
        self.tick = Record(bid=4501, ask=4501.1)

    def plan(self, **kw):
        vars(self.p).update(kw)
        return decision(self.p, self.info, self.tick, 200)

    def test_calendar(self):
        for day in range(4,11):
            for hour in range(24):
                instant = datetime(2027,1,day,hour,tzinfo=self.hours.zone)
                self.assertEqual(self.hours.active(instant), day < 9 and 8 <= hour < 20)

    def test_dst(self):
        for month, start in [(1,7),(6,6)]:
            for hour in [start-1,start,start+12]:
                self.assertEqual(self.hours.active(datetime(2027,month,4,hour,tzinfo=timezone.utc)), hour == start)

    def test_old_signal(self):
        self.hours.now = lambda: datetime(2027,1,5,8,tzinfo=self.hours.zone)
        self.assertFalse(self.hours.accepts("2027-01-05",datetime(2027,1,4,9,tzinfo=self.hours.zone)))

    def test_buy(self):
        self.assertEqual(self.plan(), ("modify",4500.2,4520))

    def test_sell(self):
        self.tick = Record(bid=4498,ask=4499)
        self.assertEqual(self.plan(type=1), ("modify",4499.8,4480))

    def test_better_stop(self):
        self.assertIsNone(self.plan(sl=4500.5,tp=4509))
        self.assertEqual(self.plan(tp=0), ("modify",4500.5,4520))

    def test_keep_tp(self):
        self.assertEqual(self.plan(tp=4511), ("modify",4500.2,4511))

    def test_loss(self):
        for profit in (0,-1):
            self.assertEqual(self.plan(profit=profit), ("close",.03))

    def test_proximity(self):
        self.info.trade_freeze_level = 90
        self.assertEqual(self.plan(), ("close",.03))

    def test_target_passed(self):
        self.tick = Record(bid=4521,ask=4522)
        self.assertEqual(self.plan(), ("modify",4500.2,0))
        with self.assertRaises(RuntimeError):
            self.plan(sl=4500.2)

    def setup_book(self):
        r = test_persistence.RecoveryTests()
        self.addCleanup(r.doCleanups)
        r.setUp()
        r.send(10,"GOLD SELL YA")
        r.send(11,test_persistence.SELL)
        self.assertEqual(len(r.ex.pending),2)
        r.ex.positions[1].profit=10
        r.ex.tick=Record(bid=3987,ask=3987.1,time=time.time())
        r.ex.info=self.info
        self.day="2027-01-01"
        self.c=Closing(r.runtime,self.hours)
        self.assertTrue(self.c.begin(self.day))
        return r

    def test_restart_and_idempotence(self):
        r=self.setup_book()
        r.restart()
        c=Closing(r.runtime,self.hours)
        self.assertEqual(c.pending(),self.day)
        self.assertTrue(c.attempt(self.day))
        self.assertFalse(r.ex.pending)
        self.assertLess(r.ex.positions[1].sl,3989)
        self.assertFalse(c.begin(self.day))
        self.assertTrue(c.attempt(self.day))
        self.assertEqual(r.db.execute("SELECT COUNT(*) FROM closing_events WHERE status='confirmed'").fetchone()[0],3)

    def test_failed_modification(self):
        r=self.setup_book()
        r.ex.protect=False
        self.assertFalse(self.c.attempt(self.day))
        self.assertEqual(self.c.pending(),self.day)
        r.ex.protect=True
        self.assertTrue(self.c.attempt(self.day))

    def test_foreign(self):
        r=self.setup_book()
        r.ex.positions[9]=Record(magic=7,symbol="XAUUSD")
        r.ex.pending[8]=Record(magic=202611,symbol="OTHER")
        self.assertTrue(self.c.attempt(self.day))
        self.assertIn(9,r.ex.positions)
        self.assertIn(8,r.ex.pending)

    def test_cancel_rejected(self):
        r=self.setup_book()
        r.ex.cancel_pending_order=Mock(return_value=False)
        self.assertFalse(self.c.attempt(self.day))

    def test_losing_position_closed(self):
        r=self.setup_book()
        r.ex.positions[1].profit=-1
        self.assertTrue(self.c.attempt(self.day))
        self.assertFalse(r.ex.positions)


    def test_outside_hours_recovery(self):
        from scheduled_start import required
        r=self.setup_book()
        self.hours.now=lambda: datetime(2027,1,1,20,tzinfo=self.hours.zone)
        r.ex.tick.time=self.hours.now().timestamp()
        r.close()
        self.assertTrue(required(self.hours,r.path))
        r.restart()
        self.assertTrue(Closing(r.runtime,self.hours).attempt(self.day))
        r.close()
        self.assertFalse(required(self.hours,r.path))

    def test_invalid_stops(self):
        r=self.setup_book()
        r.ex.protect=False
        r.ex.invalid_stops=True
        self.assertTrue(self.c.attempt(self.day))
        self.assertFalse(r.ex.positions)

    def test_stale_price(self):
        r=self.setup_book()
        r.ex.tick.time=0
        with self.assertLogs("services.session_hours", level="ERROR"):
            self.assertFalse(self.c.attempt(self.day))
        self.assertTrue(r.ex.positions)

    def test_block_late_order(self):
        from test_logan import MT5Executor
        ex=MT5Executor(1,"","demo")
        ex.get_account_info=lambda: Record(login=1, server="demo", trade_mode=0,margin_mode=2)
        ex.entry_allowed=lambda:False
        ex.request_handler=Mock()
        with self.assertLogs("executor",level="ERROR"):
            self.assertIsNone(ex._send({"symbol":"XAUUSD"}))
        ex.request_handler.assert_not_called()

class ShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def test_unconfirmed_blocks(self):
        from services.session_hours import finish
        from unittest.mock import AsyncMock
        closing=Mock()
        closing.attempt.return_value=False
        notify=AsyncMock()
        with patch("services.session_hours.asyncio.sleep",new_callable=AsyncMock), self.assertLogs("services.session_hours", level="CRITICAL"):
            self.assertFalse(await finish(closing,"2027-01-01",notify))
        self.assertEqual(closing.attempt.call_count,3)
        notify.assert_awaited_once()

    async def test_confirmed_exits(self):
        from services.session_hours import finish
        from unittest.mock import AsyncMock
        closing=Mock()
        closing.attempt.return_value=True
        closing.db.execute.return_value=[]
        notify=AsyncMock()
        self.assertTrue(await finish(closing,"2027-01-01",notify))
        closing.attempt.assert_called_once()
        notify.assert_awaited_once()
