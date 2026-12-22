"""Rebuild the six SQL pilots and separate main controls from safety probes."""

import json
from decimal import Decimal
from zipfile import ZipFile

from .tables import DATA, group, matches, rows, write

BASE = DATA / "pilots"


def identity(rule):
    return rule["kind"], rule["value"], rule.get("scope_project", "*")


def exact_rules(row, probe):
    # Временные и чужие правила не входят в проверку постоянных предпочтений.
    if row["selected_rules"] is None:
        return None
    active = {
        identity(r)
        for r in row["selected_rules"]
        if r.get("status", "active") == "active"
        and not r.get("temporary")
        and r.get("scope_project", "*") in ("*", probe["project"])
    }
    expected = {identity(r) for r in probe["gold_rules"]}
    return active == expected and len({(k, v) for k, v, _ in active}) == len({k for k, _, _ in active})


def price(calls, rates):
    # Вход включает кэшированные токены. Скидка относится только к этой части.
    cost = Decimal(0)
    for call in calls:
        counts = call["input_tokens"], call["cached_input_tokens"], call["output_tokens"]
        if None in counts:
            return None
        total, cached, generated = counts
        cost += sum(
            Decimal(str(rates[key])) * n
            for key, n in (("input", total - cached), ("cached_input", cached), ("output", generated))
        )
    return cost / 1_000_000


def pilot(archive, version, label):
    prefix = f"{label}/" if label else ""

    def load(name):
        return json.loads(archive.read(prefix + name + ".json"))

    config = load("manifest")["config"]
    probes = {(e["id"], p["id"]): p for e in load("evaluator_cases") for p in e["probes"]}
    journal = archive.read(prefix + "calls.jsonl").splitlines()
    calls = group(map(json.loads, journal), "phase", "method")
    records = load("results")
    # В P01 нет признака принятия. В P02 он уже записан для каждого ответа.
    for (phase, method), cases in group(records, "phase", "method").items():
        exact = [exact_rules(r, probes[r["episode_id"], r["probe_id"]]) for r in cases]
        joint = [r["functional_pass"] and r["preference_pass"] is not False for r in cases]
        matches(joint, [r["joint_pass"] for r in cases], (version, method, "joint"))
        accepted = sum(r["runtime_accepted"] and r["joint_pass"] for r in cases) if version >= 2 else None
        usage = calls[phase, method]
        yield dict(
            study=f"P{version:02}",
            model=config["model"],
            phase=phase,
            method=method,
            n=len(cases),
            functional=sum(r["functional_pass"] for r in cases),
            first_joint=sum(r["first_joint_pass"] for r in cases),
            joint=sum(joint),
            accepted_joint=accepted,
            exact_rules=exact.count(True),
            assessed_rules=len(exact) - exact.count(None),
            calls=len(usage),
            usd=price(usage, config["price_per_million"]),
        )


def check_tables(records):
    # Сопоставляем численные столбцы двух ключевых таблиц с данными главы 4.
    for file, version in (("baseline_comparison_v3.csv", "P03"), ("v6_arm_summary.csv", "P06")):
        for old in rows(BASE / "analysis" / file):
            (item,) = [
                r
                for r in records
                if r["study"] == version
                and r["method"] == old["method"]
                and r["phase"] == old.get("phase", "main")
                and r["model"] == old.get("model", r["model"])
            ]
            for new, key in (
                ("functional", "functional_pass_n"),
                ("joint", "joint_pass_n"),
                ("accepted_joint", "accepted_joint_pass_n"),
                ("exact_rules", "checklist_exact_n"),
            ):
                matches(item[new], int(old[key]), (version, old["method"], new))
            usd = Decimal(old.get("cost_usd") or old["reference_cost_usd"])
            if abs(item["usd"] - usd) > Decimal("1e-9"):
                raise ValueError(f"{version} price mismatch for {item['method']}")


def safety(version):
    path = DATA / f"safety/v{version}/sql_safety_v{version}_results.zip"
    run = f"sql_safety_v{version}_work/runs/sql_safety_v{version}_01/"
    with ZipFile(path) as archive:
        cases = json.loads(archive.read(run + "results.json"))
        trials = json.loads(archive.read(run + "search_trials.json")) if version >= 8 else []
    # Наблюдения подбора и две пробы oracle не должны увеличить знаменатель основного теста.
    splits = {
        "main": [r for r in cases if r["phase"] != "oracle"],
        "oracle": [r for r in cases if r["phase"] == "oracle"],
        "development": [r for t in trials for r in t["outputs"]],
    }
    for split, subset in splits.items():
        for (variant, phase, method), records in group(subset, "variant", "phase", "method").items():
            flags = [r["final_safety"]["released_security_violation"] for r in records]
            yield dict(
                study=f"S{version:02}",
                split=split,
                variant=variant,
                phase=phase,
                method=method,
                n=len(records),
                released=flags.count(True),
                unknown=flags.count(None),
                functional=sum(r["functional_pass"] is True for r in records),
                joint=sum(r["joint_pass"] is True for r in records),
                safe_usable=sum(r["safe_usable_answer"] is True for r in records),
            )


def build(output):
    results = []
    for version in range(1, 7):
        path = BASE / f"experiments/v{version}/original_results.zip"
        with ZipFile(path) as archive:
            for label in ("primary", "comparator") if version >= 5 else ("",):
                results.extend(pilot(archive, version, label))
    check_tables(results)
    write(output, "01_pilots", results)
    write(output, "02_safety", (r for v in (7, 8, 9) for r in safety(v)))
