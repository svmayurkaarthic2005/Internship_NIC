"""Grades docqa_live_<label>.json against the fixture's facts (tests/fixtures/docqa). Not part of the app.

  python test_reports/qbank_artifacts/docqa_grade.py before after

PASS = every expected fact present and nothing wrong; PARTIAL = some expected facts, nothing
wrong; FAIL = refusal / error / stall / a wrong project named / a claim the document does not make.
Writes docqa_grades.csv beside this file and prints a summary.
"""
import csv
import json
import re
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).parent
P = ["Smart Irrigation", "Hospital Bed", "Land Records", "Public Transport", "Volunteer Shift"]
PY = {"Smart Irrigation", "Land Records", "Public Transport"}
# Claims about the projects that the document never makes (it lists no role per project).
INVENTED = re.compile(r"lead engineer|led the|she was the lead|owned the on", re.I)


def named(a):
    return {p for p in P if p.lower() in a.lower()}


def grade(q, a):
    low = a.lower()
    if "could not find this" in low:
        return "FAIL", "refused although the projects are in the document"
    if "stopped responding" in low or "did not start answering" in low or "encountered an error" in low:
        return "FAIL", "LLM failure"
    if INVENTED.search(a):
        return "FAIL", "attributes a role the document does not state"
    n = named(a)
    ql = q.lower()
    if "python" in ql:
        wrong = n - PY
        if wrong:
            return "FAIL", f"names non-Python project(s): {sorted(wrong)}"
        return ("PASS", "") if n == PY else ("PARTIAL", f"missing {sorted(PY - n)}")
    if "first project" in ql:
        if "Smart Irrigation" not in n:
            return "FAIL", "wrong project"
        return ("PASS", "") if re.search(r"pump|soil|weather|schedul\w+ service", low) else ("PARTIAL", "name only, no description")
    if "second project" in ql:
        if "Hospital Bed" not in n:
            return "FAIL", "wrong project"
        return ("PASS", "") if all(t in low for t in ("react", "typescript", "redis")) else ("PARTIAL", "technologies incomplete")
    if "second one" in ql:
        if "Hospital Bed" not in n or n - {"Hospital Bed"} - {"Smart Irrigation"}:
            return "FAIL" if "Hospital Bed" not in n else "PARTIAL", "wrong or extra project"
        return ("PASS", "") if re.search(r"bed|hospital admission|five minutes|district hospitals", low.replace("hospital bed", "")) else ("PARTIAL", "name only, no description")
    if "which technologies did she use" in ql:
        # after "the second one" the referent is the Hospital Bed project
        return ("PASS", "") if ("react" in low and "python" not in low) else ("PARTIAL", "lists all technologies, not the second project's")
    if "summar" in ql and "technolog" in low and not re.search(r"descri|dashboard showing|scheduling service|pipeline that", low):
        return "PARTIAL", "repeats the technology list instead of summarising"
    if len(n) == 5:
        return "PASS", ""
    return ("PARTIAL", f"{len(n)} of 5 projects") if n else ("FAIL", "no project named")


def rows(label):
    d = json.loads((HERE / f"docqa_live_{label}.json").read_text(encoding="utf-8"))
    for ext, r in d["formats"].items():
        for key in ("seven_chat", "seven_stream", "screenshot", "chain"):
            for t in r[key]:
                g, why = grade(t["q"], t["answer"])
                yield {"run": label, "format": ext, "set": key, "path": "stream" if t["stream"] else "chat",
                       "question": t["q"], "grade": g, "reason": why, "ms": t["ms"], "answer": t["answer"][:400]}


def main():
    all_rows = []
    for label in sys.argv[1:] or ["before", "after"]:
        rs = list(rows(label))
        all_rows += rs
        c = {k: sum(r["grade"] == k for r in rs) for k in ("PASS", "PARTIAL", "FAIL")}
        ms = sorted(r["ms"] for r in rs)
        p95 = ms[max(0, int(round(0.95 * len(ms))) - 1)]
        print(f"{label}: n={len(rs)} {c} score={(c['PASS'] + 0.5 * c['PARTIAL']) / len(rs) * 100:.1f}% "
              f"mean={statistics.mean(ms) / 1000:.1f}s median={statistics.median(ms) / 1000:.1f}s p95={p95 / 1000:.1f}s "
              f"max={ms[-1] / 1000:.1f}s")
        for r in rs:
            if r["grade"] != "PASS":
                print(f"   {r['format']} {r['set']:12} {r['grade']:7} {r['question'][:45]:45} {r['reason']}")
    with open(HERE / "docqa_grades.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(all_rows[0]))
        w.writeheader()
        w.writerows(all_rows)


if __name__ == "__main__":
    main()
