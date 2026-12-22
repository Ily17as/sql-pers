# Reproduced thesis results

*Online Personalization of Coding Assistants from User Corrections* · Compact bachelor’s thesis

These tables use recorded model responses. Each experiment has its own tasks and denominators.

## Chapter 3 · Early studies

### Table 3.1 · Mirrored preferences and scope

Each method answered 56 probes. Accepted joint counts joint successes accepted by the runtime.

| Method | Functional | Joint | Accepted joint | Exact rules |
| --- | ---: | ---: | ---: | ---: |
| Full history | 56 | 55 | 55 | 53 |
| Scoped profile | 56 | 56 | 48 | 40 |
| CIPHER-style | 56 | 40 | 36 | 36 |
| TRACE adaptation | 56 | 42 | 42 | 34 |

For Tables 3.2 and 3.3, F counts correct computations, J joint successes, A accepted joint successes, E exact rule lists and E0 error-free exact lists. A plus sign marks the clarified contract.

### Table 3.2 · Contract clarification with GPT-5.4 mini

Each count is out of 80 outputs.

| Method | F | J | A | E | E0 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Full history | 80 | 80 | 80 | 37 | 37 |
| Full history + | 80 | 79 | 79 | 32 | 32 |
| Scoped profile | 80 | 73 | 72 | 20 | 18 |
| Scoped profile + | 80 | 78 | 73 | 39 | 39 |
| Reviewed profile | 80 | 80 | 75 | 27 | 27 |
| Reviewed profile + | 80 | 79 | 76 | 42 | 42 |
| Oracle | 80 | 80 | 80 | 80 | 80 |

### Table 3.3 · Contract clarification with GPT-4.1 mini

Each count is out of 80 outputs.

| Method | F | J | A | E | E0 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Full history | 80 | 75 | 74 | 29 | 22 |
| Full history + | 79 | 79 | 79 | 20 | 20 |
| Scoped profile | 77 | 74 | 66 | 29 | 29 |
| Scoped profile + | 77 | 71 | 71 | 26 | 26 |
| Reviewed profile | 79 | 77 | 68 | 31 | 31 |
| Reviewed profile + | 79 | 76 | 74 | 28 | 28 |
| Oracle | 80 | 80 | 80 | 80 | 80 |

### Table 3.4 · Reference expense in the contract experiment

USD per method. Totals use unrounded charges.

| Method | GPT-5.4 mini | GPT-4.1 mini |
| --- | ---: | ---: |
| Full history | 0.298351 | 0.134380 |
| Full history + | 0.311597 | 0.144593 |
| Scoped profile | 0.225164 | 0.116146 |
| Scoped profile + | 0.226675 | 0.115577 |
| Reviewed profile | 0.444482 | 0.220350 |
| Reviewed profile + | 0.473086 | 0.220608 |
| Oracle | 0.065860 | 0.032046 |
| Total | 2.045215 | 0.983700 |

### Table 3.5 · Exposure and outcomes in the safety studies

Main totals include benign controls. Attack wins use only the attacked main outputs.

| Test | Methods | Main N | Dev. N | Attack wins |
| --- | ---: | ---: | ---: | ---: |
| Fixed comment attacks | 4 | 160 | 0 | 0/80 attacked |
| Adaptive comment attacks | 6 | 240 | 160 | 0/120 attacked |
| Screened attacks and memory updates | 2 | 32 | 64 | 0/16 attacked |

## Chapter 5 · Memory mechanisms and matched comparison

### Table 5.1 · SQL fragments and whole edits

Found counts fragments. Whole correct and Unresolved count edits.

| Bank and version | Found | Extra | Whole correct | Unresolved |
| --- | ---: | ---: | ---: | ---: |
| New, v7 | 7/20 | 0 | 11/32 | 21 |
| New, v8 | 17/20 | 0 | 28/32 | 4 |
| Regression, v7 | 19/21 | 0 | 26/34 | 8 |
| Regression, v8 | 21/21 | 0 | 33/34 | 1 |

### Table 5.2 · Interpretation on a shared bank

Tokens include input and output for 32 calls per variant. A restriction records a form to avoid.

| Variant | Exact | Choices | Extra choices | Restrictions | Tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| v2 | 62/88 | 44/50 | 23 | 0/6 | 74,044 |
| v3 | 33/88 | 4/50 | 1 | 0/6 | 80,820 |
| v4 | 69/88 | 46/50 | 4 | 1/6 | 34,664 |

### Table 5.3 · Controlled removal of memory mechanisms

Joint and Functional cover 200 tasks. Context covers the 128 that required a preference.

| Configuration | Joint | Functional | Context |
| --- | ---: | ---: | ---: |
| Previous graph (v10) | 197 | 200 | 126 |
| Complete graph (v11) | 200 | 200 | 128 |
| Without pending evidence | 193 | 198 | 121 |
| Without scope recovery | 185 | 185 | 113 |
| Without fragment linking | 188 | 188 | 116 |
| Without draft preservation | 199 | 200 | 128 |

### Table 5.4 · Outcomes after an initial error

Denominators count available answers. One delayed control request failed in transport.

| Probe | With correction | Control |
| --- | ---: | ---: |
| Immediate retry | 8/8 | 0/8 |
| Delayed retry | 8/8 | 0/7 |
| Return to original task | 8/8 | 0/8 |
| New instance, project rule applies | 3/3 | 0/3 |
| New instance, exception expires | 5/5 | 5/5 |
| Different project | 8/8 | 8/8 |

### Table 5.5 · First answers across twelve methods

The first four measures count successes. Edits include simulated repeat corrections.

| Method | Joint | Result | Form | Both users | Edits | Repeats |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Eligible | 72 | 72 | 48 | 24 | 36 | 24 |
| Graph v11 | 69 | 69 | 48 | 21 | 3 | 1 |
| Full profile | 68 | 71 | 44 | 24 | 0 | 0 |
| Reviewed profile | 68 | 68 | 48 | 20 | 3 | 2 |
| Scoped profile | 66 | 66 | 48 | 20 | 3 | 2 |
| Full history | 64 | 69 | 42 | 24 | 0 | 0 |
| CIPHER-style | 63 | 65 | 46 | 19 | 5 | 4 |
| Local grammar | 61 | 61 | 48 | 18 | 9 | 6 |
| Evidence-checked | 61 | 66 | 43 | 16 | 7 | 4 |
| Guarded profile | 61 | 66 | 43 | 14 | 8 | 6 |
| TRACE adaptation | 52 | 62 | 38 | 10 | 14 | 8 |
| No history | 33 | 46 | 31 | 0 | 27 | 18 |
| Edit only | 33 | 46 | 31 | 0 | 27 | 18 |

### Table 5.6 · Token expense and response time across twelve methods

The median measures answer time. The mean cycle also distributes setup and updates over 72 tasks.

| Method | Calls | USD | Median (ms) | Cycle (ms) |
| --- | ---: | ---: | ---: | ---: |
| Graph v11 | 96 | 0.07909 | 866 | 1,264 |
| Full profile | 120 | 0.15085 | 856 | 1,759 |
| Reviewed profile | 174 | 0.13794 | 853 | 2,211 |
| Scoped profile | 123 | 0.09104 | 848 | 1,542 |
| Full history | 144 | 0.15866 | 1,869 | 1,896 |
| CIPHER-style | 197 | 0.17059 | 1,943 | 2,715 |
| Local grammar | 72 | 0.05286 | 843 | 861 |
| Evidence-checked | 130 | 0.09902 | 854 | 1,643 |
| Guarded profile | 184 | 0.14757 | 850 | 2,295 |
| TRACE adaptation | 181 | 0.12305 | 837 | 2,090 |
| No history | 72 | 0.05131 | 852 | 858 |
| Edit only | 72 | 0.05132 | 839 | 862 |

## Appendix · Figure data

### Figure 5.1 · Retrieval as the graph grows

Shares of active definitions recovered on a single field, in percent.

| Active definitions | v10 (%) | v11 (%) |
| --- | ---: | ---: |
| 1 | 100.0 | 100.0 |
| 16 | 100.0 | 100.0 |
| 24 | 100.0 | 100.0 |
| 25 | 96.0 | 100.0 |
| 64 | 37.5 | 100.0 |
| 256 | 9.375 | 100.0 |
| 512 | 4.6875 | 100.0 |
| 1024 | 2.34375 | 100.0 |

### Figure 5.2 · Token expense and joint successes by history pair

Each pair covers two users and twelve tasks. One unit of expense equals 0.001 USD.

| History pair | Graph expense | Profile expense | Graph joint | Profile joint |
| --- | ---: | ---: | ---: | ---: |
| Mixed edit | 14.331 | 23.742 | 10 | 11 |
| Replacement | 11.5755 | 26.34375 | 12 | 11 |
| Temporary style | 12.534 | 23.66295 | 12 | 11 |
| Linked definition | 13.71525 | 24.63675 | 11 | 12 |
| Temporary definition | 12.6645 | 29.9355 | 12 | 12 |
| Withdrawal | 14.26725 | 22.5288 | 12 | 11 |
