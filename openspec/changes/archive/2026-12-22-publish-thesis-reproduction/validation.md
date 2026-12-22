# Release verification on 22 December 2026

[Public release](https://github.com/Ily17as/sql-pers/releases/tag/thesis-v11.0) · [Tested revision](https://github.com/Ily17as/sql-pers/tree/4b7219645499061b7cb469ba552519f135a2c9e6/research) · [Instructions](https://github.com/Ily17as/sql-pers/blob/thesis-v11.0/research/README.md)

The GitHub release asset `sql-pers-evidence-v11.zip` contains 1,129 files in 179,014,157 bytes. The local and server SHA-256 values matched `0cf06d2e2bfd3f76ddacfc9cf1ada514eb9e97af8e8da763dcaaacf87869a8cb`. A recursive scan checked nested archives for credentials and private paths. Twenty early files contain normalized temporary paths or pseudonymous provider identifiers. All 636 v11 files retained their original bytes.

## Results

- The standard-library command from a fresh anonymous clone downloaded the release, verified the archive and each file, rebuilt 14 CSV files and checked 11 empirical tables and two figures. The notebook produced the same table report.
- Full offline replay from a clean Git export passed `pilots`, `contract`, `stages`, `v11` and `scaling`. All 131 files under research, skills and tools in the public checkout matched the tested export. The environment used Python 3.12.14 on macOS arm64 with DuckDB 1.4.1 and SQLGlot 27.28.1.
- The printed comparison matched 120 numerical cells. The study auditor verified 864 outcomes across six worlds each, 1,565 logged model calls and 3,415 timing records. The public skill matched 72 retrieved contexts and 72 delivered SQL queries given the recorded model outputs. No model API calls were made.
- A separate offline run of `--only v11` in the anonymous checkout reproduced the full run's 14 CSVs, both reports, paired results and audit outputs.
- The skill manifest verified 79 files. The 14 skill and installation tests and five research tests passed. The two TikZ figures compiled into one PDF. Local Markdown links, staged files, shell examples and Python sources were checked. With no OpenSpec CLI installed, the requirements, two scenarios, tasks, synchronization and archive paths were checked manually.

This verification covers replay of observed model outputs. It does not retrain the 17 prototypes, repeat live model inference or measure human satisfaction. Historical latency comes from saved samples. Local scaling timings are machine-specific.
