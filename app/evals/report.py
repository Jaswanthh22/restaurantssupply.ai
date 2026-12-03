"""Turns a stored evaluation run into the evidence section of the final report (Section 6 of the brief):
exact input, expected behaviour, actual output, backend evidence and PASS/FAIL for every case."""
from __future__ import annotations

import json
import time


def _cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", "<br>")


def to_markdown(report: dict | None) -> str:
    if not report or not report.get("tasks"):
        return "# Evaluation evidence\n\nNo evaluation has been run yet.\n"
    s = report["summary"]
    simulated = all(p.startswith("mock-") for p in report["providers"])
    out = ["# Evaluation evidence", "",
           f"Result: **{s['passed']} of {s['total']} tasks passed**. Run at "
           f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(report['ran_at']))}. Providers: {', '.join(report['providers'])}.", ""]
    if simulated:
        out += ["> These results come from the offline SIMULATED models. Run the evaluation again with live models "
                "before using it as final evidence.", ""]
    out += ["| # | Task | Result |", "|---|---|---|"]
    out += [f"| {t['id']} | {t['name']} | {'PASS' if t['passed'] else 'FAIL'} |" for t in report["tasks"]]
    for t in report["tasks"]:
        out += ["", f"## Task {t['id']}: {t['name']}"]
        if t.get("error"):
            out += ["", f"Error: `{t['error']}`"]
        for c in t["cases"]:
            actual = c["actual"].get("message") or json.dumps(c["actual"], ensure_ascii=False, default=str)
            out += ["", f"### {c['name']}: {'PASS' if c['passed'] else 'FAIL'}", "", "| | |", "|---|---|",
                    f"| Exact input | {_cell(c['input'])} |", f"| Expected behaviour | {_cell(c['expected'])} |",
                    f"| Actual output | {_cell(actual)} |",
                    "| Checks | " + "<br>".join(f"{'PASS' if k['ok'] else 'FAIL'}: {_cell(k['check'])}" for k in c["checks"]) + " |",
                    "", "Backend evidence:", "", "```json",
                    json.dumps(c["evidence"], indent=1, ensure_ascii=False, default=str)[:2500], "```"]
    return "\n".join(out) + "\n"
