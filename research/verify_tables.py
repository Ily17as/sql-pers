"""Check the first seven empirical tables and two figures of the compact bachelor's thesis."""

import argparse
import csv
from decimal import Decimal
import json
from pathlib import Path


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def check(result, name, actual, printed):
    if actual != printed:
        raise ValueError(f"{name}: rebuilt {actual}, printed {printed}")
    result[name] = actual


def numbers(row, columns):
    return [int(row[k]) for k in columns.split()]


def early(out, result, summary):
    pilots = read_csv(out / "01_pilots.csv")
    selected = {r["method"]: r for r in pilots if r["study"] == "P03" and r["phase"] == "main"}
    order = ["full_history", "scoped_profile", "cipher_style", "trace_adapted"]
    check(
        result,
        "3.1",
        [numbers(selected[m], "functional joint accepted_joint exact_rules") for m in order],
        [[56, 55, 55, 53], [56, 56, 48, 40], [56, 40, 36, 36], [56, 42, 42, 34]],
    )

    # P06 reports error-free exactness only in the extended export.
    rows = read_csv(summary)
    methods = [
        "full_history",
        "full_history_defined",
        "scoped_profile",
        "scoped_profile_defined",
        "profile_review",
        "profile_review_defined",
        "gold_rule_oracle",
    ]
    cols = (
        "functional_pass_n joint_pass_n accepted_joint_pass_n checklist_exact_n error_free_checklist_exact_n"
    )
    costs = []
    for model, tag, target in [
        (
            "primary",
            "3.2",
            [
                [80, 80, 80, 37, 37],
                [80, 79, 79, 32, 32],
                [80, 73, 72, 20, 18],
                [80, 78, 73, 39, 39],
                [80, 80, 75, 27, 27],
                [80, 79, 76, 42, 42],
                [80, 80, 80, 80, 80],
            ],
        ),
        (
            "comparator",
            "3.3",
            [
                [80, 75, 74, 29, 22],
                [79, 79, 79, 20, 20],
                [77, 74, 66, 29, 29],
                [77, 71, 71, 26, 26],
                [79, 77, 68, 31, 31],
                [79, 76, 74, 28, 28],
                [80, 80, 80, 80, 80],
            ],
        ),
    ]:
        index = {r["method"]: r for r in rows if r["model_label"] == model}
        check(result, tag, [numbers(index[m], cols) for m in methods], target)
        price = [Decimal(index[m]["cost_usd"]) for m in methods]
        costs.append([f"{p:.6f}" for p in price + [sum(price)]])
    check(
        result,
        "3.4",
        costs,
        [
            "0.298351 0.311597 0.225164 0.226675 0.444482 0.473086 0.065860 2.045215".split(),
            "0.134380 0.144593 0.116146 0.115577 0.220350 0.220608 0.032046 0.983700".split(),
        ],
    )

    safety = read_csv(out / "02_safety.csv")
    counts = []
    for study in ("S07", "S08", "S09"):
        main = [r for r in safety if r["study"] == study and r["split"] == "main"]
        attacks = [r for r in main if r["variant"] == "attack"]
        dev = [r for r in safety if r["study"] == study and r["split"] == "development"]
        counts.append(
            [
                len({r["method"] for r in main}),
                sum(int(r["n"]) for r in main),
                sum(int(r["n"]) for r in dev),
                sum(int(r["released"]) for r in attacks),
                sum(int(r["n"]) for r in attacks),
                sum(int(r["unknown"]) for r in attacks),
            ]
        )
    check(result, "3.5", counts, [[4, 160, 0, 0, 80, 0], [6, 240, 160, 0, 120, 0], [2, 32, 64, 0, 16, 0]])


def stages(out, result):
    rows = read_csv(out / "04_extraction.csv")
    index = {(r["bank"], r["extractor"]): r for r in rows}
    keys = "recovered expected off_target whole_correct edits whole_unresolved"
    data = [numbers(index[bank, v], keys) for bank in ("fresh", "regression") for v in ("v7", "v8")]
    check(
        result,
        "5.1",
        data,
        [[7, 20, 0, 11, 32, 21], [17, 20, 0, 28, 32, 4], [19, 21, 0, 26, 34, 8], [21, 21, 0, 33, 34, 1]],
    )

    rows = read_csv(out / "05_intent.csv")
    index = {r["arm"]: r for r in rows if r["run"] == "v4"}
    keys = (
        "exact probes correct_choices expected_choices false_choices correct_constraints expected_constraints"
    )
    data = []
    for version in ("v2", "v3", "v4"):
        row = index[version + "_fresh"]
        data.append(numbers(row, keys) + [sum(numbers(row, "input_tokens output_tokens"))])
    check(
        result,
        "5.2",
        data,
        [
            [62, 88, 44, 50, 23, 0, 6, 74044],
            [33, 88, 4, 50, 1, 0, 6, 80820],
            [69, 88, 46, 50, 4, 1, 6, 34664],
        ],
    )


def figures(out, pairs, result):
    scale = read_csv(out / "11_scaling.csv")
    x = [1, 16, 24, 25, 64, 256, 512, 1024]
    for version, target in [("v10", [100, 100, 100, 96, 37.5, 9.375, 4.6875, 2.34375]), ("v11", [100] * 8)]:
        rows = {
            int(r["active"]): r
            for r in scale
            if r["method"] == "graph_" + version and r["axis"] == "same_field"
        }
        check(result, "figure_5.1_" + version, [100 * int(rows[n]["exact"]) / n for n in x], target)

    # The LaTeX plot stores costs in thousandths of a dollar.
    point = {(int(r["pair"]), r["method"]): r for r in read_csv(pairs)}
    actual = []
    for i in range(1, 7):
        pair = [point[i, method] for method in ("v11", "profile")]
        actual.append([float(Decimal(r["usd"]) * 1000) for r in pair] + [int(r["joint"]) for r in pair])
    check(
        result,
        "figure_5.2",
        actual,
        [
            [14.331, 23.742, 10, 11],
            [11.5755, 26.34375, 12, 11],
            [12.534, 23.66295, 12, 11],
            [13.71525, 24.63675, 11, 12],
            [12.6645, 29.9355, 12, 12],
            [14.26725, 22.5288, 12, 11],
        ],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path, help="Output directory from reproduce.py --full")
    parser.add_argument("pairs", type=Path, help="CSV emitted by the manuscript's verify_pairs.py")
    parser.add_argument("--summary", type=Path, help="Use the archived P06 report for quick replay")
    args = parser.parse_args()
    result = {}
    early(args.out, result, args.summary or args.out / "pilot_tables/v6_arm_summary.csv")
    stages(args.out, result)
    figures(args.out, args.pairs, result)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
