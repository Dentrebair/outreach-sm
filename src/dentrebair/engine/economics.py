"""Economics computed by code, never by the model (FR-09, CR-001 §12, AT-34, AT-35).

The model proposes inputs. Each input has a low, base and high value, says whether it is evidenced (citing a claim
whose text or quotes contain that number) or an assumption, and stays null when unknown. Code then:
  * downgrades an "evidenced" input to an assumption when the cited claim is not usable or does not contain the
    number;
  * computes every figure itself, in separate lines: cash savings, potential time savings (hours and their value,
    which is not cash), potential revenue recovery, recurring operating cost (running cost, human oversight, error
    handling), net cash per month and payback;
  * leaves a figure null when any input it needs is unknown, and blocks payback (the ROI figure) unless the
    implementation cost and every input of the cash line are known (AT-35: unsupported ROI is blocked);
  * ignores any figure the model computed itself, recording only whether it disagreed.
"""
from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from pydantic import Field

from dentrebair.engine.base import StrictModel

InputKey = Literal["volume_per_month", "minutes_saved_per_item", "loaded_hourly_cost_usd", "cash_cost_removed_per_month_usd",
                   "affected_opportunities_per_month", "recoverable_fraction", "conversion_probability",
                   "average_transaction_value_usd", "recurring_cost_per_month_usd", "oversight_hours_per_month",
                   "error_handling_cost_per_month_usd"]
FRACTIONS = {"recoverable_fraction", "conversion_probability"}
SCENARIOS = ("low", "base", "high")
CENT = Decimal("0.01")


class EconInput(StrictModel):
    key: InputKey
    low: float | None = Field(ge=0)
    base: float | None = Field(ge=0)
    high: float | None = Field(ge=0)
    basis: Literal["evidenced", "assumption"]
    claim: str | None = Field(default=None, pattern=r"^K\d+$")
    note: str = Field(default="", max_length=300)


class ModelFigures(StrictModel):
    """Figures the model may have worked out itself. Never used; only compared."""
    monthly_cash_benefit_usd: float | None = None
    payback_months: float | None = None


def _d(v: float | int | Decimal | None) -> Decimal | None:
    return None if v is None else (v if isinstance(v, Decimal) else Decimal(str(v)))


def numbers_in(text: str) -> set[Decimal]:
    """Every number written in the text: 1,200 / 1200 / 3.5 / 40+ (thousands separators removed)."""
    out = set()
    for m in re.findall(r"\d[\d,]*(?:\.\d+)?", text or ""):
        try:
            out.add(Decimal(m.replace(",", "")).normalize())
        except ArithmeticError:
            continue
    return out


def check_inputs(inputs: list[EconInput], claims: dict[str, dict]) -> tuple[dict[str, dict], list[str]]:
    """`claims`: K-label -> {"usable": bool, "text": claim text plus its quotes}. Returns key -> normalised input."""
    notes: list[str] = []
    kept: dict[str, dict] = {}
    for i in inputs:
        if i.key in kept:
            notes.append(f"{i.key}: listed twice, first kept")
            continue
        values = {s: _d(getattr(i, s)) for s in SCENARIOS}
        if i.key in FRACTIONS and any(v is not None and v > 1 for v in values.values()):
            notes.append(f"{i.key}: a fraction above 1 is impossible, recorded as unknown")
            values = dict.fromkeys(SCENARIOS)
        basis = i.basis
        if basis == "evidenced":
            c = claims.get(i.claim or "")
            if c is None or not c["usable"]:
                basis = "assumption"
                notes.append(f"{i.key}: cites no usable claim, recorded as an assumption")
            elif values["base"] is None or values["base"].normalize() not in numbers_in(c["text"]):
                basis = "assumption"
                notes.append(f"{i.key}: {i.claim} does not state {values['base']}, recorded as an assumption")
        kept[i.key] = {**{s: values[s] for s in SCENARIOS}, "basis": basis, "claim": i.claim if basis == "evidenced" else None,
                       "note": i.note}
    return kept, notes


def _get(inputs: dict[str, dict], key: str, scenario: str) -> Decimal | None:
    return inputs.get(key, {}).get(scenario)


def _mul(*xs: Decimal | None) -> Decimal | None:
    if any(x is None for x in xs):
        return None
    out = Decimal(1)
    for x in xs:
        out *= x
    return out


def _add(*xs: Decimal | None) -> Decimal | None:
    return None if any(x is None for x in xs) else sum(xs, Decimal(0))


def _r(x: Decimal | None) -> str | None:
    return None if x is None else str(x.quantize(CENT, rounding=ROUND_HALF_UP))


def compute(inputs: dict[str, dict], implementation: dict[str, Decimal | None] | None) -> dict:
    """Scenarios low, base and high. Cash and potential lines are kept apart; time saved is not cash saved."""
    scenarios = {}
    for s in SCENARIOS:
        g = lambda k: _get(inputs, k, s)                                         # noqa: E731
        rate = g("loaded_hourly_cost_usd")
        hours = _mul(g("volume_per_month"), g("minutes_saved_per_item"))
        hours = None if hours is None else hours / 60
        oversight = _mul(g("oversight_hours_per_month"), rate)
        operating = _add(g("recurring_cost_per_month_usd"), oversight, g("error_handling_cost_per_month_usd"))
        cash = g("cash_cost_removed_per_month_usd")
        net = None if cash is None or operating is None else cash - operating
        impl = (implementation or {}).get(s)
        payback = impl / net if impl is not None and net is not None and net > 0 else None
        scenarios[s] = {
            "cash_savings_per_month": _r(cash),
            "time_saved_hours_per_month": _r(hours),
            "time_value_per_month_not_cash": _r(_mul(hours, rate)),
            "revenue_recovery_per_month_potential": _r(_mul(g("affected_opportunities_per_month"), g("recoverable_fraction"),
                                                            g("conversion_probability"), g("average_transaction_value_usd"))),
            "operating_cost_per_month": _r(operating),
            "net_cash_per_month": _r(net),
            "implementation_cost": _r(impl),
            "payback_months": _r(payback),
        }
    cash_keys = ["cash_cost_removed_per_month_usd", "recurring_cost_per_month_usd", "oversight_hours_per_month",
                 "loaded_hourly_cost_usd", "error_handling_cost_per_month_usd"]
    missing = [k for k in cash_keys if _get(inputs, k, "base") is None]
    if implementation is None or implementation.get("base") is None:
        missing.append("implementation_cost (operator setting)")
    if scenarios["base"]["net_cash_per_month"] is not None and Decimal(scenarios["base"]["net_cash_per_month"]) <= 0:
        roi = "no payback: the cash saved does not exceed the running cost"
    elif missing:
        roi = "blocked: unknown " + ", ".join(missing)
    else:
        roi = "computed"
    used = [v for v in inputs.values() if any(v[s] is not None for s in SCENARIOS)]
    basis = ("unknown" if not used else "evidenced" if all(v["basis"] == "evidenced" for v in used)
             else "assumption-based")
    return {"currency": "USD", "basis": basis, "roi": roi, "scenarios": scenarios,
            "inputs": {k: {**v, **{s: _r(v[s]) if v[s] is not None else None for s in SCENARIOS}} for k, v in inputs.items()}}


def compare_model(result: dict, model: ModelFigures | None) -> list[str]:
    """AT-35: the model's own arithmetic is never used. Record where it differs from code's."""
    if model is None:
        return []
    notes = []
    base = result["scenarios"]["base"]
    for mine, theirs in (("net_cash_per_month", model.monthly_cash_benefit_usd), ("payback_months", model.payback_months)):
        if theirs is None:
            continue
        ours = base[mine]
        if ours is None:
            notes.append(f"model stated {mine} {theirs}; code cannot support any figure (inputs unknown), so it is not used")
        elif abs(Decimal(ours) - Decimal(str(theirs))) > Decimal("0.5"):
            notes.append(f"model stated {mine} {theirs}; code computed {ours} from the inputs; the model figure is discarded")
    return notes
