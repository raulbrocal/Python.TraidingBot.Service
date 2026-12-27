import re
from abc import ABC, abstractmethod
from models import TradeSignal, TradeAction

class BaseMapper(ABC):
    @abstractmethod
    def map_message(self, message: str) -> TradeSignal | None:
        """Contrato obligatorio para parsear mensajes de canales específicos."""
        pass


class LoganGoldMapper(BaseMapper):
    BE_EXCEPTION_PHRASES = [
        "en tp1 muevo sl a be",
        "me he equivocado al poner sl en be y lo acabo de poner",
    ]

    def map_message(self, message: str) -> TradeSignal | None:
        if not message:
            return None

        msg_lower = message.lower().strip()

        immediate = re.fullmatch(r"gold\s+(buy|sell)\s+ya[\W_]*", msg_lower)
        if immediate:
            return TradeSignal(TradeAction[immediate[1].upper()], "XAUUSD", raw_message=message)

        block = re.match(r"^(?:gold|xauusd)\s+(buy|sell)\b", msg_lower)
        if block:
            action = TradeAction[block[1].upper()]
            try:
                symbol = "XAUUSD"

                # Rango (Soporta comas, puntos, guiones y barras. Ej: 4019.3 - 4024 o 4115/20)
                range_match = re.search(r'(\d+(?:[\.,]\d+)?)\s*(?:-|\/)\s*(\d+(?:[\.,]\d+)?)', msg_lower)
                if range_match:
                    e1_str = range_match.group(1).replace(',', '.')
                    e2_str = range_match.group(2).replace(',', '.')
                    
                    e1 = float(e1_str)
                    
                    # Inteligencia para precios abreviados (Ej: "4115" y "20" -> reconstruye a "4120")
                    if len(e2_str) < len(e1_str.split('.')[0]) and '.' not in e2_str:
                        prefix = e1_str[:len(e1_str.split('.')[0]) - len(e2_str)]
                        e2 = float(prefix + e2_str)
                    else:
                        e2 = float(e2_str)
                        
                    entry_min, entry_max = min(e1, e2), max(e1, e2)
                else:
                    entry_min = entry_max = 0.0

                # Stop Loss (Soporta falta de ":" y comas. Ej: "SL 4000" o "SL: 4000,5")
                sl_match = re.search(r'sl\s*[:\s]*(\d+(?:[\.,]\d+)?)', msg_lower, re.I)
                sl = float(sl_match.group(1).replace(',', '.')) if sl_match else 0.0

                if not range_match or not sl:
                    return None
                tps = []
                for chunk in re.split(r"\btp", msg_lower)[1:]:
                    if re.match(r"\s*(?:\d+\s*)?:?\s*abierto\b", chunk):
                        continue
                    target = re.match(r"\s*(?:(\d{1,2})\s*[:\s]\s*)?:?\s*(\d{3,}(?:[.,]\d+)?)", chunk)
                    if not target or (target[1] and int(target[1]) != len(tps) + 1):
                        tps = []
                        break
                    tps.append(float(target[2].replace(',', '.')))

                return TradeSignal(
                    action=action,
                    symbol=symbol,
                    entry_min=entry_min,
                    entry_max=entry_max,
                    stop_loss=sl,
                    take_profits=tps,
                    raw_message=message
                )
            except Exception:
                return None

        normalized = re.sub(r"tp\s+(\d)", r"tp\1", msg_lower)
        if any(phrase in normalized for phrase in self.BE_EXCEPTION_PHRASES):
            return None
        hit = re.match(r"^tp2\b(?:\s+hit\b|\s*[\u2705+]|[\W_]*$)", normalized)
        be = re.search(r"\b(?:be|b/e|break\s*even)\b", normalized)
        if be and re.search(r"\b(?:no|sin|si|cuando|luego|despu[e\u00e9]s)\b", normalized[:be.start()]):
            return None
        if hit or be:
            return TradeSignal(TradeAction.BREAKEVEN, "XAUUSD", raw_message=message)

        move_sl_match = re.match(
            r"(?:(?:movemos|muevo|muevan|mueve|mover|ajustamos|subimos|bajamos)\s+(?:el\s+)?)?"
            r"sl\b\s*(?:a|en|:)?\s*(\d+(?:[.,]\d+)?)\b", msg_lower)
        if move_sl_match:
            raw_sl = float(move_sl_match.group(1).replace(',', '.'))
            return TradeSignal(
                action=TradeAction.MOVE_SL,
                symbol="XAUUSD",
                stop_loss=raw_sl,
                raw_message=message
            )

        return None