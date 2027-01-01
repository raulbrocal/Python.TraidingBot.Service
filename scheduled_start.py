"""Scheduled entry point. Outside hours only a recorded unfinished day may run."""
from contextlib import closing
from pathlib import Path
import sqlite3
import subprocess
import sys

from database.journal import DEFAULT_DB
from services.session_hours import Hours


def required(hours, db):
    if hours.active(hours.now()):
        return True
    if not db.is_file():
        return False
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='trading_days'").fetchone():
            return False
        return bool(con.execute("SELECT 1 FROM trading_days WHERE completed=0").fetchone())


if __name__ == "__main__":
    from dotenv import load_dotenv
    root = Path(__file__).resolve().parent
    load_dotenv(root / ".env")
    if required(Hours(), DEFAULT_DB):
        sys.exit(subprocess.call(["cmd.exe", "/d", "/c", "arrancar_bot.bat"], cwd=root))
