"""One capture -> OCR -> payment run, on a worker thread, logged step by step and saved as JSON next to the PNG."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage

from . import ocr
from .config import Settings
from .payment import APPROVED, DECLINED, ERROR, JCC, PARTIAL, TERMINALS, UNKNOWN, PaymentResult, create_terminal
from .jcc import SIM_LABELS, charged_and_tip

READING = "reading"
PAYING = "paying"
READ = "read"  # OCR only, payment turned off
NO_AMOUNT = "no_amount"
ZERO = "zero"
FINISHED = {READ, NO_AMOUNT, ZERO, APPROVED, DECLINED, ERROR, PARTIAL, UNKNOWN}
PAYMENT_STATUSES = {PAYING, APPROVED, DECLINED, ERROR, PARTIAL, UNKNOWN}
MAX_AMOUNT = Decimal("99999.99")  # JCC's limit
# Log every variant read when more than the usual two were needed.
AGREEING_LOG_THRESHOLD = 2


def format_amount(amount: Decimal | None, currency: str = "") -> str:
    if amount is None:
        return "-"
    text = format(amount, ",.2f")
    return f"{currency} {text}".strip()


@dataclass
class Transaction:
    id: str
    image: str
    source: str
    area: str
    currency: str
    label: str
    payment: bool
    started: datetime = field(default_factory=datetime.now)
    status: str = READING
    message: str = ""
    ocr_lines: list[str] = field(default_factory=list)
    ocr_ms: int = 0
    ocr_reads: list = field(default_factory=list)
    amount: Decimal | None = None
    amount_text: str = ""
    terminal: str = ""
    terminal_kind: str = ""
    auth_code: str = ""
    terminal_reference: str = ""
    response_code: str = ""
    system_id: str = ""
    payment_details: dict = field(default_factory=dict)
    charged: Decimal | None = None  # what the terminal charged, including any tip
    tip: Decimal | None = None
    screen_title: str = ""
    instruction: str = ""
    rechecks: list = field(default_factory=list)
    payment_ms: int = 0
    finished: datetime | None = None
    dismissed: datetime | None = None
    closed_by: str = ""  # "operator" (tapped) or "auto" (success screen timed out)
    tap_point: str = ""
    tap_method: str = ""
    tap_error: str = ""
    tap_target: str = ""

    @property
    def done(self) -> bool:
        return self.status in FINISHED

    @property
    def amount_display(self) -> str:
        return format_amount(self.amount, self.currency)

    @property
    def tip_display(self) -> str:
        """'+ tip EUR 1.50 = EUR 8.50', or empty when there is no tip."""
        if not self.tip:
            return ""
        return f"+ tip {format_amount(self.tip, self.currency)} = {format_amount(self.charged, self.currency)}"

    @property
    def json_path(self) -> Path:
        return Path(self.image).with_suffix(".json")

    def to_json(self) -> dict:
        def stamp(value: datetime | None) -> str | None:
            return value.isoformat(timespec="milliseconds") if value else None

        return {
            "id": self.id,
            "status": self.status,
            "message": self.message,
            "source": self.source,
            "image": self.image,
            "area": self.area,
            "started": stamp(self.started),
            "finished": stamp(self.finished),
            "dismissed": stamp(self.dismissed),
            "closed_by": self.closed_by or None,
            "auto_tap": {"point": self.tap_point, "method": self.tap_method, "program": self.tap_target or None,
                         "error": self.tap_error or None}
            if self.tap_point else None,
            "ocr": {
                "label": self.label,
                "lines": self.ocr_lines,
                "amount_text": self.amount_text,
                "ms": self.ocr_ms,
                "reads": [{"variant": n, "text": t, "amount": a} for n, t, a in self.ocr_reads],
            },
            "amount": str(self.amount) if self.amount is not None else None,
            "currency": self.currency,
            "payment": {
                "requested": self.payment and self.status in PAYMENT_STATUSES and bool(self.terminal),
                "terminal": self.terminal,
                "auth_code": self.auth_code,
                "terminal_reference": self.terminal_reference,
                "response_code": self.response_code or None,
                "system_id": self.system_id or None,
                "charged": str(self.charged) if self.charged is not None else None,
                "tip": str(self.tip) if self.tip is not None else None,
                "operator_message": " ".join(p for p in (self.screen_title, self.instruction) if p) or None,
                "details": self.payment_details or None,
                "rechecks": self.rechecks or None,
                "ms": self.payment_ms,
            },
        }

    @property
    def can_recheck(self) -> bool:
        """An unclear JCC payment that JCC can be asked about again."""
        return self.status == UNKNOWN and self.terminal_kind == JCC and bool(self.terminal_reference)


class TransactionRunner(QObject):
    """Emits `changed(tx)` at each step and `finished(tx)` once; both arrive on the GUI thread."""

    changed = Signal(object)
    finished = Signal(object)
    rechecked = Signal(object)

    def start(self, image: str, source: str, area: str, settings: Settings) -> Transaction:
        tx = Transaction(
            id=Path(image).stem,
            image=image,
            source=source,
            area=area,
            currency=settings.currency.strip().upper(),
            label=settings.amount_label,
            payment=settings.payment_enabled,
        )
        threading.Thread(target=self._run, args=(tx, settings), name=f"tx-{tx.id}", daemon=True).start()
        return tx

    def recheck(self, tx: Transaction, settings: Settings) -> None:
        """Ask JCC again about an unclear payment; emits `rechecked(tx)` when done."""
        threading.Thread(target=self._recheck, args=(tx, settings), name=f"recheck-{tx.id}", daemon=True).start()

    def _recheck(self, tx: Transaction, settings: Settings) -> None:
        from .jcc import JccClient

        _log(tx, "checking the payment again with JCC (transaction %s)", tx.terminal_reference)
        try:
            outcome = JccClient(settings.jcc_config()).wait(tx.terminal_reference, tx.system_id, limit=8)
        except Exception as exc:  # noqa: BLE001
            outcome = None
            _log(tx, "re-check failed: %s", exc)
        if outcome is not None:
            tx.rechecks.append({"at": datetime.now().isoformat(timespec="seconds"), "result": outcome.kind,
                                "message": outcome.message})
            if outcome.kind != UNKNOWN:
                self._apply(tx, PaymentResult(outcome.kind, outcome.message, outcome.auth_code,
                                              outcome.transaction_id or tx.terminal_reference, outcome.response_code,
                                              outcome.system_id or tx.system_id, outcome.details, outcome.title,
                                              outcome.instruction))
            _log(tx, "re-check: %s (%s)", outcome.kind.upper(), outcome.message)
        _save(tx)
        self.rechecked.emit(tx)

    def dismiss(self, tx: Transaction, by: str = "operator") -> None:
        tx.dismissed = datetime.now()
        tx.closed_by = by
        seconds = (tx.dismissed - (tx.finished or tx.started)).total_seconds()
        if by == "auto":
            _log(tx, "result screen closed automatically after %.1f s", seconds)
        else:
            _log(tx, "result screen closed by the operator after %.1f s", seconds)
        _save(tx)

    def record_tap(self, tx: Transaction, point: str, method: str, error: str = "", target: str = "") -> None:
        tx.tap_point, tx.tap_method, tx.tap_error, tx.tap_target = point, method, error, target
        if error:
            logging.error("TX %s: tapping the POS button at %s failed: %s", tx.id, point, error)
        else:
            _log(tx, "tapped the POS button at %s in %s (%s)", point, target or "?", method)
        _save(tx)

    def _run(self, tx: Transaction, settings: Settings) -> None:
        try:
            self._process(tx, settings)
        except Exception as exc:  # noqa: BLE001 - a broken step must never leave the screen locked
            logging.exception("Transaction %s failed unexpectedly", tx.id)
            # Once the payment was sent, an exception doesn't mean it failed.
            tx.status = UNKNOWN if tx.status == PAYING else ERROR
            tx.message = f"Unexpected error: {exc}"
        tx.finished = datetime.now()
        _log(tx, "finished: %s%s", tx.status, f" ({tx.message})" if tx.message else "")
        _save(tx)
        self.finished.emit(tx)

    def _process(self, tx: Transaction, settings: Settings) -> None:
        _log(tx, "started (source: %s, area: %s, image: %s)", tx.source, tx.area, tx.image)
        self.changed.emit(tx)
        try:
            result = ocr.recognize(QImage(tx.image), tx.label)
        except ocr.OcrError as exc:
            tx.status, tx.message = NO_AMOUNT, str(exc)
            return
        tx.ocr_lines, tx.ocr_ms, tx.amount, tx.amount_text = result.lines, result.ms, result.amount, result.amount_text
        tx.ocr_reads = result.reads
        _log(tx, "OCR read %r in %d ms (%d of %d image variants)", result.text, result.ms, len(result.reads),
             len(ocr.VARIANTS))
        if len(result.reads) > AGREEING_LOG_THRESHOLD or tx.amount is None:
            for name, text, found in result.reads:
                _log(tx, "  OCR %s: %r -> %s", name, text, found)
        if tx.amount is None:
            found = result.text or "no text"
            tx.status = NO_AMOUNT
            tx.message = f"No clear amount after \u201c{tx.label}\u201d: {result.reason} (read: {found})"
            return
        _log(tx, "amount %s (from %r)", tx.amount_display, tx.amount_text)
        if not tx.payment:
            tx.status, tx.message = READ, "Payment is turned off; amount recorded only"
            return
        if tx.amount <= 0:
            tx.status, tx.message = ZERO, f"{tx.label} is {tx.amount_display}; nothing to charge"
            return
        if tx.amount > MAX_AMOUNT:
            tx.status, tx.message = ERROR, f"{tx.amount_display} is more than a card payment allows ({MAX_AMOUNT})"
            return

        terminal = create_terminal(settings)
        tx.terminal_kind = settings.terminal
        tx.terminal = TERMINALS.get(settings.terminal, terminal.name)
        if settings.terminal == JCC:
            config = settings.jcc_config()
            tx.terminal += f" {config.terminal_id}" + (f" [test: {SIM_LABELS.get(config.simulate, config.simulate)}]"
                                                         if config.simulate else "")
        tx.status = PAYING
        _log(tx, "payment request %s sent to %s", tx.amount_display, tx.terminal)
        self.changed.emit(tx)
        started = time.perf_counter()
        payment = terminal.charge(tx.amount, tx.currency, tx.id)
        tx.payment_ms = round((time.perf_counter() - started) * 1000)
        self._apply(tx, payment)
        _log(tx, "payment %s in %d ms (code %s, auth code %s, reference %s, systemId %s): %s", payment.status.upper(),
             tx.payment_ms, payment.response_code or "-", payment.auth_code or "-",
             payment.terminal_reference or "-", payment.system_id or "-", payment.message)
        if tx.tip:
            _log(tx, "customer added a tip of %s on the terminal (charged %s)", format_amount(tx.tip, tx.currency),
                 format_amount(tx.charged, tx.currency))
        if payment.details.get("amount_mismatch"):
            logging.warning("TX %s: amount mismatch: %s", tx.id, payment.details["amount_mismatch"])

    @staticmethod
    def _apply(tx: Transaction, payment: PaymentResult) -> None:
        tx.status, tx.message = payment.status, payment.message
        tx.auth_code, tx.terminal_reference = payment.auth_code, payment.terminal_reference
        tx.response_code, tx.system_id = payment.response_code, payment.system_id
        tx.payment_details = payment.details
        tx.charged, tx.tip = charged_and_tip(payment.status, payment.details, tx.amount)
        tx.screen_title, tx.instruction = payment.title, payment.instruction


def _log(tx: Transaction, message: str, *args) -> None:
    logging.info("TX %s: " + message, tx.id, *args)


def _save(tx: Transaction) -> None:
    path = tx.json_path
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(tx.to_json(), indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        logging.error("TX %s: could not save %s: %s", tx.id, path, exc)
        tmp.unlink(missing_ok=True)
