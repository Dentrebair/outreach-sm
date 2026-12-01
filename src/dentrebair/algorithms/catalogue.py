"""Catalogue of algorithm families the solution designer may recommend.

Ordered from simplest to most complex. The designer must name a simpler baseline, and the
rubric requires evidence that the algorithm beats it before it can qualify.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AlgorithmFamily:
    key: str
    name: str
    complexity: int  # 1 = simplest
    suited_for: tuple[str, ...]
    needs: tuple[str, ...]


CATALOGUE: dict[str, AlgorithmFamily] = {a.key: a for a in [
    AlgorithmFamily("rules_engine", "Rules engine / decision table", 1,
                    ("routing", "approvals", "validation", "prioritisation"), ("explicit business rules",)),
    AlgorithmFamily("queue_prioritisation", "Weighted queue prioritisation", 1,
                    ("prioritisation", "triage"), ("item attributes", "priority weights")),
    AlgorithmFamily("greedy", "Greedy heuristic", 2,
                    ("scheduling", "allocation", "packing"), ("item sizes/durations", "capacity")),
    AlgorithmFamily("matching", "Bipartite matching / assignment", 2,
                    ("matching", "reconciliation", "assignment"), ("candidate pairs", "match costs")),
    AlgorithmFamily("anomaly_detection", "Statistical anomaly detection", 2,
                    ("anomaly detection", "fraud", "data quality"), ("historical series or records",)),
    AlgorithmFamily("time_series_forecasting", "Time-series forecasting", 3,
                    ("forecasting", "demand planning", "inventory"), ("12+ months of history",)),
    AlgorithmFamily("knapsack", "Knapsack / selection optimisation", 3,
                    ("selection under budget", "capacity allocation"), ("item values", "item weights", "capacity")),
    AlgorithmFamily("graph_algorithms", "Graph algorithms (shortest path, flow)", 3,
                    ("routing", "dependency planning", "flow"), ("network of nodes/edges", "costs or capacities")),
    AlgorithmFamily("linear_integer_programming", "Linear / integer programming", 4,
                    ("resource allocation", "production planning", "inventory allocation"), ("objective", "linear constraints")),
    AlgorithmFamily("constraint_programming", "Constraint programming", 4,
                    ("scheduling", "rostering", "timetabling"), ("hard/soft constraints", "resources", "time windows")),
]}


def describe_catalogue() -> str:
    return "\n".join(f"- {a.key}: {a.name} (complexity {a.complexity}); suited for {', '.join(a.suited_for)}"
                     for a in sorted(CATALOGUE.values(), key=lambda x: x.complexity))
