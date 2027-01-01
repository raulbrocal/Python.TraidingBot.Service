import asyncio
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from listen_only import Listener, observe


class ListenerTests(unittest.TestCase):
    def setUp(self):
        self.lines = []
        self.listener = Listener(-1001, self.lines.append)

    def test_foreign(self):
        self.listener.receive(-1002, 1, "GOLD BUY YA")
        self.assertEqual(self.lines, [])

    def test_duplicate_and_edit(self):
        for _ in range(2):
            self.listener.receive(-1001, 1, "GOLD BUY YA")
        self.listener.receive(-1001, 1, "GOLD BUY 4500-4505 SL 4495 TP 4510", True)
        self.assertEqual(len(self.lines), 2)
        self.assertIn("BUY YA", self.lines[0])
        self.assertIn("EDITADO", self.lines[1])
        self.assertIn("SL=4495", self.lines[1])

    def test_no_raw_text(self):
        self.listener.receive(-1001, 1, "contenido privado")
        self.assertNotIn("contenido privado", self.lines[0])

    def test_default_offline(self):
        root = Path(__file__).resolve().parents[1]
        code = """import runpy, sys
def guard(event, args):
    if event == 'import' and args[0] in ('MetaTrader5','executor','main','telethon','dotenv','sqlite3'):
        raise AssertionError(args[0])
    if event.startswith('socket.'):
        raise AssertionError(event)
sys.addaudithook(guard)
runpy.run_path('listen_only.py', run_name='__main__')
"""
        result = subprocess.run([sys.executable, "-B", "-S", "-c", code], cwd=root,
                                capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"BREAKEVEN", result.stdout)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.handlers = {}
        self.events = SimpleNamespace(NewMessage=lambda **kw: "new", MessageEdited=lambda **kw: "edit")
        self.client = Mock()
        self.client.on = lambda key: lambda fn: self.handlers.setdefault(key, fn)
        for name in ("connect", "get_entity", "disconnect", "run_until_disconnected"):
            setattr(self.client, name, AsyncMock())
        self.client.is_user_authorized = AsyncMock(return_value=True)

    async def test_no_login_or_send(self):
        self.client.is_user_authorized.return_value = False
        with self.assertRaises(RuntimeError):
            await observe(self.client, self.events, -1001, 1)
        self.client.disconnect.assert_awaited_once()
        self.client.start.assert_not_called()
        self.client.send_message.assert_not_called()

    async def test_events(self):
        async def deliver():
            e = SimpleNamespace(chat_id=-1001, id=7, raw_text="GOLD SELL YA",
                                message=SimpleNamespace(edit_date=123))
            await self.handlers["new"](e)
            e.raw_text = "TP2 HIT"
            await self.handlers["edit"](e)
        self.client.run_until_disconnected.side_effect = deliver
        with redirect_stdout(StringIO()) as out:
            await observe(self.client, self.events, -1001, 1)
        self.assertIn("SELL YA", out.getvalue())
        self.assertIn("BREAKEVEN", out.getvalue())
        self.client.disconnect.assert_awaited_once()
        self.client.send_message.assert_not_called()

    async def test_timeout(self):
        self.client.run_until_disconnected.side_effect = asyncio.TimeoutError()
        with redirect_stdout(StringIO()):
            await observe(self.client, self.events, -1001, 1)
        self.client.disconnect.assert_awaited_once()
