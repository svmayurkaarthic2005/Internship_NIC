"""Synthetic, privacy-safe fixtures for the full-document display checks (P3.6).

Run: python tests/fixtures/docqa/make_p36_fixtures.py

Everything here is invented: no real person, officer or application appears. Output (same folder):
  p36_a_two_page.pdf       headings, paragraphs, bullets, dates, identifiers, a small table
  p36_b_ten_page.pdf       every page carries PAGE_nnn_MARKER / UNIQUE_FACT_nnn_A / _B
  p36_c_forty_page.pdf     same markers, ~1,400 characters a page: needs several display parts
  p36_d_resume_nila.pdf    fictional multi-project resume, distinct facts on the later pages
  p36_e_tamil_notes.txt    Tamil + English field notes (UTF-8)
  p36_e_tamil_notes.docx   the same, as Word
"""
from pathlib import Path

HERE = Path(__file__).parent


def _pdf(pages, name, font_size=10):
    from fpdf import FPDF

    pdf = FPDF()
    pdf.set_auto_page_break(auto=False)
    for lines in pages:
        pdf.add_page()
        pdf.set_font("Helvetica", size=font_size)
        for ln in lines:
            pdf.multi_cell(0, 5, ln, new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(HERE / name))


def two_page():
    _pdf([
        ["SYNTHETIC REVIEW NOTE ALPHA (TEST ONLY)",
         "1. Purpose",
         "This invented note exists only to exercise full-document display.",
         "2. Key dates",
         "- Opened: 03 March 2026",
         "- Reviewed: 17 March 2026",
         "- Closed: 29 April 2026",
         "3. Identifiers",
         "Reference: ALPHA-2026-0042 | Ledger: LDG/77/0193 | Token: ZX-4471-QK"],
        ["4. Allocation table",
         "Desk | Items | Status",
         "North | 12 | Done",
         "South | 7 | Open",
         "East | 19 | Done",
         "5. Closing remarks",
         "- All figures above are fictional.",
         "- No person is described in this file.",
         "Page two final line: ALPHA_END_MARKER"],
    ], "p36_a_two_page.pdf")


def numbered(n, name, words_per_page):
    pages = []
    for i in range(1, n + 1):
        p = f"{i:03d}"
        filler = " ".join(f"detail{i}x{j}" for j in range(words_per_page))
        pages.append([
            f"PAGE_{p}_MARKER",
            f"Section {i}: synthetic chapter {i}",
            f"UNIQUE_FACT_{p}_A: the lantern count for block {i} is {i * 7}.",
            f"UNIQUE_FACT_{p}_B: the survey token for block {i} is TK-{i * 131:05d}.",
            filler,
        ])
    _pdf(pages, name, font_size=9)


def resume():
    _pdf([
        ["NILA ARASAN (FICTIONAL)", "Software Engineer - invented profile for testing",
         "SUMMARY", "Builds data tools. This person does not exist.",
         "PROJECTS",
         "1. Harvest Planner (2023)", "- Crop calendar generator for a model farm.",
         "- Technologies: Python, SQLite, Flask"],
        ["2. Bus Arrival Board (2024)", "- Displays predicted arrival times at a depot.",
         "- Technologies: Go, Redis, React",
         "3. Library Shelf Locator (2025)", "- Finds a book's shelf from its catalogue code.",
         "- Technologies: Java, PostgreSQL, Spring Boot"],
        ["SKILLS", "Python, Go, Java, SQL", "EDUCATION", "B.E. Computer Science (fictional college), 2022",
         "LATE_PAGE_FACT: the profile reference is NA-LATE-9917."],
    ], "p36_d_resume_nila.pdf")


TAMIL_LINES = [
    "கள ஆய்வு குறிப்பு - சோதனைக்கு மட்டும் (கற்பனை)",
    "பக்கம் 1: அளவீடு",
    "கணக்கெடுப்பு எண்: 412/7A. நிலத்தின் பரப்பு 0.18.5 ஹெக்டேர்.",
    "வடக்கு எல்லை: நீர்ப்பாசனக் கால்வாய். தெற்கு எல்லை: மழைநீர் வடிகால்.",
    "ஆய்வு நாள்: 24 நவம்பர் 2026. கற்பனை குறிப்பு எண்: TAM-2026-0007.",
    "பக்கம் 2: திட்டங்கள்",
    "1. குளக்கரை புனரமைப்பு (2025) - தொழில்நுட்பங்கள்: GIS, CAD",
    "2. மழைநீர் வடிகால் வரைபடம் (2024) - தொழில்நுட்பங்கள்: Python, PostGIS",
    "TAMIL_END_MARKER",
]


def tamil():
    (HERE / "p36_e_tamil_notes.txt").write_text("\n".join(TAMIL_LINES) + "\n", encoding="utf-8")
    from docx import Document

    d = Document()
    for ln in TAMIL_LINES:
        d.add_paragraph(ln)
    d.save(HERE / "p36_e_tamil_notes.docx")


if __name__ == "__main__":
    two_page()
    numbered(10, "p36_b_ten_page.pdf", 40)
    numbered(40, "p36_c_forty_page.pdf", 130)
    resume()
    tamil()
    print("written to", HERE)


# ── P3.6.1: pages larger than one display part ──────────────────────────────
def _dense_page(tag, n_sentences):
    return [f"LONGPAGE_{tag}_START"] + [
        f"Sentence {tag}-{i:04d} records synthetic reading {i * 7} at marker LP{tag}{i:04d}. Further context follows for bulk, with more words than before."
        for i in range(n_sentences)] + [f"LONGPAGE_{tag}_END"]


def _tiny_pdf(pages, name):
    from fpdf import FPDF

    pdf = FPDF()
    pdf.set_auto_page_break(auto=False)
    for lines in pages:
        pdf.add_page()
        pdf.set_font("Helvetica", size=3)
        pdf.set_xy(10, 10)
        for ln in lines:
            pdf.multi_cell(0, 1.3, ln, new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(HERE / name))


def large_pages():
    _tiny_pdf([_dense_page("A", 330)], "p361_a_one_large_page.pdf")
    pages = []
    for i in range(1, 41):
        pages.append(_dense_page(f"P{i:02d}", 330) if i in (7, 21, 33) else
                     [f"PAGE_{i:03d}_MARKER", f"UNIQUE_FACT_{i:03d}_A: block {i} count {i * 7}.",
                      f"UNIQUE_FACT_{i:03d}_B: token TK-{i * 131:05d}.", "plain text " * 30])
    _tiny_pdf(pages, "p361_b_forty_with_long_pages.pdf")


if __name__ == "__main__":
    large_pages()
