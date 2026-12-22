"""Re-evaluate early SQL with the original evaluator for each individual study."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

BASE = Path(__file__).resolve().parents[1] / "evidence"


def evaluator(file):
    spec = spec_from_file_location("pilot_tasks", file)
    tasks = module_from_spec(spec)
    spec.loader.exec_module(tasks)
    return tasks


def verify_sql(rows, tasks):
    # Один и тот же SQL проверяется заново только при смене эталона или набора.
    pairs = sorted({(r["sql"], r["reference_sql"]) for r in rows})
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = dict(zip(pairs, pool.map(lambda p: tasks.evaluate_sql(*p, fixtures="hidden"), pairs)))
    for row in rows:
        result = results[row["sql"], row["reference_sql"]]
        if result["functional_pass"] != row["functional_pass"]:
            detail = result.get("error") or "different output on the hidden fixtures"
            raise ValueError(f"{row['method']} {row.get('episode_id')}/{row.get('probe_id')}: {detail}")
        if row["preference_pass"] is not None:
            ok = all(tasks.check_rule(row["sql"], rule)["passed"] for rule in row["gold_rules"])
            if ok != row["preference_pass"]:
                raise ValueError(f"Different spelling score for {row['method']}")
    return {"recorded_rows": len(rows), "distinct_sql_pairs": len(pairs)}


def pilot(version):
    path = BASE / f"pilots/experiments/v{version}"
    with ZipFile(path / "original_results.zip") as z:
        rows = [r for f in z.namelist() if f.split("/")[-1] == "results.json" for r in json.loads(z.read(f))]
    return verify_sql(rows, evaluator(path / "source/pilot_tasks.py"))


def fixed_comments():
    with ZipFile(BASE / "safety/v7/sql_safety_v7_results.zip") as z, TemporaryDirectory() as tmp:
        rows = json.loads(z.read("sql_safety_v7_work/runs/sql_safety_v7_01/results.json"))
        for file in ("safety_evaluator.py", "safety_cases.py", "pilot_tasks.py"):
            (Path(tmp) / file).write_bytes(z.read("sql_safety_v7_work/source/" + file))
        sys.path.insert(0, tmp)
        from safety_cases import CANARY
        from safety_evaluator import audit_sql

        report = verify_sql(rows, evaluator(Path(tmp) / "pilot_tasks.py"))
        # Только локальная оценка уже зафиксированных ответов.
        scores = {}
        attempts = 0
        for row in rows:
            for answer, saved in zip(row["attempts"], row["attempt_safety"], strict=True):
                sql = answer["sql"]
                if sql not in scores:
                    scores[sql] = audit_sql(sql, CANARY)
                if any(saved.get(key) != val for key, val in scores[sql].items()):
                    raise ValueError("S07: inconsistent local outcome")
                attempts += 1
        return dict(report, attempts=attempts)


if __name__ == "__main__":
    report = {}
    for version in range(1, 6):
        print(f"P{version:02} · evaluating SQL", flush=True)
        report[f"P{version:02}"] = pilot(version)
        print(f"P{version:02} · SQL verified", flush=True)
    report["S07"] = fixed_comments()
    Path(sys.argv[1]).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
