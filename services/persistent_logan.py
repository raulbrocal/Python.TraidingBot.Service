"""Journal each Telegram delivery around synchronous, non-replayable MT5 calls."""
import logging
from functools import partial
from datetime import timezone

from database.journal import Journal


log = logging.getLogger(__name__)


class PersistentLogan:
    def __init__(self, strategy, journal: Journal):
        self.strategy = strategy
        self.journal = journal

    def _observe(self):
        account = self.strategy.executor.get_account_info()
        if not account or (account.server, account.login) != self.journal.key[:2]:
            raise RuntimeError("Cuenta MT5 no disponible o distinta de la configurada")
        rows = []
        # Read pending first. Reject an ambiguous snapshot if a fill happens between reads.
        for pending in (True, False):
            for item in self.strategy._owned(pending):
                rows.append((item.ticket, item.comment, "pending" if pending else "position",
                             item.type, item.volume_current if pending else item.volume,
                             item.price_open, item.sl, item.tp))
        if len({r[1] for r in rows}) != len(rows):
            raise RuntimeError("Tramos duplicados en MT5, revisar antes de continuar")
        return account, rows

    def reconcile(self, startup=False):
        account, rows = self._observe()
        state = self.journal.latest()
        observed = {(row[0], row[1]) for row in rows}
        if observed and (not state or not observed <= self.journal.tickets()):
            raise RuntimeError("Tickets sin vinculo confirmado con SQLite. Revisar MT5")
        if self.journal.interrupted():
            if rows:
                raise RuntimeError("Operacion interrumpida con exposicion. Revisar MT5 antes de reanudar")
            log.error("Operacion interrumpida sin tickets activos. No se repite el mensaje")
        if startup or self.journal.interrupted():
            self.journal.archive_interrupted()
        self.strategy.restore_state(state)
        if startup or (state and not rows):
            self.journal.snapshot(self.strategy.export_state(), rows, account,
                                  "startup" if startup else "closed")
        if not rows:
            self.strategy.restore_state(None)
        elif startup and any(not row[6] for row in rows):
            log.critical("Hay operaciones de Logan sin SL tras recuperar el estado")

    async def process_message(self, message, is_edit=False, *, message_id, edited_at=None):
        self.handle_message(message, is_edit, message_id=message_id, edited_at=edited_at)

    def handle_message(self, message, is_edit=False, *, message_id, edited_at=None):
        revision = edited_at.astimezone(timezone.utc).isoformat() if edited_at else ""
        version = self.journal.receive(message_id, is_edit, revision, message or "")
        if version is None:
            return
        if self.journal.stale(message_id, is_edit, revision):
            self.journal.mark(version, "stale")
            return
        try:
            self.reconcile()
        except Exception:
            self.journal.mark(version, "blocked")
            raise

        # Durable intent first. Never retry a message after an ambiguous broker result.
        self.journal.mark(version, "processing")
        executor = self.strategy.executor
        executor.request_handler = partial(self.journal.submit, version)
        try:
            self.strategy.handle_message(message, is_edit, message_id=message_id, edited_at=edited_at)
        finally:
            executor.request_handler = None
        account, rows = self._observe()
        if rows and self.strategy.ya_id is None:
            raise RuntimeError("Orden sin confirmar. Revisar MT5")
        self.journal.snapshot(self.strategy.export_state(), rows, account, "message", version)
