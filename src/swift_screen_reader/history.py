"""Transaction history (the .json records next to the screenshots) and clean-up of old files.

Clean-up only touches files this app wrote: transaction records (JSON with the app's fields), screenshots
that have such a record or match the configured file name pattern, leftover temp files, and rotated log
files. Other files in the same folders are never deleted, even if the screenshots folder is shared.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from .jcc import charged_and_tip

DAY = 86400
RECORD_KEYS = {"id", "status", "image", "ocr"}
LOG_NAME = "activity.log"
# Lives in the screenshots folder but is not a transaction record, so clean-up never deletes it.
CASHOUTS_FILE = "tips-cashouts.json"


@dataclass
class Usage:
    files: int = 0
    size: int = 0

    def add(self, path: Path) -> None:
        try:
            self.size += path.stat().st_size
            self.files += 1
        except OSError:
            pass


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("bytes", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "bytes" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} bytes"


def read_record(path: Path) -> dict | None:
    """A transaction record written by this app, or None."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and RECORD_KEYS <= data.keys() else None


def load_transactions(folder: Path, limit: int = 5000) -> list[dict]:
    """Records, newest first (by start time, then file name)."""
    if not folder.is_dir():
        return []
    files = sorted(folder.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:limit]
    records = []
    for path in files:
        record = read_record(path)
        if record is not None:
            record["_json"] = str(path)
            records.append(record)
    records.sort(key=lambda r: (r.get("started") or "", r.get("id") or ""), reverse=True)
    return records


def name_pattern(file_name: str) -> re.Pattern:
    """Regex for screenshot names made from the file name pattern ({timestamp}, {date}, {time})."""
    stem = Path(file_name or "screenshot_{timestamp}.png").stem
    regex = re.escape(stem)
    for placeholder in ("timestamp", "date", "time"):
        regex = regex.replace(re.escape("{" + placeholder + "}"), r"[0-9_.\-]+")
    return re.compile(rf"^{regex}\.png$", re.IGNORECASE)


def _owned_files(folder: Path, file_name: str) -> tuple[list[Path], list[Path], list[Path]]:
    """(records, screenshots, temp files) in the screenshots folder that this app wrote."""
    if not folder.is_dir():
        return [], [], []
    records = [p for p in folder.glob("*.json") if read_record(p) is not None]
    record_stems = {p.stem for p in records}
    pattern = name_pattern(file_name)
    images = [p for p in folder.glob("*.png") if p.stem in record_stems or pattern.match(p.name)]
    temps = [p for p in folder.glob(".*.tmp") if p.name.startswith(".")]
    return records, images, temps


def load_cashouts(folder: Path) -> list[dict]:
    """Tip cash-outs, oldest first: {at, totals {currency: amount}, count, ids}."""
    try:
        data = json.loads((folder / CASHOUTS_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as exc:
        raise OSError(f"Could not read {folder / CASHOUTS_FILE}: {exc}") from exc
    return [c for c in data.get("cashouts", []) if isinstance(c, dict)] if isinstance(data, dict) else []


@dataclass
class OpenTips:
    """Tips of approved payments that were not cashed out yet."""
    totals: dict
    ids: list
    since: str = ""  # time of the last cash-out, empty if never


def open_tips(records: list[dict], cashouts: list[dict]) -> OpenTips:
    # Tracked by transaction id, not by time, so a tip found later by a re-check is not missed.
    paid = {i for c in cashouts for i in c.get("ids") or []}
    totals: dict[str, Decimal] = {}
    ids = []
    for record in records:
        tip = (record.get("payment") or {}).get("tip")
        if record.get("status") != "approved" or not tip or record.get("id") in paid:
            continue
        try:
            value = Decimal(tip)
        except ArithmeticError:
            continue
        if value > 0:
            currency = record.get("currency") or ""
            totals[currency] = totals.get(currency, Decimal("0")) + value
            ids.append(record.get("id"))
    return OpenTips(totals, ids, cashouts[-1].get("at", "") if cashouts else "")


def add_cashout(folder: Path, tips: OpenTips) -> dict:
    cashouts = load_cashouts(folder)
    entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "totals": {c: str(v) for c, v in tips.totals.items()},
             "count": len(tips.ids), "ids": tips.ids}
    path = folder / CASHOUTS_FILE
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps({"cashouts": cashouts + [entry]}, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return entry


def update_record_after_recheck(path: Path, outcome) -> None:
    """Store a JCC re-check result in a transaction record (and the new outcome if it is now clear)."""
    record = read_record(path)
    if record is None:
        return
    payment = record.setdefault("payment", {})
    payment.setdefault("rechecks", None)
    payment["rechecks"] = (payment["rechecks"] or []) + [
        {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "result": outcome.kind, "message": outcome.message}]
    if outcome.kind != "unknown":
        record["status"], record["message"] = outcome.kind, outcome.message
        payment.update({"auth_code": outcome.auth_code, "response_code": outcome.response_code or None,
                        "details": outcome.details or payment.get("details"),
                        "operator_message": " ".join(p for p in (outcome.title, outcome.instruction) if p) or None})
        try:
            amount = Decimal(record["amount"]) if record.get("amount") else None
        except ArithmeticError:
            amount = None
        charged, tip = charged_and_tip(outcome.kind, payment.get("details") or {}, amount)
        payment["charged"] = str(charged) if charged is not None else None
        payment["tip"] = str(tip) if tip is not None else None
    record.pop("_json", None)
    tmp = path.with_name(f".{path.name}.recheck.tmp")
    tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _rotated_logs(folder: Path) -> list[Path]:
    """Rotated daily logs (activity.log.2026-11-30); never the current activity.log."""
    if not folder.is_dir():
        return []
    return [p for p in folder.glob(f"{LOG_NAME}.*") if p.is_file()]


def usage(screenshots: Path, logs: Path, file_name: str) -> dict[str, Usage]:
    records, images, temps = _owned_files(screenshots, file_name)
    result = {"screenshots": Usage(), "records": Usage(), "logs": Usage()}
    for path in images + temps:
        result["screenshots"].add(path)
    for path in records:
        result["records"].add(path)
    for path in [*_rotated_logs(logs), logs / LOG_NAME]:
        if path.exists():
            result["logs"].add(path)
    return result


def _older(path: Path, days: int | None) -> bool:
    if days is None:
        return True
    try:
        return path.stat().st_mtime < time.time() - days * DAY
    except OSError:
        return False


def _delete(paths: list[Path]) -> tuple[int, int]:
    count = size = 0
    for path in paths:
        try:
            file_size = path.stat().st_size
            path.unlink()
            count += 1
            size += file_size
        except OSError as exc:
            logging.warning("Could not delete %s: %s", path, exc)
    return count, size


def clean_history(screenshots: Path, file_name: str, older_than_days: int | None,
                  images_only: bool = False) -> tuple[int, int]:
    """Delete screenshots (and their records unless images_only) older than N days, or all if None.

    Returns (files deleted, bytes freed).
    """
    records, images, temps = _owned_files(screenshots, file_name)
    victims = [p for p in images if _older(p, older_than_days)]
    victims += [p for p in temps if _older(p, 1)]  # stale temp files from an interrupted save
    if not images_only:
        victims += [p for p in records if _older(p, older_than_days)]
    return _delete(victims)


def clean_logs(logs: Path, older_than_days: int | None) -> tuple[int, int]:
    """Delete rotated log files older than N days, or all rotated ones if None (the current log is kept)."""
    return _delete([p for p in _rotated_logs(logs) if _older(p, older_than_days)])
