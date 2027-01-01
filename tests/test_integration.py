"""Exercise the actual day loop without importing the live entry point."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_persistence
from services.session_hours import Closing, Hours, run_session
from test_logan import SELL, MT5Executor


class IntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        r = self.book = test_persistence.RecoveryTests()
        self.addCleanup(r.doCleanups)
        r.setUp()
        r.ex.account.balance = 10000
        r.ex.info.trade_tick_size = .01
        r.ex.info.trade_stops_level = r.ex.info.trade_freeze_level = 0
        zone = timezone(timedelta(hours=1))
        with patch("services.session_hours.ZoneInfo", return_value=zone):
            self.hours = Hours({})
        self.now = datetime(2027, 1, 8, 19, 59, 59, tzinfo=zone)
        self.hours.now = lambda: self.now
        self.client = Mock(connect=AsyncMock(), is_user_authorized=AsyncMock(return_value=True))
        self.notify = AsyncMock()
        self.register = Mock()

    def open(self):
        r = self.book
        r.send(10, "GOLD SELL YA")
        r.send(11, SELL)
        self.assertEqual([o["volume"] for o in r.ex.sent], [.03] * 3)
        r.ex.positions[1].profit = 5
        r.ex.tick = SimpleNamespace(bid=3987, ask=3987.1, time=self.now.timestamp())

    async def cycle(self):
        return await run_session(self.book.runtime, self.hours, self.client,
                                 self.notify, self.register)

    async def test_friday_to_monday(self):
        r = self.book
        def advance(seconds):
            self.assertIs(self.register.call_args.args[0], r.runtime)
            self.open()
            self.now += timedelta(seconds=seconds)
        with patch("services.session_hours.asyncio.sleep", side_effect=advance):
            self.assertTrue(await self.cycle())
        self.register.assert_called_with(None, None)
        self.assertFalse(r.ex.pending)
        self.assertLess(r.ex.positions[1].sl, r.ex.positions[1].price_open)
        self.assertIsNone(Closing(r.runtime, self.hours).pending())
        r.ex.positions.clear()
        self.now = self.now.replace(day=11, hour=8)
        r.restart()
        self.assertFalse(r.journal.tickets())
        self.assertIsNone(r.strategy.ya_id)

    async def test_recovery_only_on_saturday(self):
        r = self.book
        Closing(r.runtime, self.hours).begin("2027-01-08")
        self.open()
        self.now = self.now.replace(day=9)
        r.ex.tick.time = self.now.timestamp()
        r.restart()
        self.assertTrue(await self.cycle())
        self.client.connect.assert_not_awaited()
        self.register.assert_not_called()
        self.assertFalse(r.ex.pending)
        self.assertIsNone(Closing(r.runtime, self.hours).pending())

    async def test_telegram_failure_does_not_prevent_cutoff(self):
        self.client.connect.side_effect = TimeoutError()
        def advance(seconds):
            self.now += timedelta(seconds=seconds)
        with patch("services.session_hours.asyncio.sleep", side_effect=advance), self.assertLogs("services.session_hours"):
            self.assertTrue(await self.cycle())
        self.assertIsNone(Closing(self.book.runtime, self.hours).pending())
        self.register.assert_called_once_with(None, None)

    async def test_unresolved_close_blocks_next_day(self):
        r = self.book
        Closing(r.runtime, self.hours).begin("2027-01-08")
        self.open()
        self.now = self.now.replace(day=11, hour=8)
        with patch("services.session_hours.asyncio.sleep", new_callable=AsyncMock), self.assertLogs("services.session_hours"):
            self.assertFalse(await self.cycle())
        self.register.assert_not_called()
        self.assertEqual(Closing(r.runtime, self.hours).pending(), "2027-01-08")
        self.assertIn("CRITICO", self.notify.call_args.args[0])


class EntryGuardTests(unittest.TestCase):
    def setUp(self):
        self.ex = MT5Executor(1, "", "sim")
        self.ex.get_account_info = Mock(return_value=SimpleNamespace(
            login=1, server="sim", trade_mode=0, margin_mode=2))
        self.ex.get_tick = Mock(return_value=SimpleNamespace(time=100, bid=10, ask=11))
        self.ex.request_handler = Mock()

    def send(self):
        import test_logan
        with patch.dict(vars(test_logan.mt5), order_send=Mock()):
            self.ex._send({"symbol": "XAUUSD"})

    def test_expired(self):
        with patch("time.time", return_value=161), self.assertLogs("executor"):
            self.send()
        self.ex.request_handler.assert_not_called()

    def test_fresh(self):
        with patch("time.time", return_value=101):
            self.send()
        self.ex.request_handler.assert_called_once()

    def test_cutoff_during_tick_lookup(self):
        self.ex.entry_allowed = Mock(side_effect=[True, False])
        with patch("time.time", return_value=101):
            self.send()
        self.ex.request_handler.assert_not_called()
