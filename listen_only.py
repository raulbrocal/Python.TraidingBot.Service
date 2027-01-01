"""Manual Logan parser diagnostic. No trading service, executor or order database."""
import argparse
import asyncio
from collections import OrderedDict
from datetime import datetime, timezone
from pathlib import Path
import sys

from mapper import LoganGoldMapper


class Listener:
    def __init__(self, channel, output=print):
        self.channel = channel
        self.output = output
        self.mapper = LoganGoldMapper()
        self.seen = OrderedDict()

    def receive(self, channel, message_id, text, edited=False, revision=None):
        if channel != self.channel:
            return
        text = text or ""
        key = (message_id, edited, revision, text)
        if key in self.seen:
            return
        self.seen[key] = None
        if len(self.seen) > 256:
            self.seen.popitem(last=False)
        signal = self.mapper.map_message(text)
        result = "sin señal reconocida"
        if signal:
            result = signal.action.value
            if signal.entry_min:
                result += f" rango={signal.entry_min:g}-{signal.entry_max:g}"
            elif result in ("BUY", "SELL"):
                result += " YA"
            if signal.stop_loss:
                result += f" SL={signal.stop_loss:g}"
            if signal.take_profits:
                result += f" TP leídos={signal.take_profits}"
        kind = "EDITADO" if edited else "NUEVO"
        self.output(f"{datetime.now(timezone.utc):%H:%M:%S} UTC | {kind} #{message_id} | {result}")


def simulate():
    listener = Listener(-1000000000001)
    for mid, text, edited in [
        (1, "GOLD BUY YA", False),
        (2, "GOLD BUY 4500-4505 SL 4495 TP1 4510 TP2 4515 TP3 4520", False),
        (2, "GOLD BUY 4500-4505 SL 4496 TP1 4510 TP2 4515 TP3 4525", True),
        (3, "TP2 HIT", False),
        (4, "MOVEMOS SL A 4508", False),
    ]:
        listener.receive(listener.channel, mid, text, edited)


async def observe(client, events, channel, seconds):
    listener = Listener(channel)

    @client.on(events.NewMessage(chats=channel, incoming=True))
    async def new(event):
        listener.receive(event.chat_id, event.id, event.raw_text)

    @client.on(events.MessageEdited(chats=channel, incoming=True))
    async def edit(event):
        listener.receive(event.chat_id, event.id, event.raw_text, True, event.message.edit_date)

    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("Sesión sin autorización")
        await client.get_entity(channel)
        print("Escucha temporal activa. Ctrl+C para terminar.", flush=True)
        try:
            await asyncio.wait_for(client.run_until_disconnected(), seconds)
        except asyncio.TimeoutError:
            pass
    finally:
        await client.disconnect()


def live(minutes):
    root = Path(__file__).resolve().parent
    session = root / "trading_bot_session.session"
    if not session.is_file() or session.is_symlink() or (root / "login_pending.session").exists():
        sys.exit("Se necesita una sesión local nueva y finalizada.")
    from dotenv import dotenv_values
    from telethon import TelegramClient, events
    config = dotenv_values(root / ".env", interpolate=False)
    channel = int(config["LOGAN_GOLD_CHANNEL_ID"])
    if channel >= 0:
        sys.exit("Revisa el ID del canal privado.")
    async def run():
        client = TelegramClient(str(session), int(config["TELEGRAM_API_ID"]),
                                config["TELEGRAM_API_HASH"], sequential_updates=True,
                                catch_up=False, auto_reconnect=False)
        await observe(client, events, channel, minutes * 60)
    asyncio.run(run())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Escucha Telegram con sesión ya autorizada")
    parser.add_argument("--minutes", type=int, default=15, choices=range(1, 61), metavar="1-60")
    args = parser.parse_args()
    if args.live:
        try:
            live(args.minutes)
        except KeyboardInterrupt:
            pass
        except Exception as exc:
            sys.exit(f"Escucha interrumpida ({type(exc).__name__}).")
    else:
        print("SIMULACIÓN LOCAL | sin conexión")
        simulate()
