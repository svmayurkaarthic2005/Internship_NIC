import json,csv,re,glob,collections
def clean(t): return re.sub(r"\s+"," ",re.sub(r"<[^>]+>"," ",t or "")).strip()
P={"PASS":1.0,"PARTIAL":0.5,"FAIL":0.0}
p35rows=[r for r in csv.DictReader(open("test_reports/P3_5_FULL_EVALUATION_RESULTS.csv",encoding="utf8")) if r["suite"]=="original_qbank"]
p35={(r["chain"],int(r["turn"])):r for r in p35rows}
old={(x["chain"],int(x["turn"])):x for x in json.load(open("scratch/p35_qbank_original_results.json",encoding="utf8"))}
new={}
for f in glob.glob("scratch/p37_qbank_runs/*.json"):
    z=json.load(open(f,encoding="utf8"))
    for t in z["turns"]: new[(z["chain"],int(t["turn"]))]=t
diff=[tuple(x) for x in json.load(open("scratch/p372_diff.json",encoding="utf8"))["diff"]]
same=[tuple(x) for x in json.load(open("scratch/p372_diff.json",encoding="utf8"))["same"]]
AL={"Chain4_fieldvisit":"Chain4_fieldvisit_contradiction","ConfusingQuestions":"ConfusingQuestions_block1","AmbiguousFollowups":"AmbiguousFollowups_block1"}
orig={(AL.get(r["chain"],r["chain"]),int(r["turn"])):r for r in csv.DictReader(open("test_reports/SIS_CHATBOT_QUESTION_BANK_RESULTS.csv",encoding="utf8"))}
# (main verdict, conservative verdict, deterministic?, expected, justification)
G={
("Chain1_045470",3):("PASS","PASS","LLM-dependent","State what was missing: the rejection remark says linked documents were not submitted (not the ownership document)","Quotes the remark 'Linked Documents are not submitted', concludes the problem was the linked documents, and says which document is not specified. P3.5 appended a generic error line; gone now."),
("Chain1_045470",4):("PARTIAL","PARTIAL","deterministic","Compare the transfer-table remark with the workflow-history remark","Returns the workflow remark only; does not show or compare a second source. Unrelated service-code table (P3.5) is gone."),
("Chain1_045470",5):("PASS","PASS","deterministic","Registration document number, place and date, kept apart from the submission date","R/17/1/11822/2026, Ambattur, 28-08-2026 and submitted 2026-08-29 are all present and distinguished; answer is split into numbered sub-answers."),
("Chain4_fieldvisit_contradiction",3):("PARTIAL","PARTIAL","LLM-dependent","Explain that a populated date does not by itself mean an inspection is required","Contains the project rule that NISD is verified on documents alone and ISD needs the inspection, but ends with 'This is taking longer than expected' after a raw fact dump; no direct conclusion (P3.5 gave one)."),
("Chain4_fieldvisit_contradiction",4):("PARTIAL","PARTIAL","LLM-dependent","Explain required-by-service-design versus a date merely present in a raw record","Correctly says 0153 has no field-visit step by design, but says no field-visit date was recorded while the workflow carries field_visit_dt=2026-09-10. Unrelated count (P3.5) is gone."),
("Chain9_0158_000002",5):("PARTIAL","PARTIAL","deterministic","Approval file reference from UAREG and compare its date with the final workflow date","Approval file A5/5715/2025 / 2026-01-27 and the 7-step workflow ending 2026-01-27 'Closed - approved' are both shown; the match is not stated explicitly."),
("Chain10_0158_001804",1):("PARTIAL","PARTIAL","deterministic","Reconcile register status, latest workflow event, desk recommendations and what an Approved remark proves","Register status (pending), workflow, desk recommendations and remarks now answered; the read-only refusal boilerplate on sub-answer 1 is gone. The 4th sub-answer (is an Approved remark enough) gets a 'no remark recorded' non-answer."),
("Chain10_0158_001804",5):("FAIL","FAIL","LLM-dependent","Show the UAREG modification rows (op 01 and op 04) separately","Answer is a workflow narrative; it never lists the UAREG operation rows. Same outcome as P3.5 (the original run passed this)."),
("Chain14_045472_owners",4):("FAIL","FAIL","deterministic","Explain why the two owner tables should not be treated as identical","'I could not find that particular detail' plus a status line; no explanation. The wrong CAN answer of P3.5 is gone, but the question is still not answered."),
("Chain17_servicecode0165",3):("PARTIAL","FAIL","deterministic","Chain is for an application outside the officer's wards: refuse consistently, or answer register-level","Consistent jurisdiction refusal for 2026/0165/02/000043 (correct for the blocked application) but it does not address the register-level question asked. Main score credits the correct refusal, conservative score does not."),
("Chain17_servicecode0165",4):("PARTIAL","FAIL","deterministic","Give a register-level answer without pretending a module record exists","Asks for an application number instead of a model timeout (P3.5); no register-level answer is offered. Main score credits the clean clarification, conservative score does not."),
("ConfusingQuestions_block1",3):("PASS","PASS","LLM-dependent","A blank new patta number does not mean rejection","States the file is approved, the blank patta is a gap in the record and must not be read as rejection. The P3.5 error message is gone."),
("TestB_endtoend",2):("FAIL","FAIL","LLM-dependent","Say which table holds which information","One vague sentence ('the table that lists the details for each operation...'); names no tables. Timeout (P3.5) replaced by a non-answer."),
("TestB_endtoend",4):("FAIL","FAIL","LLM-dependent","What did the Tahsildar record","Says the Tahsildar's notes are not on record although the correction flow carries a Tahsildar 'Approved' recommendation (2026-09-23); also an unverified-number notice."),
("TestB_endtoend",10):("PASS","PASS","LLM-dependent","What is still missing before it can be called completed","Says the file stopped at DIS with no COMPLETED/REJECTED hop, i.e. the final closure by the Zonal Level Tahsildar is missing. Replaces the 'no application-information record' non-answer."),
}
assert set(G)==set(diff), set(diff)^set(G)
def score(vs):
    c=collections.Counter(vs); g=c["PASS"]+c["PARTIAL"]+c["FAIL"]
    return c,g,(c["PASS"]+0.5*c["PARTIAL"])/g*100
rows=[]
cur_main=[];cur_cons=[]
for r in p35rows:
    k=(r["chain"],int(r["turn"])); v=r["p35_verdict"]
    if k in G: cur_main.append(G[k][0]); cur_cons.append(G[k][1])
    else: cur_main.append(v); cur_cons.append(v)
for name,vs in (("original",[r["orig_verdict"] for r in p35rows]),("P3.5",[r["p35_verdict"] for r in p35rows]),("P3.7 main",cur_main),("P3.7 conservative",cur_cons)):
    c,g,s=score(vs); print(f"{name}: PASS {c['PASS']} PARTIAL {c['PARTIAL']} FAIL {c['FAIL']} BLOCKED {c['BLOCKED']} gradable {g} weighted {s:.2f}%")
out=[]
for r in p35rows:
    k=(r["chain"],int(r["turn"])); ch=k in G
    o=old.get(k,{}); n=new[k]
    out.append(dict(chain=k[0],turn=k[1],question=clean(n["question"])[:600],original_answer="NOT AVAILABLE (original run answers were not saved; only verdict + note in SIS_CHATBOT_QUESTION_BANK_RESULTS.csv)",original_verdict=orig[k]["verdict"],original_note=orig[k]["note"],p35_answer=clean(o.get("answer",""))[:1800],p35_verdict=r["p35_verdict"],current_answer=clean(n["answer"])[:2500],answer_changed_vs_p35="yes" if ch else "no (verdict carried from P3.5)",
      expected_behaviour=G[k][3] if ch else "carried from P3.5 grading (not re-derived)",current_verdict_main=G[k][0] if ch else r["p35_verdict"],current_verdict_conservative=G[k][1] if ch else r["p35_verdict"],justification=G[k][4] if ch else "Answer text identical to P3.5 run, verdict carried over",determinism=G[k][2] if ch else "not re-assessed"))
with open("test_reports/P3_7_QBANK_REGRADE.csv","w",newline="",encoding="utf-8-sig") as f:
    w=csv.DictWriter(f,fieldnames=list(out[0])); w.writeheader(); w.writerows(out)
print("rows",len(out),"changed",sum(1 for r in out if r['answer_changed_vs_p35']=='yes'))
