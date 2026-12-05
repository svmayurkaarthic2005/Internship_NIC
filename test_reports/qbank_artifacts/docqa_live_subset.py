"""Re-run of the questions the grounding change targets (after the section label + per-item rule).

  QBANK_BASE=http://127.0.0.1:8001 python test_reports/qbank_artifacts/docqa_live_subset.py after2
Writes docqa_live_<label>.json in the same shape as docqa_live.py, so docqa_grade.py reads it.
"""
import json
import sys
from pathlib import Path

import docqa_live as L

QS = ["Describe the first project.", "Which projects involved Python?", "Summarize her project experience."]


def main():
    label = sys.argv[1] if len(sys.argv) > 1 else "after2"
    H = L.login(L.EMAIL)
    out = {"base": L.BASE, "formats": {}}
    for ext in ("txt", "docx"):
        path = L.FIX / f"resume_kavya.{ext}"
        res = {"upload": None, "screenshot": []}
        sid = L.new_session(H)
        res["upload"] = L.upload(H, sid, path)
        res["seven_chat"] = [L.ask(H, sid, q) for q in QS]
        sid2 = L.new_session(H)
        L.upload(H, sid2, path)
        res["seven_stream"] = [L.ask(H, sid2, q, stream=True) for q in QS]
        sid3 = L.new_session(H)
        L.upload(H, sid3, path)
        res["chain"] = [L.ask(H, sid3, q) for q in L.CHAIN]
        out["formats"][ext] = res
        print(ext, "done", flush=True)
    dst = Path(__file__).with_name(f"docqa_live_{label}.json")
    dst.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print("written", dst)


if __name__ == "__main__":
    main()
