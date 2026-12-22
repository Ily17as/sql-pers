"""Recompute the paired cost figure using only the Python standard library and the companion archive."""

import json
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile


def charge(usage):
    cached = usage["cached_input_tokens"]
    fresh = usage["input_tokens"] - cached
    return (fresh * Decimal("0.75") + cached * Decimal("0.075") + usage["output_tokens"] * Decimal("4.50")) / 10**6


def main(root):
    results = root / "evidence/v11/thesis_comparison_v11/results"
    (file,) = results.glob("model_api_*/returned.zip")
    with ZipFile(file) as archive:
        cases = json.loads(archive.read("case_results.json"))
        calls = json.loads(archive.read("model_calls.json"))

    owners = {case["history_id"]: case["pair"] for case in cases}
    successes, totals, costs = Counter(), Counter(), Counter()
    methods = ("v11", "profile")
    for case in cases:
        key = case["pair"], case["method"]
        successes[key] += case["score"]["success"]
        totals[key] += 1

    # Charge all calls to the owner, including setup and post-answer updates.
    for call in calls:
        if call["method"] in methods:
            meta = call["metadata"]
            owner = (meta.get("event_id") or meta["task_id"]).split("-")[0]
            assert call["usage_known"]
            costs[owners[owner], call["method"]] += charge(call["usage"])

    print("pair,method,joint,usd")
    for pair in sorted(set(owners.values())):
        for method in methods:
            key = pair, method
            assert totals[key] == 12
            print(f"{pair},{method},{successes[key]},{costs[key]:.9f}")

    for method, passed, usd in [("v11", 69, "0.07908750"), ("profile", 68, "0.15084975")]:
        assert sum(successes[i, method] for i in range(1, 7)) == passed
        assert sum(costs[i, method] for i in range(1, 7)) == Decimal(usd)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
