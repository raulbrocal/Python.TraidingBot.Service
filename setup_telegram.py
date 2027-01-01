"""Interactive, one-time Telegram login. Never imports the trading service."""
import asyncio
import re
import sys
from getpass import getpass
from pathlib import Path


def new_session_path(root: Path) -> Path:
    target = root / "trading_bot_session.session"
    if target.exists() or target.is_symlink():
        raise FileExistsError("Ya existe una sesion local. Revisa la cuenta antes de continuar.")
    return target


async def setup(root: Path) -> None:
    target = new_session_path(root)
    from dotenv import dotenv_values
    from telethon import TelegramClient
    from telethon.errors import SessionPasswordNeededError

    config = dotenv_values(root / ".env", interpolate=False)
    api_id = config.get("TELEGRAM_API_ID") or ""
    api_hash = config.get("TELEGRAM_API_HASH") or ""
    if not api_id.isdecimal() or not re.fullmatch(r"[a-fA-F0-9]{32}", api_hash):
        raise ValueError("Revisa la configuracion local de Telegram.")
    phone = getpass("Telefono con prefijo internacional (oculto): ").strip()
    if not re.fullmatch(r"\+[1-9]\d{6,14}", phone):
        raise ValueError("Formato de telefono no valido.")
    draft = root / "login_pending.session"
    if draft.exists() or draft.is_symlink():
        raise FileExistsError("Hay un inicio incompleto. Revisa login_pending.session.")
    client = TelegramClient(str(draft), int(api_id), api_hash)
    try:
        await client.connect()
        await client.send_code_request(phone)
        try:
            await client.sign_in(phone, getpass("Codigo de Telegram (oculto): ").strip())
        except SessionPasswordNeededError:
            await client.sign_in(password=getpass("Clave de dos pasos (oculta): "))
        if not await client.is_user_authorized():
            raise RuntimeError("Sin autorizacion")
    finally:
        await client.disconnect()
    draft.rename(new_session_path(root))
    print("Sesion creada. No se ha iniciado el bot.")


if __name__ == "__main__":
    if not sys.stdin.isatty():
        sys.exit("Usa una terminal local interactiva.")
    try:
        asyncio.run(setup(Path(__file__).resolve().parent))
    except (FileExistsError, ValueError) as exc:
        sys.exit(str(exc) if isinstance(exc, FileExistsError) else "Revisa los datos locales de Telegram.")
    except Exception as exc:
        sys.exit(f"Error de acceso ({type(exc).__name__}). Revisa la sesion local antes de reintentar.")
