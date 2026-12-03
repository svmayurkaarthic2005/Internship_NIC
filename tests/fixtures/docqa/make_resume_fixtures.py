"""Builds the document-QA regression fixtures: one fictional resume as TXT, DOCX and PDF.

The person, employers and projects are invented. The project section sits after a long
experience section, so in every format the later projects land in later chunks (and, in the
PDF, on page 2-3). Run: python tests/fixtures/docqa/make_resume_fixtures.py
"""
from pathlib import Path

HERE = Path(__file__).parent

PROFILE = ("Kavya Ramesh is a backend engineer with six years of experience building data "
           "platforms and public-sector software. She enjoys turning messy workflows into "
           "reliable services.")

EDUCATION = [
    "B.E. Computer Science, Coimbatore Institute of Engineering, 2014 - 2018, CGPA 8.4",
    "Higher Secondary, Sri Vidya Matriculation School, Erode, 2014",
]

SKILLS = ("Python, FastAPI, Django, PostgreSQL, Redis, Docker, Kubernetes, React, "
          "TypeScript, Apache Kafka, Terraform, AWS, Linux, Git")

EXPERIENCE = [
    ("Senior Software Engineer, Meridian Civic Systems, Chennai (2022 - present)",
     ["Leads a team of five engineers maintaining the citizen grievance backend.",
      "Reduced API latency by 40 percent by introducing connection pooling and caching.",
      "Owns the on-call rotation and incident review process for three services.",
      "Mentors two junior engineers and runs the weekly design review."]),
    ("Software Engineer, Bluepeak Analytics, Bengaluru (2019 - 2022)",
     ["Built ETL pipelines that load 20 million rows a day into the reporting warehouse.",
      "Introduced automated schema migrations and cut release failures by half.",
      "Partnered with the analytics team to define data quality checks.",
      "Maintained the internal job scheduler and its alerting dashboards."]),
    ("Graduate Trainee, Nilgiri Software Labs, Coimbatore (2018 - 2019)",
     ["Rotated through QA, support and backend teams during a one-year programme.",
      "Wrote regression suites for the billing module in Selenium and pytest."]),
]

PROJECTS = [
    ("Smart Irrigation Scheduler (2023)",
     "A scheduling service that decides when farm pumps should run, using soil-moisture "
     "sensor readings and weather forecasts.",
     "Python, FastAPI, PostgreSQL, MQTT"),
    ("Hospital Bed Availability Dashboard (2021)",
     "A live dashboard showing free beds across district hospitals, refreshed every five "
     "minutes from hospital admission systems.",
     "React, TypeScript, Node.js, Redis"),
    ("Land Records Digitisation Pipeline (2020)",
     "An OCR pipeline that converts scanned land registers into searchable records and flags "
     "pages that need manual review.",
     "Python, Tesseract OCR, Apache Kafka, Elasticsearch"),
    ("Public Transport Delay Predictor (2019)",
     "A model that predicts city bus delays from GPS traces and publishes them to a commuter app.",
     "Python, scikit-learn, Docker"),
    ("Volunteer Shift Planner (2018)",
     "A small web app for a food bank to plan volunteer shifts and send SMS reminders.",
     "Django, SQLite, Twilio"),
]

OTHER = [
    ("CERTIFICATIONS", ["AWS Certified Solutions Architect - Associate (2022)",
                        "Certified Kubernetes Application Developer (2021)"]),
    ("LANGUAGES", ["English (fluent)", "Tamil (native)", "Hindi (conversational)"]),
    ("HOBBIES", ["Carnatic violin", "Trekking in the Western Ghats", "Chess"]),
    ("REFERENCES", ["Available on request."]),
]


def sections():
    """[(heading, [lines])] in document order."""
    out = [("PROFILE", [PROFILE]), ("EDUCATION", EDUCATION), ("SKILLS", [SKILLS])]
    exp = []
    for role, points in EXPERIENCE:
        exp.append(role)
        exp += [f"- {p}" for p in points]
    out.append(("WORK EXPERIENCE", exp))
    proj = []
    for i, (name, desc, tech) in enumerate(PROJECTS, 1):
        proj += [f"{i}. {name}", f"Description: {desc}", f"Technologies: {tech}"]
    out.append(("PROJECTS", proj))
    return out + OTHER


def as_text():
    lines = ["KAVYA RAMESH", "Backend Engineer | kavya.ramesh@example.com", ""]
    for head, body in sections():
        lines += [head] + body + [""]
    return "\n".join(lines)


def write_txt():
    (HERE / "resume_kavya.txt").write_text(as_text(), encoding="utf-8")


def write_docx():
    import docx
    d = docx.Document()
    d.add_heading("KAVYA RAMESH", 0)
    d.add_paragraph("Backend Engineer | kavya.ramesh@example.com")
    for head, body in sections():
        d.add_heading(head, 1)
        for line in body:
            d.add_paragraph(line)
    d.save(HERE / "resume_kavya.docx")


def write_pdf():
    from fpdf import FPDF
    pdf = FPDF()
    pdf.set_auto_page_break(True, margin=20)
    pdf.add_page()
    pdf.set_font("Helvetica", size=11)
    for line in as_text().splitlines():
        # A forced break before PROJECTS puts the project list on later pages.
        if line in ("WORK EXPERIENCE", "PROJECTS"):
            pdf.add_page()
        pdf.multi_cell(0, 7, line or " ", new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(HERE / "resume_kavya.pdf"))


if __name__ == "__main__":
    write_txt()
    write_docx()
    write_pdf()
    print("written:", sorted(p.name for p in HERE.glob("resume_kavya.*")))
