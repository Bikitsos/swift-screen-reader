"""JCC Cloud ECR: card payments on JCC in-store terminals through JCC's cloud API.

Docs and the signing recipe: docs/jcc-cloud-ecr-notes.md. Standard library only (urllib), so the
command-line exe stays small. Card data that must never be stored (track 2, PIN, encrypted PAN, expiry,
cardholder name, CVM results) is dropped as soon as a response arrives.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import random
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from . import __version__

TEST_BASE_URL = "https://devapihub.test-jcc.com.cy/ecrMS"
# JCC's API sits behind Cloudflare, which rejects Python's default "Python-urllib" agent.
USER_AGENT = f"SwiftScreenReader/{__version__} (Windows)"
API = "/api/v1"
REQUEST_TIMEOUT = 40  # NewTransaction itself waits up to 30 s for the terminal
POLL_INTERVAL = 1.5
POLL_LIMIT = 190  # JCC keeps a terminal busy for up to 180 s
SIM_OFF, SIM_APPROVE, SIM_DECLINE, SIM_RANDOM = "", "A", "D", "R"
RANDOM_APPROVE_SHARE = 0.8  # test mode "random": 80 % approved, 20 % declined
SIM_LABELS = {SIM_APPROVE: "always approve", SIM_DECLINE: "always decline",
              SIM_RANDOM: f"random, {RANDOM_APPROVE_SHARE:.0%} approve"}

ISO_CURRENCY = {"EUR": "978", "USD": "840", "GBP": "826"}
SENSITIVE = {"track2Data", "pinValue", "panEncrypted", "expiryDate", "cardholderName", "cvmResults", "tokenNo"}
PLACEHOLDER_TEXTS = {"response text message", "error code"}

APPROVED, PARTIAL, DECLINED, ERROR, UNKNOWN = "approved", "partial", "declined", "error", "unknown"

# Operator instructions shared by several codes.
_OTHER_CARD = "Ask the customer for another card or another way to pay. Nothing was charged."
_RETRY = "Nothing was charged. Try the payment again."
_CHECK = ("Check the card terminal: if it shows the payment as approved, finish the sale on the POS. "
          "Do not charge again. Home \u2192 Check payment again asks JCC later.")
_SUPPORT = "Nothing was charged. Use another way to pay and call JCC support."
_MANAGER = "Nothing was charged. A manager should check the card terminal and the JCC settings."

# Every JCC unified response code: (outcome, JCC's meaning, operator title, operator instruction).
# A payment is only "approved" on an approval code; codes that mean success for another operation
# (handshake, close batch, ...) and anything unexpected count as "unknown", never as "failed", so a
# payment that may have gone through is not charged twice.
CODES: dict[str, tuple[str, str, str, str]] = {
    "00": (APPROVED, "Online approved", "Transaction successful", ""),
    "01": (APPROVED, "Offline approved", "Transaction successful", ""),
    "70": (APPROVED, "Online approved (loyalty/gift)", "Transaction successful", ""),
    "71": (APPROVED, "Offline approved (loyalty/gift)", "Transaction successful", ""),
    "04": (PARTIAL, "Partial approval", "Partially paid", ""),  # instruction built with the amounts

    "10": (DECLINED, "Declined by the card issuer", "Card declined", _OTHER_CARD),
    "12": (DECLINED, "Offline declined (not allowed)", "Card declined", _OTHER_CARD),
    "13": (DECLINED, "Offline declined (installments)", "Card declined", _OTHER_CARD),
    "17": (DECLINED, "Balance not available", "Card declined", _OTHER_CARD),
    "20": (DECLINED, "Magnetic stripe not allowed", "Use the card's chip",
           "Insert the card (chip) or tap it, instead of swiping. Nothing was charged; try again."),
    "21": (DECLINED, "Card number does not match", "Card declined", _OTHER_CARD),
    "22": (DECLINED, "Chip card removed too early", "Card removed too early",
           "Insert the card again and leave it in until the terminal says so. Nothing was charged; try again."),
    "30": (DECLINED, "Cancelled on the terminal", "Payment cancelled",
           "The payment was cancelled on the card terminal. Nothing was charged."),
    "31": (DECLINED, "Terminal timeout", "Payment timed out", _RETRY),
    "32": (DECLINED, "No card presented in time", "No card presented",
           "The customer did not present a card in time. Nothing was charged; try again."),
    "72": (DECLINED, "Online declined (loyalty/gift)", "Card declined", _OTHER_CARD),
    "73": (DECLINED, "Offline declined (loyalty/gift)", "Card declined", _OTHER_CARD),
    "81": (DECLINED, "Loyalty card not accepted", "Card not accepted", _OTHER_CARD),
    "90": (DECLINED, "Terminal returned to its menu", "Payment cancelled",
           "The card terminal left the payment (menu). Nothing was charged; try again."),
    "95": (DECLINED, "Card reader busy / card still inserted", "Card reader busy",
           "Remove any card from the terminal, then try again. Nothing was charged."),
    "EC": (DECLINED, "Expired card", "Card expired", _OTHER_CARD),
    "NF": (DECLINED, "Local card or currency conversion not allowed", "Card not accepted", _OTHER_CARD),

    "18": (ERROR, "Bank host not available", "Bank not reachable",
           "The terminal could not reach the bank. Nothing was charged. Try again in a moment, or use another "
           "way to pay."),
    "40": (ERROR, "No connection", "No connection",
           "The card terminal has no connection. Nothing was charged. Check its network and try again."),
    "11": (ERROR, "Batch must be closed", "Card terminal needs end of day",
           "The terminal's batch must be closed (end of day) before it takes payments. Nothing was charged. "
           "A manager should close the batch on the terminal."),
    "16": (ERROR, "Close batch failed", "Card terminal problem", _MANAGER),
    "19": (ERROR, "Merchant or terminal id not available", "Card terminal not set up", _MANAGER),
    "96": (ERROR, "Card reader possibly tampered", "Card terminal security alert",
           "Stop using this card terminal and call JCC support. Nothing was charged."),
    "97": (ERROR, "Card reader disconnected", "Card reader disconnected",
           "Check the card terminal's cables and power, then try again. Nothing was charged. If it keeps "
           "happening, call JCC support."),
    "IM": (ERROR, "Invalid security code (MAC) from the bank", "Card terminal problem", _SUPPORT),
    "94": (ERROR, "Request field format error", "Payment request rejected", _SUPPORT),
    "99": (ERROR, "Cashier request format error", "Payment request rejected", _SUPPORT),
    "98": (ERROR, "Unknown transaction or auth code", "Payment request rejected", _SUPPORT),
    "IS": (ERROR, "Currency data error", "Payment request rejected", _MANAGER),
    "ID": (ERROR, "Invalid transaction data", "Payment request rejected", _SUPPORT),
    "14": (ERROR, "No matching transaction / already voided", "Payment request rejected", _SUPPORT),
    "27": (ERROR, "Cashback amount exceeded", "Payment request rejected", _SUPPORT),
    "28": (ERROR, "Cashback not allowed", "Payment request rejected", _SUPPORT),
    "29": (ERROR, "Cashback not supported", "Payment request rejected", _SUPPORT),
    "80": (ERROR, "Invalid loyalty flag", "Payment request rejected", _SUPPORT),

    "02": (UNKNOWN, "Already completed", "Payment status unknown", _CHECK),
    "CA": (UNKNOWN, "Card accepted, no final answer", "Payment status unknown", _CHECK),
    "50": (UNKNOWN, "Hold: payment result timeout", "Payment status unknown", _CHECK),
    "51": (UNKNOWN, "Currency conversion (DCC) alert", "Payment status unknown", _CHECK),
    "53": (UNKNOWN, "BOC loyalty alert", "Payment status unknown", _CHECK),
    "54": (UNKNOWN, "Cashback alert", "Payment status unknown", _CHECK),
    "05": (UNKNOWN, "Handshake approved (not a payment answer)", "Payment status unknown", _CHECK),
    "06": (UNKNOWN, "Card number captured (not a payment answer)", "Payment status unknown", _CHECK),
    "07": (UNKNOWN, "Admin approved (not a payment answer)", "Payment status unknown", _CHECK),
    "15": (UNKNOWN, "Close batch succeeded (not a payment answer)", "Payment status unknown", _CHECK),
    "ZZ": (UNKNOWN, "Unknown error on the terminal", "Payment status unknown", _CHECK),
}
RESPONSE_CODES = {code: meaning for code, (_, meaning, _, _) in CODES.items()}

# Problems before or around the request, not answered by the terminal.
NOT_SET_UP = ("Card payments not set up", "Nothing was charged. A manager should complete the JCC settings on the "
              "Payment page.")
LOGIN_REFUSED = ("Card payments not set up", "JCC refused the login. Nothing was charged. A manager should check "
                 "the App Id and App secret on the Payment page.")
REQUEST_REJECTED = ("Payment request rejected", "JCC rejected the request. Nothing was charged. A manager should check "
                    "the JCC settings (Terminal Id) on the Payment page.")
TERMINAL_OFFLINE = ("Card terminal offline", "Nothing was charged. Turn the card terminal on and check that it is "
                    "connected to the network and in Cloud ECR mode, then try again.")
SERVICE_PROBLEM = ("JCC service problem", "Nothing was charged. Try again; if it keeps happening, use another way to pay.")
NO_CONNECTION = ("No connection to JCC", "Nothing was charged. Check this PC's internet connection and try again.")
NO_ANSWER = ("Payment status unknown", _CHECK)


class JccError(Exception):
    """A request failed. `sent` is True when JCC may have received it (the outcome is then unknown)."""

    def __init__(self, message: str, sent: bool = False, status: int = 0) -> None:
        super().__init__(message)
        self.sent = sent
        self.status = status


@dataclass
class JccConfig:
    base_url: str
    app_id: str
    app_secret: str
    terminal_id: str
    language: str = "en"
    print_receipt: bool = True
    simulate: str = SIM_OFF

    def problems(self) -> list[str]:
        out = []
        if not self.base_url.startswith("https://"):
            out.append("the JCC address must start with https://")
        if not self.app_id.isdigit():
            out.append("App Id is missing")
        if not self.app_secret:
            out.append("App secret is missing")
        if not (self.terminal_id.isdigit() and len(self.terminal_id) == 12):
            out.append("Terminal Id must be 12 digits")
        return out


@dataclass
class JccOutcome:
    """Result of a payment: kind is approved / partial / declined / error / unknown.

    `message` is the technical description (log, .json, Home page); `title` and `instruction` are what the
    operator sees on the payment screen.
    """

    kind: str
    message: str
    transaction_id: str = ""
    system_id: str = ""
    response_code: str = ""
    auth_code: str = ""
    details: dict = field(default_factory=dict)
    title: str = ""
    instruction: str = ""


def _outcome(kind: str, message: str, screen: tuple[str, str], system_id: str = "", transaction_id: str = "") -> JccOutcome:
    return JccOutcome(kind, message, transaction_id, system_id, title=screen[0], instruction=screen[1])


# -- signing ------------------------------------------------------------------------


def encode_uri(url: str) -> str:
    """JavaScript encodeURIComponent(url).toLowerCase(), as in JCC's Postman script."""
    return urllib.parse.quote(url, safe="-_.!~*'()").lower()


def sign(app_id: str, app_secret: str, method: str, url: str, body: bytes, timestamp_ms: int, nonce: str) -> str:
    body_hash = base64.b64encode(hashlib.sha256(body).digest()).decode() if body else ""
    raw = f"{app_id}{method.upper()}{encode_uri(url)}{timestamp_ms}{nonce}{body_hash}"
    key = base64.b64decode(app_secret)
    signature = base64.b64encode(hmac.new(key, raw.encode("utf-8"), hashlib.sha256).digest()).decode()
    return f"hmacauth {app_id}:{signature}:{nonce}:{timestamp_ms}"


# -- client -------------------------------------------------------------------------


def _ssl_contexts() -> list[tuple[str, ssl.SSLContext]]:
    """Certificate checks to try, in order. Verification is never turned off.

    1. Windows' own certificate verification (truststore): like a browser, it downloads missing root
       certificates on demand and trusts company/antivirus roots installed on the PC. Python's default
       context only reads roots already in the store, which a fresh POS often lacks (JCC's chain ends at
       DigiCert Global Root CA).
    2. Mozilla's root list (certifi), for PCs where Windows can't fetch roots (automatic updates off).
    """
    contexts = []
    try:
        import truststore

        contexts.append(("Windows", truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)))
    except Exception as exc:  # noqa: BLE001
        logging.debug("truststore unavailable: %s", exc)
    try:
        import certifi

        contexts.append(("certifi", ssl.create_default_context(cafile=certifi.where())))
    except Exception as exc:  # noqa: BLE001
        logging.debug("certifi unavailable: %s", exc)
    contexts.append(("Python", ssl.create_default_context()))
    return contexts


_good_context: tuple[str, ssl.SSLContext] | None = None


def _is_certificate_error(exc: BaseException) -> bool:
    reason = getattr(exc, "reason", exc)
    return isinstance(reason, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(reason)


class JccClient:
    def __init__(self, config: JccConfig) -> None:
        self.config = config

    def url(self, path: str, query: dict | None = None) -> str:
        url = self.config.base_url.rstrip("/") + API + path
        return url + ("?" + urllib.parse.urlencode(query) if query else "")

    def request(self, method: str, path: str, body: dict | None = None, query: dict | None = None,
                auth: bool = True, timeout: float = 20) -> tuple[int, object]:
        url = self.url(path, query)
        data = json.dumps(body, separators=(",", ":")).encode("utf-8") if body is not None else b""
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if data:
            headers["Content-Type"] = "application/json"
        if auth:
            headers["Authorization"] = sign(self.config.app_id, self.config.app_secret, method, url, data,
                                            int(time.time() * 1000), str(uuid.uuid4()))
        req = urllib.request.Request(url, data=data or None, method=method, headers=headers)
        global _good_context
        candidates = [_good_context] if _good_context else _ssl_contexts()
        for index, (name, context) in enumerate(candidates):
            try:
                with urllib.request.urlopen(req, timeout=timeout, context=context) as response:
                    if _good_context is None:
                        _good_context = (name, context)
                        logging.info("JCC: HTTPS certificate verified (%s certificate store)", name)
                    return response.status, _json(response.read())
            except urllib.error.HTTPError as exc:
                _good_context = _good_context or (name, context)
                return exc.code, _json(exc.read())
            except urllib.error.URLError as exc:
                if _is_certificate_error(exc):
                    # The handshake failed, so nothing was sent: safe to try the next certificate store.
                    logging.warning("JCC: certificate check failed with the %s certificate store: %s", name, exc.reason)
                    if index + 1 < len(candidates):
                        continue
                    _good_context = None
                    raise JccError("Could not verify JCC's HTTPS certificate. Check the PC's date and time, and "
                                   "that Windows can update its root certificates (or a proxy/antivirus is not "
                                   f"replacing it): {exc.reason}", sent=False) from exc
                reason = exc.reason
                # Name lookup or connection refused: the request never left this PC.
                refused = isinstance(reason, (socket.gaierror, ConnectionRefusedError))
                raise JccError(f"Could not reach JCC ({reason})", sent=not refused) from exc
            except (TimeoutError, socket.timeout) as exc:
                raise JccError("JCC did not answer in time", sent=True) from exc
            except OSError as exc:
                raise JccError(f"Connection to JCC failed ({exc})", sent=True) from exc
        raise JccError("No way to verify JCC's HTTPS certificate", sent=False)

    # -- calls ----------------------------------------------------------------------

    def health(self) -> str:
        status, data = self.request("GET", "/Health/Get", auth=False)
        if status != 200 or not isinstance(data, dict):
            raise JccError(f"JCC health check failed (HTTP {status})", status=status)
        bad = [i.get("name") for i in data.get("items", []) if i.get("status") != "Healthy"]
        return data.get("status", "?") + (f" (not healthy: {', '.join(bad)})" if bad else "")

    def active_terminals(self) -> list[str]:
        status, data = self.request("GET", "/Merchant/GetActiveTerminals")
        if status == 404 and isinstance(data, dict) and "ActiveTerminals" in data:
            # The login worked; JCC just has no terminal of this App Id online right now.
            return []
        if status != 200:
            raise JccError(_http_message(status, data), status=status)
        return [t.get("terminalId", "") for t in data or [] if t.get("terminalId")]

    def get_transaction(self, transaction_id: str) -> tuple[int, object]:
        return self.request("GET", "/Transaction/GetTransaction", query={"id": transaction_id})

    def check_connection(self, system_id: str) -> JccOutcome:
        return self._run(self._body(system_id, "CheckConnection", None, None, simulate=SIM_OFF), None)

    def pay(self, amount: Decimal, currency: str, system_id: str, cancelled: threading.Event | None = None) -> JccOutcome:
        return self._run(self._body(system_id, "Payment", amount, currency), cancelled)

    # -- internals ------------------------------------------------------------------

    def _body(self, system_id: str, kind: str, amount: Decimal | None, currency: str | None,
              simulate: str | None = None) -> dict:
        c = self.config
        payload: dict = {"language": c.language or None}
        if amount is not None:
            payload["amount"] = float(amount.quantize(Decimal("0.01")))
            payload["prepareReceiptIndicator"] = c.print_receipt
            payload["currencyCode"] = ISO_CURRENCY.get((currency or "").upper())
        body = {"systemId": system_id, "terminalId": c.terminal_id, "transactionType": kind, "runAsync": False,
                "payload": payload}
        sim = c.simulate if simulate is None else simulate
        if sim == SIM_RANDOM:
            sim = SIM_APPROVE if random.random() < RANDOM_APPROVE_SHARE else SIM_DECLINE
        if sim:
            body["posSimRespType"] = sim
        return body

    def _run(self, body: dict, cancelled: threading.Event | None) -> JccOutcome:
        system_id = body["systemId"]
        logging.info("JCC: %s %s to terminal %s (systemId %s%s)", body["transactionType"],
                     body["payload"].get("amount", ""), body["terminalId"], system_id,
                     f", simulated {body['posSimRespType']}" if body.get("posSimRespType") else "")
        try:
            status, data = self.request("POST", "/Transaction/NewTransaction", body=body, timeout=REQUEST_TIMEOUT)
        except JccError as exc:
            if exc.sent:
                return _outcome(UNKNOWN, f"{exc}; the payment may have reached the terminal", NO_ANSWER, system_id)
            return _outcome(ERROR, str(exc), NO_CONNECTION, system_id)
        if status == 200:
            return interpret(data, system_id)
        if status in (401, 403):
            return _outcome(ERROR, _http_message(status, data), LOGIN_REFUSED, system_id)
        if status in (400, 404):
            message = _http_message(status, data)
            screen = TERMINAL_OFFLINE if "offline" in message.lower() else REQUEST_REJECTED
            return _outcome(ERROR, message, screen, system_id)
        if status != 202:
            # A server error can happen after the payment was passed to the terminal.
            return _outcome(UNKNOWN, _http_message(status, data), NO_ANSWER, system_id)

        transaction_id = data.get("id", "") if isinstance(data, dict) else ""
        logging.info("JCC: waiting for the terminal (transaction %s)", transaction_id)
        if not transaction_id:
            return _outcome(UNKNOWN, "JCC accepted the payment but sent no transaction id", NO_ANSWER, system_id)
        return self.wait(transaction_id, system_id, cancelled)

    def wait(self, transaction_id: str, system_id: str = "", cancelled: threading.Event | None = None,
             limit: float | None = None) -> JccOutcome:
        deadline = time.monotonic() + (POLL_LIMIT if limit is None else limit)
        last_problem = ""
        while time.monotonic() < deadline:
            if cancelled is not None and cancelled.wait(POLL_INTERVAL):
                break
            if cancelled is None:
                time.sleep(POLL_INTERVAL)
            try:
                status, data = self.get_transaction(transaction_id)
            except JccError as exc:
                last_problem = str(exc)
                continue  # temporary network problem: keep trying until the limit
            if status == 200:
                outcome = interpret(data, system_id)
                outcome.transaction_id = outcome.transaction_id or transaction_id
                return outcome
            if status != 202:
                last_problem = _http_message(status, data)
        why = f" (last problem: {last_problem})" if last_problem else ""
        return _outcome(UNKNOWN, f"No answer from the card terminal in time{why}", NO_ANSWER, system_id, transaction_id)


def interpret(data: object, system_id: str = "") -> JccOutcome:
    """Map a TransactionCreated response to an outcome."""
    if not isinstance(data, dict):
        return _outcome(UNKNOWN, "JCC sent an unreadable answer", NO_ANSWER, system_id)
    results = data.get("results") or []
    transaction_id = data.get("id", "")
    if not results:
        return _outcome(UNKNOWN, "JCC sent no terminal result", NO_ANSWER, system_id, transaction_id)
    result = results[-1]
    response = dict(result.get("transactionResponse") or {})
    for key in SENSITIVE:
        response.pop(key, None)
    code = str(result.get("responseCode") or response.get("responseCode") or "").strip().upper()
    kind, text, title, instruction = CODES.get(
        code, (UNKNOWN, f"Unrecognised response code {code or '(none)'}", NO_ANSWER[0], NO_ANSWER[1]))
    terminal_text = (response.get("responseTextMessage") or result.get("errorCode") or "").strip()
    if terminal_text.lower() in PLACEHOLDER_TEXTS:
        terminal_text = ""  # the test environment's dummy responses fill in field names
    message = f"{text}" + (f" ({terminal_text})" if terminal_text and terminal_text.lower() != text.lower() else "")
    details = {
        "status": result.get("status"),
        "error_code": result.get("errorCode"),
        **{k: response.get(k) for k in ("receiptNo", "batchNo", "rrnFinancialAuthorization", "terminalNo",
                                        "finalAmount", "modifiedAmount", "netAmount", "currencyCode",
                                        "cardProduct", "entryMode",
                                        "accountNumber", "dateTime", "transactionReceiptTicket", "hostResponse")
           if response.get(k) not in (None, "")},
    }
    if kind == PARTIAL:
        paid = cents_to_amount(response.get("finalAmount"))
        message = f"Partial approval: only {paid if paid is not None else 'part of the amount'} was paid"
    auth = (response.get("authCode") or "") if kind in (APPROVED, PARTIAL) else ""
    return JccOutcome(kind, message, transaction_id, system_id or str(result.get("systemId", "")), code, auth, details,
                      title, instruction)


def cents_to_amount(value: object) -> Decimal | None:
    """JCC's finalAmount is in cents ("700" = 7.00)."""
    try:
        return (Decimal(str(value).strip()) / 100).quantize(Decimal("0.01"))
    except (ArithmeticError, ValueError):
        return None


def charged_and_tip(kind: str, details: dict, amount: Decimal | None) -> tuple[Decimal | None, Decimal | None]:
    """What the card was charged and the tip the customer added on the terminal, for an approved payment.

    The app never sends a tip; the customer adds it on the terminal and JCC reports the tip itself in
    modifiedAmount or netAmount (cents). Without a tip those hold 0, the amount sent or finalAmount. As a
    fallback, a finalAmount above the amount sent is a total that includes a tip.
    """
    if kind != APPROVED or amount is None or not details:
        return None, None
    final = cents_to_amount(details.get("finalAmount"))
    tip = None
    for key in ("modifiedAmount", "netAmount"):
        value = cents_to_amount(details.get(key))
        if value and value > 0 and value not in (amount, final):
            tip = value
            break
    if tip is None and final is not None and final > amount:
        tip = final - amount
    if tip is not None:
        return amount + tip, tip
    return (final if final else None), None


_last_system_id = ""
_system_id_lock = threading.Lock()


def new_system_id(now: datetime | None = None) -> str:
    """Unique 12-digit numeric id (YYMMDDhhmmss), bumped by a second if two payments start in the same second."""
    global _last_system_id
    with _system_id_lock:
        candidate = (now or datetime.now()).strftime("%y%m%d%H%M%S")
        if candidate <= _last_system_id:
            candidate = f"{int(_last_system_id) + 1:012d}"
        _last_system_id = candidate
        return candidate


def _json(raw: bytes) -> object:
    try:
        return json.loads(raw.decode("utf-8")) if raw else None
    except ValueError:
        return raw.decode("utf-8", "replace")[:300]


def _http_message(status: int, data: object) -> str:
    if status in (401, 403):
        return f"JCC refused the login (HTTP {status}): check the App Id and App secret"
    if isinstance(data, dict):
        parts = []
        for key, value in data.items():
            if key in ("type", "title", "status", "traceId"):
                continue
            parts.append(f"{key}: {' '.join(value) if isinstance(value, list) else value}")
        if data.get("errors"):
            parts = [f"{k}: {' '.join(v)}" for k, v in data["errors"].items()]
        if parts:
            return f"JCC error (HTTP {status}): " + "; ".join(str(p) for p in parts)[:400]
    return f"JCC error (HTTP {status}){': ' + str(data)[:200] if data else ''}"
