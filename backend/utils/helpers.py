"""
Helper utilities and official TamilNilam Urban Schema / Service Codes / District Codes
Streamlined specifically for Sub Inspector Surveyors (SIS) in Urban jurisdictions.
"""
from datetime import datetime, date
from typing import Dict, List, Optional, Tuple
import re
import uuid


# The TAMILNILAM master dumps (district_unicode, taluk) loaded into
# sis_chatbot_db are the department's *demo* geography, so almost every name
# carries a test marker -- "Thoothukudi(Test)", "தூத்துக்குடி(மாதிரி)",
# "PERAMBALUR--Test--", "Alandur_Test", "மாதவரம்(--மாதிரி--)". Those markers
# are an artefact of the extract, not part of the place name, and must never
# reach an officer. District.name / Taluk.name strip them at read time (see the
# hybrid_property in backend/models.py); the master rows themselves are left
# verbatim so a dump reload stays byte-for-byte the source.
_PLACE_TEST_MARKER_RE = re.compile(
    r"[\s(_-]*(?:--)?\(?\s*(?:test|மாதிரி)\s*\)?(?:--)?[\s()_-]*$",
    re.IGNORECASE,
)


def clean_place_name(name: Optional[str]) -> Optional[str]:
    """Strip TAMILNILAM demo-extract test markers from a district / taluk name.

    "Thoothukudi(Test)" -> "Thoothukudi", "PERAMBALUR--Test--" -> "PERAMBALUR",
    "தூத்துக்குடி(மாதிரி)" -> "தூத்துக்குடி". A clean name is returned unchanged.
    """
    if not name:
        return name
    return _PLACE_TEST_MARKER_RE.sub("", name).strip() or name

# ========== TAMIL NADU 38 DISTRICTS (Official Codes) ==========
TAMIL_NADU_DISTRICTS = {
    "01": {"name": "Tiruvallur", "name_ta": "திருவள்ளூர்"},
    "02": {"name": "Chennai", "name_ta": "சென்னை"},
    "03": {"name": "Kancheepuram", "name_ta": "காஞ்சிபுரம்"},
    "04": {"name": "Vellore", "name_ta": "வேலூர்"},
    "05": {"name": "Dharmapuri", "name_ta": "தருமபுரி"},
    "06": {"name": "Tiruvannamalai", "name_ta": "திருவண்ணாமலை"},
    "07": {"name": "Viluppuram", "name_ta": "விழுப்புரம்"},
    "08": {"name": "Salem", "name_ta": "சேலம்"},
    "09": {"name": "Namakkal", "name_ta": "நாமக்கல்"},
    "10": {"name": "Erode", "name_ta": "ஈரோடு"},
    "11": {"name": "Nilgiris", "name_ta": "நீலகிரி"},
    "12": {"name": "Coimbatore", "name_ta": "கோயம்புத்தூர்"},
    "13": {"name": "Dindigul", "name_ta": "திண்டுக்கல்"},
    "14": {"name": "Karur", "name_ta": "கரூர்"},
    "15": {"name": "Tiruchirappalli", "name_ta": "திருச்சிராப்பள்ளி"},
    "16": {"name": "Perambalur", "name_ta": "பெரம்பலூர்"},
    "17": {"name": "Ariyalur", "name_ta": "அரியலூர்"},
    "18": {"name": "Cuddalore", "name_ta": "கடலூர்"},
    "19": {"name": "Nagapattinam", "name_ta": "நாகப்பட்டினம்"},
    "20": {"name": "Tiruvarur", "name_ta": "திருவாரூர்"},
    "21": {"name": "Thanjavur", "name_ta": "தஞ்சாவூர்"},
    "22": {"name": "Pudukkottai", "name_ta": "புதுக்கோட்டை"},
    "23": {"name": "Sivagangai", "name_ta": "சிவகங்கை"},
    "24": {"name": "Madurai", "name_ta": "மதுரை"},
    "25": {"name": "Theni", "name_ta": "தேனி"},
    "26": {"name": "Virudhunagar", "name_ta": "விருதுநகர்"},
    "27": {"name": "Ramanathapuram", "name_ta": "இராமநாதபுரம்"},
    "28": {"name": "Thoothukudi", "name_ta": "தூத்துக்குடி"},
    "29": {"name": "Tirunelveli", "name_ta": "திருநெல்வேலி"},
    "30": {"name": "Kanniyakumari", "name_ta": "கன்னியாகுமரி"},
    "31": {"name": "Krishnagiri", "name_ta": "கிருஷ்ணகிரி"},
    "32": {"name": "Tiruppur", "name_ta": "திருப்பூர்"},
    "33": {"name": "Kallakurichi", "name_ta": "கள்ளக்குறிச்சி"},
    "34": {"name": "Tenkasi", "name_ta": "தென்காசி"},
    "35": {"name": "Chengalpattu", "name_ta": "செங்கல்பட்டு"},
    "36": {"name": "Tirupathur", "name_ta": "திருப்பத்தூர்"},
    "37": {"name": "Ranipet", "name_ta": "இராணிப்பேட்டை"},
    "38": {"name": "Mayiladuthurai", "name_ta": "மயிலாடுதுறை"},
}

# ========== SIS URBAN SERVICE CODES (Complete official TamilNilam Urban list) ==========
SIS_URBAN_SERVICES = {
    "0153": {"name": "Not Involving Subdivision",                     "short": "NISD",             "category": "Urban", "requires_field_visit": False},
    "0154": {"name": "Involving Subdivision",                         "short": "ISD",              "category": "Urban", "requires_field_visit": True},
    "0156": {"name": "TSLR Extract with Sketch",                      "short": "TSLR_SKETCH",      "category": "Urban", "requires_field_visit": False},
    "0157": {"name": "TSLR Extract Only",                             "short": "TSLR_EXTRACT",     "category": "Urban", "requires_field_visit": False},
    "0158": {"name": "Modification / Anadeenam",                      "short": "MODIFICATION",     "category": "Urban", "requires_field_visit": True},
    "0159": {"name": "Addition",                                       "short": "ADDITION",         "category": "Urban", "requires_field_visit": True},
    "0160": {"name": "Deletion",                                       "short": "DELETION",         "category": "Urban", "requires_field_visit": True},
    "0161": {"name": "Street Master",                                  "short": "STREET_MASTER",    "category": "Urban", "requires_field_visit": False},
    "0162": {"name": "Street and Door Number Modification",            "short": "STREET_DOOR_MOD",  "category": "Urban", "requires_field_visit": False},
    "0163": {"name": "Block/Revoke Town Survey Number",               "short": "REVOKE_TSN",       "category": "Urban", "requires_field_visit": False},
    "0164": {"name": "ULC Land Subdivision",                          "short": "ULC_SUBDIV",       "category": "Urban", "requires_field_visit": True},
    "0165": {"name": "TSLR Owner Name Correction",                    "short": "NAME_CORRECTION",  "category": "Urban", "requires_field_visit": False},
    "0167": {"name": "TSLR Settlement - Owner Entry",                 "short": "SETTLE_OWNER",     "category": "Urban", "requires_field_visit": False},
    "0168": {"name": "TSLR Settlement - Subdivision",                 "short": "SETTLE_SUBDIV",    "category": "Urban", "requires_field_visit": True},
    "0169": {"name": "Govt to Private",                               "short": "GOVT_TO_PRIVATE",  "category": "Urban", "requires_field_visit": True},
    "0170": {"name": "TSLR Sketch Verification",                      "short": "SKETCH_VERIFY",    "category": "Urban", "requires_field_visit": True},
    "0171": {"name": "Rural-Urban Correlation",                       "short": "RURAL_URBAN_CORR", "category": "Urban", "requires_field_visit": True},
    "0172": {"name": "Town Settlement",                               "short": "TOWN_SETTLE",      "category": "Urban", "requires_field_visit": True},
    "0173": {"name": "Temple Land Unblock",                           "short": "TEMPLE_UNBLOCK",   "category": "Urban", "requires_field_visit": True},
    "0175": {"name": "Block Change",                                  "short": "BLOCK_CHANGE",     "category": "Urban", "requires_field_visit": False},
    "0176": {"name": "Govt to Govt Poramboke",                        "short": "GOVT_PORAMBOKE",   "category": "Urban", "requires_field_visit": True},
    "0178": {"name": "F-Line (Urban Demarcation)",                    "short": "F_LINE",           "category": "Urban", "requires_field_visit": True},
    "0179": {"name": "Settlement Govt to Private",                    "short": "SETTLE_GOVT_PVT",  "category": "Urban", "requires_field_visit": True},
    "0181": {"name": "Settlement Modification",                       "short": "SETTLE_MOD",       "category": "Urban", "requires_field_visit": True},
    "0183": {"name": "Settlement Govt Poramboke to Private (GO-506)", "short": "SETTLE_PORM_PVT",  "category": "Urban", "requires_field_visit": True},
    "0184": {"name": "TSR Preparation Subdivision",                   "short": "TSR_PREP_SUBDIV",  "category": "Urban", "requires_field_visit": True},
    "0185": {"name": "F-Line Appeal",                                  "short": "F_LINE_APPEAL",    "category": "Urban", "requires_field_visit": True},
    "0187": {"name": "Register Patta",                                "short": "REG_PATTA",        "category": "Urban", "requires_field_visit": False},
    "0188": {"name": "Natham Settlement",                             "short": "NATHAM_SETTLE",    "category": "Urban", "requires_field_visit": True},
}


# ========== ESSENTIAL TABLE FIELDS REQUIRED FOR SIS WORKFLOW ==========
SIS_REQUIRED_COLUMNS = [
    "application_id",             # Application Number (e.g. 2026/0154/02/000001)
    "service_code",               # Urban Service Code (0154, 0153, 0156, etc.)
    "application_type",           # ISD, NISD
    "district_code",              # District Code (e.g. 02 for Chennai)
    "taluk_code",                 # Taluk Code (e.g. CHN-AMB)
    "urban_unit_code",            # Town / Urban Unit Code
    "ward_code",                  # Ward Number (e.g. 12)
    "block_code",                 # Block Number (e.g. B1)
    "survey_number",              # Town Survey Number (TS No)
    "subdivision_number",         # Subdivision Number (e.g. 145/1A)
    "current_subdivision_number", # Target New Subdivision
    "patta_number",               # Patta / TSLR Register Number
    "application_date",           # Submission Date
    "application_status",         # pending, in_progress, approved, rejected
    "workflow_state",             # SIS, SD, DIS, TAHSILDAR, COMPLETED
    "last_updated_datetime",      # Last modification timestamp
    "user_id",                    # Assigned SIS Officer ID
    "sale_deed_number",           # Registered Sale Deed Number
    "sale_deed_registered",       # Boolean flag
    "declared_reason",            # sale, inheritance, partition, gift_deed
    "field_visit_date",           # Scheduled/Actual Field Visit Date
    "field_visit_scheduled",      # Boolean flag
    "is_overdue",                 # Boolean flag
    "priority_flag",              # Priority flag
    "source_code",                # CSC, CITIZEN, IGRS
    "can_number",                 # Citizen Access Number
    "notes"                       # Officer Inspection Remarks / Notes
]


def generate_application_number(application_type: str = "NISD", district_code: str = "02", year: int = None, submission_date: date = None) -> str:
    """
    Generate unique application number for SIS Urban jurisdiction.
    Format: YYYY/URBAN_SERVICE_CODE/DISTRICT_CODE/SEQUENCE
    Example: 2026/0154/02/000001
    """
    if submission_date and hasattr(submission_date, 'year'):
        year = submission_date.year
    if not year:
        year = datetime.now().year
    
    service_code = "0153"
    if application_type:
        app_t = str(application_type).upper()
        if app_t == "ISD":
            service_code = "0154"
        elif app_t == "NISD":
            service_code = "0153"
        elif app_t in SIS_URBAN_SERVICES:
            service_code = app_t
            
    dist_code = str(district_code).zfill(2)
    unique_part = str(uuid.uuid4().int)[:6].zfill(6)
    return f"{year}/{service_code}/{dist_code}/{unique_part}"


def calculate_days_between(start_date: date, end_date: date = None) -> int:
    """Calculate days between two dates. If end_date is None, use today."""
    if end_date is None:
        end_date = date.today()
    return (end_date - start_date).days


def is_overdue(submission_date: date, threshold_days: int = 30) -> bool:
    """Check if an application is overdue based on submission date."""
    days_elapsed = calculate_days_between(submission_date)
    return days_elapsed > threshold_days


def format_area(area_sqm: float, unit: str = "sqm") -> str:
    """Format area with proper unit."""
    if unit == "sqm":
        return f"{area_sqm:.2f} sq.m"
    elif unit == "sqft":
        return f"{area_sqm * 10.7639:.2f} sq.ft"
    elif unit == "cent":
        return f"{area_sqm / 40.4686:.2f} cents"
    elif unit == "ground":
        return f"{area_sqm / 222.967:.2f} grounds"
    return f"{area_sqm:.2f}"


# ========== SERVICE CODE EXPLANATIONS ==========
# The three codes the SIS chatbot's register actually carries get the full
# workflow / fee / SLA answer; every other urban code gets its official name
# plus the one thing an officer cares about (does it need a field visit) and an
# explicit note that no application in the register uses it.
SIS_SERVICE_CODE_DETAIL = {
    "0153": {
        "meaning": 'NISD = Not Involving Sub-Division. The whole survey number changes hands (sale, gift, inheritance), so the land is not divided and the patta simply moves to the new owner',
        "meaning_ta": 'NISD = உட்பிரிவு இல்லாதது. முழு சர்வே எண்ணும் புதிய உரிமையாளருக்கு மாறுகிறது (விற்பனை, தானம், வாரிசு); நிலம் பிரிக்கப்படுவதில்லை',
        "example": 'Example: an owner sells the entire survey number 24 to one buyer — the patta for 24 is transferred as it is',
        "example_ta": 'எ.கா.: ஒருவர் சர்வே எண் 24 முழுவதையும் ஒரு வாங்குபவருக்கு விற்கிறார் — 24-க்கான பட்டா அப்படியே மாற்றப்படும்',
        "outcome": 'Outcome: a patta transfer order for the same survey number; no new sub-division numbers',
        "outcome_ta": 'விளைவு: அதே சர்வே எண்ணுக்கு பட்டா மாறுதல் ஆணை; புதிய உட்பிரிவு எண்கள் இல்லை',
        "versus": 'Difference from ISD: ISD splits the parcel (field visit + sketch); NISD does not',
        "versus_ta": 'ISD-யிலிருந்து வேறுபாடு: ISD-யில் நிலம் பிரிக்கப்படும் (கள ஆய்வு + வரைபடம்); NISD-யில் இல்லை',
        "tamil_name": "உட்பிரிவு இல்லாத பட்டா மாறுதல்",
        "summary": "a straight patta transfer of the whole survey number — no new "
                   "sub-division is created, so no field visit and no SD sketch",
        "summary_ta": "முழு கணக்கெண்ணின் நேரடி பட்டா மாறுதல் — புதிய உட்பிரிவு "
                      "உருவாக்கப்படாது, எனவே கள ஆய்வோ SD வரைபடமோ தேவையில்லை",
        "govt_fee": "₹100.00",
        "csc_fee": "₹60.00",
        "sla_days": "15-20 working days",
        "sla_days_ta": "15-20 வேலை நாட்கள்",
        "workflow": "Citizen / CSC / Sub-Registrar → SIS (document verification) "
                    "→ Zonal Deputy Tahsildar (DSC signature, order generated)",
        "workflow_ta": "குடிமகன் / CSC / சார்-பதிவாளர் → SIS (ஆவண சரிபார்ப்பு) → "
                       "மண்டல துணை வட்டாட்சியர் (DSC கையொப்பம், ஆணை உருவாக்கம்)",
    },
    "0154": {
        "meaning": 'ISD = Involving Sub-Division. Only a part of a survey number is transferred, so the parcel is split and the new portion needs its own sub-division number',
        "meaning_ta": 'ISD = உட்பிரிவு உள்ளது. சர்வே எண்ணின் ஒரு பகுதி மட்டுமே மாறுகிறது; நிலம் பிரிக்கப்பட்டு புதிய பகுதிக்கு தனி உட்பிரிவு எண் வழங்கப்படும்',
        "example": 'Example: an owner sells one part of survey number 24 — it becomes 24/3 and 24/4, after the surveyor measures it on the ground',
        "example_ta": 'எ.கா.: சர்வே எண் 24-இன் ஒரு பகுதி விற்கப்படுகிறது — நில அளவையர் நேரில் அளந்த பிறகு அது 24/3, 24/4 ஆகும்',
        "outcome": 'Outcome: a patta transfer order plus new sub-division numbers (a temporary number such as 24/T1 while the file is open, the final number on approval)',
        "outcome_ta": 'விளைவு: பட்டா மாறுதல் ஆணையுடன் புதிய உட்பிரிவு எண்கள் (கோப்பு திறந்திருக்கும்போது தற்காலிக எண், ஒப்புதலில் இறுதி எண்)',
        "versus": 'Difference from NISD: NISD moves the whole survey number, with no field visit and no sketch',
        "versus_ta": 'NISD-யிலிருந்து வேறுபாடு: NISD-யில் முழு சர்வே எண்ணும் மாறும்; கள ஆய்வும் வரைபடமும் இல்லை',
        "tamil_name": "உட்பிரிவு உள்ள பட்டா மாறுதல்",
        "summary": "a patta transfer in which the parcel is split, so a field "
                   "inspection and a sub-division sketch are required",
        "summary_ta": "நிலம் பிரிக்கப்படும் பட்டா மாறுதல், எனவே கள ஆய்வும் "
                      "உட்பிரிவு வரைபடமும் தேவை",
        "govt_fee": "₹400.00",
        "csc_fee": "₹60.00",
        "sla_days": "30-35 working days",
        "sla_days_ta": "30-35 வேலை நாட்கள்",
        "workflow": "Citizen / CSC / Sub-Registrar → SIS (mandatory field visit) "
                    "→ Senior Draughtsman (SD sketch) → DIS → Tahsildar (DSC)",
        "workflow_ta": "குடிமகன் / CSC / சார்-பதிவாளர் → SIS (கட்டாய கள ஆய்வு) → "
                       "மூத்த வரைவாளர் (SD வரைபடம்) → DIS → தாசில்தார் (DSC)",
    },
}

# Codes the chatbot's `applications` table admits (ck_application_type).
SIS_HANDLED_SERVICE_CODES = ("0153", "0154")


def normalize_service_code(token: str) -> Optional[str]:
    """'153', '0153', '154' → the 4-digit code, if it is a real urban service code."""
    if not token:
        return None
    digits = "".join(ch for ch in str(token) if ch.isdigit())
    if not digits:
        return None
    candidate = digits.zfill(4)
    return candidate if candidate in SIS_URBAN_SERVICES else None


_SVC_NAME_STOPWORDS = frozenset({
    "of", "to", "and", "for", "with", "the", "a", "an", "or", "in", "on",
})


def _svc_name_keywords(name: str) -> frozenset:
    """The distinctive words in a service's official name -- lowercased,
    punctuation split, common connectives dropped. "F-Line (Urban
    Demarcation)" -> {"line", "urban", "demarcation"}; a bare "f" is noise."""
    words = re.findall(r"[a-z]{2,}", name.lower())
    return frozenset(w for w in words if w not in _SVC_NAME_STOPWORDS)


# A code whose common colloquial name isn't just its official-name words
# minus stopwords. "F-Line (Urban Demarcation)" -> {"line", "urban",
# "demarcation"} per _svc_name_keywords, so an officer typing "f-line" (the
# term this department actually uses -- "F" is explicitly dropped as noise,
# and "line" alone is below the 2-distinct-words threshold the keyword index
# requires) matched nothing at all: "what is f-line?" and "show f-line
# applications" both fell through to the LLM / a generic filter-word error
# instead of the deterministic 0178 lookup. Same gap, same fix, for every
# other code this department refers to by a standard abbreviation that is
# only ONE of its official name's several distinctive words: ULC (0164 "ULC
# Land Subdivision" -- land/subdivision/ulc, 1 of 3) and TSR (0184 "TSR
# Preparation Subdivision" -- preparation/subdivision/tsr, 1 of 3). TSLR is
# deliberately NOT aliased here: it is shared by five different codes
# (0156/0157/0165/0167/0170), so a bare "what is TSLR" is genuinely
# ambiguous -- picking one of the five would be a guess, not a lookup.
_SVC_NAME_ALIASES = {
    "0185": ("f-line appeal", "f line appeal", "fline appeal"),
    "0178": ("f-line", "f line", "fline"),
    "0164": ("ulc",),
    "0184": ("tsr",),
}


def _svc_name_alias_match(text: str) -> Optional[str]:
    low = str(text or "").lower()
    # Check aliases sorted by length descending so longer, more specific phrases
    # ("f-line appeal") match before shorter substring aliases ("f-line").
    all_aliases = []
    for code, aliases in _SVC_NAME_ALIASES.items():
        for alias in aliases:
            all_aliases.append((len(alias), alias, code))
    all_aliases.sort(key=lambda x: x[0], reverse=True)
    for _, alias, code in all_aliases:
        if re.search(r'(?<![a-z])' + re.escape(alias) + r'(?![a-z])', low):
            return code
    return None


def _all_alias_codes(text: str) -> List[str]:
    """Every code with an alias present as a distinct non-overlapping substring,
    in order of appearance. A longer alias ("f-line appeal" for 0185) takes
    precedence over its shorter substring ("f-line" for 0178) at the SAME
    position, so "what is F-Line Appeal?" yields only 0185. But when a message
    names BOTH separately ("difference between F-Line and F-Line Appeal",
    "What is similar between F-Line and F-Line Appeal?"), the separate
    occurrence of "F-Line" is preserved and both codes are returned."""
    low = str(text or "").lower()
    all_spans: List[Tuple[int, int, int, str]] = []  # (start, end, length, code)
    for code, aliases in _SVC_NAME_ALIASES.items():
        for alias in aliases:
            for m in re.finditer(r'(?<![a-z])' + re.escape(alias) + r'(?![a-z])', low):
                all_spans.append((m.start(), m.end(), len(alias), code))
    all_spans.sort(key=lambda x: (x[0], -x[2]))
    selected: List[Tuple[int, str]] = []
    occupied: List[Tuple[int, int]] = []
    for start, end, l, code in all_spans:
        if any(not (end <= o_start or start >= o_end) for o_start, o_end in occupied):
            continue
        selected.append((start, code))
        occupied.append((start, end))
    selected.sort()
    seen: List[str] = []
    for _, code in selected:
        if code not in seen:
            seen.append(code)
    return seen


def _build_catalogue_service_phrases() -> Dict[str, List[str]]:
    phrases_by_code: Dict[str, List[str]] = {}
    for code, info in SIS_URBAN_SERVICES.items():
        plist: List[str] = []
        raw_name = info["name"].lower()
        plist.append(raw_name)
        if "/" in raw_name:
            plist.append(raw_name.replace("/", " "))
            plist.append(raw_name.replace("/", " / "))
            for part in raw_name.split("/"):
                p_clean = part.strip()
                # Exclude common administrative geography words ('block', 'land', etc.)
                # so a revenue block query does not falsely resolve to 0163 Block/Revoke.
                _GENERIC_GEO_WORDS = {"block", "land", "town", "ward", "survey", "number", "patta", "sub", "division"}
                if len(p_clean) >= 4 and p_clean not in plist and p_clean.lower() not in _GENERIC_GEO_WORDS:
                    plist.append(p_clean)
        if "-" in raw_name:
            plist.append(raw_name.replace("-", " "))
            plist.append(raw_name.replace("-", ""))
        if "(" in raw_name:
            c_no_paren = re.sub(r"\(.*?\)", "", raw_name).strip()
            if c_no_paren and c_no_paren not in plist:
                plist.append(c_no_paren)
        short = info.get("short", "").lower()
        if short and len(short) >= 3 and short not in plist:
            plist.append(short)
        phrases_by_code[code] = plist

    special_aliases = {
        "0178": ["f-line", "f line", "fline"],
        "0185": ["f-line appeal", "f line appeal", "fline appeal"],
        "0164": ["ulc", "ulc land subdivision", "ulc subdivision"],
        "0184": ["tsr", "tsr prep", "tsr preparation subdivision"],
        "0153": ["nisd"],
        "0154": ["isd"],
    }
    for code, aliases in special_aliases.items():
        if code in phrases_by_code:
            for a in aliases:
                if a not in phrases_by_code[code]:
                    phrases_by_code[code].append(a)
    return phrases_by_code


_CATALOGUE_SERVICE_PHRASES = _build_catalogue_service_phrases()


def _all_catalogue_service_codes(text: str) -> List[str]:
    """Resolves all non-overlapping service codes explicitly named by their
    catalogue official names, aliases, or short codes."""
    low = str(text or "").lower()
    all_spans: List[Tuple[int, int, int, str]] = []  # (start, end, length, code)
    for code, phrases in _CATALOGUE_SERVICE_PHRASES.items():
        for phrase in phrases:
            pattern = r'(?<![a-z0-9])' + re.escape(phrase) + r'(?![a-z0-9])'
            for m in re.finditer(pattern, low):
                all_spans.append((m.start(), m.end(), len(phrase), code))
    all_spans.sort(key=lambda x: (x[0], -x[2]))
    selected: List[Tuple[int, str]] = []
    occupied: List[Tuple[int, int]] = []
    for start, end, l, code in all_spans:
        if any(not (end <= o_start or start >= o_end) for o_start, o_end in occupied):
            continue
        selected.append((start, code))
        occupied.append((start, end))
    selected.sort()
    seen: List[str] = []
    for _, code in selected:
        if code not in seen:
            seen.append(code)
    return seen


_SVC_NAME_INDEX = {
    code: _svc_name_keywords(info["name"])
    for code, info in SIS_URBAN_SERVICES.items()
}


def find_service_code_by_name(text: str) -> Optional[str]:
    """The one urban service unambiguously named by its official name rather
    than its digit code -- "what is street master?", "show natham settlement
    applications" -- typo-tolerant via the project's standard edit-distance
    rule. A match needs either 2+ of a name's distinctive words, or its only
    distinctive word when the name has just one ("Addition", "Deletion") --
    so a bare "settlement" (one word shared by four names) or "patta" (one
    word out of "Register Patta"'s two, and common domain vocabulary in its
    own right) never wins on a single shared word, but "name correction" out
    of "TSLR Owner Name Correction" does. Ranked by (hit count, coverage
    ratio), so "govt to private" prefers 0169 "Govt to
    Private" (2/2 words) over 0179 "Settlement Govt to Private" (2/3) even
    though both match on raw word count. A tie on both is refused rather than
    guessed, the same rule `followup_context._correct_typos` uses for an
    ambiguous spelling fix.
    """
    from backend.utils.fuzzy import is_token_typo_match, is_qwerty_first_letter_typo
    tokens = re.findall(r"[a-z]{2,}", str(text or "").lower())
    if not tokens:
        return None
    scores: Dict[str, tuple] = {}
    for code, keywords in _SVC_NAME_INDEX.items():
        if not keywords:
            continue
        # A dropped LEADING letter ("treet" for "street", "atham" for
        # "natham") is a real edit the typo matcher's own first-character
        # guard refuses to cross on its own -- the same shape as "evai" for
        # "sevai" in the channel matcher.
        hits = sum(1 for kw in keywords
                   if any(is_token_typo_match(tok, kw)
                          or (len(tok) >= 4 and kw[1:] == tok)
                          or is_qwerty_first_letter_typo(tok, kw)
                          for tok in tokens))
        ratio = hits / len(keywords)
        # A single matched word is only enough when it IS the whole name
        # ("Addition", "Deletion"). Otherwise one shared word out of two is
        # too weak a signal on its own -- "what is patta" (patta is common
        # domain vocabulary, not a request about 0187 "Register Patta"
        # specifically) must not resolve to one code from a single word.
        # Coverage still matters even at 2+ hits: "survey number 1355" hits
        # "survey" and "number" in 0163 "Block/Revoke Town Survey Number"
        # (2 of 5 words, 40%) and used to be misread as that service code --
        # a plain survey-number question has nothing to do with it.
        if (hits >= 2 and ratio >= 0.5) or (hits == 1 and len(keywords) == 1):
            scores[code] = (hits, ratio)
    if scores:
        best = max(scores.values())
        winners = [c for c, s in scores.items() if s == best]
        if len(winners) == 1:
            return winners[0]
        # A genuine tie on the real keyword scoring is refused outright
        # (never falls through to the alias, which cannot resolve a tie
        # either) -- same rule `followup_context._correct_typos` uses.
        return None
    # The scoring above found nothing at all: this is the case
    # `_SVC_NAME_ALIASES` exists for -- a colloquial abbreviation ("f-line",
    # "ulc", "tsr") that is only ONE of its official name's several
    # distinctive words, so it can never itself reach the 2-word/whole-name
    # threshold above. Checked AFTER scoring, not before: "F-Line Appeal"
    # scores a clean, unique win for 0185 on its own two distinctive words
    # ("line", "appeal") and must never reach this fallback at all --
    # checking the alias first unconditionally matched the substring
    # "f-line" inside "F-Line Appeal" and returned 0178, silently discarding
    # the real, more specific match. Confirmed live through the chatbot UI,
    # 2026-10-13 (SIS_FLine_Appeal_Failure_Cases.jsonl).
    return _svc_name_alias_match(text)


def _norm_fragment(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", str(s or "").lower().replace("_", " "))).strip()


def _build_exact_fragment_index() -> Dict[str, set]:
    """normalised official name / short name / either half of an 'A / B' or 'A (B)'
    name -> the set of codes it names. Used for EXACT matching only."""
    idx: Dict[str, set] = {}
    for code, info in SIS_URBAN_SERVICES.items():
        forms = {code, info.get("name", ""), info.get("short", "")}
        forms.update(p for p in re.split(r"\s*[/()]\s*", info.get("name", "")) if p)
        for f in forms:
            n = _norm_fragment(f)
            if n:
                idx.setdefault(n, set()).add(code)
    return idx


_EXACT_FRAGMENT_INDEX = _build_exact_fragment_index()


# Tamil-script form of the English word in a service name (transliteration, not translation).
_TAMIL_FRAGMENT_ALIASES = {"அனாதீனம்": "0158"}


def exact_service_fragment(text: str) -> Optional[str]:
    """The ONE service code a message names and nothing else -- "0158", "Modification /
    Anadeenam", "F-Line"-style bare category fragments. Exact (normalised) match on the
    code, the official name, its short name or one half of a two-part name; no fuzzy
    matching, and a form shared by several codes names none. Never returns for a sentence
    ("what is 0158?" has other words), so a definition question is left alone."""
    codes = _EXACT_FRAGMENT_INDEX.get(_norm_fragment(text))
    if codes is None and re.search(r"[஀-௿]", str(text or "")):
        hit = {c for part in re.split(r"\s*[/()]\s*", str(text)) if (c := _TAMIL_FRAGMENT_ALIASES.get(part.strip()))}
        codes = hit or None
    if codes is None:
        codes = _fuzzy_fragment_codes(text)
    if codes and len(codes) == 1:
        code = next(iter(codes))
        n = _norm_fragment(text)
        # a single bare word that is also a word of ANOTHER service's name ("Modification",
        # "Settlement") is not enough evidence to pick one
        if n and " " not in n and not n.isdigit():
            if any(c != code and n in _norm_fragment(i.get("name", "")).split() for c, i in SIS_URBAN_SERVICES.items()):
                return None
        return code
    return None


_AMB_STOP = {"application", "applications", "service", "number", "and", "the", "of", "to", "for", "name", "with", "from"}


def ambiguous_service_word(text: str) -> List[tuple]:
    """A message that is ONE word shared by the names of several services ("Modification",
    "Settlement") -> [(code, name), ...] (2 or more); otherwise []. Not enough evidence to pick one."""
    n = _norm_fragment(text)
    if not n or " " in n or n.isdigit() or n in _AMB_STOP or len(n) < 4:
        return []
    hits = [(c, i.get("name", "")) for c, i in SIS_URBAN_SERVICES.items()
            if n in _norm_fragment(i.get("name", "")).split()]
    return hits if len(hits) >= 2 else []


def _phon(s: str) -> str:
    """A rough Tamil-in-Latin spelling key: dh/th -> d/t, long vowels shortened, h dropped, repeats collapsed."""
    s = _norm_fragment(s).replace(" ", "")
    for a, b in (("dh", "d"), ("th", "t"), ("aa", "a"), ("ee", "e"), ("ii", "i"), ("oo", "o"), ("uu", "u")):
        s = s.replace(a, b)
    return re.sub(r"(.)\1+", r"\1", s.replace("h", ""))


def _edit_distance(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


_FUZZY_KEYS = None


def _fuzzy_fragment_codes(text: str) -> Optional[set]:
    """Typo / phonetic tolerance for a bare service-name fragment, never for a code or a sentence.
    Every typed part must land within a small edit budget of exactly ONE service; anything that could
    be two services (or none) returns None so the caller asks instead of guessing."""
    global _FUZZY_KEYS
    raw = str(text or "")
    if re.search(r"\d|[஀-௿]", raw) or len(raw.split()) > 5:
        return None
    if _FUZZY_KEYS is None:
        _FUZZY_KEYS = [(_phon(k), cs) for k, cs in _EXACT_FRAGMENT_INDEX.items() if len(_phon(k)) >= 7 and not k.isdigit()]
    parts = [p for p in re.split(r"\s*[/()]\s*", raw) if p.strip()]
    if not parts:
        return None
    found = set()
    for part in ([raw] if len(parts) == 1 else parts):
        key = _phon(part)
        if len(key) < 7:
            return None
        best, hits = 99, set()
        for k, cs in _FUZZY_KEYS:
            d = _edit_distance(key, k)
            if d < best:
                best, hits = d, set(cs)
            elif d == best:
                hits |= set(cs)
        if best > (1 if len(key) < 10 else 2) or len(hits) != 1:
            return None
        found |= hits
    return found if len(found) == 1 else None


def find_service_codes(text: str) -> List[str]:
    """Every urban service code named in a message, in order, without
    duplicates. Resolves numeric codes, catalogue names/aliases, and comparative
    clauses across all 29 urban services."""
    import re as _re
    found: List[str] = []
    for token in _re.findall(r'\b\d{3,4}\b', str(text or "")):
        code = normalize_service_code(token)
        if code and code not in found:
            found.append(code)
    if len(found) >= 2:
        return found

    # Catalogue-aware multi-phrase resolution for all 29 services
    cat_codes = _all_catalogue_service_codes(text)
    if len(cat_codes) >= 2:
        return cat_codes

    if not found:
        if cat_codes:
            found.extend(cat_codes)
        else:
            by_name = find_service_code_by_name(text)
            if by_name:
                found.append(by_name)
            else:
                alias_codes = _all_alias_codes(text)
                if alias_codes:
                    found.append(alias_codes[0])

    # If comparison language is present and we still have fewer than 2 codes,
    # evaluate candidate comparative clauses independently (typo/delimiter tolerance)
    if len(found) < 2 and re.search(
            r'\bdiffer\w*|\bcompa?r\w*|\bversus\b|\bvs\.?\b|\bboth\b|\btwo\b|\bsame\b|\bor\s+not\b|'
            r'\bsimilar\w*|\bcommon\w*|\bshar\w*|\balike\b|\bresembl\w*|'
            r'வேறுபா\w*|ஒப்பீ\w*|ஒற்றுமை\w*|பொதுவான\w*|ஒரே|வித்தியாச\w*',
            text or "", re.IGNORECASE):
        clauses = re.split(r'\s+(?:and|&|vs\.?|versus|to|அல்லது|மற்றும்|விட)\s+', text or "", flags=re.IGNORECASE)
        if len(clauses) >= 2:
            clause_codes: List[str] = []
            for c_text in clauses:
                c_clean = c_text.strip()
                if not c_clean:
                    continue
                c_matches = _all_catalogue_service_codes(c_clean)
                c_hit = c_matches[0] if c_matches else find_service_code_by_name(c_clean)
                if c_hit and c_hit not in clause_codes:
                    clause_codes.append(c_hit)
            if len(clause_codes) >= 2:
                return clause_codes
            for cc in clause_codes:
                if cc not in found:
                    found.append(cc)
    return found


def describe_service_code(code: str, is_tamil: bool = False, brief: bool = False) -> Optional[str]:
    """A full, deterministic explanation of one urban service code.

    When brief=True a single one-liner is returned so the officer can read it
    fast and ask \"explain in detail\" for the full bullets.  brief=False (the
    default) preserves the existing multi-bullet answer.
    """
    code = normalize_service_code(code)
    if not code:
        return None
    info = SIS_URBAN_SERVICES[code]
    detail = SIS_SERVICE_CODE_DETAIL.get(code)
    short = info["short"]
    name = info["name"]

    # ── brief one-liner ──────────────────────────────────────────────────────
    if brief:
        visit_en = "field visit required" if info["requires_field_visit"] else "no field visit"
        visit_ta = "கள ஆய்வு தேவை" if info["requires_field_visit"] else "கள ஆய்வு தேவையில்லை"
        if detail:
            # summary is one short clause ("a straight patta transfer…"),
            # meaning is a full sentence — use summary to keep brief truly brief.
            summary = detail.get("summary_ta" if is_tamil else "summary", "")
            if is_tamil:
                return (
                    f"சேவை குறியீடு {code} = {short} ({detail['tamil_name']}) — "
                    f"{summary.rstrip('.')}. ({visit_ta})"
                )
            return (
                f"Service code {code} = {short} ({name}) — {summary.rstrip('.')}. "
                f"({visit_en})"
            )
        # non-core code
        if is_tamil:
            return (
                f"சேவை குறியீடு {code} = {name} ({short}) — TAMILNILAM நகர்ப்புற சேவை, "
                f"{visit_ta}. இந்த குறியீட்டின் கோப்புகள் உங்கள் பதிவேட்டில் உள்ளன."
            )
        return (
            f"Service code {code} = {name} ({short}) — TAMILNILAM urban service, "
            f"{visit_en}. Files under it are held in your register."
        )

    if detail:
        if is_tamil:
            # summary/workflow/sla_days used to be read from the English-only
            # keys even in the Tamil branch -- "0154 என்றால் என்ன" answered
            # with a Tamil header and then dropped into "a patta transfer in
            # which the parcel is split..." verbatim. summary_ta/workflow_ta/
            # sla_days_ta now carry the real Tamil text; .get(..., english)
            # falls back for any future code detail entered without one.
            return (
                f"சேவை குறியீடு {code} = {short} ({name} / {detail['tamil_name']}).\n"
                f"  • {detail.get('meaning_ta', detail.get('summary_ta', detail['summary']))}\n"
                f"  • {detail.get('example_ta', '')}\n"
                f"  • {detail.get('outcome_ta', '')}\n"
                f"  • {detail.get('summary_ta', detail['summary'])}\n"
                f"  • பணிப்பாய்வு: {detail.get('workflow_ta', detail['workflow'])}\n"
                f"  • கட்டணம்: பதிவேட்டில் பதிவான தொகை ('{short} கட்டணம் என்ன' எனக் கேளுங்கள்)\n"
                f"  • கால அளவு: {detail.get('sla_days_ta', detail['sla_days'])}\n"
                f"  • கள ஆய்வு: {'தேவை' if info['requires_field_visit'] else 'தேவையில்லை'}\n"
                f"  • {detail.get('versus_ta', '')}"
            )
        return (
            f"Service code {code} = {short} ({name}).\n"
            f"  • Meaning: {detail.get('meaning', detail['summary'])}.\n"
            f"  • {detail.get('example', '')}.\n"
            f"  • {detail.get('outcome', '')}.\n"
            f"  • What it is: {detail['summary']}.\n"
            f"  • Workflow: {detail['workflow']}.\n"
            f"  • Fee: as recorded in the register, since fees can be revised (ask \"what is the fee for {short}\").\n"
            f"  • SLA: {detail['sla_days']}.\n"
            f"  • Field visit: {'required' if info['requires_field_visit'] else 'not required'}.\n"
            f"  • {detail.get('versus', '')}."
        )

    visit_en = "requires a field visit" if info["requires_field_visit"] else "needs no field visit"
    visit_ta = "கள ஆய்வு தேவை" if info["requires_field_visit"] else "கள ஆய்வு தேவையில்லை"
    # The register holds every service code; only the detailed ISD / NISD tracking is limited to 0153 / 0154.
    if is_tamil:
        return (
            f"சேவை குறியீடு {code} = {name} ({short}) — TAMILNILAM நகர்ப்புற சேவை, {visit_ta}.\n"
            f"{code} கோப்புகள் உங்கள் பதிவேட்டில் நிலை, கட்டம், சர்வே மற்றும் பணிப்பாய்வு பதிவுடன் உள்ளன; "
            f"கள ஆய்வு திட்டமிடல் மற்றும் தாமத கண்காணிப்பு 0153 / 0154-க்கு மட்டுமே. "
            f"\"{code} கோப்புகள் எத்தனை\" என்று கேளுங்கள்."
        )
    return (
        f"Service code {code} = {name} ({short}) — a TAMILNILAM urban service that {visit_en}.\n"
        f"Files under {code} are held in your register with their status, stage, survey and workflow log; "
        f"field-visit scheduling and the overdue flag are tracked only for 0153 (NISD) / 0154 (ISD). "
        f"Ask \"how many {code} files\" or \"show my {code} applications\" to see them."
    )


def is_code_only_request(text: str) -> bool:
    """True when user asks for code only without explanation (BREVITY-001)."""
    t = str(text or "").lower()
    return bool(
        re.search(r"\b(?:code\s+only|codes\s+only|bare\s+code|just\s+(?:the\s+)?code)\b", t)
        or re.search(r"\b(?:don'?t|dont|do\s+not)\s+explain\b.*\b(?:give|tell|show|list)\b.*\bcode\b", t)
        or re.search(r"\b(?:don'?t|dont|do\s+not)\s+explain\s+(?:the\s+)?difference\b.*\blist\b.*\bcode", t)
        or re.search(r"\bjust\s+give\s+me\s+the\s+.*\bcode\b", t)
        or re.search(r"குறியீடு\s*மட்டும்|விளக்கம்\s*(?:வேண்டாம்|இன்றி)", t)
    )


def is_code_and_desc_request(text: str) -> bool:
    """True when user asks for only service code and description (BREVITY-001)."""
    t = str(text or "").lower()
    return bool(
        re.search(r"\b(?:only\s+(?:the\s+)?(?:service\s+)?code\s+and\s+description|code\s+and\s+description\s+only|code\s+and\s+name\s+only)\b", t)
        or re.search(r"\bgive\s+only\s+(?:the\s+)?(?:service\s+)?code\s+and\s+description\b", t)
    )


def is_table_only_request(text: str) -> bool:
    """True when user asks for table only without explanation (BREVITY-001)."""
    t = str(text or "").lower()
    return bool(
        re.search(r"\b(?:table\s+only|only\s+(?:the\s+)?table|return\s+only\s+(?:the\s+)?table|as\s+a\s+table\s+only|tabular\s+only)\b", t)
        or re.search(r"\b(?:no\s+explanation|don'?t\s+explain)\b.*\btable\b", t)
    )


def service_code_one_liner(code: str, is_tamil: bool = False) -> Optional[str]:
    """One sentence naming what a service code means — for use beside a field value."""
    code = normalize_service_code(code)
    if not code:
        return None
    info = SIS_URBAN_SERVICES[code]
    detail = SIS_SERVICE_CODE_DETAIL.get(code)
    if is_tamil:
        tail = f" — {detail['tamil_name']}" if detail else ""
        return f"{code} = {info['short']} ({info['name']}){tail}."
    tail = f" — {detail['summary']}" if detail else ""
    return f"{code} = {info['short']} ({info['name']}){tail}."



# "which code is used for TSLR Extract with Sketch", "what is the code for Modification", "ULC Land Subdivision
# entha service code" -- a service NAME asked for its code. Without this the record modules took the name as a
# record word (TSLR, modification) and answered about whichever application was last in the conversation.
_CODE_ASK_RE = re.compile(r"\b(?:which|what|entha|endha)\b.{0,30}\b(?:co?de?|cod)\b|\bco?de?\s+(?:for|of|is\s+used)\b|"
                          r"\bservice\s+cod\w*\s+(?:handles|for)\b|கோடு|குறியீடு", re.IGNORECASE)


def _name_tokens(s: str) -> List[str]:
    s = re.sub(r"\bf[\s_-]*line\b", "fline", s.lower())
    return [w for w in re.findall(r"[a-z]+", s) if len(w) >= 3 and w not in ("and", "the", "with", "only", "for", "what", "which")]


def _tok_hit(a: str, words: List[str]) -> bool:
    """Name token `a` is in the message: exactly, as a slip, or cut short ("Sketc", "Modificatio")."""
    from backend.utils.fuzzy import is_token_typo_match
    for w in words:
        if w == a:
            return True
        if len(a) >= 5 and len(w) >= 5 and (w.startswith(a[:-1]) or a.startswith(w[:-1]) or is_token_typo_match(w, a)):
            return True
    return False


def code_for_name(message: str, is_tamil: bool = False) -> Optional[str]:
    """'<service name> is service code NNNN', or None when no service name is asked about."""
    m = message or ""
    if not _CODE_ASK_RE.search(m) or re.search(r"\d{4}/\d{3,4}/|(?<!\d)0?1[5-9]\d(?!\d)", m):
        return None
    words = _name_tokens(m)
    best = None
    for code, info in SIS_URBAN_SERVICES.items():
        for cand in (info["name"], info["short"].replace("_", " ")):
            toks = _name_tokens(cand)
            if toks and all(_tok_hit(t, words) for t in toks):
                score = (len(toks), len(cand))
                if not best or score > best[0]:
                    best = (score, code, info)
    if not best:
        return None
    _, code, info = best
    if is_tamil:
        return f"{info['name']} — சேவை குறியீடு {code} ({info['short']})."
    return f"{info['name']} is service code {code} ({info['short']})."
