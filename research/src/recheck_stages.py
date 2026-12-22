"""Repeat component decisions using the submitted SQL, schemas and model replies."""

import json
import shutil
import sys
from hashlib import sha256
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
STAGES = ROOT / "evidence/stages"


def read(path):
    return json.loads(path.read_bytes())


def same(actual, expected, label):
    # JSON приводит кортежи путей в дереве SQL к массивам.
    if json.loads(json.dumps(actual)) != expected:
        raise ValueError(f"Different result in {label}")


def extraction(work):
    from content_extraction_v8.run_comparison import ARMS, BANKS, analyze, metrics

    schema = read(work / "SQL_Content_Graph_Experiment/config/schema.json")
    fixtures = read(work / "SQL_Content_Graph_Experiment/data/fixtures.json")
    count = 0
    for dataset, path in BANKS.items():
        cases = read(path)
        recorded = read(STAGES / "1_extraction" / dataset / "case_results.json")
        for arm, extractor in ARMS.items():
            pipeline = extractor(schema, fixtures, cache_size=256)
            try:
                proposals, _ = analyze(pipeline, cases)
            finally:
                pipeline.close()
            for case, proposal, old in zip(cases, proposals, recorded[arm], strict=True):
                new = metrics.compact(case, proposal)
                for key in ("id", "predicted_whole", "candidate_paths", "score"):
                    same(new[key], old[key], (dataset, arm, case["id"], key))
                count += 1
    return count


def intentions(work):
    from intent_context_v4.evaluation import (
        FRESH_BANK_PATH,
        REGRESSION_BANK_PATH,
        adapt_response,
        evaluate_case,
        evaluate_probes,
        load_bank,
    )
    from intent_context_v4.run_model_evaluation import fixtures

    schema = read(work / "SQL_Content_Graph_Experiment/config/schema.json")
    arms = {
        "v2_fresh": FRESH_BANK_PATH,
        "v3_fresh": FRESH_BANK_PATH,
        "v4_fresh": FRESH_BANK_PATH,
        "v4_regression": REGRESSION_BANK_PATH,
    }
    count = 0
    with ZipFile(STAGES / "2_intent/v4.zip") as archive:
        for arm, path in arms.items():
            version = arm.split("_")[0]
            module = f"intent_context_{version}"
            pipeline = import_module(module + ".pipeline").IntentPipeline
            validate = import_module(module + ".contract").validate_response
            saved = json.loads(archive.read(f"{arm}/graph.json"))
            snapshots = {c["event_id"]: c["graph"] for c in saved["cases"]}
            for case in load_bank(path):
                key = case["event"]["id"]
                name = sha256(key.encode()).hexdigest()[:16]
                packet = json.loads(archive.read(f"{arm}/{name}.json"))
                with pipeline(schema, fixtures()) as graph:
                    request = graph.prepare(case["event"])
                    same(request, packet["request"], (arm, key, "request"))
                    # Отклонённые ответы входят в оценку наравне с принятыми.
                    answer = error = None
                    try:
                        parsed = validate(request, packet["response"])
                        graph.complete(key, parsed)
                        answer = adapt_response(parsed, request, version)
                    except ValueError as exc:
                        error = type(exc).__name__
                    same(error, packet["error"], (arm, key, "contract"))
                    same(graph.graph.snapshot(), snapshots[key], (arm, key, "graph"))
                    probes = evaluate_probes(case, request, None if error else graph.graph)
                    same(probes, packet["retrieval_probes"], (arm, key, "probes"))
                    result = evaluate_case(case, request, answer, error=error)
                    # Отказ валидатора не означает, что от модели не пришёл ответ.
                    result["model_response_observed"] = packet["response"] is not None
                    for field in result:
                        same(result[field], packet["evaluation"][field], (arm, key, field))
                count += 1
    return count


def selection(work):
    from applicability_stage_v1.run_experiment import (
        ACTUAL_BANK_PATH,
        load_bank,
        paired,
        prepare_actual,
        prepare_fresh,
    )

    # Повторный тест извлечения использует уже восстановленный граф v4.
    fresh, actual = load_bank(), load_bank(ACTUAL_BANK_PATH)
    file = work / actual["source_runpath"] / "raw/v4_fresh/graph.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(STAGES / "2_intent/v4.zip") as z:
        file.write_bytes(z.read("v4_fresh/graph.json"))
    catalogues, _ = prepare_fresh(fresh)
    known, truth, cases, _ = prepare_actual(actual)
    computed = {
        "fresh": paired(fresh["cases"], catalogues, repeats=1),
        "actual": paired(cases, known, truth=truth, repeats=1),
    }
    old = read(STAGES / "3_selection/case_results.json")
    for bank, result in computed.items():
        for item, saved in zip(result["packets"], old[bank], strict=True):
            for key in ("mode", "case_id", "evaluation"):
                same(item[key], saved[key], (bank, saved["case_id"], key))
    return sum(len(items) for items in old.values())


def lifecycle(version):
    from lifecycle_stage_v1.contract import canonical
    from lifecycle_stage_v1.runner import CoreFactory, evaluate_factories
    from lifecycle_stage_v1.sources import EventPreparer, prepare_history

    if version == 1:
        from lifecycle_stage_v1.evaluation import FRESH, load_bank
        from lifecycle_stage_v1.model_profile import PROMPT, ModelProfileFactory

        arm = "llm_profile"
    else:
        from lifecycle_profile_v2.api_comparison import FRESH, load_bank
        from lifecycle_profile_v2.model import PROMPT, ModelProfileFactory

        arm = "llm_profile_v2"

    with ZipFile(STAGES / f"4_lifecycle/v{version}.zip") as z:
        records = json.loads(z.read("model_inputs_and_updates.json"))
        cases = json.loads(z.read("case_results.json"))
    sequence = iter(records)

    def answer(messages):
        # Подстановка допустима только при точном совпадении входа модели.
        packet = next(sequence)
        expected = [
            {"role": "system", "content": PROMPT},
            {"role": "user", "content": canonical(packet["input"])},
        ]
        same(messages, expected, (arm, "prompt"))
        return packet["response"]

    prep = EventPreparer()
    histories = [prepare_history(h, prep) for h in load_bank(FRESH)["histories"]]
    methods = {"incremental": CoreFactory(), arm: ModelProfileFactory(answer)}
    run = evaluate_factories(histories, methods, repeats=1)
    same(next(sequence, None), None, (arm, "unused responses"))
    for name in methods:
        for actual, old in zip(run["methods"][name]["packets"], cases[name], strict=True):
            same(actual["evaluation"], old["evaluation"], (arm, name, old["history"], old["step"]))
    return {"model_replies": len(records), "events_and_probes": sum(map(len, cases.values()))}


def main():
    with (
        TemporaryDirectory() as tmp,
        patch("socket.socket.connect", side_effect=RuntimeError("Offline only")),
    ):
        work = Path(tmp)
        shutil.copytree(ROOT / "evidence/v11", work, dirs_exist_ok=True)
        shutil.copytree(STAGES / "support", work, dirs_exist_ok=True)
        sys.path.insert(0, str(work))
        results = {}
        for step in (extraction, intentions, selection):
            results[step.__name__] = step(work)
            print(step.__name__, results[step.__name__], flush=True)
        for version in (1, 2):
            results[f"lifecycle_v{version}"] = lifecycle(version)
        Path(sys.argv[1]).write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
