# Reproduce the SQL personalization study

**Ilyas Galiev · Innopolis University · Online Personalization of Coding Assistants from User Corrections**

[Russian instructions](README.ru.md) · [All thesis tables](expected/THESIS.md) · [Figures 5.1 and 5.2](figures/figures.pdf) · [How to read the numbers](RESULTS.md) · [Pinned evidence](https://github.com/Ily17as/sql-pers/releases/tag/thesis-v11.0)

This package checks the 11 empirical tables and two experimental figures of the 74-page compact bachelor’s thesis. The first run downloads about 171 MiB of recorded evidence. **No API key or GPU is required.** Leave about 3 GiB free for the environment and temporary copies. Run from a writable checkout using Python 3.12. The reference environment is macOS arm64, Python 3.12.14, DuckDB 1.4.1 and SQLGlot 27.28.1. Use a standard, unoptimized Python interpreter.

If you prefer Jupyter, open [Reproduce.ipynb](Reproduce.ipynb) inside the tagged checkout with a Python 3.12 kernel. It calls the same runner. The notebook requires the accompanying source tree.

## Quick replay

```sh
git clone --depth 1 --branch thesis-v11.0 https://github.com/Ily17as/sql-pers.git
cd sql-pers
python3.12 -B research/reproduce.py
```

This uses only the Python standard library. The runner verifies the release SHA-256 and the paths and hashes of 1,129 files before running research code from the bundle. Subsequent runs verify the existing `research/evidence/` directory. Keep that directory unchanged.

Start with **`research/reproduced/THESIS.md`**. The first run writes to `reproduced/`, subsequent runs use a fresh numbered directory. You can choose a new path with `--out PATH`. The process exits on a mismatch. A completed run writes `run.json` last.

The quick pass rebuilds 14 CSV files and compares their bytes to the [reference exports](expected/). It checks all printed experimental tables, figure data and three safety journals. It uses recorded scores and the archived P06 report for error-free checklist counts. The quick pass does not re-execute the benchmark SQL or replay the public adapter. In this mode `replayed` is empty and `adapter_replayed` is false.

## Full replay

From the repository root, install the [pinned packages](requirements.txt) into an isolated environment. This can be the first run. Allow several minutes for the hidden SQL tests and model journal checks.

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r research/requirements.txt
.venv/bin/python -m pip check
.venv/bin/python -B research/reproduce.py --full --out research/reproduced-full
cat research/reproduced-full/run.json
```

A successful full run reports `complete: true`, `adapter_replayed: true`, 14 CSVs, 11 thesis tables, 2 figures and `model_api_calls: 0`. The following five names must all appear under `replayed`. To inspect one block, use `--only v11` or another name from the table in place of `--full`. Each block also runs the quick pass.

| Block | What is rechecked | Output examples |
|---|---|---|
| `pilots` | SQL and preference checks for P01–P05, plus safety S07–S09 | `early_sql.json`, `safety_9_sql.json` |
| `contract` | P06 contracts for 1,120 answers from two models using 2,883 stored calls | `pilot_replay.json`, `pilot_tables/v6_arm_summary.csv` |
| `stages` | Edit extraction, intent, retrieval and changes to stored rules | `stages.json` |
| `v11` | Ablation, correction trajectories, 864 matched responses on six databases each, public skill and readable implementation | `comparison_audit.json`, `ablation_audit.json`, `public_check.json` |
| `scaling` | Graph structure and retrieval decisions as memory grows, with fresh local timings | `scaling_local.json` |

For a small working example after preparing the evidence and packages, run `.venv/bin/python -B research/demo.py`. To test the downloader and comparison guards without data or packages, run `python3.12 -B research/test_reproduction.py`. [The installation tests](../docs/testing.md) cover Codex and Claude Code separately.

## Check a result

| Question | Where to look |
|---|---|
| What did the thesis print? | [Reconstructed tables](expected/THESIS.md) and [the map of methods, denominators and evidence](RESULTS.md) |
| How do I verify the comparison? | [Matched results](expected/12_comparison.csv), [disagreements](expected/13_disagreements.csv), [independent calculation](verify_public.py) and the generated `public_check.json` |
| How do I verify each figure? | [Figure 5.1 data](expected/11_scaling.csv), [pair calculation](verify_pairs.py), generated `pairs.csv` and `tables.json`. To compile the original TikZ plots, run `cd research/figures && tectonic figures.tex` with Tectonic installed. |
| Where is the code? | [Runner](reproduce.py), [summaries and evaluators](src/), [readable graph](sql_memory/), [public adapter](../skills/sql-memory-v11/scripts/memory.py). Archived baselines, original source, data and API logs are listed in [sources.csv](sources.csv). |

**Expected headline.** On 72 simulated tasks per method, v11 passed 69 joint checks and the full profile passed 68. The reference token charges were $0.07908750 and $0.15084975, respectively. The 47.57% reduction applies to this workload and price schedule. The graph incurred three simulated corrections and the profile incurred none. The graph passed fewer computation checks and more form checks. Neither superiority in general accuracy nor user satisfaction follows from this sample.

## Offline use and provenance

Download [the ZIP](https://github.com/Ily17as/sql-pers/releases/download/thesis-v11.0/sql-pers-evidence-v11.zip) and take it with the tagged checkout to the target machine. Run the following from the repository root with the ZIP in the current directory.

```sh
python3.12 -B research/reproduce.py --offline --archive sql-pers-evidence-v11.zip --verify
python3.12 -B research/reproduce.py --offline
```

With packages installed, use `.venv/bin/python -B research/reproduce.py --offline --full`. For an air-gapped machine, prepare wheels on a connected machine with the same platform and Python version using `python3.12 -m pip download -d wheels -r research/requirements.txt`. Transfer the directory and use `.venv/bin/python -m pip install --no-index --find-links wheels -r research/requirements.txt`.

- The [release checksum](sql-pers-evidence-v11.zip.sha256) identifies the public ZIP. The [file inventory](sources.csv) gives each public path, size, content hash, original input hash and source name. The original 13 December bundle has SHA-256 `888eafd0779dbf1a70dd2d43bc25f684fe2ed675932cababbdaa739f1af3be5e`. That bundle also contained an older manuscript. This distribution separates evidence from code and omits the draft.
- Public packaging normalized local temporary paths and pseudonymized provider identifiers in 20 historical files. All v11 evidence is byte-identical to the frozen inputs. The comparison ZIP hash must match [the skill manifest](../skills/sql-memory-v11/scripts/origin.json). The public P02 export now calculates `accepted_joint` from the existing observations. P01 has no acceptance field and stays blank.
- Reference edition SHA-256 is `2cb9873722070c82146dbd60c0443b96632e92bb4edd0aa3e7f4ae9ef4109bfd`. The checks use values transcribed from this edition. The full manuscript is not needed to run them.
- Model replies are inputs. Full replay recomputes outcomes from those replies. Historical time and token charges come from the archived samples. New model inference, retraining the 17 development prototypes and repeating adaptive attack generation are outside this check. Earlier research notebooks are preserved for inspection. Running them independently may require paid services.

## Troubleshooting

- If the download fails, use the direct ZIP link and `--offline --archive PATH`. On a checksum error, verify the release tag. Move any edited `research/evidence/` directory aside before preparing a clean copy. The runner never overwrites an existing evidence tree.
- The archived pilot evaluator has a four-second subprocess timeout. If a timeout is reported, keep the diagnostic and retry `--only pilots` on an idle machine. A persistent mismatch should be investigated at the reported method and probe. One earlier isolated replay stopped during P01 without a detailed reason. It passed on repeat.
- Use a new output directory for each run. A partial directory without `run.json` is incomplete. An older copy of the skill alone does not include this research runner.
