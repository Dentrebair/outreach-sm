"""Automation scope, calculated from workload rather than activity counts.

Definitions (per month, minutes):
  W(a)            = frequency(a) x minutes(a)
  baseline_manual = W(a) x (1 - existing_automation_fraction(a))   for activities with human time
  eliminated      = baseline_manual x elimination_fraction(a)       (from ELIMINATE/SIMPLIFY/STANDARDISE)
  remaining       = baseline_manual - eliminated
  newly(a)        = remaining x automatable(a) x (1 - residual_review(a))
                    -- only if a proposed automation component covers the activity
  scope           = sum(newly) / sum(remaining) x 100

Every activity in the reconstructed process stays in the denominator; an activity without a
workload estimate makes the estimate non-credible instead of silently shrinking the boundary.

The conservative estimate is the minimum scope over all workload values inside the given
ranges, using low automatable fractions and high review fractions. The optimistic estimate
is the symmetric maximum. Both are computed exactly (Dinkelbach iteration on a ratio of sums).
"""
from __future__ import annotations

from dataclasses import dataclass

from dentrebair.schemas.common import Level
from dentrebair.schemas.research import ProcessModel
from dentrebair.schemas.solution import ActivityScope, ScopeResult, SolutionDesign


@dataclass
class _Row:
    ref: str
    w_low: float
    w_central: float
    w_high: float
    f_low: float
    f_central: float
    f_high: float
    eliminated_central: float
    baseline_central: float


def _combined_elimination(fractions: list[float]) -> float:
    keep = 1.0
    for f in fractions:
        keep *= 1.0 - max(0.0, min(1.0, f))
    return 1.0 - keep


def _extreme_ratio(rows: list[tuple[float, float, float]], minimise: bool) -> float | None:
    """rows: (w_low, w_high, f). Extreme of sum(f*w)/sum(w) with w in [w_low, w_high]."""
    if not rows or sum(r[1] for r in rows) <= 0:
        return None
    ws = [r[1] for r in rows]
    ratio = sum(r[2] * w for r, w in zip(rows, ws)) / sum(ws)
    for _ in range(len(rows) + 2):
        if minimise:
            ws = [r[1] if r[2] < ratio else r[0] for r in rows]
        else:
            ws = [r[1] if r[2] > ratio else r[0] for r in rows]
        total = sum(ws)
        if total <= 0:
            return None
        new = sum(r[2] * w for r, w in zip(rows, ws)) / total
        if abs(new - ratio) < 1e-12:
            break
        ratio = new
    return ratio


def compute_scope(process: ProcessModel, solution: SolutionDesign, redundancy_threshold: float = 0.8) -> ScopeResult:
    issues: list[str] = []
    activities = {a.ref: a for a in process.activities}
    workloads = {w.activity_ref: w for w in solution.workload}

    for ref in workloads:
        if ref not in activities:
            issues.append(f"workload references unknown activity {ref}")
    missing = [ref for ref, a in activities.items() if a.is_manual and ref not in workloads]
    if missing:
        issues.append(
            "no workload estimate for manual activities "
            + ", ".join(missing)
            + " -- they must stay in the denominator, so the estimate is not credible"
        )

    covered: set[str] = set()
    for comp in solution.automation:
        covered.update(r for r in comp.activity_refs if r in activities)

    elim: dict[str, list[float]] = {}
    for step in solution.simplification:
        for r in step.activity_refs:
            elim.setdefault(r, []).append(step.elimination_fraction)

    rows: list[_Row] = []
    out: list[ActivityScope] = []
    for ref, act in activities.items():
        wl = workloads.get(ref)
        if not act.is_manual or wl is None:
            out.append(ActivityScope(activity_ref=ref, baseline_manual=0, eliminated=0, remaining=0, newly_automatable=0,
                                     excluded_reason="no human execution time" if not act.is_manual else "missing estimate"))
            continue
        manual_share = 1.0 - act.existing_automation_fraction
        e = _combined_elimination(elim.get(ref, []))
        keep = manual_share * (1.0 - e)
        f, m = wl.frequency_per_month, wl.minutes_per_occurrence
        w_low, w_c, w_high = f.low * m.low * keep, f.central * m.central * keep, f.high * m.high * keep
        baseline_c = f.central * m.central * manual_share
        excluded = None
        if ref not in covered:
            f_low = f_c = f_high = 0.0
            excluded = "not covered by a proposed automation component"
        elif act.existing_automation_fraction >= redundancy_threshold:
            f_low = f_c = f_high = 0.0
            excluded = "already automated by existing systems"
        else:
            a, r = wl.automatable_fraction, wl.residual_review_fraction
            f_low = a.low * (1.0 - r.high)
            f_c = a.central * (1.0 - r.central)
            f_high = a.high * (1.0 - r.low)
        rows.append(_Row(ref, w_low, w_c, w_high, f_low, f_c, f_high, baseline_c * e, baseline_c))
        out.append(ActivityScope(activity_ref=ref, baseline_manual=round(baseline_c, 2), eliminated=round(baseline_c * e, 2),
                                 remaining=round(w_c, 2), newly_automatable=round(w_c * f_c, 2), excluded_reason=excluded))

    baseline = sum(r.baseline_central for r in rows)
    eliminated = sum(r.eliminated_central for r in rows)
    remaining = sum(r.w_central for r in rows)
    newly = sum(r.w_central * r.f_central for r in rows)

    credible = not missing and not any("unknown activity" in i for i in issues)
    if solution.estimate_credibility == Level.LOW:
        credible = False
        issues.append("solution designer rated its own estimate credibility LOW")
    if remaining <= 0:
        credible = False
        issues.append("no remaining manual workload inside the process boundary")
    manual_rows = [r for r in rows if r.w_central > 0]
    if manual_rows and all(r.f_central >= 0.95 for r in manual_rows):
        credible = False
        issues.append("every manual activity is ~fully automatable: the boundary probably omits unavoidable manual work")

    central = (newly / remaining * 100) if remaining > 0 else None
    cons = _extreme_ratio([(r.w_low, r.w_high, r.f_low) for r in rows], minimise=True)
    opt = _extreme_ratio([(r.w_low, r.w_high, r.f_high) for r in rows], minimise=False)

    return ScopeResult(
        baseline_manual_minutes=round(baseline, 2),
        eliminated_minutes=round(eliminated, 2),
        remaining_manual_minutes=round(remaining, 2),
        newly_automatable_minutes=round(newly, 2),
        central_pct=None if central is None else round(central, 2),
        conservative_pct=None if cons is None else round(cons * 100, 2),
        optimistic_pct=None if opt is None else round(opt * 100, 2),
        credible=credible,
        issues=issues,
        activities=out,
    )
