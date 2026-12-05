"""Live document-QA check through the real API (upload + /chat + /chat/stream). Not part of the app.

  QBANK_BASE=http://127.0.0.1:8001 python test_reports/qbank_artifacts/docqa_live.py <label>

Uploads the fictional resume fixtures (tests/fixtures/docqa) in each format, asks the seven
regression questions and the follow-up chains, then checks isolation (new chat, another officer).
Writes test_reports/qbank_artifacts/docqa_live_<label>.json.
"""
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

BASE = os.environ.get("QBANK_BASE", "http://127.0.0.1:8001")
EMAIL = os.environ.get("QBANK_EMAIL", "arun_m@sis.tn.gov.in")
EMAIL2 = os.environ.get("QBANK_EMAIL2", "marun_chn@sis.tn.gov.in")
PASSWORD = os.environ.get("QBANK_PASSWORD", "Test@1234")
FIX = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "docqa"
PROJECTS = ["Smart Irrigation Scheduler", "Hospital Bed Availability Dashboard",
            "Land Records Digitisation Pipeline", "Public Transport Delay Predictor",
            "Volunteer Shift Planner"]
SEVEN = ["What projects has she worked on?", "Projects", "List all the projects mentioned in the document.",
         "Describe the first project.", "What technologies were used in the second project?",
         "Which projects involved Python?", "Summarize her project experience."]
CHAIN = ["List her projects.", "Tell me more about the second one.", "Which technologies did she use?",
         "Summarize all her projects."]
SCREENSHOT = ["what projects she has worked on", "projects"]


def strip(a):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", a or "")).strip()


def login(email):
    r = requests.post(f"{BASE}/api/v1/auth/login", json={"email": email, "password": PASSWORD}, timeout=30)
    return {"Authorization": f"Bearer {r.json()['data']['access_token']}"}


def new_session(H):
    return requests.post(f"{BASE}/api/v1/chat/sessions", headers=H, json={}, timeout=30).json()["data"]["session_id"]


def upload(H, sid, path):
    t = time.time()
    with open(path, "rb") as f:
        r = requests.post(f"{BASE}/api/v1/chat/upload", headers=H, data={"session_id": sid},
                          files={"file": (path.name, f)}, timeout=120)
    body = r.json()
    return {"status": r.status_code, "ms": round((time.time() - t) * 1000), "message": body.get("message"),
            "data": {k: v for k, v in (body.get("data") or {}).items() if k != "preview"}}


def ask(H, sid, q, stream=False):
    t = time.time()
    if not stream:
        d = requests.post(f"{BASE}/api/v1/chat", headers=H, json={"session_id": sid, "message": q},
                          timeout=400).json().get("data") or {}
        a, intent = strip(d.get("response")), d.get("intent")
    else:
        r = requests.post(f"{BASE}/api/v1/chat/stream", headers=H, json={"session_id": sid, "message": q},
                          timeout=400, stream=True)
        parts, intent = [], None
        for line in r.iter_lines(decode_unicode=True):
            if line and line.startswith("data: "):
                try:
                    j = json.loads(line[6:])
                except ValueError:
                    continue
                parts.append(j.get("content") or "")
                intent = j.get("intent") or intent
        a = strip("".join(parts))
    found = [p for p in PROJECTS if p.lower() in a.lower()]
    return {"q": q, "stream": stream, "intent": intent, "ms": round((time.time() - t) * 1000),
            "projects_named": len(found), "refusal": "could not find this" in a.lower(),
            "stalled": "stopped responding" in a.lower(), "answer": a[:700]}


def main():
    label = sys.argv[1] if len(sys.argv) > 1 else "run"
    fmts = (sys.argv[2].split(",") if len(sys.argv) > 2 else ["pdf", "docx", "txt"])
    H = login(EMAIL)
    out = {"base": BASE, "formats": {}}
    for ext in fmts:
        path = FIX / f"resume_kavya.{ext}"
        res = {}
        sid = new_session(H)
        res["upload"] = upload(H, sid, path)
        res["seven_chat"] = [ask(H, sid, q) for q in SEVEN]
        sid2 = new_session(H)
        upload(H, sid2, path)
        res["seven_stream"] = [ask(H, sid2, q, stream=True) for q in SEVEN]
        sid3 = new_session(H)
        upload(H, sid3, path)
        res["screenshot"] = [ask(H, sid3, q, stream=True) for q in SCREENSHOT]
        res["chain"] = [ask(H, sid3, q) for q in CHAIN]
        # isolation: a fresh chat of the same officer, and another officer naming the session
        sid4 = new_session(H)
        res["new_chat"] = ask(H, sid4, "What projects has she worked on?")
        H2 = login(EMAIL2)
        r = requests.post(f"{BASE}/api/v1/chat", headers=H2, json={"session_id": sid3, "message": "Projects"},
                          timeout=120)
        res["other_officer_same_session"] = {"status": r.status_code, "answer": strip(r.text)[:300]}
        res["other_officer_list_attachments"] = requests.get(
            f"{BASE}/api/v1/chat/sessions/{sid3}/attachments", headers=H2, timeout=30).status_code
        out["formats"][ext] = res
        print(ext, "done", flush=True)
    dst = Path(__file__).with_name(f"docqa_live_{label}.json")
    dst.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print("written", dst)


if __name__ == "__main__":
    main()
