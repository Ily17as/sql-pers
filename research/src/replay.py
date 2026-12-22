"""Run the historical evaluators on private, disposable copies of the evidence."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
PILOTS = ROOT / "evidence/pilots"
SAFETY = ROOT / "evidence/safety"
FINAL = ROOT / "evidence/v11"
STUDY = "thesis_comparison_v11.results.model_api_20261213T110407097114Z"
ABLATION = "end_to_end_v11.results.model_api_20261213T101233352826Z"


def run(directory, *args):
    # Не передаём исследовательским скриптам ключи и пользовательский PYTHONPATH.
    env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "TMPDIR", "LANG") if k in os.environ}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
    proc = subprocess.run(
        [sys.executable, "-B", *args],
        cwd=directory,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if proc.returncode:
        raise RuntimeError(f"{args[0]} failed\n{proc.stdout[-2800:]}")
    return proc.stdout


def extract(path, destination, prefix=""):
    # Распаковываем только необходимые файлы. Имена берём из проверенного реестра.
    with ZipFile(path) as archive:
        for name in archive.namelist():
            if name.startswith(prefix):
                if ".." in Path(name).parts or Path(name).is_absolute():
                    raise ValueError(f"Unexpected member {name}")
                archive.extract(name, destination)


def pilot_contract(output, work):
    print("P06 · Проверка контрактов по ответам двух моделей", flush=True)
    target = work / "pilot/experiments/v6"
    source = PILOTS / "experiments/v6"
    shutil.copytree(source / "source", target / "source")
    shutil.copytree(PILOTS / "analysis", work / "pilot/analysis")
    extract(source / "original_results.zip", target / "results")
    run(
        work / "pilot",
        PILOTS / "tools/reproduce_report_tables.py",
        "--bundle-root",
        work / "pilot",
        "--output",
        output / "pilot_tables",
        "--check",
    )
    run(
        work / "pilot",
        PILOTS / "tools/reproduce_v6.py",
        "--bundle-root",
        work / "pilot",
        "--output",
        work / "pilot_run",
        "--replay-cached",
    )
    shutil.copyfile(work / "pilot_run/verification_report.json", output / "pilot_replay.json")


def early_sql(output, work):
    print("P01–P05 и S07 · Перепроверка SQL на скрытых данных", flush=True)
    run(work, "-I", ROOT / "src/recheck_pilots.py", output / "early_sql.json")
    for version in (8, 9):
        print(f"S0{version} · Повторная локальная оценка SQL", flush=True)
        base = SAFETY / f"v{version}"
        file = base / f"sql_safety_v{version}_results.zip"
        folder = f"sql_safety_v{version}_work/source"
        extract(file, work, folder + "/")
        run(
            work,
            base / "recheck_sql.py",
            file,
            "--source-dir",
            work / folder,
            "--output",
            output / f"safety_{version}_sql.json",
        )


def final_study(output, work):
    # Исходные аудиторы записывают отчёты рядом с входами, поэтому им нужна копия.
    target = work / "v11"
    shutil.copytree(FINAL, target)
    for module, name in ((ABLATION, "ablation"), (STUDY, "comparison")):
        print(f"v11 · {name}", flush=True)
        run(target, "-m", module + ".audit")
        report = target.joinpath(*module.split(".")) / "audit.json"
        shutil.copyfile(report, output / f"{name}_audit.json")
    run(target, "-m", STUDY + ".diagnostics")
    table = target.joinpath(*STUDY.split(".")) / "comparison.csv"
    shutil.copyfile(table, output / "v11_replayed.csv")
    result = run(target, "-I", "final_v11/replay.py")
    (output / "skill_replay.json").write_text(result, encoding="utf-8")
    readable = run(work, "-I", ROOT / "src/compare_source.py")
    if json.loads(readable) != json.loads(result):
        raise ValueError("Skill and readable implementation diverged")
    (output / "readable_replay.json").write_text(readable, encoding="utf-8")


def components(output, work):
    print("Этапы 1–4 · Воспроизведение решений по правкам", flush=True)
    run(work, "-I", ROOT / "src/recheck_stages.py", output / "stages.json")


def scaling(output, work):
    print("Рост графа · Новый замер на текущем компьютере", flush=True)
    base = work / "scaling"
    shutil.copytree(FINAL, base)
    path = Path("end_to_end_v11/results/scaling/measurements.json")
    run(base, "-m", "end_to_end_v11.scaling")

    # Время меняется от машины к машине. Должны совпасть решения и структура графа.
    def counts(root):
        runs = json.loads((root / path).read_bytes())["results"]
        keys = ("observations", "active", "exact", "missing", "edges")
        return {
            (model, axis): [[r[k] for k in keys] for r in points]
            for model, data in runs.items()
            for axis, points in data.items()
        }

    if counts(FINAL) != counts(base):
        raise ValueError("Scaling results differ")
    shutil.copyfile(base / path, output / "scaling_local.json")


def audit_safety(output):
    for version in (7, 8, 9):
        base = SAFETY / f"v{version}"
        run(
            base,
            "-I",
            base / "verify_results.py",
            base / f"sql_safety_v{version}_results.zip",
            "--output",
            output / f"safety_{version}_audit.json",
        )


def replay(output, steps):
    with tempfile.TemporaryDirectory(prefix="sql_replay_") as folder:
        for step in steps:
            step(output, Path(folder))
