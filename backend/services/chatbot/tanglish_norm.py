"""Tanglish (Tamil in Latin letters) -> the English wording the routing rules already understand.

Language is detected on the ORIGINAL text, so the reply stays Tamil/Tanglish; only the text the
rules read is rewritten. Closed, high-precision patterns: anything not matched is returned unchanged
(never a guess). Application numbers, service codes and digits are never touched.
"""
import re

_DEIC = r"(?:intha|indha|inda|idha|idhu|ithu|itha|ithan|indha)"
_FILL = r"(?:oda|ooda|la|laa|ula|ulla|ku|kku|ah|a)"
_MARKER = re.compile(r"\b(?:enna|eppo|epo|evlo|evalo|irukku|irukkura|irukkara|mattum|matum|kaatu|kaattu|kaatunga|"
                     r"pannu|pannunga|pannanga|aachu|aana|aanadhu|oda|ithoda|idhoda|ella|ellam)\b", re.I)

_STATUS = {r"reject(?:ed)?\s+aan\w*|reject(?:ed)?\s+ana\w*": "rejected",
           r"approv(?:e|ed)\s+aan\w*|approv(?:e|ed)\s+ana\w*": "approved",
           r"pending\s+(?:la|ah|a)?\s*(?:irukk\w+|ulla)|pending\s+(?:la|ah)\b": "pending",
           r"approv(?:e|ed)\s+(?:la|ah)?\s*(?:irukk\w+|ulla)": "approved",
           r"reject(?:ed)?\s+(?:la|ah)?\s*(?:irukk\w+|ulla)": "rejected"}
_FIELD = r"(status|workflow|reason|stage|remarks?|survey\s+number|ward|block|rejection\s+reason|fee|area)"


_TA_SYNONYMS = (
    (r"அனுமதிக்கப்பட்ட|அனுமதி\s+பெற்ற", "அங்கீகரிக்கப்பட்ட"),
    (r"முதல்\s+விண்ணப்பத்தையும்\s+இரண்டாவது\s+விண்ணப்பத்தையும்", "முதலாவதையும் இரண்டாவதையும்"),
    (r"இதன்\s+நிராகரிப்புக்கான\s+காரணம்\s+என்ன", "what is the rejection reason of this application"),
    (r"முதலாவதையும்\s+இரண்டாவதையும்\s+ஒப்பிடு", "compare the first and second one"),
)


def _tamil(message: str) -> str:
    out = message
    for pat, rep in _TA_SYNONYMS:
        out = re.sub(pat, rep, out)
    return out


def _spacing(m: str) -> str:
    """Typing slips that are not spelling: "showall" (missing space), "allll" (held key)."""
    out = re.sub(r"(?<![\w/])(show|list|display|give|get)(all|pending|approved|rejected|my)\b", r"\1 \2", m, flags=re.I)
    return re.sub(r"([a-zA-Z])\1{2,}", r"\1\1", out)


def normalise(message: str) -> str:
    message = _spacing(message) if message and not re.search(r"[஀-௿]", message) else message
    m = (message or "").strip()
    if re.search(r"[஀-௿]", m):
        return _tamil(message)
    if not m or re.search(r"[^\x00-\x7f]", m) or not _MARKER.search(m) and not re.search(_DEIC, m, re.I):
        return message
    t = " " + re.sub(r"\s+", " ", m.lower().rstrip("?.! ")) + " "
    # "X-um" / "X um" (and) after ella
    t = re.sub(r"\bella(?:m)?\s+(\w+?)(?:\s*-\s*|\s+)?um\b", r"all \1", t)
    t = re.sub(r"\bella(?:m)?\b", "all", t)
    for pat, word in _STATUS.items():
        t = re.sub(pat, word, t)
    # deictics: "intha application oda" -> "this application"
    t = re.sub(rf"\b{_DEIC}\s+(application|app|service|file|list)\b(?:\s+{_FILL}\b)?", r"this \1", t)
    t = re.sub(r"\b(?:ithoda|idhoda|ithu\s+oda|idhu\s+oda|ithoda)\b", "its", t)
    t = re.sub(r"\b(?:idhu|ithu|itha)\b", "it", t)
    t = re.sub(r"\b((?:\w+\s)?\w+)\s+(?:la|laa)\s+(?:vandh\w+|vanth\w+)\b", r"from \1", t)       # citizen portal la vandhadhu
    # questions
    t = re.sub(r"\b(?:eppo|epo)\s+(?:submit|submitted)\s+\w+", "when was it submitted", t)
    t = re.sub(r"\b(?:eppo|epo)\s+submit\s+(?:pannanga|pannaanga|panna|aachu|aanadhu|aanathu)\b", "when was it submitted", t)
    t = re.sub(rf"\b{_FIELD}\s+(?:enna|ena)\b", r"what is the \1", t)
    t = re.sub(r"\bevlo\b", "how many", t)
    t = re.sub(r"\bkaat+u(?:nga)?\b", "show", t)
    t = re.sub(r"\b(?:matt?um)\b", "only", t)
    t = re.sub(r"\b(?:irukku|irukkura|irukkara|irukkum)\b", "", t)
    t = re.sub(r"\b(?:pannu|pannunga)\b", "", t)
    t = re.sub(r"\b(?:oda|ooda)\b", "", t)
    t = re.sub(r"\s+", " ", t).strip()
    # "this application what is the status" / "show this application workflow" -> English word order
    mm = re.match(rf"^(this application|its|it)\s+(?:oda\s+)?(what is the {_FIELD}|show(?: the)? {_FIELD})$", t)
    if mm:
        fld = mm.group(3) or mm.group(4)
        subj = "this application"
        t = (f"what is the {fld} of {subj}" if mm.group(2).startswith("what") else f"show the {fld} of {subj}")
    t = re.sub(r"^show show\b", "show", t)
    t = re.sub(r"\bfirst application and second application compare\b", "compare the first and second application", t)
    if re.search(r"first.*second", t):
        t = re.sub(r"^(.*?)\s+compare$", r"compare \1", t)
    # English word order for the verb-final / question-final Tamil patterns
    t = re.sub(r"^(this application|it) when was it submitted$", r"when was \1 submitted", t)
    t = re.sub(r"^when was it submitted$", "when was it submitted", t)
    t = re.sub(r"^(?:rejected) what is the reason$", "what is the rejection reason", t)
    t = re.sub(r"^(this application|it) (workflow|status|stage|remarks?) show$", r"show the \2 of \1", t)
    t = re.sub(r"^(approved|pending|rejected) only$", r"only \1", t)
    t = re.sub(r"^(.*?) show$", r"show \1", t)
    t = re.sub(r"^(.*?) how many$", r"how many \1", t)
    t = re.sub(r"^this service how many (applications?)$", r"how many \1 in this service", t)
    return t if t != m.lower() else message
