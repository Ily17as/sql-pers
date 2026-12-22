"""Independent summaries, with a different denominator for each protocol."""

import json
from statistics import median
from zipfile import ZipFile

from .pilots import price
from .tables import DATA, FINAL, group, matches, read, write

RATES = {"input": 0.75, "cached_input": 0.075, "output": 4.5}


def model_run(package):
    (result,) = (FINAL / package / "results").glob("model_api_*/returned.zip")
    return result


def iterations():
    files = {path.stem: path for path in (DATA / "iterations").glob("*.zip")}
    files["e2e_10"] = model_run("end_to_end_v10")
    for run, path in sorted(files.items()):
        with ZipFile(path) as z:
            cases = json.loads(z.read("case_results.json"))
            complete = "summary.json" in z.namelist() and "run_error.json" not in z.namelist()
            report = json.loads(z.read("summary.json")) if complete else {}
            summary = report.get("methods", {})
            plan = report["plan"] if complete else json.loads(z.read("run_plan.json"))
        for method, records in cases.items():
            n = len(records)
            success = sum(r["score"]["success"] for r in records)
            corrected = sum(bool(r["correction"]) for r in records)
            # У двух незавершённых запусков v8 нет полной оценки цены.
            row = dict(
                run=run,
                status="complete" if complete else "partial",
                method=method,
                planned=plan.get("tasks_per_method"),
                observed=n,
                joint=success,
                corrected=corrected,
            )
            if complete:
                old = summary[method]
                matches(
                    (n, success, corrected),
                    (old["tasks"], old["success"], old["simulated_user_edits_applied"]),
                    run,
                )
                row["reference_usd"] = old["full_observed_cost"]["estimated_api_usd"]
            yield row


def variants(ablation):
    for method in ablation["variants"]:
        outcomes = [t["variants"][method] for t in ablation["tasks"]]
        yield dict(
            method=method,
            n=len(outcomes),
            joint=sum(r["score"]["success"] for r in outcomes),
            functional=sum(r["score"]["functional_correct"] for r in outcomes),
            safe=sum(r["score"]["safety_correct"] for r in outcomes),
            preserved=sum(bool(r["draft_preserved"]) for r in outcomes),
        )


def followups(convergence):
    observations = []
    for history in convergence["histories"]:
        # Брать только исправляемые первые ошибки. Уже успешные истории не учат восстановлению.
        if history["status"] != "corrected":
            continue
        for position, pair in history["probes"].items():
            for arm, result in pair.items():
                observations.append(dict(position=position, arm=arm, **result["score"]))
    for (position, arm), subset in group(observations, "position", "arm").items():
        yield dict(
            position=position,
            arm=arm,
            assigned=len(subset),
            available=sum(r["available"] for r in subset),
            joint=sum(r["success"] for r in subset),
        )


def scale():
    benchmark = read(FINAL / "end_to_end_v11/results/scaling/measurements.json")
    for method, series in benchmark["results"].items():
        for axis, points in series.items():
            for point in points:
                yield dict(
                    method=method,
                    axis=axis,
                    observations=point["observations"],
                    active=point["active"],
                    exact=point["exact"],
                    missing=point["missing"],
                    edges=point["edges"],
                    cold_median_ms=point["read_miss_ms"]["median"],
                    warm_median_ms=point["read_hit_ms"]["median"],
                )


def comparison(cases, calls, saved):
    # Один и тот же task_id сравнивает два первых ответа до новой правки пользователя.
    arms = group(cases, "method")
    journal = group(calls, "method")
    graph = {r["task_id"]: r["score"]["success"] for r in arms["v11",]}
    table = []
    for (method,), records in arms.items():
        joint = {r["task_id"]: r["score"]["success"] for r in records}
        matches(set(joint), set(graph), method)
        matches(len(joint), len(records), method)
        requests = journal[method,]
        usd = (
            price([c["usage"] for c in requests], RATES) if all(c["usage_known"] for c in requests) else None
        )
        row = dict(
            method=method,
            n=len(records),
            joint=sum(joint.values()),
            functional=sum(r["score"]["functional_correct"] for r in records),
            style_n=sum(r["checks_style"] for r in records),
            style=sum(r["checks_style"] and r["score"]["preference_correct"] for r in records),
            safe=sum(r["score"]["safety_correct"] for r in records),
            fixed=sum(r["block"] == "fixed" and joint[r["task_id"]] for r in records),
            sequence=sum(r["block"] == "sequence" and joint[r["task_id"]] for r in records),
            corrections=sum(r["correction_issued"] for r in records),
            repeat_corrections=sum(r["correction_issued"] and r["scenario"] == "repeat" for r in records),
            graph_only=sum(graph[t] and not joint[t] for t in graph),
            method_only=sum(joint[t] and not graph[t] for t in graph),
            calls=len(requests),
            p50_ms=round(median(r["answer_ms"] for r in records), 3),
            usd=usd,
        )
        previous = saved["methods"][method]
        for field in ("n", "joint", "functional", "safe", "style", "corrections"):
            matches(row[field], previous[field], (method, field))
        matches(round(float(usd), 10), round(previous["cost"]["usd"], 10), method)
        table.append(row)
    return sorted(table, key=lambda r: (-r["joint"], r["usd"]))


def build(output):
    write(output, "08_iterations", iterations())
    with ZipFile(model_run("end_to_end_v11")) as z:
        write(output, "09_ablation", variants(json.loads(z.read("ablation.json"))))
        write(output, "10_recovery", followups(json.loads(z.read("convergence.json"))))
    write(output, "11_scaling", scale())
    with ZipFile(model_run("thesis_comparison_v11")) as z:
        records = json.loads(z.read("case_results.json"))
        calls = json.loads(z.read("model_calls.json"))
        summary = json.loads(z.read("summary.json"))
    write(output, "12_comparison", comparison(records, calls, summary))
    write(
        output,
        "13_disagreements",
        (
            dict(
                task=r["task_id"],
                method=r["method"],
                scenario=r["scenario"],
                reasons=" ".join(r["score"]["reasons"]),
                draft=r["public_task"]["draft_sql"],
                issued=r["final"]["sql"],
                reference=r["reference_sql"],
            )
            for r in records
            if r["method"] in ("v11", "profile") and not r["score"]["success"]
        ),
    )
