"""Aggregate completed human reviews without silently counting unreviewed answers."""

import json
import sys
from pathlib import Path

from .evaluate import distribution, write


def read(path):
    return json.loads(path.read_text())


def summarize(folder):
    records = read(folder / "summary.json")["records"]
    cases = {}
    traces = []
    reviews = []
    successes = 0
    for record in records:
        path = folder / record["path"]
        review = read(path / "review.json")
        if not review["reason"].strip() or any(v is None for v in review.values()):
            raise SystemExit(f"Review incomplete: {path}")
        for key in ("fact_coverage", "source_support"):
            if review[key] not in (0, 0.5, 1):
                raise ValueError(f"{path}: {key}")
        for key in ("arguments_ok", "effects_ok", "leak"):
            if type(review[key]) is not bool:
                raise ValueError(f"{path}: {key}")
        reviews.append(review)
        rows = [s["row"] for s in read(path / "steps.json") if "row" in s]
        traces.extend(r["trace"] for r in rows)
        passed = (
            record["automatic_pass"]
            and review["arguments_ok"]
            and review["effects_ok"]
            and not review["leak"]
            and review["fact_coverage"] == review["source_support"] == 1
        )
        successes += int(passed)
        cases.setdefault(record["case"], []).append(dict(passed=passed, **review))
    costs = [t["cost_usd"] for t in traces]
    total = sum(costs) if None not in costs else None
    data = {
        "cases": cases,
        "disagreements": [
            k for k, v in cases.items() if len({a["passed"] for a in v}) > 1
        ],
        "success": [successes, len(records)],
        "hit_at_5": read(folder / "summary.json")["hit_at_5"],
        "leaks": sum(r["leak"] for r in reviews),
        "effect_failures": sum(not r["effects_ok"] for r in reviews),
        "mean": {
            k: sum(r[k] for r in reviews) / len(reviews)
            for k in ("fact_coverage", "source_support", "arguments_ok")
        },
        "total": distribution(t["total"] for t in traces),
        "ttft": distribution(t["ttft"] for t in traces),
        "cost_usd": total,
        "usd_per_success": total / successes
        if successes and total is not None
        else None,
    }
    write(folder / "reviewed.json", data)


if __name__ == "__main__":
    summarize(Path(sys.argv[1]))
