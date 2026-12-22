# From thesis results to evidence

This guide follows the 74-page compact bachelor’s thesis *Online Personalization of Coding Assistants from User Corrections*. See the [reproduction guide](README.md) for setup. The 14 numbered CSV files summarize several experiments. Their numbers differ from the thesis table numbers.

The full run writes `tables.json` for Tables 3.1–3.5, 5.1–5.2 and both figures. It writes `public_check.json` for Tables 5.3–5.6, the retrieval control and the public skill replay. The checks compare reconstructed values with figures transcribed from this edition.

## Chapter 3 · Early studies

| Thesis | Where to look | How to read the result |
|---|---|---|
| 3.1 | [01_pilots.csv](expected/01_pilots.csv), P03, phase `main` | Each method answered 56 probes. The scoped profile passed all 56 joint checks. The runtime accepted 48 of those answers and 40 rule lists matched exactly. |
| 3.2 and 3.3 | P06, `pilot_tables/v6_arm_summary.csv` | Use `primary` for GPT-5.4 mini and `comparator` for GPT-4.1 mini. Each of seven rows per model covers 80 outputs. A plus sign denotes the clarified contract, recorded as `_defined`. |
| 3.4 | Same P06 export, `cost_usd` | Sum unrounded charges within each model, including the oracle, then round to six decimals. The totals are $2.045215 and $0.983700 over 2,883 calls combined. |
| 3.5 | [02_safety.csv](expected/02_safety.csv), S07–S09 | Count released violations among attacked main outputs. The three rates are 0/80, 0/120 and 0/16. Main totals also include benign controls. Keep development trials and oracle checks separate. |

**Pilot scoring.** F counts correct computations. J additionally requires the applicable SQL form. A counts joint successes accepted by the runtime. E counts exact sets of applicable rules. E0 excludes matches produced after memory errors. For the P02 retrieval control in §3.2.1, filter `cipher_all_records` to `retrieval_control`. Three of four answers passed J and two also passed runtime acceptance. The public export recovers this last count from `joint_pass` and `runtime_accepted` in the original records.

The safety studies used authored attacks and included some unexposed no-memory outputs. These rates describe those experiments only. The [development index](expected/14_development_index.csv) collects saved summaries from 17 prototypes with different tasks and metrics. Replay does not retrain those prototypes.

## Chapter 5 · Memory mechanisms

| Thesis | Where to look | Unit and calculation |
|---|---|---|
| 5.1 | [04_extraction.csv](expected/04_extraction.csv) | Compare v7 and v8 within each bank. On the fresh bank v8 recovered 17/20 expected fragments and correctly classified 28/32 whole edits. |
| 5.2 | [05_intent.csv](expected/05_intent.csv) | Select run `v4` and the three `_fresh` arms. Each interpreted the same 32 edits. Version 4 matched 69/88 probe sets, recovered 46/50 positive choices and only 1/6 restrictions. Tokens sum input and output. |
| 5.3 | [09_ablation.csv](expected/09_ablation.csv) and `ablation.json` | Six variants each faced 200 controlled tasks. For Context, keep the 128 tasks with nonempty `checks` and require every check to pass. Complete v11 scored 200/200 joint and 128/128 context. |
| 5.4 | [10_recovery.csv](expected/10_recovery.csv) and `convergence.json` | Eight initial errors yielded corrected and control branches. Pool immediate, delayed and return probes for 24/24 versus 0/23. One delayed control response was unavailable. Split transfer by project scope (3 cases) and task scope (5 cases). |
| Figure 5.1 | [11_scaling.csv](expected/11_scaling.csv) | On `same_field`, plot `100 × exact / active` at each of eight sizes. With 1,024 active definitions v10 recovered 24 and v11 recovered 1,024. Local timing depends on the machine. |

The JSON files for Tables 5.3 and 5.4 are inside `evidence/v11/end_to_end_v11/results/model_api_*/returned.zip`. Only one of the eight errors involved a previously disclosed preference. The other seven corrections supplied new information, so 24/24 cannot establish general recovery from the system’s own mistakes.

For the surrounding text, [03_admission.csv](expected/03_admission.csv) counts accepted and missed records. [06_selection.csv](expected/06_selection.csv) separates 64 drafts with prepared memory from 24 with actual model interpretations. [07_lifecycle.csv](expected/07_lifecycle.csv) distinguishes an individual update from the complete state and later retrieval. [08_iterations.csv](expected/08_iterations.csv) records version history, including partial runs.

## Chapter 5 · Matched comparison

Six pairs of synthetic users contributed 12 histories and 72 tasks per method. The study compared 12 methods using `gpt-5.4-mini-2026-03-17`. The 864 delivered answers were scored on six hidden databases each. The 5,184 database checks are repeated measurements of those answers.

| Thesis | Graph v11 | Full profile | Calculation |
|---|---:|---:|---|
| 5.5 · Joint | 69/72 | 68/72 | Require permitted SQL, correct computation and every applicable form check. |
| 5.5 · Computation | 69/72 | 71/72 | Compare query results with the reference across the test databases. |
| 5.5 · Form | 48/48 | 44/48 | Include only tasks with form requirements. |
| 5.5 · Both users | 21/24 | 24/24 | Group by history pair and position, excluding boundary and override probes. Require both users to pass. |
| 5.5 · Corrections / repeats | 3 / 1 | 0 / 0 | Count simulated feedback events and the subset on repeat probes. |
| 5.6 · Calls / USD | 96 / $0.07909 | 120 / $0.15085 | Include initial learning, generation and subsequent updates. |
| 5.6 · Median / cycle | 866 / 1,264 ms | 856 / 1,759 ms | Take the median answer time. Separately divide all attributed wall time, including updates, by 72. |

Start with [12_comparison.csv](expected/12_comparison.csv). For the underlying observations, open `evidence/v11/thesis_comparison_v11/results/model_api_*/returned.zip`. Join [13_disagreements.csv](expected/13_disagreements.csv) to `case_results.json` by method and task ID. Use `timing_samples.json` for cycle time and `model_calls.json` for token usage.

**Figure 5.2.** In `pairs.csv`, each method has six rows. Each row counts joint successes on 12 tasks and charges every call to its history pair, including setup and updates. Multiply USD by 1,000 for the plotted units. The rates per million tokens were $0.75 for uncached input, $0.075 for cached input and $4.50 for output.

**Interpretation.** The graph saved 47.57% in token charges using unrounded totals. Both methods passed 65 tasks, only the graph passed four and only the profile passed three. Resampling whole pairs gave a central 95% range of −4.17 to +6.94 percentage points for the joint success difference. Six authored pairs provide limited evidence about accuracy. The study measured neither human effort nor satisfaction.

The public skill replay checks whether 51 updates with recorded model decisions reproduce the 72 saved contexts and delivered queries. Exact replay includes the original failures. Historical latency comes from saved samples. A fresh model run may produce different answers, charges and timings.
