import logging
from datetime import datetime
import re
from decimal import Decimal
from math import floor, isfinite
import MetaTrader5 as mt5
from models import TradeSignal, TradeAction
from services.base_service import BaseService

logger = logging.getLogger(__name__)

# Nivel intermedio entre INFO (20) y WARNING (30): marca "hitos importantes"
# (YA, parámetros aplicados, BE, cierres) que sí quieres ver por Telegram,
# sin llegar al ruido de cada línea INFO normal (mensajes recibidos, texto
# crudo, confirmaciones por posición individual...). Los ERROR/CRITICAL de
# siempre (slippage, SL sospechoso, corrección de bloque) ya quedan por
# encima de este nivel, así que se siguen mandando igual sin tocar nada.
MILESTONE = 25
logging.addLevelName(MILESTONE, "MILESTONE")

# Minimum balance in EUR and reference volume in hundredths of a lot.
LOT_TABLE = ((200, 4), (400, 7), (700, 9), (1000, 10), (2000, 13),
             (3000, 15), (4000, 20), (5000, 25), (10000, 50))


def lot_per_leg(balance: float, info) -> float:
    if not info or not 200 <= balance <= 10000 or info.volume_step <= 0:
        return 0.0
    reference = next(value for minimum, value in reversed(LOT_TABLE) if balance >= minimum)
    step = Decimal(str(info.volume_step))
    volume = float((Decimal(reference) // (300 * step)) * step)
    return volume if info.volume_min <= volume <= info.volume_max else 0.0


class LoganGoldService(BaseService):
    def __init__(self, channel_id: int, mapper, executor, *, reference_capital: float = 1000):
        super().__init__(channel_id, executor)
        if not 200 <= reference_capital <= 10000:
            raise ValueError("REFERENCE_CAPITAL debe estar entre 200 y 10000 EUR")
        self.reference_capital = reference_capital
        self.mapper = mapper
        self.magic_number = 202611
        self.block_sl = None
        self.stop_override = None
        self.ya_id = None
        self.block_id = None
        self.last_edit = None
        self.planned = set()
        self.at_be = False

        # Diferencia maxima (en puntos de precio) que se tolera entre el SL que
        # ya tenian las posiciones y un SL nuevo llegado en un mensaje NUEVO
        # (no edicion) antes de considerarlo sospechoso. Ajustalo si ves falsos
        # positivos o si quieres ser mas estricto.
        self.max_sl_jump_points = 20.0
        # A partir de cuantos puntos de distancia entre el precio real de
        # ejecucion y el rango de entrada declarado se considera que hay un
        # error sistematico en TODO el bloque de precios (rango+SL+TPs), no
        # solo una diferencia normal. Ajustalo si ves falsos positivos.
        self.price_block_sanity_threshold = 40.0

    def export_state(self):
        return {
            "ya_id": self.ya_id, "block_id": self.block_id,
            "block_sl": self.block_sl, "stop_override": self.stop_override,
            "planned": sorted(self.planned), "at_be": self.at_be,
            "last_edit": self.last_edit.isoformat() if self.last_edit else None,
        }

    def restore_state(self, state):
        state = state or {}
        self.ya_id = state.get("ya_id")
        self.block_id = state.get("block_id")
        self.block_sl = state.get("block_sl")
        self.stop_override = state.get("stop_override")
        self.planned = set(state.get("planned", []))
        self.at_be = state.get("at_be", False)
        self.last_edit = datetime.fromisoformat(state["last_edit"]) if state.get("last_edit") else None

    def _owned(self, pending=False):
        query = self.executor.get_pending_orders if pending else self.executor.get_positions
        items = query(magic_number=self.magic_number)
        if items is None:
            raise RuntimeError("No se pudo consultar el estado de Logan en MT5")
        return [item for item in items if item.symbol == "XAUUSD" and item.magic == self.magic_number]

    async def process_message(self, message: str, is_edit: bool = False, *, message_id=None, edited_at=None):
        self.handle_message(message, is_edit, message_id=message_id, edited_at=edited_at)

    def handle_message(self, message: str, is_edit: bool = False, *, message_id=None, edited_at=None) -> None:
        text = (message or "").strip().lower()
        if not is_edit and re.match(r"^(?:todos los tps|posiciones cerradas|cerrar todo)\b", text):
            self._execute_complete_close_all()
            return
        signal = self.mapper.map_message(message)
        if not signal:
            # Record a draft without using incomplete prices to trade.
            if (not is_edit and self.ya_id is not None and message_id is not None
                    and message_id > self.ya_id and self.block_id is None
                    and re.match(r"^(?:gold|xauusd)\s+(buy|sell)\s+\d+\s*[-/]", text)):
                self.block_id = message_id
                self.logger.warning("Bloque incompleto %s, esperando edicion", message_id)
            return
        if signal.action in (TradeAction.BREAKEVEN, TradeAction.MOVE_SL):
            if self.ya_id is None and is_edit and message_id is not None:
                return
            if self.ya_id is not None and message_id is not None and message_id <= self.ya_id:
                return
            if signal.action == TradeAction.BREAKEVEN:
                self.stop_override = None
                self.at_be = True
                self._set_trades_to_breakeven()
            else:
                self._update_dynamic_sl(signal.stop_loss)
            return
        if not signal.entry_min:
            if not is_edit:
                self._open_initial(signal, message_id)
            return

        # A YA can itself be edited into a full block. Otherwise only
        # revisions of the original parameter message may affect this trade.
        if message_id is not None:
            if self.ya_id is None:
                self.logger.warning("Sin referencia YA para el mensaje %s", message_id)
                return
            if self.block_id is None:
                if message_id < self.ya_id or (message_id == self.ya_id and not is_edit):
                    return
            elif message_id != self.block_id or not is_edit:
                return
            if edited_at and self.last_edit and edited_at < self.last_edit:
                return
        self._process_signal_parameters(signal, message_id, edited_at)

    def _open_initial(self, signal: TradeSignal, message_id):
        if self.ya_id is not None and message_id is not None and message_id <= self.ya_id:
            return
        if self._owned() or self._owned(pending=True):
            self.logger.warning("YA ignorado: hay una operacion o pendiente activa")
            return
        account = self.executor.get_account_info()
        info = self.executor.get_symbol_info(signal.symbol)
        capital = min(account.balance, self.reference_capital) if account and account.currency == "EUR" else 0
        lot = lot_per_leg(capital, info)
        tick = self.executor.get_tick(signal.symbol)
        if not lot or not tick or not 0 < tick.bid <= tick.ask:
            self.logger.error("YA bloqueado: revisar saldo EUR, volumen o cotizacion")
            return
        buy = signal.action == TradeAction.BUY
        result = self.executor.send_order(
            symbol=signal.symbol, order_type=mt5.ORDER_TYPE_BUY if buy else mt5.ORDER_TYPE_SELL,
            volume=lot, price=tick.ask if buy else tick.bid, sl=0.0, tp=0.0,
            magic=self.magic_number, comment="Logan YA", is_market=True)
        if result:
            self.block_sl = self.stop_override = None
            self.ya_id = message_id
            self.block_id = self.last_edit = None
            self.planned.clear()
            self.at_be = False
            self.logger.log(MILESTONE, "YA %s %.4f sin SL hasta recibir parametros", signal.action.name, lot)

    def _reconcile_signal_with_market(self, signal: TradeSignal, reference_price: float):
        """
        A veces el analista escribe TODO el bloque de precios (rango, SL, TPs)
        con el mismo error sistemático en las centenas -- p.ej. "4493-4487"
        cuando el precio real ronda 4393: sobran 100 puntos en TODOS los
        números del mensaje, no solo en uno. _sanitize_tp corrige TPs sueltos
        comparándolos contra el precio; esto es lo mismo pero a nivel de
        bloque entero, usando como referencia un precio que SÍ sabemos que es
        correcto: el precio real de apertura de las posiciones ya abiertas
        por el "ya".

        Deliberadamente NO se dispara por "el rango es ancho" (eso ya lo
        probamos hace unos mensajes y daba falsos positivos con rangos anchos
        legítimos), sino por "el precio real queda FUERA del rango declarado,
        y no por poco". Si el precio real cae dentro del rango (por ancho que
        sea), no se toca nada.
        """
        if signal.entry_min <= 0.0 or signal.entry_max <= 0.0 or reference_price <= 0.0:
            return

        if reference_price < signal.entry_min:
            raw_offset = signal.entry_min - reference_price
        elif reference_price > signal.entry_max:
            raw_offset = signal.entry_max - reference_price
        else:
            return  # el precio real cae DENTRO del rango declarado -> nada que corregir

        if abs(raw_offset) < self.price_block_sanity_threshold:
            return  # se sale del rango pero por poco, dentro de lo normal

        offset = round(raw_offset / 50.0) * 50.0
        if offset == 0.0:
            return

        self.logger.error(
            f"⚠️ CORRECCIÓN AUTOMÁTICA DE BLOQUE DE PRECIOS: el rango declarado "
            f"({signal.entry_min}-{signal.entry_max}) está a {abs(raw_offset):.1f} puntos del "
            f"precio real de ejecución ({reference_price}). Aplicando {-offset:+.0f} puntos "
            f"a rango, SL y TPs por igual."
        )
        self.logger.info(
            f"   Antes:   rango=({signal.entry_min}, {signal.entry_max}) sl={signal.stop_loss} tps={signal.take_profits}"
        )

        signal.entry_min = round(signal.entry_min - offset, 2)
        signal.entry_max = round(signal.entry_max - offset, 2)
        if signal.stop_loss > 0.0:
            signal.stop_loss = round(signal.stop_loss - offset, 2)
        signal.take_profits = [round(tp - offset, 2) for tp in signal.take_profits]

        self.logger.info(
            f"   Después: rango=({signal.entry_min}, {signal.entry_max}) sl={signal.stop_loss} tps={signal.take_profits}"
        )

    def _process_signal_parameters(self, signal: TradeSignal, message_id, edited_at):
        positions = self._owned()
        orders = self._owned(pending=True)
        buy = signal.action == TradeAction.BUY
        side = mt5.POSITION_TYPE_BUY if buy else mt5.POSITION_TYPE_SELL
        limit = mt5.ORDER_TYPE_BUY_LIMIT if buy else mt5.ORDER_TYPE_SELL_LIMIT
        active = {pos.comment: pos for pos in positions}
        pending = {order.comment: order for order in orders}
        labels = set(active) | set(pending)
        if (not positions or len(labels) != len(positions) + len(orders)
                or not labels <= {"Logan YA", "Logan B", "Logan C", "Logan D"}
                or any(pos.type != side for pos in positions)
                or any(order.type != limit for order in orders)):
            self.logger.warning("Estado incompatible con el bloque de Logan")
            return
        initial = active.get("Logan YA")
        if not self.planned and (not initial or initial.tp or len(labels) != 1):
            return
        if message_id is not None:
            self.block_id = message_id
            if edited_at:
                self.last_edit = edited_at
        reference = initial or positions[0]
        self._reconcile_signal_with_market(signal, reference.price_open)
        block_sl = signal.stop_loss
        changed = block_sl != self.block_sl
        sl = block_sl if changed or self.stop_override is None else self.stop_override
        if not isfinite(sl) or sl <= 0 or any(
                p.sl and abs(p.sl - sl) > self.max_sl_jump_points for p in positions):
            self.logger.error("SL sospechoso")
            return
        tick = self.executor.get_tick(signal.symbol)
        if not tick or not 0 < tick.bid <= tick.ask:
            self.logger.error("YA sin cotizacion para validar SL")
            return
        if self.planned and (tick.bid <= sl if buy else tick.ask >= sl):
            self.logger.error("Edicion con SL ya rebasado, se conserva la proteccion actual")
            return
        if (tick.bid <= sl if buy else tick.ask >= sl):
            self.logger.error("SL rebasado, cierre de emergencia")
            self._execute_complete_close_all()
            return
        low, high = signal.entry_min, signal.entry_max
        if not 0 < low < high or (sl >= low if buy else sl <= high):
            self.logger.error("Rango o SL incompatible con la direccion")
            return
        targets = signal.take_profits.copy()
        if len(targets) == 3:
            info = self.executor.get_symbol_info(signal.symbol)
            if info:
                targets.append(round(2 * targets[2] - targets[1], info.digits))
        ordered = all(a < b if buy else a > b for a, b in zip(targets, targets[1:]))
        if (len(targets) < 4 or not ordered or not all(isfinite(t) and t > 0 for t in targets)
                or (targets[1] <= high if buy else targets[1] >= low)
                or (targets[-1] <= tick.ask if buy else targets[-1] >= tick.bid)):
            self.logger.error("Objetivos invalidos, no se sustituyen los TP existentes")
            if initial and not initial.tp and not initial.sl:
                if not self.executor.modify_position_sl(initial.ticket, sl):
                    self.logger.error("Fallo al proteger YA")
            return

        levels = (high if buy else low, floor((low + high) / 2), low if buy else high)
        plan = {f"Logan {label}": (level, target) for label, level, target
                in zip("BCD", levels, targets[1:-1])}
        if any(not low <= level <= high for level, _ in plan.values()):
            self.logger.error("Nivel calculado fuera de rango")
            return

        # A TP-only edit must not undo an intervening BE or separate SL instruction.
        def requested_stop(item):
            if self.at_be and not changed and self.stop_override is None:
                return item.sl or sl
            return sl

        for name in sorted(active, key=lambda key: key != "Logan YA"):
            pos = active[name]
            target = targets[-1] if name == "Logan YA" else plan.get(name, (None, pos.tp))[1]
            stop = requested_stop(pos)
            if (stop, target) == (pos.sl, pos.tp):
                continue
            if (target <= max(tick.ask, pos.price_open) if buy
                    else target >= min(tick.bid, pos.price_open)):
                self.logger.error("TP incompatible con posicion %s", pos.ticket)
                return
            if not self.executor.modify_position(pos.ticket, sl=stop, tp=target):
                self.logger.error("Error modificando posicion %s, se detiene el plan", pos.ticket)
                return

        for name, order in pending.items():
            if self.at_be or name not in plan:
                if not self.executor.cancel_pending_order(order.ticket):
                    self.logger.error("Fallo cancelando %s", order.ticket)
                    return
                continue
            level, target = plan[name]
            stop = requested_stop(order)
            if (level, stop, target) == (order.price_open, order.sl, order.tp):
                continue
            if (stop >= level if buy else stop <= level):
                self.logger.error("SL incompatible con nueva entrada %s", name)
                return
            crossed = tick.ask <= level if buy else tick.bid >= level
            if crossed and level != order.price_open:
                if not self.executor.cancel_pending_order(order.ticket):
                    self.logger.error("Cancelacion sin confirmar para %s", name)
                    return
                remaining = self._owned(pending=True)
                current = self._owned()
                if (any(item.comment == name for item in remaining + current)
                        or not any(item.ticket == reference.ticket for item in current)
                        or order.volume_current != order.volume_initial):
                    self.logger.error("Cambio de estado durante cancelacion de %s", name)
                    return
                if not self._place_leg(signal, buy, level, target, order.volume_current,
                                       name[-1], stop=stop):
                    self.logger.error("No se pudo sustituir %s", name)
                    return
                continue
            if not self.executor.modify_pending_order(order, level, stop, target):
                self.logger.error("Fallo modificando pendiente %s", order.ticket)
                return

        self.block_sl = block_sl
        if changed:
            self.stop_override = sl
        if self.at_be or not initial:
            return
        for name, (level, target) in plan.items():
            if name in labels or name in self.planned:
                continue
            # Reserve before sending. A timeout does not imply non-execution.
            self.planned.add(name)
            if not self._place_leg(signal, buy, level, target, initial.volume, name[-1], stop=sl):
                self.logger.error("Se interrumpe el plan en la entrada %s", name)
                return

    def _place_leg(self, signal, buy, level, target, volume, label, stop=None):
        stop = stop if stop is not None else signal.stop_loss
        tick = self.executor.get_tick(signal.symbol)
        if not tick or not 0 < tick.bid <= tick.ask:
            return False
        price = tick.ask if buy else tick.bid
        if not (stop < tick.bid <= tick.ask < target if buy
                else target < tick.bid <= tick.ask < stop):
            return False
        market = price <= level if buy else price >= level
        if buy:
            kind = mt5.ORDER_TYPE_BUY if market else mt5.ORDER_TYPE_BUY_LIMIT
        else:
            kind = mt5.ORDER_TYPE_SELL if market else mt5.ORDER_TYPE_SELL_LIMIT
        return self.executor.send_order(
            symbol=signal.symbol, order_type=kind, volume=volume,
            price=price if market else level, sl=stop, tp=target,
            magic=self.magic_number, comment=f"Logan {label}", is_market=market)

    def _update_dynamic_sl(self, raw_sl: float):
        positions = self._owned()
        if not positions: return

        reference_price = positions[0].price_open
        final_sl = raw_sl

        # Inteligencia para precios abreviados
        if raw_sl < 1000:
            str_ref = str(int(reference_price))
            str_raw = str(int(raw_sl))
            prefix = str_ref[:-len(str_raw)]
            final_sl = float(prefix + str(raw_sl))

        orders = self._owned(pending=True)
        tick = self.executor.get_tick("XAUUSD")
        buy = positions[0].type == mt5.POSITION_TYPE_BUY
        limit = mt5.ORDER_TYPE_BUY_LIMIT if buy else mt5.ORDER_TYPE_SELL_LIMIT
        if (not tick or not 0 < tick.bid <= tick.ask or not isfinite(final_sl)
                or raw_sl <= 0 or (final_sl >= tick.bid if buy else final_sl <= tick.ask)
                or any(p.type != positions[0].type for p in positions)
                or any(o.type != limit or (final_sl >= o.price_open if buy
                                          else final_sl <= o.price_open) for o in orders)
                or any(p.sl and abs(p.sl - final_sl) > self.max_sl_jump_points
                       for p in positions + orders)):
            self.logger.error("SL incompatible con la operacion: %s", final_sl)
            return
        self.stop_override = final_sl
        for pos in positions:
            if pos.sl != final_sl and not self.executor.modify_position_sl(pos.ticket, final_sl):
                self.logger.error("Fallo al ajustar SL de posicion %s", pos.ticket)
        for order in orders:
            if order.sl != final_sl and not self.executor.modify_pending_order(
                    order, order.price_open, final_sl, order.tp):
                self.logger.error("Fallo al ajustar SL de pendiente %s", order.ticket)

    def _set_trades_to_breakeven(self):
        # 1. Proteger las posiciones activas pasándolas a Breakeven
        positions = self._owned()
        for pos in positions:
            si = self.executor.get_symbol_info(pos.symbol)
            if not si: continue

            offset = max(si.spread + 5, 20) * si.point
            new_sl = round(pos.price_open + offset, si.digits) if pos.type == mt5.POSITION_TYPE_BUY else round(pos.price_open - offset, si.digits)
            
            if (pos.type == mt5.POSITION_TYPE_BUY and pos.sl < new_sl) or (pos.type == mt5.POSITION_TYPE_SELL and (pos.sl > new_sl or pos.sl == 0.0)):
                if not self.executor.modify_position_sl(pos.ticket, new_sl):
                    self.logger.error("Fallo BE ticket %s", pos.ticket)
                    continue
                self.logger.info(f"✅ SL de Ticket #{pos.ticket} blindado en {new_sl}")

        # 2. Cancelar cualquier orden Limit pendiente (ya no son válidas)
        pending = self._owned(pending=True)
        if pending:
            self.logger.info(f"🗑️ Operación asegurada en BE. Cancelando {len(pending)} órdenes Limit pendientes...")
            for order in pending:
                if not self.executor.cancel_pending_order(order.ticket):
                    self.logger.error("Fallo cancelando %s", order.ticket)

    def _execute_complete_close_all(self):
        positions = self._owned()
        for pos in (positions or []):
            if not self.executor.close_position(pos.ticket, pos.volume):
                self.logger.error("Fallo al cerrar %s", pos.ticket)
            
        pending = self._owned(pending=True)
        for order in (pending or []):
            if not self.executor.cancel_pending_order(order.ticket):
                self.logger.error("Fallo al cancelar %s", order.ticket)
