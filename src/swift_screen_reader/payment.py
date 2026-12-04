"""Card payment terminals: a simulator and JCC in-store terminals through JCC Cloud ECR."""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from decimal import Decimal

APPROVED = "approved"
DECLINED = "declined"
ERROR = "error"
PARTIAL = "partial"  # only part of the amount was paid
UNKNOWN = "unknown"  # the request may have reached the terminal but no clear answer came back

SIMULATED = "simulated"
JCC = "jcc"
TERMINALS = {SIMULATED: "Simulated terminal (always approves)", JCC: "JCC in-store terminal (Cloud ECR)"}


@dataclass(frozen=True)
class PaymentResult:
    status: str
    message: str
    auth_code: str = ""
    terminal_reference: str = ""  # JCC: the Cloud ECR transaction id, used to check the payment again
    response_code: str = ""
    system_id: str = ""
    details: dict = field(default_factory=dict)
    title: str = ""  # what the operator sees on the payment screen; empty = a generic title
    instruction: str = ""

    @property
    def approved(self) -> bool:
        return self.status == APPROVED


class PaymentTerminal:
    """Interface for a card terminal. `charge` blocks (it runs on a worker thread) and must not raise."""

    name = "terminal"

    def charge(self, amount: Decimal, currency: str, reference: str) -> PaymentResult:
        raise NotImplementedError


class SimulatedTerminal(PaymentTerminal):
    name = "Simulated terminal"

    def __init__(self, delay_seconds: float = 2.0) -> None:
        self.delay_seconds = delay_seconds

    def charge(self, amount: Decimal, currency: str, reference: str) -> PaymentResult:
        time.sleep(max(0.0, self.delay_seconds))
        return PaymentResult(
            APPROVED,
            "Transaction successful",
            auth_code=f"{random.randint(0, 999999):06d}",
            terminal_reference=f"SIM-{reference}",
        )


class JccTerminal(PaymentTerminal):
    name = "JCC in-store terminal"

    def __init__(self, config) -> None:
        self.config = config

    def charge(self, amount: Decimal, currency: str, reference: str) -> PaymentResult:
        from . import jcc

        problems = self.config.problems()
        if problems:
            return PaymentResult(ERROR, "JCC is not set up: " + "; ".join(problems), title=jcc.NOT_SET_UP[0],
                                 instruction=jcc.NOT_SET_UP[1])
        try:
            outcome = jcc.JccClient(self.config).pay(amount, currency, jcc.new_system_id())
        except Exception as exc:  # noqa: BLE001 - must not raise; we can't tell whether it was sent
            return PaymentResult(UNKNOWN, f"Unexpected error talking to JCC: {exc}", title=jcc.NO_ANSWER[0],
                                 instruction=jcc.NO_ANSWER[1])
        final = jcc.cents_to_amount(outcome.details.get("finalAmount"))
        details = dict(outcome.details)
        instruction = outcome.instruction
        # A larger amount is a tip added on the terminal, not a mismatch.
        if outcome.kind == APPROVED and final is not None and Decimal("0.00") < final < amount:
            details["amount_mismatch"] = f"asked {amount}, terminal reports {final}"
        if outcome.kind == PARTIAL:
            if final is not None and Decimal("0") < final < amount:
                instruction = (f"{currency} {final:.2f} was paid by card. Collect the remaining "
                               f"{currency} {amount - final:.2f} another way.")
            else:
                instruction = "Only part of the amount was paid by card. Check the card terminal's receipt and " \
                              "collect the rest another way."
        return PaymentResult(outcome.kind, outcome.message, outcome.auth_code, outcome.transaction_id,
                             outcome.response_code, outcome.system_id, details, outcome.title, instruction)


def create_terminal(settings) -> PaymentTerminal:
    if settings.terminal == SIMULATED:
        return SimulatedTerminal(settings.simulated_seconds)
    if settings.terminal == JCC:
        return JccTerminal(settings.jcc_config())
    raise ValueError(f"Unknown payment terminal {settings.terminal!r}")
