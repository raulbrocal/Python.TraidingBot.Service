"""Trading window and restartable end-of-day reconciliation."""
from datetime import datetime, time
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import asyncio
import logging
import math
import os
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)


class Hours:
    def __init__(self, config=None):
        env = os.environ if config is None else config
        self.zone = ZoneInfo(env.get("TRADING_TIMEZONE", "Europe/Madrid"))
        self.start = time.fromisoformat(env.get("TRADING_START", "08:00"))
        self.end = time.fromisoformat(env.get("TRADING_END", "20:00"))
        self.days = {"MON TUE WED THU FRI".split().index(x.strip())
                     for x in env.get("TRADING_DAYS", "MON,TUE,WED,THU,FRI").split(",")}
        self.pips = int(env.get("END_OF_DAY_TP_PIPS", "200"))
        if self.start >= self.end or self.pips <= 0:
            raise ValueError("Horario o TP no valido")

    def now(self):
        return datetime.now(self.zone)

    def active(self, instant):
        local = instant.astimezone(self.zone)
        return local.weekday() in self.days and self.start <= local.time() < self.end

    def accepts(self, day, sent=None):
        now = self.now()
        return (self.active(now) and now.date().isoformat() == day and
                (sent is None or (self.active(sent) and sent.astimezone(self.zone).date() == now.date())))


def decision(p, info, tick, pips):
    """None means verified protection. Never loosen an existing BE stop."""
    side = 1 if p.type == 0 else -1
    protected = p.sl > 0 and side * (p.sl - p.price_open) >= 0
    if protected and p.tp:
        return None
    if not all(math.isfinite(x) for x in (p.profit, tick.bid, tick.ask, p.price_open,
                                           p.sl, p.tp)) or not 0 < tick.bid <= tick.ask:
        raise ValueError("Datos de mercado invalidos")
    if not protected and p.profit <= 0:
        return ("close", p.volume)

    def level(distance):
        step = Decimal(str(info.trade_tick_size))
        value = Decimal(str(p.price_open)) + side * Decimal(str(distance))
        rounding = ROUND_CEILING if side == 1 else ROUND_FLOOR
        return round(float((value / step).to_integral_value(rounding=rounding) * step), info.digits)

    market = tick.bid if side == 1 else tick.ask
    limit = max(info.trade_stops_level, info.trade_freeze_level) * info.point
    sl = p.sl if protected else level(max(info.spread + 5, 20) * info.point)
    if not protected and side * (market - sl) <= limit + 1e-9:
        return ("close", p.volume)
    tp = p.tp or level(Decimal(pips) / 10)
    if side * (tp - market) <= limit + 1e-9:
        if not protected and not p.tp:
            return ("modify", sl, 0.0)
        raise RuntimeError("TP alcanzado o demasiado cercano. Revision requerida")
    return ("modify", sl, tp)


class Closing:
    def __init__(self, service, hours):
        self.service = service
        self.strategy = service.strategy
        self.ex = self.strategy.executor
        self.db = service.journal.db
        self.hours = hours

    def pending(self):
        row = self.db.execute("SELECT day FROM trading_days WHERE completed=0 ORDER BY day LIMIT 1").fetchone()
        return row[0] if row else None

    def begin(self, day):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO trading_days(day) VALUES(?)", (day,))
        return self.pending() == day

    def record(self, day, ticket, action, status):
        with self.db:
            self.db.execute("INSERT INTO closing_events(day,ticket,action,status) VALUES(?,?,?,?)",
                            (day, ticket, action, status))

    def plan(self, pos):
        if pos.tp and pos.sl and (pos.sl - pos.price_open) * (1 if pos.type == 0 else -1) >= 0:
            return None
        info = self.ex.get_symbol_info(pos.symbol)
        tick = self.ex.get_tick(pos.symbol)
        if not info or not tick or abs(self.hours.now().timestamp() - tick.time) > 60:
            raise RuntimeError("Sin cotizacion reciente")
        return decision(pos, info, tick, self.hours.pips)

    def process(self, day, pending, ticket):
        item = next((p for p in self.strategy._owned(pending) if p.ticket == ticket), None)
        if item is None:
            return
        if pending and item.type not in (2, 3):
            raise RuntimeError("Orden pendiente inesperada")
        plan = ("cancel",) if pending else self.plan(item)
        if not plan:
            return
        action, *args = plan
        self.record(day, ticket, action, "intent")
        method = {"cancel": self.ex.cancel_pending_order, "close": self.ex.close_position,
                  "modify": self.ex.modify_position}[action]
        result = method(ticket, *args)
        if (action == "modify" and not result and getattr(self.ex, "invalid_stops", False)
                and args[0] != item.sl):
            # Distinguish an invalid new TP from an unusable break-even stop.
            current = next((p for p in self.strategy._owned() if p.ticket == ticket), None)
            if current and current.sl == item.sl and current.tp == item.tp:
                self.record(day, ticket, action, "invalid_stops")
                if args[1] != current.tp:
                    self.record(day, ticket, "protect_only", "intent")
                    self.ex.modify_position(ticket, args[0], current.tp)
                current = next((p for p in self.strategy._owned() if p.ticket == ticket), None)
                if (self.ex.invalid_stops and current and current.sl == item.sl
                        and current.tp == item.tp):
                    self.record(day, ticket, "close", "intent")
                    action = "close"
                    self.ex.close_position(ticket, current.volume)
        after = next((p for p in self.strategy._owned(pending) if p.ticket == ticket), None)
        ok = after is None or (action == "modify" and (after.sl, after.tp) == tuple(args))
        self.record(day, ticket, action, "confirmed" if ok else "unconfirmed")

    def attempt(self, day):
        if self.pending() != day:
            return self.pending() is None
        self.service.reconcile()
        for pending in (True, False):
            for item in self.strategy._owned(pending):
                try:
                    self.process(day, pending, item.ticket)
                except Exception:
                    log.exception("Cierre pendiente para ticket %s", item.ticket)
        account, rows = self.service._observe()
        if any(r[2] == "pending" or not r[6] or not r[7] or
               (r[6]-r[5]) * (1 if r[3] == 0 else -1) < 0 for r in rows):
            return False
        self.strategy.at_be = True
        self.service.journal.snapshot(self.strategy.export_state(), rows, account, "end_of_day")
        with self.db:
            self.db.execute("UPDATE trading_days SET completed=1 WHERE day=?", (day,))
        return True


async def finish(closing, day, notify):
    for attempt in range(3):
        try:
            if closing.attempt(day):
                rows = closing.db.execute(
                    "SELECT action,count(*) FROM closing_events WHERE day=? AND status='confirmed' GROUP BY action",
                    (day,))
                summary = ", ".join(f"{r[0]}={r[1]}" for r in rows) or "sin cambios confirmados"
                await notify(f"Cierre verificado {day}: {summary}. Sin LIMIT. Posiciones restantes protegidas.")
                return True
        except Exception:
            log.exception("No se pudo verificar el cierre")
        if attempt < 2:
            await asyncio.sleep(5)
    msg = f"CRITICO: cierre pendiente {day}. Entradas bloqueadas. Revisar MT5."
    log.critical(msg)
    await notify(msg)
    return False


async def run_session(service, hours, client, notify, register):
    closing = Closing(service, hours)
    pending = closing.pending()
    if pending and not hours.accepts(pending):
        if not await finish(closing, pending, notify):
            return False
    now = hours.now()
    day = now.date().isoformat()
    if not hours.active(now):
        return True
    if not closing.begin(day):
        return True
    service.reconcile(startup=True)
    while hours.accepts(day):
        try:
            await asyncio.wait_for(client.connect(), timeout=10)
            if not await asyncio.wait_for(client.is_user_authorized(), timeout=10):
                raise RuntimeError("Sesion no autorizada")
            if not hours.accepts(day):
                break
            register(service, day)
            await notify("Bot DEMO iniciado.")
            while hours.accepts(day) and client.is_connected():
                await asyncio.sleep(1)
        except Exception:
            log.exception("Telegram no disponible")
        finally:
            register(None, None)
        if hours.accepts(day):
            await asyncio.sleep(5)
    return await finish(closing, day, notify)
