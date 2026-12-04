"""System tray app: keeps the capture service resident; each capture reads the amount and takes the payment."""

from __future__ import annotations

import argparse
import base64
import logging
import os
import signal
import sys
import threading
import time
from dataclasses import asdict
from decimal import Decimal
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QCloseEvent, QColor, QDesktopServices, QIcon, QImage, QKeySequence, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QKeySequenceEdit,
    QLabel,
    QLineEdit,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import APP_NAME, CLI_EXE_NAME, COMPANY, CREDITS, EXE_NAME, __version__, build_info, config, default_logs_dir, ipc, pipe_name
from .capture import CaptureError, capture_png
from .config import (
    DEFAULT_AMOUNT_LABEL,
    DEFAULT_FILE_NAME,
    DEFAULT_HOTKEY_CAPTURE,
    DEFAULT_HOTKEY_SELECT,
    DEFAULT_HOTKEY_TAP,
    DEFAULT_JCC_URL,
    SECRET_FIELDS,
    Area,
)
from .jcc import JccClient
from .admin import PasswordGate, hash_password
from .history import (OpenTips, add_cashout, clean_history, clean_logs, format_size, load_cashouts, load_transactions,
                      open_tips, update_record_after_recheck, usage)
from .secrets_store import protect
from .hotkeys import HotkeyManager, display
from .ocr import OcrError, recognize
from .ocr import warm_up as ocr_warm_up
from .overlay import FAILURE, SUCCESS, WARNING, PaymentScreen
from .payment import APPROVED, DECLINED, ERROR, JCC, PARTIAL, SIMULATED, TERMINALS, UNKNOWN
from .selector import AreaHighlight, AreaSelector, PointHighlight, PointPicker
from .service import BusyError, CaptureService
from .tap import TAP_METHODS, TapError, parse_point, tap
from .elevation import is_elevated, relaunch_elevated, set_startup_task, startup_task_exists, window_owner_at
from .transaction import NO_AMOUNT, PAYING, READ, ZERO, Transaction, TransactionRunner, format_amount
from .updater import Release, UpdateChecker, UpdateDownloader, can_self_update, is_newer, run_installer

COORD_LIMIT = 100_000
CAPTURE, SELECT, PICK = "Capture now", "Select area", "Pick POS button"
# Wait after the payment screen closes before tapping, so the tap reaches the POS and not the closing cover.
TAP_DELAY_MS = 200
UNLOCK_MINUTES = 10
PORTABLE = QKeySequence.SequenceFormat.PortableText
LOG_NAME = "activity.log"

STATUS_COLORS = {
    APPROVED: "#2e7d32", DECLINED: "#c62828", ERROR: "#c62828", NO_AMOUNT: "#ef6c00", ZERO: "#ef6c00", READ: "#1565c0",
    PARTIAL: "#ef6c00", UNKNOWN: "#ef6c00",
}
STATUS_TEXT = {
    APPROVED: "Approved", DECLINED: "Declined", ERROR: "Failed", NO_AMOUNT: "Amount not read", ZERO: "Nothing to pay",
    READ: "Amount read (payment off)", PAYING: "Processing payment...", PARTIAL: "Partially paid",
    UNKNOWN: "Payment status unknown",
}
JCC_LANGUAGES = {"en": "English", "el": "Ελληνικά (Greek)"}
JCC_SIMULATE = {"": "Off: use the real terminal", "A": "Always approve (no terminal)", "D": "Always decline (no terminal)",
                "R": "Random: 80% approve, 20% decline (no terminal)"}

# Pages anyone can open; the others need the settings password.
OPEN_PAGES = {0, 1}
NO_ACTIVE_TERMINALS = ("Login OK, but JCC has no active terminal for this App Id right now. Turn the terminal on, "
                       "make sure it is connected (network) and in Cloud ECR mode, then try again; or ask JCC to "
                       "activate the terminal for this App Id. You can also type the Terminal Id by hand.")
HISTORY_COLUMNS = ["Time", "Amount", "Tip", "Result", "Code", "Auth code", "Reference", "Source", "Details"]
HISTORY_RESULT_COLUMN = HISTORY_COLUMNS.index("Result")
HISTORY_MONEY_COLUMNS = {HISTORY_COLUMNS.index("Amount"), HISTORY_COLUMNS.index("Tip")}
HISTORY_FILTERS = {"all": "All", "approved": "Approved", "failed": "Declined or failed",
                   "attention": "Partial or unknown", "other": "Not charged (no amount, 0.00, payment off)"}
HISTORY_FILTER_STATUSES = {"all": None, "approved": {APPROVED}, "failed": {DECLINED, ERROR},
                           "attention": {PARTIAL, UNKNOWN}, "other": {NO_AMOUNT, ZERO, READ}}


def _decimal_totals(totals: dict | None) -> dict[str, Decimal]:
    out = {}
    for currency, value in (totals or {}).items():
        try:
            out[currency] = Decimal(value)
        except ArithmeticError:
            pass
    return out


def _money_text(totals: dict[str, Decimal]) -> str:
    """'EUR 3.50' (one line per currency), or the zero amount when empty."""
    return ", ".join(format_amount(v, c) for c, v in totals.items()) or "0.00"


def _time_text(stamp: str | None) -> str:
    return (stamp or "").replace("T", " ")[:16]


def _record_money(record: dict, key: str) -> Decimal | None:
    value = record.get(key) if key == "amount" else (record.get("payment") or {}).get(key)
    try:
        return Decimal(value) if value else None
    except ArithmeticError:
        return None


def _history_values(record: dict) -> list[str]:
    payment = record.get("payment") or {}
    started = (record.get("started") or "").replace("T", " ")[:19]
    currency = record.get("currency") or ""
    amount = _record_money(record, "amount")
    tip = _record_money(record, "tip")
    return [
        started,
        format_amount(amount, currency) if amount is not None else "-",
        format_amount(tip, currency) if tip else "",
        STATUS_TEXT.get(record.get("status"), record.get("status") or "?"),
        payment.get("response_code") or "",
        payment.get("auth_code") or "",
        payment.get("system_id") or "",
        record.get("source") or "",
        payment.get("operator_message") or record.get("message") or "",
    ]


def _history_details(record: dict) -> str:
    payment = record.get("payment") or {}
    details = payment.get("details") or {}
    ocr = record.get("ocr") or {}
    currency = record.get("currency") or ""
    time_text, amount, tip, result = _history_values(record)[:4]
    lines = [
        f"{result}   {amount}",
        f"Time:            {time_text}   (source: {record.get('source') or ''})",
    ]
    if tip:
        lines.append(f"Tip:             {tip}   (charged {format_amount(_record_money(record, 'charged'), currency)})")
    terminal_amounts = [f"{k} {details[k]}" for k in ("finalAmount", "modifiedAmount", "netAmount") if details.get(k)]
    if terminal_amounts:
        lines.append(f"Terminal amounts: {', '.join(terminal_amounts)} (cents)")
    if payment.get("operator_message"):
        lines.append(f"Shown to staff:  {payment['operator_message']}")
    if record.get("message"):
        lines.append(f"Details:         {record['message']}")
    if payment.get("terminal"):
        lines.append(f"Terminal:        {payment['terminal']}")
    for label, value in (("Response code", payment.get("response_code")), ("Auth code", payment.get("auth_code")),
                         ("Reference", payment.get("system_id")), ("JCC transaction", payment.get("terminal_reference")),
                         ("Receipt no.", details.get("receiptNo")), ("Batch no.", details.get("batchNo")),
                         ("RRN", details.get("rrnFinancialAuthorization")), ("Card", " ".join(
                             p for p in (details.get("cardProduct"), f"****{details['accountNumber']}"
                                         if details.get("accountNumber") else "") if p))):
        if value:
            lines.append(f"{label + ':':<17}{value}")
    if record.get("closed_by"):
        lines.append(f"Screen closed:   {record['closed_by']} at {(record.get('dismissed') or '').replace('T', ' ')[:19]}")
    tap = record.get("auto_tap") or {}
    if tap:
        lines.append(f"POS button:      {'failed: ' + tap['error'] if tap.get('error') else 'pressed'} at {tap.get('point')}")
    for check in payment.get("rechecks") or []:
        lines.append(f"Re-checked:      {check.get('at', '').replace('T', ' ')}: {check.get('result')} ({check.get('message')})")
    lines.append(f"OCR read:        {' | '.join(ocr.get('lines') or []) or '-'}  (label {ocr.get('label')!r}, "
                 f"{ocr.get('ms', 0)} ms)")
    lines.append(f"Screenshot:      {record.get('image')}")
    if details.get("transactionReceiptTicket"):
        lines += ["", "Card terminal receipt:", details["transactionReceiptTicket"].rstrip()]
    return "\n".join(lines)

STYLE = """
#nav { border: none; background: palette(alternate-base); font-size: 11pt; padding: 6px; outline: 0; }
#nav::item { padding: 9px 14px; border-radius: 4px; }
#nav::item:selected { background: palette(highlight); color: palette(highlighted-text); }
#pageTitle { font-size: 16pt; font-weight: bold; }
#statusTitle { font-size: 18pt; font-weight: bold; }
#amount { font-size: 20pt; font-weight: bold; }
QPushButton#primary { background: #1e88e5; color: white; font-weight: bold; font-size: 11pt;
                      padding: 10px 26px; border: none; border-radius: 4px; }
QPushButton#primary:hover { background: #1976d2; }
QPushButton#primary:pressed { background: #1565c0; }
QPushButton#big { font-size: 11pt; padding: 9px 18px; }
"""


def _hint(text: str) -> QLabel:
    label = QLabel(text)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setStyleSheet("color: #888;")
    return label


def _row(*widgets, stretch: bool = True) -> QHBoxLayout:
    row = QHBoxLayout()
    for widget in widgets:
        row.addWidget(widget)
    if stretch:
        row.addStretch(1)
    return row


def make_icon(active: bool) -> QIcon:
    """Screenshot-style icon: four corner brackets around a filled area."""
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    p = QPainter(pixmap)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    color = QColor("#1e88e5") if active else QColor("#9e9e9e")
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(color.lighter(150))
    p.drawRoundedRect(14, 14, 36, 36, 4, 4)
    pen = QPen(color, 7)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    for x, y, dx, dy in ((6, 6, 1, 1), (58, 6, -1, 1), (6, 58, 1, -1), (58, 58, -1, -1)):
        p.drawLine(x, y, x + 14 * dx, y)
        p.drawLine(x, y, x, y + 14 * dy)
    p.end()
    return QIcon(pixmap)


class LogEmitter(QObject):
    message = Signal(str)


class QtLogHandler(logging.Handler):
    def __init__(self, emitter: LogEmitter) -> None:
        super().__init__()
        self.emitter = emitter

    def emit(self, record: logging.LogRecord) -> None:
        self.emitter.message.emit(self.format(record))


def setup_file_logging() -> Path | None:
    """Detailed activity log in <app>/logs/activity.log, a new file each day, kept for 90 days."""
    folder = default_logs_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        handler = TimedRotatingFileHandler(folder / LOG_NAME, when="midnight", backupCount=90, encoding="utf-8")
    except OSError as exc:
        logging.warning("Could not open the log file in %s: %s", folder, exc)
        return None
    handler.setFormatter(logging.Formatter("%(asctime)s.%(msecs)03d %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    logging.getLogger().addHandler(handler)
    return folder / LOG_NAME


class MainWindow(QMainWindow):
    _background_done = Signal(object, object)  # callback, result of _run_in_background

    def __init__(self, log_emitter: LogEmitter, log_file: Path | None = None) -> None:
        super().__init__()
        self._background_done.connect(lambda callback, result: callback(result))
        self.setWindowTitle(f"{APP_NAME} {__version__}" + (" (Administrator)" if is_elevated() else ""))
        self.resize(900, 640)
        self.log_file = log_file
        self.settings = config.load()
        self._saved = asdict(self.settings)
        self.service = CaptureService(self.settings, self)
        self.hotkeys = HotkeyManager(self)
        self.hotkeys.triggered.connect(self._on_hotkey)
        self.runner = TransactionRunner(self)
        self.runner.changed.connect(self._on_tx_changed)
        self.runner.finished.connect(self._on_tx_finished)
        self.runner.rechecked.connect(self._on_tx_rechecked)
        self.screen_cover = PaymentScreen(self)
        self.screen_cover.dismissed.connect(self._on_result_dismissed)
        self.current_tx: Transaction | None = None
        self._tap_problem = ""
        self.gate = PasswordGate()
        self._unlocked = False
        self._lock_timer = QTimer(self, singleShot=True, interval=UNLOCK_MINUTES * 60 * 1000)
        self._lock_timer.timeout.connect(self.lock_settings)
        self.last_tx: Transaction | None = None
        self.last_path: str | None = None
        self._selector: AreaSelector | None = None
        self._picker: PointPicker | None = None
        self._service_started = False
        self._loading = False
        self._tray_hint_shown = False
        self._tray_click = self.open_last
        self._update_silent = False
        self._icon_on, self._icon_off = make_icon(True), make_icon(False)
        self.setWindowIcon(self._icon_on)
        self.update_checker = UpdateChecker(self)
        self.update_checker.finished.connect(self._on_update_checked)
        self._save_timer = QTimer(self, singleShot=True, interval=400)
        self._save_timer.timeout.connect(self._save_settings)
        self._http_timer = QTimer(self, singleShot=True, interval=800)
        self._http_timer.timeout.connect(self._restart_http)

        self.setStyleSheet(STYLE)
        self._build_ui()
        self._build_tray()
        self._load_settings()
        self.refresh_tips()
        log_emitter.message.connect(self.log_view.appendPlainText)
        logging.info("%s %s (%s) started", APP_NAME, __version__, build_info()[0])
        if self.log_file:
            logging.info("Activity log: %s", self.log_file)

        self.service.captured.connect(self._on_captured)
        self.service.failed.connect(self._on_failed)
        self.service.command.connect(self._on_command)
        QApplication.instance().focusChanged.connect(self._on_focus_changed)

    # -- UI -------------------------------------------------------------------

    def _build_ui(self) -> None:
        file_menu = self.menuBar().addMenu("&File")
        file_menu.addAction("Capture now", lambda: self.capture_now("menu"), "Ctrl+Shift+S")
        file_menu.addAction("Select area...", self.select_area)
        file_menu.addAction("Open screenshots folder", self.open_folder)
        file_menu.addAction("Open activity log", self.open_log)
        file_menu.addSeparator()
        file_menu.addAction("Quit", self.request_quit)
        help_menu = self.menuBar().addMenu("&Help")
        help_menu.addAction("Check for updates...", lambda: self.check_for_updates(silent=False))
        help_menu.addAction("About", self.show_about)

        self.nav = QListWidget()
        self.nav.setObjectName("nav")
        self.nav.setFixedWidth(180)
        self.pages = QStackedWidget()
        for name, page in (
            ("Home", self._build_home_page()),
            ("Transactions", self._build_transactions_page()),
            ("Capture", self._build_capture_page()),
            ("Payment", self._build_payment_page()),
            ("Shortcuts", self._build_shortcuts_page()),
            ("Service", self._build_service_page()),
            ("Activity log", self._build_log_page()),
        ):
            self.nav.addItem(name)
            self.pages.addWidget(page)
        self.nav.currentRowChanged.connect(self._on_nav)
        self.nav.setCurrentRow(0)

        central = QWidget()
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.nav)
        layout.addWidget(self.pages, 1)
        self.setCentralWidget(central)
        self.statusBar().showMessage(CREDITS)

    def _page(self, title: str, subtitle: str = "") -> tuple[QScrollArea, QVBoxLayout]:
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(24, 18, 24, 18)
        heading = QLabel(title)
        heading.setObjectName("pageTitle")
        layout.addWidget(heading)
        if subtitle:
            layout.addWidget(_hint(subtitle))
        layout.addSpacing(6)
        # Scroll instead of squashing the controls on small or highly scaled screens.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(content)
        return scroll, layout

    def _build_transactions_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(24, 18, 24, 18)
        heading = QLabel("Transactions")
        heading.setObjectName("pageTitle")
        layout.addWidget(heading)
        layout.addWidget(_hint("Every capture with its amount and payment result, newest first. "
                               "Select one to see the details."))

        self.tx_filter = QComboBox()
        for key, name in HISTORY_FILTERS.items():
            self.tx_filter.addItem(name, key)
        self.tx_filter.currentIndexChanged.connect(self._fill_history)
        self.tx_search = QLineEdit()
        self.tx_search.setPlaceholderText("Search amount, code, reference, auth code...")
        self.tx_search.setClearButtonEnabled(True)
        self.tx_search.textChanged.connect(self._fill_history)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh_history)
        top = QHBoxLayout()
        top.addWidget(QLabel("Show:"))
        top.addWidget(self.tx_filter)
        top.addWidget(self.tx_search, 1)
        top.addWidget(refresh)
        layout.addLayout(top)
        self.tx_summary = QLabel()
        self.tx_summary.setStyleSheet("font-weight: bold;")
        layout.addWidget(self.tx_summary)

        self.history_table = QTableWidget(0, len(HISTORY_COLUMNS))
        self.history_table.setHorizontalHeaderLabels(HISTORY_COLUMNS)
        self.history_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.history_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.history_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.setAlternatingRowColors(True)
        header = self.history_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(len(HISTORY_COLUMNS) - 1, QHeaderView.ResizeMode.Stretch)
        self.history_table.itemSelectionChanged.connect(self._show_history_details)
        self.history_table.doubleClicked.connect(lambda _: self._open_history_file("image"))

        self.history_details = QPlainTextEdit()
        self.history_details.setReadOnly(True)
        self.history_details.setPlaceholderText("Select a transaction to see its details.")
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.history_table)
        splitter.addWidget(self.history_details)
        splitter.setSizes([380, 220])
        layout.addWidget(splitter, 1)

        self.history_open_image = QPushButton("Open screenshot")
        self.history_open_image.clicked.connect(lambda: self._open_history_file("image"))
        self.history_open_json = QPushButton("Open details (.json)")
        self.history_open_json.clicked.connect(lambda: self._open_history_file("_json"))
        self.history_recheck = QPushButton("Check payment again")
        self.history_recheck.setToolTip("Ask JCC how this payment ended")
        self.history_recheck.clicked.connect(self._recheck_history)
        folder = QPushButton("Screenshots folder")
        folder.clicked.connect(self.open_folder)
        layout.addLayout(_row(self.history_open_image, self.history_open_json, self.history_recheck, folder))
        self._history: list[dict] = []
        self._history_shown: list[dict] = []
        self._update_history_buttons()
        return page

    def refresh_history(self) -> None:
        self._history = load_transactions(self.settings.screenshots_dir())
        self._fill_history()
        self.refresh_tips(self._history)

    def refresh_tips(self, records: list[dict] | None = None) -> OpenTips | None:
        folder = self.settings.screenshots_dir()
        try:
            tips = open_tips(load_transactions(folder) if records is None else records, load_cashouts(folder))
        except OSError as exc:
            logging.error("Tips: %s", exc)
            self.tips_total.setText("?")
            self.tips_count.setText(str(exc))
            self.cashout_button.setEnabled(False)
            return None
        self._open_tips = tips
        self.tips_total.setText(_money_text(tips.totals or {self.settings.currency: Decimal("0")}))
        self.tips_count.setText(f"{len(tips.ids)} card payment(s)" + (f" since {_time_text(tips.since)}"
                                                                     if tips.since else ""))
        try:
            last = load_cashouts(folder)[-1] if tips.since else None
        except OSError:
            last = None
        self.tips_last.setText(f"{_money_text(_decimal_totals(last.get('totals')))} on {_time_text(last.get('at'))}"
                               if last else "never")
        self.cashout_button.setEnabled(bool(tips.ids))
        return tips

    def cash_out_tips(self) -> None:
        if self.service.busy:
            QMessageBox.information(self, APP_NAME, "Finish the current transaction first.")
            return
        tips = self.refresh_tips()
        if tips is None:
            return
        if not tips.ids:
            QMessageBox.information(self, APP_NAME, "There are no tips to cash out.")
            return
        amount = _money_text(tips.totals)
        since = f" since {_time_text(tips.since)}" if tips.since else ""
        first = QMessageBox.question(
            self, "Cash out tips", f"Cash out {amount} in tips from {len(tips.ids)} card payment(s){since}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if first != QMessageBox.StandardButton.Yes:
            return
        box = QMessageBox(QMessageBox.Icon.Warning, "Confirm cash-out",
                          f"Please confirm again.\n\nHand over {amount} in cash. The tips total goes back to 0 "
                          "and this cannot be undone.", parent=self)
        confirm = box.addButton(f"Yes, cash out {amount}", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.exec()
        if box.clickedButton() is not confirm:
            return
        try:
            entry = add_cashout(self.settings.screenshots_dir(), tips)
        except OSError as exc:
            logging.error("Tips: cash-out could not be saved: %s", exc)
            QMessageBox.warning(self, APP_NAME, f"The cash-out could not be saved; nothing was changed.\n\n{exc}")
            return
        logging.info("Tips cashed out: %s from %d card payment(s) (transactions %s)", amount, entry["count"],
                     ", ".join(str(i) for i in tips.ids))
        self.refresh_tips()
        QMessageBox.information(self, APP_NAME, f"Tips cashed out: {amount}.")

    def _fill_history(self) -> None:
        if not hasattr(self, "history_table"):
            return
        wanted = HISTORY_FILTER_STATUSES[self.tx_filter.currentData() or "all"]
        needle = self.tx_search.text().strip().lower()
        selected = self._selected_history()
        rows = []
        for record in self._history:
            if wanted is not None and record.get("status") not in wanted:
                continue
            values = _history_values(record)
            if needle and needle not in " ".join(values).lower():
                continue
            rows.append((record, values))
        self._history_shown = [r for r, _ in rows]

        table = self.history_table
        table.setUpdatesEnabled(False)
        table.setRowCount(len(rows))
        for row, (record, values) in enumerate(rows):
            color = QColor(STATUS_COLORS.get(record.get("status"), "#888"))
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == HISTORY_RESULT_COLUMN:
                    item.setForeground(color)
                    font = item.font()
                    font.setBold(True)
                    item.setFont(font)
                if column in HISTORY_MONEY_COLUMNS:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                table.setItem(row, column, item)
        table.setUpdatesEnabled(True)

        approved = [r for r, _ in rows if r.get("status") == APPROVED]
        totals: dict[str, Decimal] = {}
        tips: dict[str, Decimal] = {}
        for record in approved:
            currency = record.get("currency") or ""
            totals[currency] = totals.get(currency, Decimal("0")) + (_record_money(record, "amount") or 0)
            tip = _record_money(record, "tip")
            if tip:
                tips[currency] = tips.get(currency, Decimal("0")) + tip
        total_text = ", ".join(format_amount(v, c) for c, v in totals.items()) or "-"
        tip_text = (f"   \u00b7   tips {', '.join(format_amount(v, c) for c, v in tips.items())}" if tips else "")
        self.tx_summary.setText(f"{len(rows)} transaction(s) shown   \u00b7   {len(approved)} approved   \u00b7   "
                                f"approved total {total_text}{tip_text}")
        if selected is not None and selected in self._history_shown:
            table.selectRow(self._history_shown.index(selected))
        else:
            self.history_details.clear()
        self._update_history_buttons()

    def _selected_history(self) -> dict | None:
        rows = self.history_table.selectionModel().selectedRows() if hasattr(self, "history_table") else []
        if not rows or rows[0].row() >= len(self._history_shown):
            return None
        return self._history_shown[rows[0].row()]

    def _show_history_details(self) -> None:
        record = self._selected_history()
        self._update_history_buttons()
        if record is None:
            self.history_details.clear()
            return
        self.history_details.setPlainText(_history_details(record))

    def _update_history_buttons(self) -> None:
        record = self._selected_history()
        self.history_open_image.setEnabled(bool(record and Path(record.get("image") or "").exists()))
        self.history_open_json.setEnabled(record is not None)
        payment = (record or {}).get("payment") or {}
        can_recheck = bool(record and record.get("status") == UNKNOWN and payment.get("terminal_reference")
                           and "JCC" in (payment.get("terminal") or ""))
        self.history_recheck.setVisible(can_recheck)

    def _open_history_file(self, key: str) -> None:
        record = self._selected_history()
        if record and record.get(key) and Path(record[key]).exists():
            self._open_path(record[key])

    def _recheck_history(self) -> None:
        record = self._selected_history()
        if record is None:
            return
        payment = record.get("payment") or {}
        reference, system_id = payment.get("terminal_reference"), payment.get("system_id") or ""
        self.history_recheck.setEnabled(False)
        self.history_recheck.setText("Checking...")
        logging.info("TX %s: checking the payment again with JCC from Transactions (transaction %s)",
                     record.get("id"), reference)
        config = self.settings.jcc_config()

        def done(outcome) -> None:
            self.history_recheck.setEnabled(True)
            self.history_recheck.setText("Check payment again")
            if isinstance(outcome, Exception):
                logging.error("TX %s: re-check failed: %s", record.get("id"), outcome)
                QMessageBox.warning(self, APP_NAME, f"Could not check the payment.\n\n{outcome}")
                return
            update_record_after_recheck(Path(record["_json"]), outcome)
            logging.info("TX %s: re-check: %s (%s)", record.get("id"), outcome.kind.upper(), outcome.message)
            self.refresh_history()
            if outcome.kind != UNKNOWN:
                QMessageBox.information(self, APP_NAME, f"{STATUS_TEXT.get(outcome.kind, outcome.kind)}: "
                                                        f"{outcome.title}\n\n{outcome.message}\n\nThe POS button is not "
                                                        "pressed automatically after a re-check; finish the sale on "
                                                        "the POS.")
            else:
                QMessageBox.information(self, APP_NAME, f"Still no clear answer from JCC.\n\n{outcome.message}")

        self._run_in_background(lambda: JccClient(config).wait(reference, system_id, limit=8), done)

    def _build_home_page(self) -> QWidget:
        page, layout = self._page("Home")
        self.status_title = QLabel()
        self.status_title.setObjectName("statusTitle")
        self.status_detail = QLabel()
        self.status_detail.setStyleSheet("font-size: 11pt;")
        layout.addWidget(self.status_title)
        layout.addWidget(self.status_detail)
        self.problem_label = QLabel()
        self.problem_label.setWordWrap(True)
        self.problem_label.setStyleSheet("color: #c62828; font-size: 11pt;")
        self.problem_button = QPushButton("Restart as administrator")
        self.problem_button.clicked.connect(self.restart_as_admin)
        layout.addWidget(self.problem_label)
        layout.addLayout(_row(self.problem_button))
        layout.addSpacing(10)

        capture = QPushButton("Capture now")
        capture.setObjectName("primary")
        capture.clicked.connect(lambda: self.capture_now("button"))
        select = QPushButton("Select area...")
        select.setObjectName("big")
        select.clicked.connect(self.select_area)
        show = QPushButton("Show area")
        show.setObjectName("big")
        show.clicked.connect(self.show_area)
        layout.addLayout(_row(capture, select, show))
        layout.addSpacing(14)

        box = QGroupBox("Last transaction")
        grid = QGridLayout(box)
        grid.setColumnStretch(1, 1)
        self.tx_amount = QLabel("-")
        self.tx_amount.setObjectName("amount")
        self.tx_status = QLabel("No transaction yet")
        self.tx_status.setStyleSheet("font-size: 12pt; font-weight: bold;")
        self.tx_time = QLabel("-")
        self.tx_source = QLabel("-")
        self.tx_read = QLabel("-")
        self.tx_message = QLabel("-")
        self.tx_auth = QLabel("-")
        self.tx_code = QLabel("-")
        for label in (self.tx_read, self.tx_message, self.tx_time, self.tx_auth, self.tx_code):
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            label.setWordWrap(True)
        rows = (("Amount", self.tx_amount), ("Status", self.tx_status), ("Time", self.tx_time),
                ("Source", self.tx_source), ("Read by OCR", self.tx_read), ("Details", self.tx_message),
                ("Auth code", self.tx_auth), ("Terminal code", self.tx_code))
        for row, (name, widget) in enumerate(rows):
            caption = QLabel(name + ":")
            caption.setStyleSheet("color: #888;")
            grid.addWidget(caption, row, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(widget, row, 1)
        self.open_last_button = QPushButton("Open screenshot")
        self.open_last_button.clicked.connect(self.open_last)
        self.open_json_button = QPushButton("Open details (.json)")
        self.open_json_button.clicked.connect(self.open_last_json)
        self.recheck_button = QPushButton("Check payment again")
        self.recheck_button.setToolTip("Ask JCC again how this payment ended")
        self.recheck_button.clicked.connect(self.recheck_payment)
        self.recheck_button.setVisible(False)
        folder = QPushButton("Screenshots folder")
        folder.clicked.connect(self.open_folder)
        grid.addLayout(_row(self.open_last_button, self.open_json_button, self.recheck_button, folder), len(rows), 0, 1, 2)
        self.open_last_button.setEnabled(False)
        self.open_json_button.setEnabled(False)
        layout.addWidget(box)

        tips_box = QGroupBox("Tips")
        tips_grid = QGridLayout(tips_box)
        tips_grid.setColumnStretch(1, 1)
        self.tips_total = QLabel("-")
        self.tips_total.setObjectName("amount")
        self.tips_count = QLabel("-")
        self.tips_last = QLabel("-")
        for row, (name, widget) in enumerate((("Not cashed out", self.tips_total), ("From", self.tips_count),
                                              ("Last cash-out", self.tips_last))):
            caption = QLabel(name + ":")
            caption.setStyleSheet("color: #888;")
            tips_grid.addWidget(caption, row, 0, Qt.AlignmentFlag.AlignTop)
            tips_grid.addWidget(widget, row, 1)
        self.cashout_button = QPushButton("Cash out tips...")
        self.cashout_button.setObjectName("big")
        self.cashout_button.setToolTip("Pay the tips to the staff in cash and start counting again from 0")
        self.cashout_button.clicked.connect(self.cash_out_tips)
        tips_grid.addLayout(_row(self.cashout_button), 3, 0, 1, 2)
        layout.addWidget(tips_box)
        self._open_tips = OpenTips({}, [])
        layout.addStretch(1)
        return page

    def _build_capture_page(self) -> QWidget:
        page, layout = self._page("Capture", "The screen area to capture and where the screenshots are saved.")

        area_box = QGroupBox("Capture area (physical pixels)")
        area_layout = QVBoxLayout(area_box)
        self.area_label = QLabel()
        self.area_label.setStyleSheet("font-size: 11pt; font-weight: bold;")
        area_layout.addWidget(self.area_label)
        coords = QHBoxLayout()
        self.x_spin, self.y_spin, self.w_spin, self.h_spin = (QSpinBox() for _ in range(4))
        for label, spin, minimum in (("X", self.x_spin, -COORD_LIMIT), ("Y", self.y_spin, -COORD_LIMIT),
                                     ("Width", self.w_spin, 0), ("Height", self.h_spin, 0)):
            spin.setRange(minimum, COORD_LIMIT)
            spin.valueChanged.connect(self._on_area_edited)
            coords.addWidget(QLabel(label))
            coords.addWidget(spin, 1)
        area_layout.addLayout(coords)
        select = QPushButton("Select area...")
        select.clicked.connect(self.select_area)
        show = QPushButton("Show area")
        show.clicked.connect(self.show_area)
        area_layout.addLayout(_row(select, show))
        layout.addWidget(area_box)

        output_box = QGroupBox("Screenshots")
        form = QFormLayout(output_box)
        self.folder_edit = QLineEdit()
        self.folder_edit.setPlaceholderText(str(config.Settings().screenshots_dir()))
        self.folder_edit.textChanged.connect(self._schedule_save)
        browse = QPushButton("Browse...")
        browse.clicked.connect(self._browse_folder)
        open_folder = QPushButton("Open")
        open_folder.clicked.connect(self.open_folder)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder_edit, 1)
        folder_row.addWidget(browse)
        folder_row.addWidget(open_folder)
        form.addRow("Folder:", folder_row)
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText(DEFAULT_FILE_NAME)
        self.name_edit.textChanged.connect(self._schedule_save)
        form.addRow("File name:", self.name_edit)
        form.addRow("", _hint("Placeholders: {timestamp}, {date}, {time}.\n"
                              "A .json file with the amount and payment result is saved next to each screenshot."))
        self.clipboard_check = QCheckBox("Also copy the screenshot to the clipboard")
        self.clipboard_check.toggled.connect(self._schedule_save)
        self.notify_check = QCheckBox("Show a tray notification after each capture")
        self.notify_check.toggled.connect(self._schedule_save)
        form.addRow("", self.clipboard_check)
        form.addRow("", self.notify_check)
        layout.addWidget(output_box)
        layout.addStretch(1)
        return page

    def _build_jcc_box(self) -> QGroupBox:
        self.jcc_box = QGroupBox("JCC in-store terminal (Cloud ECR)")
        form = QFormLayout(self.jcc_box)
        self.jcc_url_edit = QLineEdit()
        self.jcc_url_edit.setPlaceholderText(DEFAULT_JCC_URL)
        self.jcc_url_edit.textChanged.connect(self._schedule_save)
        form.addRow("JCC address:", self.jcc_url_edit)
        form.addRow("", _hint("Leave empty for JCC's test environment. JCC gives the production address."))
        self.jcc_app_id_edit = QLineEdit()
        self.jcc_app_id_edit.setMaximumWidth(160)
        self.jcc_app_id_edit.textChanged.connect(self._schedule_save)
        form.addRow("App Id:", _row(self.jcc_app_id_edit))
        self.jcc_secret_edit = QLineEdit()
        self.jcc_secret_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.jcc_secret_edit.setMinimumWidth(300)
        self.jcc_secret_edit.editingFinished.connect(self._save_jcc_secret)
        clear_secret = QPushButton("Remove")
        clear_secret.clicked.connect(self._clear_jcc_secret)
        form.addRow("App secret:", _row(self.jcc_secret_edit, clear_secret))
        self.jcc_secret_hint = _hint("")
        form.addRow("", self.jcc_secret_hint)
        self.jcc_terminal_combo = QComboBox()
        self.jcc_terminal_combo.setEditable(True)
        self.jcc_terminal_combo.setMinimumWidth(170)
        self.jcc_terminal_combo.lineEdit().setMaxLength(12)
        self.jcc_terminal_combo.currentTextChanged.connect(self._schedule_save)
        load = QPushButton("Load terminals")
        load.clicked.connect(self.load_jcc_terminals)
        form.addRow("Terminal Id:", _row(self.jcc_terminal_combo, load))
        self.jcc_language_combo = QComboBox()
        for key, name in JCC_LANGUAGES.items():
            self.jcc_language_combo.addItem(name, key)
        self.jcc_language_combo.currentIndexChanged.connect(self._schedule_save)
        form.addRow("Terminal language:", _row(self.jcc_language_combo))
        self.jcc_receipt_check = QCheckBox("The card terminal prints its receipt")
        self.jcc_receipt_check.toggled.connect(self._schedule_save)
        form.addRow("", self.jcc_receipt_check)
        self.jcc_sim_combo = QComboBox()
        for key, name in JCC_SIMULATE.items():
            self.jcc_sim_combo.addItem(name, key)
        self.jcc_sim_combo.currentIndexChanged.connect(self._schedule_save)
        form.addRow("Test mode:", _row(self.jcc_sim_combo))
        form.addRow("", _hint("Test mode only works on JCC's test environment: JCC answers by itself and the\n"
                              "terminal is not used, to try the approved and declined screens."))
        test = QPushButton("Test connection")
        test.clicked.connect(self.test_jcc_connection)
        self.jcc_status = QLabel()
        self.jcc_status.setWordWrap(True)
        self.jcc_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow("", _row(test))
        form.addRow("", self.jcc_status)
        return self.jcc_box

    def _jcc_secret_set(self) -> bool:
        return bool(self.settings.jcc_app_secret)

    def _save_jcc_secret(self) -> None:
        text = self.jcc_secret_edit.text().strip()
        if not text:
            return
        try:
            base64.b64decode(text, validate=True)
        except ValueError:
            QMessageBox.warning(self, APP_NAME, "The App secret should be the base64 text JCC gave you.")
            return
        try:
            self.settings.jcc_app_secret = protect(text)
        except OSError as exc:
            QMessageBox.warning(self, APP_NAME, f"Could not store the App secret.\n\n{exc}")
            return
        self.jcc_secret_edit.clear()
        logging.info("JCC App secret saved (encrypted for this Windows user)")
        self._schedule_save()

    def _clear_jcc_secret(self) -> None:
        self.jcc_secret_edit.clear()
        if not self.settings.jcc_app_secret:
            return
        if QMessageBox.question(self, APP_NAME, "Remove the saved JCC App secret?\n\n"
                                "Card payments will stop working until it is entered again.") \
                != QMessageBox.StandardButton.Yes:
            return
        self.settings.jcc_app_secret = ""
        logging.info("JCC App secret removed")
        self._schedule_save()

    def _run_in_background(self, work, done) -> None:
        """Run work() on a thread and done(result) on the GUI thread; work's exception becomes the result."""
        def run() -> None:
            try:
                result = work()
            except Exception as exc:  # noqa: BLE001
                result = exc
            self._background_done.emit(done, result)

        threading.Thread(target=run, daemon=True).start()

    def _set_jcc_status(self, text: str, ok: bool | None) -> None:
        color = {True: "#2e7d32", False: "#c62828", None: "#888"}[ok]
        self.jcc_status.setStyleSheet(f"color: {color};")
        self.jcc_status.setText(text)

    def test_jcc_connection(self) -> None:
        config = self.settings.jcc_config()
        self._set_jcc_status("Testing...", None)
        logging.info("JCC: testing the connection to %s", config.base_url)

        def work() -> list[tuple[bool, str]]:
            client = JccClient(config)
            steps = [(True, f"JCC service: {client.health()}")]
            problems = config.problems()
            if problems:
                return steps + [(False, "Not set up: " + "; ".join(problems))]
            terminals = client.active_terminals()
            steps.append((True, f"Login OK (App Id {config.app_id}); terminals: {', '.join(terminals) or 'none'}"))
            if not terminals:
                steps.append((False, NO_ACTIVE_TERMINALS))
            elif config.terminal_id not in terminals:
                steps.append((False, f"Terminal {config.terminal_id} is not one of this App Id's active terminals"))
            return steps

        def done(result) -> None:
            if isinstance(result, Exception):
                logging.error("JCC connection test failed: %s", result)
                self._set_jcc_status(f"Failed: {result}", False)
                return
            for ok, text in result:
                (logging.info if ok else logging.warning)("JCC connection test: %s", text)
            self._set_jcc_status("\n".join(text for _, text in result), all(ok for ok, _ in result))

        self._run_in_background(work, done)

    def load_jcc_terminals(self) -> None:
        config = self.settings.jcc_config()
        if not config.app_id or not config.app_secret:
            self._set_jcc_status("Enter the App Id and App secret first.", False)
            return
        self._set_jcc_status("Loading terminals...", None)

        def done(result) -> None:
            if isinstance(result, Exception):
                self._set_jcc_status(f"Could not load the terminals: {result}", False)
                logging.error("JCC: loading terminals failed: %s", result)
                return
            current = self.jcc_terminal_combo.currentText()
            self.jcc_terminal_combo.blockSignals(True)
            if result:
                self.jcc_terminal_combo.clear()
                self.jcc_terminal_combo.addItems(result)
                self.jcc_terminal_combo.setCurrentText(current if current in result else result[0])
            self.jcc_terminal_combo.blockSignals(False)
            self._schedule_save()
            logging.info("JCC: active terminals: %s", ", ".join(result) or "none")
            if result:
                self._set_jcc_status(f"{len(result)} active terminal(s) found.", True)
            else:
                self._set_jcc_status(NO_ACTIVE_TERMINALS, False)

        self._run_in_background(lambda: JccClient(config).active_terminals(), done)

    def _build_payment_page(self) -> QWidget:
        page, layout = self._page("Payment", "After each capture the amount is read from the screenshot and sent "
                                             "to the card terminal.")

        ocr_box = QGroupBox("Read the amount (OCR)")
        form = QFormLayout(ocr_box)
        self.ocr_check = QCheckBox("Read the amount from each screenshot")
        self.ocr_check.toggled.connect(self._schedule_save)
        form.addRow("", self.ocr_check)
        self.label_edit = QLineEdit()
        self.label_edit.setPlaceholderText(DEFAULT_AMOUNT_LABEL)
        self.label_edit.setMaximumWidth(260)
        self.label_edit.textChanged.connect(self._schedule_save)
        form.addRow("Text before the amount:", self.label_edit)
        form.addRow("", _hint("The amount is the number after this text, on the same line or the next one."))
        test = QPushButton("Test: read the amount now")
        test.clicked.connect(self.test_ocr)
        self.ocr_result = QLabel()
        self.ocr_result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.ocr_result.setWordWrap(True)
        form.addRow("", _row(test))
        form.addRow("", self.ocr_result)
        layout.addWidget(ocr_box)

        pay_box = QGroupBox("Card terminal")
        pay_form = QFormLayout(pay_box)
        self.payment_check = QCheckBox("Charge the amount and show the payment screen")
        self.payment_check.toggled.connect(self._schedule_save)
        pay_form.addRow("", self.payment_check)
        self.terminal_combo = QComboBox()
        for key, name in TERMINALS.items():
            self.terminal_combo.addItem(name, key)
        self.terminal_combo.currentIndexChanged.connect(self._schedule_save)
        pay_form.addRow("Terminal:", _row(self.terminal_combo))
        self.currency_edit = QLineEdit()
        self.currency_edit.setMaxLength(3)
        self.currency_edit.setMaximumWidth(70)
        self.currency_edit.setPlaceholderText("EUR")
        self.currency_edit.textChanged.connect(self._schedule_save)
        pay_form.addRow("Currency:", _row(self.currency_edit))
        self.sim_spin = QSpinBox()
        self.sim_spin.setRange(0, 30)
        self.sim_spin.setSuffix(" s")
        self.sim_spin.valueChanged.connect(self._schedule_save)
        self.sim_label = QLabel("Simulated processing time:")
        pay_form.addRow(self.sim_label, _row(self.sim_spin))
        pay_form.addRow("", _hint("Shows \u201cProcessing payment...\u201d, then the result.\n"
                                  "Other captures are refused until the transaction is finished, so nothing is "
                                  "charged twice."))
        layout.addWidget(pay_box)
        layout.addWidget(self._build_jcc_box())

        after_box = QGroupBox("After a successful payment")
        after_form = QFormLayout(after_box)
        self.auto_close_check = QCheckBox("Close the success screen automatically after")
        self.auto_close_check.toggled.connect(self._schedule_save)
        self.success_spin = QSpinBox()
        self.success_spin.setRange(1, 30)
        self.success_spin.setSuffix(" s")
        self.success_spin.valueChanged.connect(self._schedule_save)
        after_form.addRow("", _row(self.auto_close_check, self.success_spin))
        self.tap_check = QCheckBox("Then press this POS button:")
        self.tap_check.toggled.connect(self._schedule_save)
        self.tap_label = QLabel()
        self.tap_label.setStyleSheet("font-weight: bold;")
        after_form.addRow("", _row(self.tap_check, self.tap_label))
        pick = QPushButton("Pick button...")
        pick.clicked.connect(self.pick_tap_point)
        show_point = QPushButton("Show")
        show_point.clicked.connect(self.show_tap_point)
        test_tap = QPushButton("Test tap")
        test_tap.clicked.connect(self.test_tap)
        after_form.addRow("", _row(pick, show_point, test_tap))
        self.tap_method_combo = QComboBox()
        for key, name in TAP_METHODS.items():
            self.tap_method_combo.addItem(name, key)
        self.tap_method_combo.currentIndexChanged.connect(self._schedule_save)
        after_form.addRow("Press it with:", _row(self.tap_method_combo))
        self.pick_hint = _hint("")
        after_form.addRow("", self.pick_hint)
        layout.addWidget(after_box)
        layout.addStretch(1)
        return page

    def _build_shortcuts_page(self) -> QWidget:
        page, layout = self._page("Shortcuts", "Work anywhere in Windows, also while the app is hidden in the tray.")
        box = QGroupBox("Keyboard shortcuts")
        form = QFormLayout(box)
        self.hotkey_edits: dict[str, QKeySequenceEdit] = {}
        for name, default in ((CAPTURE, DEFAULT_HOTKEY_CAPTURE), (SELECT, DEFAULT_HOTKEY_SELECT),
                              (PICK, DEFAULT_HOTKEY_TAP)):
            edit = QKeySequenceEdit()
            edit.setMaximumSequenceLength(1)
            edit.setClearButtonEnabled(True)
            edit.editingFinished.connect(self._schedule_save)
            edit.keySequenceChanged.connect(self._schedule_save)
            reset = QPushButton("Default")
            reset.clicked.connect(lambda _=False, e=edit, d=default: self._reset_hotkey(e, d))
            row = QHBoxLayout()
            row.addWidget(edit, 1)
            row.addWidget(reset)
            form.addRow(f"{name}:", row)
            self.hotkey_edits[name] = edit
        self.hotkey_status = QLabel()
        form.addRow("", self.hotkey_status)
        form.addRow("", _hint("Click a box and press the new keys; clear it to turn the shortcut off.\n"
                              "Use Ctrl, Alt or Win with a letter, digit or F-key. F1-F24, Print and Pause also work "
                              "alone."))
        layout.addWidget(box)
        layout.addStretch(1)
        return page

    def _build_service_page(self) -> QWidget:
        page, layout = self._page("Service", "How other programs call the app, administrator, password and clean-up.")
        self.service_page = page
        box = QGroupBox("Background service")
        form = QFormLayout(box)
        self.service_label = QLabel()
        self.service_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow("Status:", self.service_label)
        self.http_check = QCheckBox("Local HTTP endpoint on 127.0.0.1, port")
        self.http_check.toggled.connect(self._on_http_changed)
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1024, 65535)
        self.port_spin.valueChanged.connect(self._on_http_changed)
        form.addRow("", _row(self.http_check, self.port_spin))
        self.update_check = QCheckBox("Check for updates at startup")
        self.update_check.toggled.connect(self._schedule_save)
        form.addRow("", self.update_check)
        form.addRow("", _hint(
            f"Call it with the keyboard shortcuts, {CLI_EXE_NAME}.exe (prints the saved path),\n"
            f"{EXE_NAME}.exe --capture, or GET http://127.0.0.1:<port>/capture or /capture.png."
        ))
        layout.addWidget(box)

        admin_box = QGroupBox("Administrator")
        admin_form = QFormLayout(admin_box)
        self.admin_label = QLabel()
        self.admin_label.setStyleSheet("font-weight: bold;")
        admin_form.addRow("Status:", self.admin_label)
        self.restart_admin_button = QPushButton("Restart as administrator")
        self.restart_admin_button.clicked.connect(self.restart_as_admin)
        admin_form.addRow("", _row(self.restart_admin_button))
        self.admin_startup_check = QCheckBox("Start with Windows as administrator (no permission prompt)")
        self.admin_startup_check.toggled.connect(self._on_admin_startup_toggled)
        admin_form.addRow("", self.admin_startup_check)
        admin_form.addRow("", _hint("Needed when the POS program runs as administrator: Windows blocks simulated "
                                    "taps\nfrom programs that don't. Restart as administrator once, then tick the "
                                    "box above\nso it always starts that way (a Task Scheduler task replaces the "
                                    "normal startup entry)."))
        layout.addWidget(admin_box)

        lock_box = QGroupBox("Settings password")
        lock_form = QFormLayout(lock_box)
        lock_form.addRow("", _hint("Only the Home and Transactions pages are open to everyone. The other pages, selecting "
                                   "the area,\npicking the POS button, Quit, Restart as administrator, updates and "
                                   f"clean-up need this password.\nIt stays unlocked for {UNLOCK_MINUTES} minutes of "
                                   "use, until Lock now, or until the window is closed."))
        self.lock_button = QPushButton("Lock now")
        self.lock_button.clicked.connect(self.lock_settings)
        self.lock_button.setEnabled(False)
        change = QPushButton("Change password...")
        change.clicked.connect(self.change_password)
        reset = QPushButton("Use default password")
        reset.clicked.connect(self.reset_password)
        lock_form.addRow("", _row(self.lock_button, change, reset))
        layout.addWidget(lock_box)
        layout.addWidget(self._build_cleanup_box())
        layout.addStretch(1)
        return page

    def _build_cleanup_box(self) -> QGroupBox:
        box = QGroupBox("History and clean-up")
        form = QFormLayout(box)
        self.storage_label = QLabel()
        self.storage_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        refresh = QPushButton("Refresh")
        refresh.clicked.connect(self.refresh_storage)
        form.addRow("Disk use:", _row(self.storage_label, refresh))
        self.images_only_check = QCheckBox("Only delete screenshots, keep the transaction records")
        self.images_only_check.toggled.connect(self._schedule_save)
        form.addRow("", self.images_only_check)

        self.cleanup_days = QSpinBox()
        self.cleanup_days.setRange(1, 3650)
        self.cleanup_days.setValue(30)
        self.cleanup_days.setSuffix(" days")
        delete_old = QPushButton("Delete history")
        delete_old.clicked.connect(lambda: self.delete_history(self.cleanup_days.value()))
        form.addRow("Older than:", _row(self.cleanup_days, delete_old))
        delete_all = QPushButton("Delete all history...")
        delete_all.clicked.connect(lambda: self.delete_history(None))
        form.addRow("", _row(delete_all))

        self.log_days = QSpinBox()
        self.log_days.setRange(1, 3650)
        self.log_days.setValue(30)
        self.log_days.setSuffix(" days")
        delete_logs = QPushButton("Delete old logs")
        delete_logs.clicked.connect(lambda: self.delete_logs(self.log_days.value()))
        form.addRow("Logs older than:", _row(self.log_days, delete_logs))

        self.auto_cleanup_check = QCheckBox("Every day, automatically delete history and logs older than")
        self.auto_cleanup_check.toggled.connect(self._schedule_save)
        self.auto_cleanup_spin = QSpinBox()
        self.auto_cleanup_spin.setRange(1, 3650)
        self.auto_cleanup_spin.setSuffix(" days")
        self.auto_cleanup_spin.valueChanged.connect(self._schedule_save)
        form.addRow("", _row(self.auto_cleanup_check, self.auto_cleanup_spin))
        form.addRow("", _hint("History = screenshots and their transaction records (.json). Only files this app made "
                              "are deleted,\nnever other files in the same folder. The current log file is always "
                              "kept; old logs are\nalso removed by themselves after 90 days."))
        self._cleanup_timer = QTimer(self, interval=24 * 3600 * 1000)
        self._cleanup_timer.timeout.connect(self.auto_cleanup)
        self._cleanup_timer.start()
        QTimer.singleShot(60 * 1000, self.auto_cleanup)
        return box

    def _log_dir(self) -> Path:
        return self.log_file.parent if self.log_file else default_logs_dir()

    def refresh_storage(self) -> None:
        settings, logs = self.settings, self._log_dir()

        def done(result) -> None:
            if isinstance(result, Exception):
                self.storage_label.setText(f"Could not read the folders: {result}")
                return
            self.storage_label.setText(
                "\n".join(f"{name}: {u.files} file(s), {format_size(u.size)}" for name, u in (
                    ("Screenshots", result["screenshots"]), ("Transaction records", result["records"]),
                    ("Logs", result["logs"]))))

        self.storage_label.setText("Counting...")
        self._run_in_background(lambda: usage(settings.screenshots_dir(), logs, settings.file_name), done)

    def delete_history(self, older_than_days: int | None) -> None:
        if not self.unlock("delete history"):
            return
        if self.service.busy:
            QMessageBox.information(self, APP_NAME, "Finish the current transaction first.")
            return
        images_only = self.images_only_check.isChecked()
        what = "screenshots" if images_only else "screenshots and transaction records"
        when = f"older than {older_than_days} days" if older_than_days else "ALL"
        if QMessageBox.question(self, APP_NAME, f"Delete {when} {what}?\n\nThis cannot be undone.") \
                != QMessageBox.StandardButton.Yes:
            return
        folder, file_name = self.settings.screenshots_dir(), self.settings.file_name

        def done(result) -> None:
            if isinstance(result, Exception):
                logging.error("Deleting history failed: %s", result)
                QMessageBox.warning(self, APP_NAME, f"Deleting failed.\n\n{result}")
                return
            count, size = result
            logging.info("History deleted (%s %s): %d file(s), %s freed", when.lower(), what, count, format_size(size))
            QMessageBox.information(self, APP_NAME, f"Deleted {count} file(s), {format_size(size)} freed.")
            self.refresh_storage()
            self.refresh_history()
            if older_than_days is None and not images_only:
                self.last_tx = None

        self._run_in_background(lambda: clean_history(folder, file_name, older_than_days, images_only), done)

    def delete_logs(self, older_than_days: int) -> None:
        if not self.unlock("delete old logs"):
            return
        if QMessageBox.question(self, APP_NAME, f"Delete log files older than {older_than_days} days?\n\n"
                                "The current log file is kept.") != QMessageBox.StandardButton.Yes:
            return
        logs = self._log_dir()

        def done(result) -> None:
            if isinstance(result, Exception):
                QMessageBox.warning(self, APP_NAME, f"Deleting failed.\n\n{result}")
                return
            count, size = result
            logging.info("Old logs deleted (older than %d days): %d file(s), %s freed", older_than_days, count,
                         format_size(size))
            QMessageBox.information(self, APP_NAME, f"Deleted {count} log file(s), {format_size(size)} freed.")
            self.refresh_storage()

        self._run_in_background(lambda: clean_logs(logs, older_than_days), done)

    def auto_cleanup(self) -> None:
        s = self.settings
        if not s.auto_cleanup or self.service.busy:
            return
        days, images_only = s.auto_cleanup_days, s.auto_cleanup_images_only
        folder, file_name, logs = s.screenshots_dir(), s.file_name, self._log_dir()

        def work() -> tuple[tuple[int, int], tuple[int, int]]:
            return clean_history(folder, file_name, days, images_only), clean_logs(logs, days)

        def done(result) -> None:
            if isinstance(result, Exception):
                logging.error("Automatic clean-up failed: %s", result)
                return
            (files, size), (log_files, log_size) = result
            if files or log_files:
                logging.info("Automatic clean-up (older than %d days%s): %d history file(s) and %d log file(s), "
                             "%s freed", days, ", screenshots only" if images_only else "", files, log_files,
                             format_size(size + log_size))

        self._run_in_background(work, done)

    def _build_log_page(self) -> QWidget:
        page, layout = self._page("Activity log", "Every capture, amount read, payment step and setting change.")
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        self.log_view.setMinimumHeight(300)
        self.log_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        layout.addWidget(self.log_view, 1)
        open_file = QPushButton("Open log file")
        open_file.clicked.connect(self.open_log)
        open_folder = QPushButton("Open logs folder")
        open_folder.clicked.connect(lambda: self._open_path(self.log_file.parent if self.log_file else default_logs_dir()))
        layout.addLayout(_row(open_file, open_folder))
        layout.addWidget(_hint(f"Saved to {self.log_file or default_logs_dir()}; a new file each day, kept 90 days."))
        return page

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self._icon_off, self)
        menu = QMenu(self)
        bold = QAction("Capture now", self)
        font = bold.font()
        font.setBold(True)
        bold.setFont(font)
        bold.triggered.connect(lambda: self.capture_now("tray"))
        menu.addAction(bold)
        select = menu.addAction("Select area...", self.select_area)
        pick = menu.addAction("Pick POS button...", self.pick_tap_point)
        self._tray_actions = {CAPTURE: (bold, "Capture now"), SELECT: (select, "Select area..."),
                              PICK: (pick, "Pick POS button...")}
        menu.addAction("Show area", self.show_area)
        menu.addAction("Open screenshots folder", self.open_folder)
        menu.addSeparator()
        menu.addAction("Show window", self.show_window)
        menu.addAction("About", self.show_about)
        menu.addAction("Quit", self.request_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.messageClicked.connect(lambda: self._tray_click())
        self.tray.setToolTip(APP_NAME)
        self.tray.show()

    # -- settings -------------------------------------------------------------

    def _load_settings(self) -> None:
        self._loading = True
        s = self.settings
        area = s.area or Area(0, 0, 0, 0)
        self.x_spin.setValue(area.x)
        self.y_spin.setValue(area.y)
        self.w_spin.setValue(area.width)
        self.h_spin.setValue(area.height)
        self.folder_edit.setText(s.output_dir)
        self.name_edit.setText("" if s.file_name == DEFAULT_FILE_NAME else s.file_name)
        self.clipboard_check.setChecked(s.copy_to_clipboard)
        self.notify_check.setChecked(s.notify)
        self.http_check.setChecked(s.http_enabled)
        self.port_spin.setValue(s.http_port)
        self.update_check.setChecked(s.check_updates)
        self.hotkey_edits[CAPTURE].setKeySequence(QKeySequence.fromString(s.hotkey_capture, PORTABLE))
        self.hotkey_edits[SELECT].setKeySequence(QKeySequence.fromString(s.hotkey_select, PORTABLE))
        self.hotkey_edits[PICK].setKeySequence(QKeySequence.fromString(s.hotkey_tap, PORTABLE))
        self.auto_close_check.setChecked(s.success_auto_close)
        self.success_spin.setValue(s.success_seconds)
        self.tap_check.setChecked(s.tap_enabled)
        self.tap_method_combo.setCurrentIndex(max(0, self.tap_method_combo.findData(s.tap_method)))
        self.ocr_check.setChecked(s.ocr_enabled)
        self.label_edit.setText("" if s.amount_label == DEFAULT_AMOUNT_LABEL else s.amount_label)
        self.payment_check.setChecked(s.payment_enabled)
        self.terminal_combo.setCurrentIndex(max(0, self.terminal_combo.findData(s.terminal)))
        self.currency_edit.setText(s.currency)
        self.sim_spin.setValue(s.simulated_seconds)
        self.jcc_url_edit.setText("" if s.jcc_base_url == DEFAULT_JCC_URL else s.jcc_base_url)
        self.jcc_app_id_edit.setText(s.jcc_app_id)
        self.jcc_terminal_combo.setCurrentText(s.jcc_terminal_id)
        self.jcc_language_combo.setCurrentIndex(max(0, self.jcc_language_combo.findData(s.jcc_language)))
        self.jcc_receipt_check.setChecked(s.jcc_print_receipt)
        self.jcc_sim_combo.setCurrentIndex(max(0, self.jcc_sim_combo.findData(s.jcc_simulate)))
        self.auto_cleanup_check.setChecked(s.auto_cleanup)
        self.auto_cleanup_spin.setValue(s.auto_cleanup_days)
        self.images_only_check.setChecked(s.auto_cleanup_images_only)
        self._loading = False
        self._apply_payment_state()
        self._update_area_label()
        self._update_admin_status()

    def _schedule_save(self) -> None:
        if self._loading:
            return
        s = self.settings
        s.output_dir = self.folder_edit.text().strip()
        s.file_name = self.name_edit.text().strip() or DEFAULT_FILE_NAME
        s.copy_to_clipboard = self.clipboard_check.isChecked()
        s.notify = self.notify_check.isChecked()
        s.http_enabled = self.http_check.isChecked()
        s.http_port = self.port_spin.value()
        s.check_updates = self.update_check.isChecked()
        s.hotkey_capture = self.hotkey_edits[CAPTURE].keySequence().toString(PORTABLE)
        s.hotkey_select = self.hotkey_edits[SELECT].keySequence().toString(PORTABLE)
        s.hotkey_tap = self.hotkey_edits[PICK].keySequence().toString(PORTABLE)
        s.success_auto_close = self.auto_close_check.isChecked()
        s.success_seconds = self.success_spin.value()
        s.tap_enabled = self.tap_check.isChecked()
        s.tap_method = self.tap_method_combo.currentData() or "touch"
        s.ocr_enabled = self.ocr_check.isChecked()
        s.amount_label = self.label_edit.text().strip() or DEFAULT_AMOUNT_LABEL
        s.payment_enabled = self.payment_check.isChecked()
        s.terminal = self.terminal_combo.currentData() or "simulated"
        s.currency = self.currency_edit.text().strip().upper() or "EUR"
        s.simulated_seconds = self.sim_spin.value()
        s.jcc_base_url = self.jcc_url_edit.text().strip().rstrip("/") or DEFAULT_JCC_URL
        s.jcc_app_id = self.jcc_app_id_edit.text().strip()
        s.jcc_terminal_id = self.jcc_terminal_combo.currentText().strip()
        s.jcc_language = self.jcc_language_combo.currentData() or "en"
        s.jcc_print_receipt = self.jcc_receipt_check.isChecked()
        s.jcc_simulate = self.jcc_sim_combo.currentData() or ""
        s.auto_cleanup = self.auto_cleanup_check.isChecked()
        s.auto_cleanup_days = self.auto_cleanup_spin.value()
        s.auto_cleanup_images_only = self.images_only_check.isChecked()
        self._apply_payment_state()
        self._save_timer.start()

    def _apply_payment_state(self) -> None:
        s = self.settings
        for widget in (self.payment_check, self.terminal_combo, self.currency_edit, self.sim_spin, self.label_edit):
            widget.setEnabled(s.ocr_enabled)
        simulated = s.terminal == SIMULATED
        self.sim_label.setVisible(simulated)
        self.sim_spin.setVisible(simulated)
        self.jcc_box.setVisible(s.terminal == JCC)
        self.jcc_secret_edit.setPlaceholderText("saved (encrypted); type to replace" if self._jcc_secret_set()
                                                else "paste the App secret from JCC")
        self.jcc_secret_hint.setText("Stored encrypted for this Windows user; it is never shown or logged."
                                     if self._jcc_secret_set() else "Not set.")
        self.success_spin.setEnabled(s.success_auto_close)
        self.service.hold_after_capture = s.ocr_enabled and s.payment_enabled
        point = parse_point(s.tap_point)
        self.tap_label.setText(f"({point[0]}, {point[1]})" if point else "not picked yet")
        key = display(s.hotkey_tap) if s.hotkey_tap else ""
        self.pick_hint.setText(
            f"Pick button... (or {key} anywhere): tap the POS button once to save its position.\n"
            "Failed, declined or unread payments still wait for the operator to tap." if key else
            "Pick button...: tap the POS button once to save its position.\n"
            "Failed, declined or unread payments still wait for the operator to tap.")
        self._update_home()

    def _save_settings(self) -> None:
        current = asdict(self.settings)
        changes = [f"{key}={'<changed>' if key in SECRET_FIELDS else repr(current[key])}" for key in current
                   if key != "extra" and current[key] != self._saved.get(key)]
        try:
            config.save(self.settings)
        except OSError as exc:
            logging.error("Could not save settings: %s", exc)
            return
        if changes:
            logging.info("Settings changed: %s", ", ".join(changes))
        self._saved = current

    def _on_area_edited(self) -> None:
        if self._loading:
            return
        area = Area(self.x_spin.value(), self.y_spin.value(), self.w_spin.value(), self.h_spin.value())
        self.settings.area = area if area.valid else None
        self._update_area_label()
        self._schedule_save()

    def _set_area(self, area: Area) -> None:
        self._loading = True
        self.x_spin.setValue(area.x)
        self.y_spin.setValue(area.y)
        self.w_spin.setValue(area.width)
        self.h_spin.setValue(area.height)
        self._loading = False
        self.settings.area = area
        self._update_area_label()
        self._schedule_save()

    def _update_area_label(self) -> None:
        area = self.settings.area
        if area:
            self.area_label.setText(f"{area.width} x {area.height} pixels at ({area.x}, {area.y})")
        else:
            self.area_label.setText("No area selected yet. Click Select area... and drag over the screen.")
        self._update_home()

    def _update_home(self) -> None:
        if not hasattr(self, "status_title"):
            return
        s = self.settings
        if self.service.busy:
            title, color, detail = "Transaction in progress", "#1565c0", "Waiting for the operator to finish on the payment screen."
        elif s.area is None:
            title, color, detail = "Select a capture area", "#ef6c00", "Click Select area... and drag over the amount on the POS screen."
        else:
            title, color = "Ready", "#2e7d32"
            action = "capture and take the payment" if s.ocr_enabled and s.payment_enabled else (
                "capture and read the amount" if s.ocr_enabled else "capture")
            key = display(s.hotkey_capture) if s.hotkey_capture else ""
            detail = f"Press {key} anywhere to {action}." if key else f"Click Capture now to {action}."
            if s.ocr_enabled and s.payment_enabled and s.tap_enabled and not parse_point(s.tap_point):
                pick = display(s.hotkey_tap) if s.hotkey_tap else "Payment > Pick button..."
                detail += f"\nNo POS button picked yet for after a successful payment (use {pick})."
        self.status_title.setText(title)
        self.status_title.setStyleSheet(f"color: {color};")
        self.status_detail.setText(detail)
        problem = getattr(self, "_tap_problem", "")
        self.problem_label.setText(f"The POS button could not be pressed: {problem}" if problem else "")
        self.problem_label.setVisible(bool(problem))
        self.problem_button.setVisible(bool(problem) and "administrator" in problem and not is_elevated())

    def _on_http_changed(self) -> None:
        if self._loading:
            return
        self._schedule_save()
        self._http_timer.start()

    def _restart_http(self) -> None:
        self.service.restart_http()
        self._update_status()

    def _update_status(self) -> None:
        parts = [f"Running. Pipe \\\\.\\pipe\\{pipe_name()}"]
        if self.service.http_running:
            parts.append(f"HTTP http://127.0.0.1:{self.settings.http_port}/")
        elif self.service.http_error:
            parts.append(f"HTTP off: {self.service.http_error}")
        self.service_label.setText("\n".join(parts))
        self.tray.setIcon(self._icon_on)
        self.tray.setToolTip(f"{APP_NAME} {__version__}: ready")

    def _browse_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Screenshots folder", str(self.settings.screenshots_dir()))
        if folder:
            self.folder_edit.setText(folder)

    # -- administrator --------------------------------------------------------

    def _update_admin_status(self) -> None:
        elevated = is_elevated()
        self.admin_label.setText("Running as administrator" if elevated else "Not running as administrator")
        self.admin_label.setStyleSheet(f"font-weight: bold; color: {'#2e7d32' if elevated else '#888'};")
        self.restart_admin_button.setVisible(not elevated)
        self._loading, was_loading = True, self._loading
        self.admin_startup_check.setChecked(startup_task_exists())
        self._loading = was_loading
        self.admin_startup_check.setEnabled(elevated)
        self.admin_startup_check.setToolTip("" if elevated else "Restart as administrator first.")

    def restart_as_admin(self) -> None:
        if self.service.busy:
            QMessageBox.information(self, APP_NAME, "Finish the current transaction first.")
            return
        if not self.unlock("restart as administrator"):
            return
        args = ["--replace", str(os.getpid())] + ([] if self.isVisible() else ["--minimized"])
        error = relaunch_elevated(*args)
        if error == "cancelled":
            logging.info("Restart as administrator cancelled at the Windows prompt")
            return
        if error:
            logging.error("Could not restart as administrator: %s", error)
            QMessageBox.warning(self, APP_NAME, f"Could not restart as administrator ({error}).")
            return
        logging.info("Restarting as administrator")
        self.quit()

    def _on_admin_startup_toggled(self, checked: bool) -> None:
        if self._loading:
            return
        error = set_startup_task(checked)
        if error:
            logging.error("Could not change the start-at-logon task: %s", error)
            QMessageBox.warning(self, APP_NAME, f"Could not change how the app starts with Windows.\n\n{error}")
        self._update_admin_status()

    def _check_tap_target(self, point: tuple[int, int]) -> None:
        owner = window_owner_at(*point)
        if owner is None:
            logging.warning("No window found at the POS button position (%d, %d)", *point)
            return
        admin = {True: "yes", False: "no", None: "unknown"}[owner.elevated]
        logging.info("POS button is in %s (runs as administrator: %s)", owner.name, admin)
        if owner.elevated and not is_elevated():
            self._tap_problem = (f"{owner.name} runs as administrator, so Windows blocks simulated taps from "
                                 "Swift Screen Reader. Run Swift Screen Reader as administrator (Service page).")
            self._update_home()
            box = QMessageBox(QMessageBox.Icon.Warning, APP_NAME,
                              f"{owner.name} runs as administrator.\n\nWindows only lets programs that also run as "
                              "administrator press its buttons. Restart Swift Screen Reader as administrator now?",
                              parent=self)
            restart = box.addButton("Restart as administrator", QMessageBox.ButtonRole.AcceptRole)
            box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() is restart:
                self.restart_as_admin()
        else:
            self._tap_problem = ""
            self._update_home()

    # -- keyboard shortcuts ---------------------------------------------------

    def _is_hotkey_widget(self, widget: QWidget | None) -> bool:
        return widget is not None and any(e is widget or e.isAncestorOf(widget) for e in self.hotkey_edits.values())

    def _on_focus_changed(self, old: QWidget | None, now: QWidget | None) -> None:
        was, is_ = self._is_hotkey_widget(old), self._is_hotkey_widget(now)
        if is_ and not was:
            # Pause the global shortcuts while recording, or pressing the current one would trigger it.
            self.hotkeys.stop()
        elif was and not is_:
            self.apply_hotkeys()

    def _reset_hotkey(self, edit: QKeySequenceEdit, default: str) -> None:
        edit.setKeySequence(QKeySequence.fromString(default, PORTABLE))
        self.apply_hotkeys()

    def apply_hotkeys(self) -> None:
        if not self._service_started:
            return
        shortcuts = {CAPTURE: self.settings.hotkey_capture, SELECT: self.settings.hotkey_select,
                     PICK: self.settings.hotkey_tap}
        errors = self.hotkeys.apply(shortcuts)
        active = [name for name, text in shortcuts.items() if text and name not in errors]
        if errors:
            self.hotkey_status.setStyleSheet("color: #c62828;")
            self.hotkey_status.setText("\n".join(errors.values()))
        elif active:
            self.hotkey_status.setStyleSheet("color: #2e7d32;")
            self.hotkey_status.setText("Active.")
        else:
            self.hotkey_status.setStyleSheet("color: #888;")
            self.hotkey_status.setText("No shortcuts set.")
        for name, (action, label) in self._tray_actions.items():
            text = shortcuts[name]
            action.setText(f"{label}\t{display(text)}" if text and name not in errors else label)
        self._update_home()

    def _on_hotkey(self, name: str) -> None:
        text = {CAPTURE: self.settings.hotkey_capture, SELECT: self.settings.hotkey_select,
                PICK: self.settings.hotkey_tap}[name]
        logging.info("Shortcut %s pressed: %s", display(text), name)
        if self._selector is not None or self._picker is not None or self.screen_cover.visible:
            logging.info("Shortcut ignored: %s", "payment screen is showing" if self.screen_cover.visible
                         else "a selection is open")
            return
        if name == CAPTURE:
            self.capture_now("shortcut")
        elif name == SELECT:
            self.select_area()
        elif name == PICK:
            self.pick_tap_point()

    # -- capture and transactions --------------------------------------------

    def start_service(self) -> bool:
        if not self.service.start():
            return False
        self._service_started = True
        self._update_status()
        self.apply_hotkeys()
        threading.Thread(target=ocr_warm_up, name="ocr-warm-up", daemon=True).start()
        return True

    def _on_command(self, cmd: str) -> None:
        logging.info("Command from the command line: %s", cmd)
        if cmd == "show":
            self.show_window()
        elif cmd == "select":
            self.select_area()
        elif cmd == "quit":
            QTimer.singleShot(0, self.quit)

    def capture_now(self, source: str = "button") -> None:
        if self.settings.area is None:
            logging.info("Capture (%s): no area selected yet, opening the area selection", source)
            self.select_area()
            return
        try:
            self.service.capture(source=source)
        except BusyError as exc:
            self.statusBar().showMessage(str(exc), 4000)
        except (CaptureError, OSError):
            pass  # already logged through the failed signal

    def _on_captured(self, path: str, source: str, area: str) -> None:
        self.last_path = path
        self.open_last_button.setEnabled(True)
        logging.info("Screenshot saved (source: %s, area: %s): %s", source, area, path)
        if self.settings.copy_to_clipboard:
            image = QImage(path)
            if not image.isNull():
                QApplication.clipboard().setImage(image)
        if self.settings.notify:
            self._tray_click = self.open_last
            self.tray.showMessage(APP_NAME, f"Saved {Path(path).name}", QSystemTrayIcon.MessageIcon.Information, 2000)
        if not self.settings.ocr_enabled:
            self.service.release()
            return
        tx = self.runner.start(path, source, area, self.settings)
        self.current_tx = tx
        if tx.payment:
            self.screen_cover.show_processing("Reading amount...")
            logging.info("TX %s: payment screen shown", tx.id)
        self._show_tx(tx)
        self._update_home()

    def _on_failed(self, error: str, source: str) -> None:
        logging.error("Capture failed (source: %s): %s", source, error)
        if self.settings.notify:
            self.tray.showMessage(APP_NAME, f"Capture failed: {error}", QSystemTrayIcon.MessageIcon.Warning, 4000)

    def _on_tx_changed(self, tx: Transaction) -> None:
        if tx.status == PAYING and tx.payment and self.screen_cover.visible:
            detail = tx.amount_display
            if self.settings.terminal == JCC:
                detail += "\nFollow the instructions on the card terminal"
            self.screen_cover.show_processing("Processing payment...", detail)
        self._show_tx(tx)

    def _on_tx_finished(self, tx: Transaction) -> None:
        self.last_tx = tx
        self._show_tx(tx)
        if not (tx.payment and self.screen_cover.visible):
            self._end_transaction(tx)
            return
        if tx.status == APPROVED:
            auto = self.settings.success_seconds if self.settings.success_auto_close else None
            detail = tx.amount_display + (f"\n{tx.tip_display}" if tx.tip else "")
            self.screen_cover.show_result(SUCCESS, "Transaction successful", detail,
                                          "Continuing..." if auto else "Tap anywhere to continue", auto_close_seconds=auto)
        elif tx.status in (DECLINED, ERROR, PARTIAL, UNKNOWN):
            defaults = {
                DECLINED: ("Card declined", tx.message),
                ERROR: ("Payment failed", tx.message),
                PARTIAL: ("Partially paid", f"{tx.message}. Collect the rest another way."),
                UNKNOWN: ("Payment status unknown", f"{tx.message}. Check the card terminal before charging again."),
            }[tx.status]
            kind = FAILURE if tx.status in (DECLINED, ERROR) else WARNING
            self.screen_cover.show_result(kind, tx.screen_title or defaults[0],
                                          f"{tx.amount_display}: {tx.instruction or defaults[1]}",
                                          f"{self._support_line(tx)}Tap anywhere to continue")
        elif tx.status == ZERO:
            self.screen_cover.show_result(WARNING, "Nothing to pay", tx.message)
        else:
            self.screen_cover.show_result(WARNING, "Could not read the amount", tx.message)
        logging.info("TX %s: result screen shown (%s)", tx.id, STATUS_TEXT.get(tx.status, tx.status))

    @staticmethod
    def _support_line(tx: Transaction) -> str:
        """'Code 10 · Ref 261201104352 · ' for support; empty when there is nothing to quote."""
        parts = []
        if tx.response_code:
            parts.append(f"Code {tx.response_code}")
        if tx.system_id:
            parts.append(f"Ref {tx.system_id}")
        return "   \u00b7   ".join(parts) + ("      " if parts else "")

    def recheck_payment(self) -> None:
        tx = self.last_tx
        if tx is None or not tx.can_recheck:
            return
        self.recheck_button.setEnabled(False)
        self.recheck_button.setText("Checking...")
        self.runner.recheck(tx, self.settings)

    def _on_tx_rechecked(self, tx: Transaction) -> None:
        self.recheck_button.setText("Check payment again")
        self._show_tx(tx)
        if self.pages.currentIndex() == 1:
            self.refresh_history()
        else:
            self.refresh_tips()
        if tx.status != UNKNOWN:
            QMessageBox.information(self, APP_NAME, f"{STATUS_TEXT.get(tx.status, tx.status)}: {tx.amount_display}\n\n"
                                                    f"{tx.message}\n\nThe POS button is not pressed automatically "
                                                    "after a re-check; finish the sale on the POS.")

    def _on_result_dismissed(self, by: str) -> None:
        tx = self.current_tx
        if tx is None:
            return
        self.runner.dismiss(tx, by)
        point = parse_point(self.settings.tap_point)
        if tx.status == APPROVED and self.settings.tap_enabled and point:
            # Still busy until the tap is done, so a capture can't sneak in between.
            QTimer.singleShot(TAP_DELAY_MS, lambda: self._tap_pos_button(tx, point))
        else:
            self._end_transaction(tx)

    def _tap_pos_button(self, tx: Transaction, point: tuple[int, int]) -> None:
        text = f"{point[0]},{point[1]}"
        try:
            method, target = tap(*point, self.settings.tap_method)
        except TapError as exc:
            self.runner.record_tap(tx, text, self.settings.tap_method, str(exc))
            self._tap_problem = str(exc)
            if self.settings.notify or "administrator" in str(exc):
                self.tray.showMessage(APP_NAME, f"Could not press the POS button: {exc}",
                                      QSystemTrayIcon.MessageIcon.Warning, 8000)
        else:
            self.runner.record_tap(tx, text, method, target=target)
            self._tap_problem = ""
        self._end_transaction(tx)

    def _end_transaction(self, tx: Transaction) -> None:
        if self.current_tx is tx:
            self.current_tx = None
        self.service.release()
        self._update_home()
        if self.pages.currentIndex() == 1:
            self.refresh_history()
        else:
            self.refresh_tips()
        if self.settings.notify and tx.status in STATUS_TEXT:
            self.tray.showMessage(APP_NAME, f"{STATUS_TEXT[tx.status]}: {tx.amount_display}",
                                  QSystemTrayIcon.MessageIcon.Information, 3000)

    def _show_tx(self, tx: Transaction) -> None:
        self.tx_amount.setText(" ".join(p for p in (tx.amount_display, tx.tip_display) if p)
                               if tx.amount is not None else "-")
        status = STATUS_TEXT.get(tx.status, "Reading amount..." if not tx.done else tx.status)
        self.tx_status.setText(status)
        self.tx_status.setStyleSheet(f"font-size: 12pt; font-weight: bold; color: {STATUS_COLORS.get(tx.status, '#1565c0')};")
        self.tx_time.setText(tx.started.strftime("%Y-%m-%d %H:%M:%S"))
        self.tx_source.setText(tx.source)
        self.tx_read.setText(" | ".join(tx.ocr_lines) if tx.ocr_lines else "-")
        self.tx_message.setText(" ".join(p for p in (tx.instruction, f"({tx.message})" if tx.message else "") if p) or "-")
        self.tx_auth.setText(tx.auth_code or "-")
        self.tx_code.setText(self._support_line(tx).strip() or "-")
        self.open_json_button.setEnabled(tx.done)
        self.recheck_button.setVisible(tx.can_recheck)
        self.recheck_button.setEnabled(tx.can_recheck)

    def test_ocr(self) -> None:
        area = self.settings.area
        if area is None:
            self.ocr_result.setText("Select a capture area first.")
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            result = recognize(QImage.fromData(capture_png(area)), self.settings.amount_label)
        except (CaptureError, OcrError) as exc:
            self.ocr_result.setStyleSheet("color: #c62828;")
            self.ocr_result.setText(str(exc))
            logging.warning("OCR test failed: %s", exc)
            return
        finally:
            QApplication.restoreOverrideCursor()
        amount = format_amount(result.amount, self.settings.currency) if result.amount is not None else (
            f"not found ({result.reason})")
        ok = result.amount is not None
        self.ocr_result.setStyleSheet(f"color: {'#2e7d32' if ok else '#c62828'};")
        self.ocr_result.setText(f"Amount: {amount}\nRead: {result.text or '(no text)'}  "
                                f"({result.ms} ms, {len(result.reads)} image variants)")
        logging.info("OCR test: read %r, amount %s (%d ms)", result.text, amount, result.ms)
        for name, text, found in result.reads:
            logging.info("  OCR %s: %r -> %s", name, text, found)

    def select_area(self) -> None:
        if self._selector is not None:
            return
        if not self.unlock("select the capture area"):
            return
        was_visible = self.isVisible()
        self.hide()
        logging.info("Area selection opened")

        def done(area: Area | None) -> None:
            self._selector = None
            if area is not None:
                self._set_area(area)
                logging.info("Capture area set to %s", area)
                self.show_area()
            else:
                logging.info("Area selection cancelled")
            if was_visible or area is None and self.settings.area is None:
                self.show_window()

        # Give the window time to disappear so it isn't in the way of the selection.
        def start() -> None:
            self._selector = AreaSelector(self.settings.area, self)
            self._selector.finished.connect(done)
            self._selector.start()

        QTimer.singleShot(200, start)

    def show_area(self) -> None:
        if self.settings.area is None:
            QMessageBox.information(self, APP_NAME, "No capture area selected yet.")
            return
        highlight = AreaHighlight(self.settings.area)
        if highlight.valid:
            highlight.show()
        else:
            highlight.deleteLater()
            logging.warning("The capture area %s is not on any connected screen", self.settings.area)

    def pick_tap_point(self) -> None:
        if self._picker is not None or self._selector is not None or self.screen_cover.visible:
            return
        if not self.unlock("pick the POS button"):
            return
        was_visible = self.isVisible()
        self.hide()
        logging.info("POS button picker opened")

        def done(point: tuple[int, int] | None) -> None:
            self._picker = None
            if point is not None:
                self.settings.tap_point = f"{point[0]},{point[1]}"
                if not self.tap_check.isChecked():
                    self.tap_check.setChecked(True)
                self._schedule_save()
                logging.info("POS button set to (%d, %d)", *point)
                self.show_tap_point()
                # Once the picker is gone, see which program owns the button.
                QTimer.singleShot(400, lambda: self._check_tap_target(point))
            else:
                logging.info("POS button picker cancelled")
            if was_visible:
                self.show_window()

        def start() -> None:
            self._picker = PointPicker("Tap the POS button to press after a successful payment.   Esc to cancel.", self)
            self._picker.finished.connect(done)
            self._picker.start()

        QTimer.singleShot(200, start)

    def show_tap_point(self) -> None:
        point = parse_point(self.settings.tap_point)
        if point is None:
            QMessageBox.information(self, APP_NAME, "No POS button picked yet.")
            return
        marker = PointHighlight(*point)
        if marker.valid:
            marker.show()
        else:
            marker.deleteLater()
            logging.warning("The POS button position (%d, %d) is not on any connected screen", *point)

    def test_tap(self) -> None:
        point = parse_point(self.settings.tap_point)
        if point is None:
            QMessageBox.information(self, APP_NAME, "Pick the POS button first.")
            return
        was_visible = self.isVisible()
        self.hide()  # the window may be covering the button

        def run() -> None:
            try:
                method, target = tap(*point, self.settings.tap_method)
                logging.info("Test tap at (%d, %d) in %s (%s)", point[0], point[1], target, method)
                self._tap_problem = ""
            except TapError as exc:
                logging.error("Test tap at (%d, %d) failed: %s", point[0], point[1], exc)
                self._tap_problem = str(exc)
            self._update_home()
            if was_visible:
                QTimer.singleShot(500, self.show_window)

        QTimer.singleShot(TAP_DELAY_MS + 200, run)

    def _open_path(self, path: str | Path) -> None:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def open_folder(self) -> None:
        folder = self.settings.screenshots_dir()
        folder.mkdir(parents=True, exist_ok=True)
        self._open_path(folder)

    def open_last(self) -> None:
        if self.last_path and Path(self.last_path).exists():
            self._open_path(self.last_path)

    def open_last_json(self) -> None:
        if self.last_tx and self.last_tx.json_path.exists():
            self._open_path(self.last_tx.json_path)

    def open_log(self) -> None:
        if self.log_file and self.log_file.exists():
            self._open_path(self.log_file)

    # -- updates --------------------------------------------------------------

    def check_for_updates(self, silent: bool = False) -> None:
        self._update_silent = silent
        logging.info("Checking for updates...")
        self.update_checker.check()

    def _on_update_checked(self, release: Release | None, error: str) -> None:
        silent = self._update_silent
        if error or release is None:
            logging.warning("Update check failed: %s", error)
            if not silent:
                QMessageBox.warning(self, "Check for updates", f"Could not check for updates.\n\n{error}")
            return
        if not is_newer(release.version):
            logging.info("Up to date (latest release is %s)", release.version)
            if not silent:
                QMessageBox.information(self, "Check for updates", f"You have the latest version ({__version__}).")
            return
        logging.info("Update available: %s", release.version)
        if silent:
            self._tray_click = lambda: self._prompt_update(release)
            self.tray.showMessage(
                "Update available",
                f"Version {release.version} is available. Click to update.",
                QSystemTrayIcon.MessageIcon.Information,
                10000,
            )
        else:
            self._prompt_update(release)

    def _prompt_update(self, release: Release) -> None:
        self.show_window()
        notes = release.notes.strip()
        if len(notes) > 1500:
            notes = notes[:1500] + "\n..."
        box = QMessageBox(self)
        box.setWindowTitle("Update available")
        box.setIconPixmap(self._icon_on.pixmap(64, 64))
        box.setText(f"Version {release.version} is available (you have {__version__}).")
        if notes:
            box.setDetailedText(notes)
        if can_self_update():
            box.setInformativeText("Download and install it now? The app will close and restart after the update.")
            install = box.addButton("Download and install", QMessageBox.ButtonRole.AcceptRole)
        else:
            box.setInformativeText("Automatic updates only work in the installed app. Open the release page instead?")
            install = None
        page = box.addButton("Open release page", QMessageBox.ButtonRole.ActionRole)
        box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if install is not None and box.clickedButton() is install:
            self._download_update(release)
        elif box.clickedButton() is page:
            QDesktopServices.openUrl(QUrl(release.page_url))

    def _download_update(self, release: Release) -> None:
        if self.service.busy:
            QMessageBox.information(self, "Update", "Finish the current transaction first.")
            return
        if not self.unlock("install the update"):
            return
        dialog = QProgressDialog(f"Downloading {release.asset_name}...", "Cancel", 0, 100, self)
        dialog.setWindowTitle("Updating")
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        downloader = UpdateDownloader(self)

        def on_progress(done: int, total: int) -> None:
            if total > 0:
                dialog.setValue(int(done * 100 / total))

        def on_finished(path: str, error: str) -> None:
            dialog.close()
            downloader.deleteLater()
            if error:
                if error != "Operation canceled":
                    logging.error("Update download failed: %s", error)
                    QMessageBox.warning(self, "Update failed", f"Could not download the update.\n\n{error}")
                return
            logging.info("Starting installer %s", path)
            try:
                run_installer(path)
            except OSError as exc:
                QMessageBox.warning(self, "Update failed", f"Could not start the installer.\n\n{exc}")
                return
            self.quit()

        downloader.progress.connect(on_progress)
        downloader.finished.connect(on_finished)
        dialog.canceled.connect(downloader.cancel)
        dialog.show()
        downloader.start(release)

    def show_about(self) -> None:
        build_date, commit = build_info()
        build = f"{build_date} ({commit})" if commit else build_date
        box = QMessageBox(self)
        box.setWindowTitle(f"About {APP_NAME}")
        box.setIconPixmap(self._icon_on.pixmap(64, 64))
        box.setTextFormat(Qt.TextFormat.RichText)
        box.setText(
            f"<h3>{APP_NAME}</h3>"
            f"<p>Version {__version__}<br>Build: {build}</p>"
            "<p>Captures a preselected screen area when called, reads the amount with OCR "
            "and takes the card payment.</p>"
            f"<p><b>{CREDITS}</b></p>"
        )
        box.exec()

    # -- window / tray behaviour ----------------------------------------------

    def show_window(self) -> None:
        if sys.platform == "win32" and self.isVisible():
            import ctypes

            if not ctypes.windll.user32.IsWindowVisible(ctypes.c_void_p(int(self.winId()))):
                # Qt thinks it is shown but Windows hid it (a launcher's hidden show flag): show it again.
                self.hide()
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.show_window()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.lock_settings()
        if QSystemTrayIcon.isSystemTrayAvailable():
            event.ignore()
            self.hide()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self.tray.showMessage(APP_NAME, "Still running in the system tray.", QSystemTrayIcon.MessageIcon.Information, 3000)
        else:
            self.quit()

    # -- settings password ----------------------------------------------------

    def _on_nav(self, row: int) -> None:
        if row not in OPEN_PAGES and not self.unlock(f"open {self.nav.item(row).text()}"):
            self.nav.blockSignals(True)
            self.nav.setCurrentRow(self.pages.currentIndex())
            self.nav.blockSignals(False)
            return
        self.pages.setCurrentIndex(row)
        if row == 0:
            self.refresh_tips()
        elif row == 1:
            self.refresh_history()
        elif self.pages.widget(row) is self.service_page:
            self.refresh_storage()

    def unlock(self, purpose: str) -> bool:
        """Ask for the settings password unless already unlocked; True when allowed."""
        if self._unlocked:
            self._lock_timer.start()  # keep unlocked while being used
            return True
        parent = self if self.isVisible() else None
        wait = self.gate.seconds_locked()
        if wait:
            QMessageBox.warning(parent, APP_NAME, f"Too many wrong passwords. Try again in {wait} seconds.")
            return False
        dialog = QInputDialog(parent)
        dialog.setWindowTitle(f"{APP_NAME}: settings password")
        dialog.setLabelText(f"Enter the settings password to {purpose}:")
        dialog.setTextEchoMode(QLineEdit.EchoMode.Password)
        dialog.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        dialog.setWindowIcon(self._icon_on)
        if not dialog.exec():
            return False
        if self.gate.check(dialog.textValue(), self.settings.settings_password_hash):
            self._unlocked = True
            self._lock_timer.start()
            self.lock_button.setEnabled(True)
            logging.info("Settings unlocked (to %s)", purpose)
            return True
        logging.warning("Wrong settings password (trying to %s)", purpose)
        wait = self.gate.seconds_locked()
        QMessageBox.warning(parent, APP_NAME, "Wrong password." +
                            (f"\n\nToo many wrong passwords. Try again in {wait} seconds." if wait else ""))
        return False

    def lock_settings(self) -> None:
        self._lock_timer.stop()
        if not self._unlocked:
            return
        self._unlocked = False
        self.lock_button.setEnabled(False)
        if self.pages.currentIndex() not in OPEN_PAGES:
            self.nav.blockSignals(True)
            self.nav.setCurrentRow(0)
            self.nav.blockSignals(False)
            self.pages.setCurrentIndex(0)
        logging.info("Settings locked")

    def change_password(self) -> None:
        if not self.unlock("change the settings password"):
            return
        new, ok = QInputDialog.getText(self, APP_NAME, "New settings password (at least 6 characters):",
                                       QLineEdit.EchoMode.Password)
        if not ok:
            return
        if len(new) < 6:
            QMessageBox.warning(self, APP_NAME, "The password must have at least 6 characters.")
            return
        again, ok = QInputDialog.getText(self, APP_NAME, "Enter the new password again:", QLineEdit.EchoMode.Password)
        if not ok:
            return
        if again != new:
            QMessageBox.warning(self, APP_NAME, "The passwords are different. The password was not changed.")
            return
        self.settings.settings_password_hash = hash_password(new)
        self._schedule_save()
        logging.info("Settings password changed")
        QMessageBox.information(self, APP_NAME, "The settings password was changed.")

    def reset_password(self) -> None:
        if not self.unlock("reset the settings password"):
            return
        if QMessageBox.question(self, APP_NAME, "Go back to the default settings password?") \
                != QMessageBox.StandardButton.Yes:
            return
        self.settings.settings_password_hash = ""
        self._schedule_save()
        logging.info("Settings password reset to the default")

    def request_quit(self) -> None:
        if self.unlock("quit Swift Screen Reader"):
            self.quit()

    def quit(self) -> None:
        logging.info("Quitting")
        if self._save_timer.isActive():
            self._save_timer.stop()
            self._save_settings()
        self.service.stop()
        self.hotkeys.stop()
        self.screen_cover.hide()
        QApplication.instance().focusChanged.disconnect(self._on_focus_changed)
        self.tray.hide()
        QApplication.quit()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=EXE_NAME, description=f"{APP_NAME} (system tray)")
    parser.add_argument("--minimized", action="store_true", help="start hidden in the system tray")
    parser.add_argument("--select", action="store_true", help="start by selecting the capture area")
    parser.add_argument("--capture", action="store_true", help="take a screenshot and exit (see the CLI for options)")
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    parser.add_argument("--replace", type=int, metavar="PID", help=argparse.SUPPRESS)
    args, qt_args = parser.parse_known_args(sys.argv[1:] if argv is None else argv)

    if args.replace:
        # Restarted (e.g. as administrator): let the old copy exit and release the pipe first.
        from .elevation import wait_for_exit

        wait_for_exit(args.replace, 15)

    # Single instance: hand the request to the running copy instead of starting another one.
    request = {"cmd": "select" if args.select else ("ping" if args.minimized else "show")}
    if ipc.request(request) is not None:
        return 0
    if not ipc.acquire_instance_lock():
        # Another copy is starting right now; pass the request on once it is listening.
        for _ in range(100):
            time.sleep(0.1)
            if ipc.request(request) is not None:
                break
        return 0

    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setOrganizationName(COMPANY)
    app.setQuitOnLastWindowClosed(False)
    signal.signal(signal.SIGINT, signal.SIG_DFL)

    emitter = LogEmitter()
    handler = QtLogHandler(emitter)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    log_file = setup_file_logging()

    window = MainWindow(emitter, log_file)
    if not window.start_service():
        QMessageBox.critical(None, APP_NAME, f"{APP_NAME} could not open its pipe: another copy may be running.")
        return 1
    if args.select or window.settings.area is None and not args.minimized:
        window.show_window()
        if args.select:
            window.select_area()
    elif not args.minimized or not QSystemTrayIcon.isSystemTrayAvailable():
        window.show_window()
    if window.settings.check_updates:
        QTimer.singleShot(5000, lambda: window.check_for_updates(silent=True))
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
