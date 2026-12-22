"""Recompute the recorded thesis results. No credentials or model calls."""

import argparse
import json
import sys
from pathlib import Path

from src import components, development, evidence, experiments, pilots, replay
from src.manuscript import write_manuscript
from src.report import study_report
from src.tables import ROOT

STEPS = {
    "pilots": replay.early_sql,
    "contract": replay.pilot_contract,
    "stages": replay.components,
    "v11": replay.final_study,
    "scaling": replay.scaling,
}


def thesis_checks(out, selected):
    # Quick mode uses archived P06 totals. Contract replay regenerates the same file.
    summary = [] if "contract" in selected else ["--summary", ROOT / "evidence/pilots/analysis/v6_arm_summary.csv"]
    adapter = [] if "v11" in selected else ["--tables-only"]
    checks = [
        ("pairs.csv", "verify_pairs.py", ROOT),
        ("tables.json", "verify_tables.py", out, out / "pairs.csv", *summary),
        ("public_check.json", "verify_public.py", ROOT.parent, ROOT, *adapter),
    ]
    for name, script, *args in checks:
        result = replay.run(ROOT, "-I", ROOT / script, *args)
        (out / name).write_text(result, encoding="utf-8")
    write_manuscript(out)
    if (out / "THESIS.md").read_bytes() != (ROOT / "expected/THESIS.md").read_bytes():
        raise ValueError("The reconstructed thesis tables differ from expected/THESIS.md")
    metrics = json.loads((out / "public_check.json").read_bytes())["tables_5_5_and_5_6"]
    scores = metrics["by_method"]
    print(f"Joint: v11 {scores['v11'][0]}/72, profile {scores['profile'][0]}/72. "
          f"Token cost reduction: {metrics['saving_percent']}%.")


def rebuild(out):
    for block in (pilots, components, experiments, development):
        block.build(out)
    study_report(out)
    references = sorted((ROOT / "expected").glob("*.csv"))
    if len(references) != 14:
        raise ValueError("Expected 14 reference tables")
    for reference in references:
        if (out / reference.name).read_bytes() != reference.read_bytes():
            raise ValueError(f"Table mismatch: {reference.name}")
    replay.audit_safety(out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--full", action="store_true", help="Recheck SQL, model journals and scaling")
    mode.add_argument("--only", choices=STEPS, help="Recheck a specific block after the quick pass")
    mode.add_argument("--verify", action="store_true", help="Get and verify the evidence only")
    parser.add_argument("--archive", type=Path, help="Local copy of the pinned evidence ZIP")
    parser.add_argument("--offline", action="store_true", help="Require existing evidence or a local archive")
    parser.add_argument("--out", type=Path, help="New directory for output")
    args = parser.parse_args()
    if not __debug__:
        parser.error("Use normal Python mode. Historical checks require assertions.")
    if sys.version_info[:2] != (3, 12):
        parser.error("Use Python 3.12 to match the study environment.")
    try:
        checksum = evidence.prepare(args.archive, args.offline)
    except (OSError, ValueError) as error:
        parser.error(f"{error}. See research/README.md for offline setup and recovery.")
    if args.verify:
        return
    selected = list(STEPS) if args.full else ([args.only] if args.only else [])
    out = args.out.resolve() if args.out else ROOT / "reproduced"
    if not args.out:
        counter = 1
        while out.exists():
            counter += 1
            out = ROOT / f"reproduced_{counter}"
    out.mkdir(parents=True, exist_ok=False)
    print(f"Output directory: {out}", flush=True)
    rebuild(out)
    print("14 CSV files matched the reference exports.", flush=True)
    if selected:
        replay.replay(out, [STEPS[s] for s in selected])
    thesis_checks(out, selected)
    status = {
        "complete": True,
        "python": sys.version.split()[0],
        "tables": 14,
        "thesis_tables": 11,
        "thesis_figures": 2,
        "adapter_replayed": "v11" in selected,
        "evidence_sha256": checksum,
        "replayed": selected,
        "model_api_calls": 0,
    }
    (out / "run.json").write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
    print(f"Verified 11 empirical tables and 2 figures. See {out / 'THESIS.md'}")


if __name__ == "__main__":
    main()
