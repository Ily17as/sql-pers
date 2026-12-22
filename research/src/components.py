"""Separate extraction, admission, retrieval and maintenance have different units."""

import json
from zipfile import ZipFile

from .tables import DATA, group, read, write

STAGES = DATA / "stages"


def extraction():
    for bank in ("fresh", "regression"):
        cases = read(STAGES / "1_extraction" / bank / "case_results.json")
        for model, records in cases.items():
            totals = {key: sum(r["score"][key] for r in records) for key in records[0]["score"]}
            yield dict(bank=bank, extractor=model, edits=len(records), **totals)


def admission():
    folder = STAGES / "admission_v2"
    truth = read(folder / "test_decisions.json")
    earlier = read(folder / "v1_test_decisions.json")
    policies = {("test", "v2"): truth}
    for name, data in earlier.items():
        # У v1 одно решение на событие. В смешанной правке оцениваем каждый фрагмент.
        event = {row["event_id"]: row["admitted"] for row in data["decisions"]}
        policies["test", name] = [dict(t, admitted=event[t["event_id"]]) for t in truth]
    for variant in ("without_task", "without_fragment"):
        policies["test", variant] = read(folder / f"{variant}_test.json")
    for bank in ("fresh", "regression"):
        for variant in ("decisions", "pooled_decisions"):
            policies[bank, variant] = read(folder / "relations" / bank / f"{variant}.json")
    for (bank, name), decisions in policies.items():
        positives = sum(r["expected_admitted"] for r in decisions)
        tp = sum(r["admitted"] and r["expected_admitted"] for r in decisions)
        fp = sum(r["admitted"] and not r["expected_admitted"] for r in decisions)
        yield dict(
            bank=bank, policy=name, n=len(decisions), expected=positives, tp=tp, fp=fp, fn=positives - tp
        )


def intentions():
    for file in sorted((STAGES / "2_intent").glob("*.zip")):
        with ZipFile(file) as z:
            for path in sorted(n for n in z.namelist() if n.endswith("summary.json")):
                data = json.loads(z.read(path))
                probes = [p for event in data.get("probe_rows", []) for p in event["rows"]]
                usage = data["model_usage"]
                row = dict(
                    run=file.stem,
                    arm=path.split("/")[0] if "/" in path else "initial",
                    cases=len(data["rows"]),
                    calls=usage.get("calls"),
                    input_tokens=usage.get("input_tokens"),
                    output_tokens=usage.get("output_tokens"),
                )
                if probes:
                    row.update(probes=len(probes), exact=sum(p["exact"] for p in probes))
                    for key in (
                        "expected_choices",
                        "correct_choices",
                        "false_choices",
                        "expected_constraints",
                        "correct_constraints",
                        "false_constraints",
                    ):
                        if key in probes[0]:
                            row[key] = sum(p[key] for p in probes)
                yield row


def selection():
    for bank, cases in read(STAGES / "3_selection/case_results.json").items():
        for (mode,), subset in group(cases, "mode").items():
            scores = [r["evaluation"] for r in subset]
            yield dict(
                bank=bank,
                mode=mode,
                n=len(scores),
                **{
                    k: sum(s[k] for s in scores)
                    for k in ("exact", "expected", "correct", "missed", "extra", "context_bytes")
                },
            )


def lifecycle():
    root = STAGES / "4_lifecycle"
    experiments = {"local": read(root / "local/case_results.json")}
    for path in sorted(root.glob("*.zip")):
        with ZipFile(path) as z:
            experiments[path.stem] = json.loads(z.read("case_results.json"))
    for name, arms in experiments.items():
        for method, records in arms.items():
            # Одно обновление может иметь несколько последующих SQL-проб.
            updates = [r["evaluation"] for r in records if "event" in r]
            probes = [r["evaluation"] for r in records if "probe" in r]
            yield dict(
                run=name,
                method=method,
                updates=len(updates),
                update_correct=sum(r["update_correct"] for r in updates),
                state_exact=sum(r["state"]["exact"] for r in updates),
                lost=sum(r["state"]["lost_retained_records"] for r in updates),
                probes=len(probes),
                context_exact=sum(r["exact"] for r in probes),
                stale=sum(r["stale_exposures"] for r in probes),
            )


def build(output):
    for name, compute in (
        ("03_admission", admission),
        ("04_extraction", extraction),
        ("05_intent", intentions),
        ("06_selection", selection),
        ("07_lifecycle", lifecycle),
    ):
        write(output, name, compute())
