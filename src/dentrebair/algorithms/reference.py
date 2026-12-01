"""Small reference implementations used for baseline comparisons during solution design."""
from __future__ import annotations

import statistics
from itertools import permutations


def knapsack(values: list[float], weights: list[int], capacity: int) -> tuple[float, list[int]]:
    """0/1 knapsack by DP. Returns (best value, chosen indices)."""
    n = len(values)
    dp = [[0.0] * (capacity + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        for c in range(capacity + 1):
            dp[i][c] = dp[i - 1][c]
            if weights[i - 1] <= c:
                dp[i][c] = max(dp[i][c], dp[i - 1][c - weights[i - 1]] + values[i - 1])
    chosen, c = [], capacity
    for i in range(n, 0, -1):
        if dp[i][c] != dp[i - 1][c]:
            chosen.append(i - 1)
            c -= weights[i - 1]
    return dp[n][capacity], sorted(chosen)


def greedy_knapsack(values: list[float], weights: list[int], capacity: int) -> tuple[float, list[int]]:
    order = sorted(range(len(values)), key=lambda i: values[i] / max(weights[i], 1e-9), reverse=True)
    total, used, chosen = 0.0, 0, []
    for i in order:
        if used + weights[i] <= capacity:
            used += weights[i]
            total += values[i]
            chosen.append(i)
    return total, sorted(chosen)


def min_cost_assignment(cost: list[list[float]]) -> tuple[float, list[int]]:
    """Exact assignment for small square matrices (n <= 8) by enumeration."""
    n = len(cost)
    if n > 8:
        raise ValueError("enumeration limited to n <= 8")
    best, best_perm = float("inf"), list(range(n))
    for perm in permutations(range(n)):
        c = sum(cost[i][perm[i]] for i in range(n))
        if c < best:
            best, best_perm = c, list(perm)
    return best, best_perm


def robust_anomalies(series: list[float], threshold: float = 3.5) -> list[int]:
    """Indices whose modified z-score (median/MAD) exceeds the threshold."""
    if len(series) < 5:
        return []
    med = statistics.median(series)
    mad = statistics.median(abs(x - med) for x in series)
    if mad == 0:
        return [i for i, x in enumerate(series) if x != med]
    return [i for i, x in enumerate(series) if abs(0.6745 * (x - med) / mad) > threshold]


def seasonal_naive_forecast(history: list[float], season: int, horizon: int) -> list[float]:
    if len(history) < season:
        raise ValueError("need at least one full season of history")
    return [history[-season + (h % season)] for h in range(horizon)]
