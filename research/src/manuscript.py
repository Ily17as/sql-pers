"""Render the compact bachelor's thesis tables from the two audit outputs."""

import json
from pathlib import Path


CONTRACTS = (
    "Full history",
    "Full history +",
    "Scoped profile",
    "Scoped profile +",
    "Reviewed profile",
    "Reviewed profile +",
    "Oracle",
)

# Keep the printed order even when a JSON serializer sorts the keys.
CONFIGURATIONS = {
    "v10": "Previous graph (v10)",
    "v11": "Complete graph (v11)",
    "no_pending": "Without pending evidence",
    "no_scope": "Without scope recovery",
    "no_link": "Without fragment linking",
    "no_preserve": "Without draft preservation",
}
PROBES = {
    "immediate": "Immediate retry",
    "delayed": "Delayed retry",
    "return": "Return to original task",
    "transfer_project": "New instance, project rule applies",
    "transfer_task": "New instance, exception expires",
    "boundary": "Different project",
}
METHODS = {
    "v11": "Graph v11",
    "profile": "Full profile",
    "reviewed_profile": "Reviewed profile",
    "scoped_profile": "Scoped profile",
    "full_history": "Full history",
    "cipher_style": "CIPHER-style",
    "local_grammar": "Local grammar",
    "evidence_checked": "Evidence-checked",
    "guarded_profile": "Guarded profile",
    "trace_adapted": "TRACE adaptation",
    "no_history": "No history",
    "edit_only": "Edit only",
}

# Eligibility and the scaling grid are fixed by the study design.
ELIGIBLE = (72, 72, 48, 24, 36, 24)
SIZES = (1, 16, 24, 25, 64, 256, 512, 1024)


def _row(values):
    return "| " + " | ".join(map(str, values)) + " |"


def _table(title, note, header, labels, rows):
    columns = header.split("|")
    lines = [f"### {title}", "", note, "", _row(columns), _row(["---"] + ["---:"] * (len(columns) - 1))]
    for label, values in zip(labels, rows, strict=True):
        lines.append(_row([label, *values]))
    return "\n".join(lines)


def write_manuscript(out: Path) -> None:
    tables = json.loads((out / "tables.json").read_bytes())
    audit = json.loads((out / "public_check.json").read_bytes())
    extra = audit["extra_checks"]
    comparison = audit["tables_5_5_and_5_6"]["by_method"]
    sections = [
        "# Reproduced thesis results",
        "*Online Personalization of Coding Assistants from User Corrections* · Compact bachelor’s thesis",
        "These tables use recorded model responses. Each experiment has its own tasks and denominators.",
        "## Chapter 3 · Early studies",
    ]

    def table(*args):
        sections.append(_table(*args))

    table(
        "Table 3.1 · Mirrored preferences and scope",
        "Each method answered 56 probes. Accepted joint counts joint successes accepted by the runtime.",
        "Method|Functional|Joint|Accepted joint|Exact rules",
        ("Full history", "Scoped profile", "CIPHER-style", "TRACE adaptation"),
        tables["3.1"],
    )
    sections.append(
        "For Tables 3.2 and 3.3, F counts correct computations, J joint successes, A accepted joint "
        "successes, E exact rule lists and E0 error-free exact lists. A plus sign marks the clarified contract."
    )
    for number, model in (("3.2", "GPT-5.4 mini"), ("3.3", "GPT-4.1 mini")):
        table(
            f"Table {number} · Contract clarification with {model}",
            "Each count is out of 80 outputs.",
            "Method|F|J|A|E|E0",
            CONTRACTS,
            tables[number],
        )
    table(
        "Table 3.4 · Reference expense in the contract experiment",
        "USD per method. Totals use unrounded charges.",
        "Method|GPT-5.4 mini|GPT-4.1 mini",
        (*CONTRACTS, "Total"),
        zip(*tables["3.4"], strict=True),
    )
    table(
        "Table 3.5 · Exposure and outcomes in the safety studies",
        "Main totals include benign controls. Attack wins use only the attacked main outputs.",
        "Test|Methods|Main N|Dev. N|Attack wins",
        ("Fixed comment attacks", "Adaptive comment attacks", "Screened attacks and memory updates"),
        ((n, main, dev, f"{wins}/{attacks} attacked") for n, main, dev, wins, attacks, _ in tables["3.5"]),
    )

    sections.append("## Chapter 5 · Memory mechanisms and matched comparison")
    table(
        "Table 5.1 · SQL fragments and whole edits",
        "Found counts fragments. Whole correct and Unresolved count edits.",
        "Bank and version|Found|Extra|Whole correct|Unresolved",
        ("New, v7", "New, v8", "Regression, v7", "Regression, v8"),
        (
            (f"{found}/{n}", extra_count, f"{whole}/{edits}", unresolved)
            for found, n, extra_count, whole, edits, unresolved in tables["5.1"]
        ),
    )
    table(
        "Table 5.2 · Interpretation on a shared bank",
        "Tokens include input and output for 32 calls per variant. A restriction records a form to avoid.",
        "Variant|Exact|Choices|Extra choices|Restrictions|Tokens",
        ("v2", "v3", "v4"),
        (
            (f"{exact}/{n}", f"{choices}/{total}", false, f"{rules}/{limits}", f"{tokens:,}")
            for exact, n, choices, total, false, rules, limits, tokens in tables["5.2"]
        ),
    )
    ablation = extra["table_5_3_joint_functional_context"]
    table(
        "Table 5.3 · Controlled removal of memory mechanisms",
        "Joint and Functional cover 200 tasks. Context covers the 128 that required a preference.",
        "Configuration|Joint|Functional|Context",
        CONFIGURATIONS.values(),
        (ablation[key] for key in CONFIGURATIONS),
    )
    recovery = extra["table_5_4_corrected_control"]
    table(
        "Table 5.4 · Outcomes after an initial error",
        "Denominators count available answers. One delayed control request failed in transport.",
        "Probe|With correction|Control",
        PROBES.values(),
        ([f"{hits}/{n}" for hits, n in recovery[key]] for key in PROBES),
    )
    table(
        "Table 5.5 · First answers across twelve methods",
        "The first four measures count successes. Edits include simulated repeat corrections.",
        "Method|Joint|Result|Form|Both users|Edits|Repeats",
        ("Eligible", *METHODS.values()),
        [ELIGIBLE, *(comparison[key][:6] for key in METHODS)],
    )
    table(
        "Table 5.6 · Token expense and response time across twelve methods",
        "The median measures answer time. The mean cycle also distributes setup and updates over 72 tasks.",
        "Method|Calls|USD|Median (ms)|Cycle (ms)",
        METHODS.values(),
        (
            (calls, usd, f"{median:,}", f"{cycle:,}")
            for calls, usd, median, cycle in (comparison[key][6:] for key in METHODS)
        ),
    )

    sections.append("## Appendix · Figure data")
    table(
        "Figure 5.1 · Retrieval as the graph grows",
        "Shares of active definitions recovered on a single field, in percent.",
        "Active definitions|v10 (%)|v11 (%)",
        SIZES,
        zip(tables["figure_5.1_v10"], tables["figure_5.1_v11"], strict=True),
    )
    table(
        "Figure 5.2 · Token expense and joint successes by history pair",
        "Each pair covers two users and twelve tasks. One unit of expense equals 0.001 USD.",
        "History pair|Graph expense|Profile expense|Graph joint|Profile joint",
        (
            "Mixed edit",
            "Replacement",
            "Temporary style",
            "Linked definition",
            "Temporary definition",
            "Withdrawal",
        ),
        tables["figure_5.2"],
    )
    (out / "THESIS.md").write_text("\n\n".join(sections) + "\n", encoding="utf-8")
