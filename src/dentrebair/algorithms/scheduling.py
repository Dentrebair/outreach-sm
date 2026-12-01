"""Reference single-machine scheduling: greedy baselines vs an exact optimiser.

Used to demonstrate (with the prospect's own representative numbers when available) whether
an optimisation algorithm meaningfully beats a simple rule before recommending it.
Objective: minimise total weighted tardiness, sum(w_j * max(0, C_j - d_j)).
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Job:
    id: str
    duration: int
    due: int
    weight: float = 1.0


def weighted_tardiness(order: list[Job]) -> float:
    t, total = 0, 0.0
    for j in order:
        t += j.duration
        total += j.weight * max(0, t - j.due)
    return total


def earliest_due_date(jobs: list[Job]) -> list[Job]:
    return sorted(jobs, key=lambda j: (j.due, j.id))


def first_come_first_served(jobs: list[Job]) -> list[Job]:
    return list(jobs)


def optimal_dp(jobs: list[Job]) -> list[Job]:
    """Exact subset DP, O(2^n * n). Intended for representative instances (n <= 16)."""
    n = len(jobs)
    if n > 16:
        raise ValueError("exact DP limited to 16 jobs; use constraint programming for larger instances")
    dur = [j.duration for j in jobs]
    full = (1 << n) - 1
    span = [0] * (1 << n)
    for mask in range(1, 1 << n):
        low = (mask & -mask).bit_length() - 1
        span[mask] = span[mask & (mask - 1)] + dur[low]
    best = [float("inf")] * (1 << n)
    choice = [-1] * (1 << n)
    best[0] = 0.0
    for mask in range(1, 1 << n):
        end = span[mask]
        for k in range(n):
            if mask & (1 << k):
                prev = best[mask ^ (1 << k)]
                cost = prev + jobs[k].weight * max(0, end - jobs[k].due)
                if cost < best[mask]:
                    best[mask], choice[mask] = cost, k
    order: list[Job] = []
    mask = full
    while mask:
        k = choice[mask]
        order.append(jobs[k])
        mask ^= 1 << k
    return list(reversed(order))


@dataclass
class BaselineComparison:
    baseline_name: str
    baseline_cost: float
    optimised_cost: float

    @property
    def improvement_pct(self) -> float:
        if self.baseline_cost <= 0:
            return 0.0
        return round((self.baseline_cost - self.optimised_cost) / self.baseline_cost * 100, 2)

    def justifies_optimisation(self, min_improvement_pct: float = 10.0) -> bool:
        return self.improvement_pct >= min_improvement_pct


def compare_against_baseline(jobs: list[Job]) -> BaselineComparison:
    """Compare the exact optimiser against the better of the simple rules."""
    edd = weighted_tardiness(earliest_due_date(jobs))
    fcfs = weighted_tardiness(first_come_first_served(jobs))
    name, base = ("earliest_due_date", edd) if edd <= fcfs else ("first_come_first_served", fcfs)
    return BaselineComparison(name, base, weighted_tardiness(optimal_dp(jobs)))
