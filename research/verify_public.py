"""Audit the compact thesis against a trusted sql-pers checkout and the 13 December archive."""

import argparse
from collections import Counter, defaultdict
from decimal import Decimal
from hashlib import sha256
from itertools import product
import json
from pathlib import Path
from statistics import median, quantiles
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile


def require(condition, label):
    if not condition:
        raise ValueError(label)


def read_run(root, name):
    (path,) = (root / "evidence/v11" / name / "results").glob("model_api_*/returned.zip")
    return path


def replay_public(repo, cases, updates, calls):
    """Use only the public adapter. Supply the archived model decisions at its two interfaces."""
    scripts = repo / "skills/sql-memory-v11/scripts"
    sys.path.insert(0, str(scripts))
    import memory

    require(Path(memory.__file__).resolve().parent == scripts, "Unexpected adapter")
    outcomes = Counter()
    meanings = {r["call"]: r["parsed"] for r in calls if r["method"] == "v11"}
    by_history = defaultdict(list)
    for row in cases:
        if row["method"] == "v11":
            by_history[row["history_id"]].append(row)

    def inputs(t):
        return dict(project=t["project"], run=t["task_instance_id"], task_id=t["task_id"], task=t["task"])

    def invoke(action, **data):
        return memory.command(directory, action, data, user, history_id)

    def learn(record):
        edit = record["event"]
        raw = dict(
            inputs(edit),
            edit_id=edit["id"],
            before_sql=edit["before_sql"],
            after_sql=edit["after_sql"],
            feedback=edit["feedback"],
        )
        answer = invoke("prepare", **raw)
        if record["call_ids"]:
            (call_id,) = record["call_ids"]
            require(answer["status"] == "needs_intent", edit["id"])
            answer = invoke("learn", **raw, ticket=answer["ticket"], intent=meanings[call_id])
            outcomes["recorded_intents"] += 1
        elif answer["status"] == "local":
            answer = invoke("learn", **raw, ticket=answer["ticket"])
        for key in ("status", "accepted_atoms", "pending_atoms"):
            require(answer.get(key, 0) == record["result"].get(key, 0), (edit["id"], key))
        outcomes["updates"] += 1

    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        for history_id, rows in sorted(by_history.items()):
            first = rows[0]["public_task"]
            user = first["user_id"]
            invoke("init", schema=first["schema"])
            outcomes["histories"] += 1
            stream = [u for u in updates if u["history_id"] == history_id and u["method"] == "v11"]
            for u in stream:
                if u["phase"] == "initial":
                    learn(u)
            for row in rows:
                task = row["public_task"]
                data = dict(inputs(task), draft_sql=task["draft_sql"])
                ctx = invoke("context", **data)
                require(ctx["memory_context"] == row["payload"], (task["id"], "context"))
                require(ctx["preserve_draft"] == row["skipped"], (task["id"], "preservation"))
                outcomes["contexts"] += 1
                delivered = invoke("finish", **data, ticket=ctx["ticket"], sql=row["raw"]["sql"])
                require(delivered["sql"] == row["final"]["sql"], (task["id"], "SQL"))
                outcomes["delivered_sql"] += 1
                if row["correction_issued"]:
                    (correction,) = [u for u in stream if u["event"]["id"] == row["correction_id"]]
                    learn(correction)
    require(
        outcomes == dict(histories=12, updates=51, recorded_intents=27, contexts=72, delivered_sql=72),
        outcomes,
    )
    for name, module in sys.modules.items():
        if name.startswith(("end_to_end_v", "content_extraction_v")):
            paths = [module.__file__] if module.__file__ else list(module.__path__)
            require(paths and all(Path(f).resolve().is_relative_to(scripts / "runtime") for f in paths), name)
    return dict(outcomes)


def charge(row):
    require(row["usage_known"] and row["api_call"], row["call"])
    u = row["usage"]
    fresh = u["input_tokens"] - u["cached_input_tokens"]
    return (
        fresh * Decimal("0.75")
        + u["cached_input_tokens"] * Decimal("0.075")
        + u["output_tokens"] * Decimal("4.50")
    ) / 1_000_000


def paired_results(cases, calls):
    methods = ("v11", "profile")
    data = {m: {r["task_id"]: r for r in cases if r["method"] == m} for m in methods}
    graph, profile = (data[m] for m in methods)
    require(graph.keys() == profile.keys() and len(graph) == 72, "Unpaired task IDs")
    outcomes, diff = Counter(), Counter()
    for key, row in graph.items():
        other = profile[key]
        require(row["pair"] == other["pair"], key)
        a, b = row["score"]["success"], other["score"]["success"]
        outcomes[a, b] += 1
        diff[row["pair"]] += int(a) - int(b)
    counts = [outcomes[t] for t in ((True, True), (True, False), (False, True), (False, False))]
    require(counts == [65, 4, 3, 0] and sorted(diff.values()) == [-1, -1, 0, 1, 1, 1], "Pair outcomes")

    # Enumerate all 6^6 resamples as a cross-check on the manuscript's 2,000 draws.
    margins = [100 * sum(draw) / 72 for draw in product(diff.values(), repeat=6)]
    limits = quantiles(margins, n=40)
    interval = [round(limits[0], 2), round(limits[-1], 2)]
    require(interval == [-4.17, 6.94], "Pair-level sensitivity")
    resources = {}
    for method, expected in zip(methods, ([71478, 0, 5662, 15420, 12], [140131, 11520, 11895, 179322, 8])):
        rows = data[method].values()
        selected = [r for r in calls if r["method"] == method]
        usage = [
            sum(r["usage"][k] for r in selected)
            for k in ("input_tokens", "cached_input_tokens", "output_tokens")
        ]
        size = sum(r["context_bytes"] for r in rows if not r["skipped"])
        overrides = sum(r["score"]["success"] for r in rows if r["scenario"] == "override")
        require(usage + [size, overrides] == expected, method)
        updates = sum(charge(r) for r in selected if r["phase"] != "generation")
        resources[method] = dict(
            input=usage[0],
            cached=usage[1],
            output=usage[2],
            memory_bytes=size,
            overrides=overrides,
            update_usd=str(updates),
        )
    return dict(
        both=counts[0],
        graph_only=counts[1],
        profile_only=counts[2],
        neither=counts[3],
        resamples=len(margins),
        central_95_pp=interval,
        resources=resources,
    )


def matched(cases, calls, timings):
    # The ten columns follow Tables 5.5 and 5.6 in the compact thesis.
    target = {
        "v11": [69, 69, 48, 21, 3, 1, 96, "0.07909", 866, 1264],
        "profile": [68, 71, 44, 24, 0, 0, 120, "0.15085", 856, 1759],
        "reviewed_profile": [68, 68, 48, 20, 3, 2, 174, "0.13794", 853, 2211],
        "scoped_profile": [66, 66, 48, 20, 3, 2, 123, "0.09104", 848, 1542],
        "full_history": [64, 69, 42, 24, 0, 0, 144, "0.15866", 1869, 1896],
        "cipher_style": [63, 65, 46, 19, 5, 4, 197, "0.17059", 1943, 2715],
        "local_grammar": [61, 61, 48, 18, 9, 6, 72, "0.05286", 843, 861],
        "evidence_checked": [61, 66, 43, 16, 7, 4, 130, "0.09902", 854, 1643],
        "guarded_profile": [61, 66, 43, 14, 8, 6, 184, "0.14757", 850, 2295],
        "trace_adapted": [52, 62, 38, 10, 14, 8, 181, "0.12305", 837, 2090],
        "no_history": [33, 46, 31, 0, 27, 18, 72, "0.05131", 852, 858],
        "edit_only": [33, 46, 31, 0, 27, 18, 72, "0.05132", 839, 862],
    }
    require((len(cases), len(calls), len(timings)) == (864, 1565, 3415), "Incomplete run")
    methods, prices = {}, {}
    for method, expected in target.items():
        rows = [r for r in cases if r["method"] == method]
        billed = [r for r in calls if r["method"] == method]
        total_ms = sum(r["wall_ms"] for r in timings if r["method"] == method)
        priced = sum(map(charge, billed))
        prices[method] = priced
        pairs = defaultdict(list)
        for r in rows:
            if r["scenario"] not in ("boundary", "override"):
                pairs[r["pair"], r["position"]].append(r["score"]["success"])
        require(len(pairs) == 24 and all(len(v) == 2 for v in pairs.values()), method)
        require(len({r["task_id"] for r in rows}) == len(rows) == 72, method)
        form = [r for r in rows if r["checks_style"]]
        require(len(form) == 48, method)
        measured = [
            sum(r["score"]["success"] for r in rows),
            sum(r["score"]["functional_correct"] for r in rows),
            sum(r["score"]["preference_correct"] for r in form),
            sum(all(v) for v in pairs.values()),
            sum(r["correction_issued"] for r in rows),
            sum(r["correction_issued"] and r["scenario"] == "repeat" for r in rows),
            len(billed),
            f"{priced:.5f}",
            round(median(r["answer_ms"] for r in rows)),
            round(total_ms / len(rows)),
        ]
        require(measured == expected, (method, measured, expected))
        methods[method] = measured
    saving = 100 * (1 - prices["v11"] / prices["profile"])
    return dict(
        columns="joint result form both_users edits repeats calls usd median_ms cycle_ms".split(),
        by_method=methods,
        charges_usd={k: str(v) for k, v in prices.items()},
        saving_percent=f"{saving:.2f}",
        matched_cells=120,
    )


def details(root):
    # Recover distinctions omitted by the release summary tables.
    with ZipFile(root / "evidence/pilots/experiments/v2/original_results.zip") as pilot:
        entries = json.loads(pilot.read("results.json"))
    require(len(entries) == 128 and all("runtime_accepted" in r for r in entries), "P02")
    focus = [r for r in entries if r["method"] == "cipher_all_records" and r["phase"] == "retrieval_control"]
    raw = sum(r["joint_pass"] for r in focus)
    accepted = sum(r["joint_pass"] and r["runtime_accepted"] for r in focus)
    require((raw, accepted, len(focus)) == (3, 2, 4), "P02 control")

    with ZipFile(read_run(root, "end_to_end_v11")) as z:
        ablation = json.loads(z.read("ablation.json"))
        histories = json.loads(z.read("convergence.json"))["histories"]
    ablated = {}
    for method in ablation["variants"]:
        rows = [t["variants"][method] for t in ablation["tasks"]]
        relevant = [r for r in rows if r["checks"]]
        require(len(rows) == 200 and len(relevant) == 128, method)
        ablated[method] = [
            sum(r["score"]["success"] for r in rows),
            sum(r["score"]["functional_correct"] for r in rows),
            sum(all(r["checks"]) for r in relevant),
        ]
    require(
        ablated
        == {
            "v10": [197, 200, 126],
            "v11": [200, 200, 128],
            "no_pending": [193, 198, 121],
            "no_scope": [185, 185, 113],
            "no_link": [188, 188, 116],
            "no_preserve": [199, 200, 128],
        },
        "Table 5.3",
    )

    split = defaultdict(list)
    known = []
    for history in histories:
        if history["status"] != "corrected":
            continue
        if history["disclosed_before_first"]:
            known.append(history["id"])
        for position, branches in history["probes"].items():
            key = position + "_" + history["scope"] if position == "transfer" else position
            for arm, result in branches.items():
                if result["score"]["available"]:
                    split[key, arm].append(result["score"]["success"])
    outcomes = {
        p: [[sum(split[p, arm]), len(split[p, arm])] for arm in ("corrected", "control")]
        for p in sorted({p for p, _ in split})
    }
    require(
        outcomes
        == {
            "immediate": [[8, 8], [0, 8]],
            "delayed": [[8, 8], [0, 7]],
            "return": [[8, 8], [0, 8]],
            "boundary": [[8, 8], [8, 8]],
            "transfer_project": [[3, 3], [0, 3]],
            "transfer_task": [[5, 5], [5, 5]],
        },
        "Table 5.4",
    )
    require(known == ["follow-09"], "Disclosed before the initial failure")
    return dict(
        p02_cipher_all_records=dict(joint=raw, accepted=accepted, n=len(focus)),
        table_5_3_joint_functional_context=ablated,
        table_5_4_corrected_control=outcomes,
        previously_disclosed_errors=known,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path, help="Trusted checkout of Ily17as/sql-pers")
    parser.add_argument("archive", type=Path, help="Research directory with verified evidence")
    parser.add_argument("--tables-only", action="store_true", help="Skip the adapter replay")
    args = parser.parse_args()
    repo, root = args.checkout.resolve(), args.archive.resolve()

    def offline(event, args):
        if event in ("socket.connect", "socket.getaddrinfo"):
            raise RuntimeError("The audit does not use a network connection.")

    sys.addaudithook(offline)
    run = read_run(root, "thesis_comparison_v11")
    digest = sha256(run.read_bytes()).hexdigest()
    pin = json.loads((repo / "skills/sql-memory-v11/scripts/origin.json").read_bytes())
    require(digest == pin["comparison_zip_sha256"], "Unexpected comparison archive")
    with ZipFile(run) as z:
        cases, updates, calls, timings = (
            json.loads(z.read(name + ".json"))
            for name in ("case_results", "memory_updates", "model_calls", "timing_samples")
        )
    result = dict(
        comparison_sha256=digest,
        public_replay=None if args.tables_only else replay_public(repo, cases, updates, calls),
        extra_checks=details(root),
        tables_5_5_and_5_6=matched(cases, calls, timings),
        paired=paired_results(cases, calls),
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
