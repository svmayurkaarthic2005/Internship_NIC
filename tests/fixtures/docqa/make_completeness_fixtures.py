"""Build synthetic multi-page, table/bullet, and large batched-doc QA fixtures.

Run: python tests/fixtures/docqa/make_completeness_fixtures.py
"""
from pathlib import Path

HERE = Path(__file__).parent


def write_five_page_pdf():
    from fpdf import FPDF

    pages = [
        [
            "SYNTHETIC SIS FIVE-PAGE SURVEY PACK (TEST ONLY)",
            "Page 1 - Case and Survey Identification",
            "Fictional Case ID: PACK-2026-FIV-001",
            "Taluk: Ambattur | Ward: 108 | Town: Pattabiram",
            "Survey Number: 412/7A | Extent: 0.18.5 hectares",
            "Applicant: Selvamuthu Nadarajan (fictional test record)",
            "Application Type: ISD (Service Code 0154 - Involving Sub-Division)",
        ],
        [
            "Page 2 - Field Inspection and Boundary Measurements",
            "Inspection Date: 24 November 2026 at 09:45 AM",
            "Survey Instrument: Electronic Total Station ETS-902",
            "Northern Boundary: Survey 412/6 irrigation feeder canal",
            "Southern Boundary: Municipal stormwater masonry drain",
            "Eastern Boundary: 12-metre public panchayat road",
            "Field Verification Note: Stone pillar B-19 aligned along west peg.",
        ],
        [
            "PROJECTS",
            "Page 3 - Infrastructure Survey Works Portfolio",
            "1. Tank Bund Restoration Scheme (2025)",
            "- Rebuilding masonry sluice gate and tank bund stone lining.",
            "- Technologies: Total Station CAD, GIS Shapefile",
            "2. Storm Water Drain Mapping (2024)",
            "- Digitizing culvert invert slopes across Ward 108.",
            "- Technologies: Python, PostGIS, QGIS",
            "3. FMB Vector Digitization Drive (2023)",
            "- Converting legacy subdivision sketches into verified vector layers.",
            "- Technologies: Tesseract OCR, PostgreSQL",
        ],
        [
            "SCHEDULE SUMMARY",
            "Page 4 - Fee Receipt and Verification Register",
            "columns: Fee Head | Receipt ID | Amount | Status",
            "- Subdivision Scrutiny Fee | CH-88412 | Rs. 1600 | Paid",
            "- Boundary Demarcation Fee | CH-88413 | Rs. 450 | Paid",
            "Treasury Bank Reference: SBI Link Ref 99041-B",
            "Scrutiny Checker: Inspector V. Rajeshwari (fictional)",
        ],
        [
            "FINAL APPROVAL RECOMMENDATION",
            "Page 5 - Closing Remarks and Audit Sign-off",
            "Final Sign-off Code: ORDER-5509-FINAL",
            "Recommended Subdivisions: 412/7A1 (0.10.0 ha) and 412/7A2 (0.08.5 ha)",
            "Condition: Attach geo-tagged corner stone photographs before ZDT dispatch.",
            "Audit Marker: FINAL_PAGE_MARKER_991 (synthetic test verification token).",
        ],
    ]
    pdf = FPDF()
    pdf.set_auto_page_break(True, margin=15)
    pdf.set_font("Helvetica", size=11)
    for page_lines in pages:
        pdf.add_page()
        for ln in page_lines:
            pdf.multi_cell(0, 7, ln, new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(HERE / "sis_five_page_survey_pack.pdf"))


def write_table_and_bullets_docx():
    import docx

    d = docx.Document()
    d.add_heading("SIS PARCEL INSPECTION & TABLE PACK (SYNTHETIC)", 0)

    d.add_heading("FIELD CHECKLIST", 1)
    for item in [
        "Steel measuring tape (30m) calibrated",
        "Prior FMB sketch copy with north arrow",
        "Owner and adjacent holder witness slip",
    ]:
        d.add_paragraph(f"- {item}")

    d.add_heading("PROJECTS", 1)
    for item in [
        "1. Canal Bund Alignment (2025) - Slope levelling using Digital Level",
        "2. Ward 108 Contour Grid (2024) - Spatial join via PostGIS and QGIS",
    ]:
        d.add_paragraph(item)

    table = d.add_table(rows=3, cols=4)
    rows = [
        ["Parcel", "Survey No", "Subdivision", "Decision"],
        ["Lot-A", "305", "305/1A", "Verified"],
        ["Lot-B", "305", "305/2B", "Pending Sketch"],
    ]
    for r_i, row_vals in enumerate(rows):
        for c_i, val in enumerate(row_vals):
            table.rows[r_i].cells[c_i].text = val

    d.save(HERE / "sis_table_and_bullets_pack.docx")


def write_large_eight_page_pdf():
    from fpdf import FPDF

    pdf = FPDF()
    pdf.set_auto_page_break(True, margin=15)
    pdf.set_font("Helvetica", size=10)
    for p in range(1, 9):
        pdf.add_page()
        pdf.multi_cell(0, 6, f"Page {p} - Multi-Batch Survey Dossier Section {p}", new_x="LMARGIN", new_y="NEXT")
        pdf.multi_cell(0, 6, f"Distinct Batch Key: BATCH_FACT_{p}0{p} for Parcel 60{p}/1A.", new_x="LMARGIN", new_y="NEXT")
        if p in (2, 5, 7):
            pdf.multi_cell(0, 6, f"Project Entry {p}: Scheme P-{p}00 Wetland Buffer Mapping using Python.", new_x="LMARGIN", new_y="NEXT")
        for idx in range(1, 9):
            pdf.multi_cell(
                0, 6,
                f"- Entry {p}.{idx}: Survey chaining log ref SL-{p}{idx:02d} verified along traverse "
                f"station T{p}{idx} with recorded offset {idx * 3}.5 metres.",
                new_x="LMARGIN", new_y="NEXT",
            )
        if p == 8:
            pdf.multi_cell(0, 6, "Closing Audit Marker: DOSSIER_END_FACT_808 final sign-off complete.", new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(HERE / "sis_long_dossier_pack.pdf"))


def write_ten_page_fulltext_pack():
    from fpdf import FPDF

    pages = [
        {
            "heading": "Page 1 - Survey Identification and Case Header",
            "lines": [
                "FULLTEXT-PAGE-1-MARKER",
                "Case ID: TEN-2026-FULLTEXT-001",
                "Applicant: Meenakshi Sundaram (fictional test record)",
                "Taluk: Sholinganallur | Ward: 212 | Survey Number: 88/5B",
                "Application Type: NISD (Service Code 0153)",
                "Submission Date: 05 November 2026",
            ],
        },
        {
            "heading": "Page 2 - Jurisdiction and Officer Assignment",
            "lines": [
                "FULLTEXT-PAGE-2-MARKER",
                "Assigned Officer: Sub Inspector Surveyor Grade II (fictional)",
                "Jurisdiction: Sholinganallur Block, Chennai District",
                "District Code: 60123",
                "Tahsildar Reference: CHN-TAHL-204-2026",
                "Priority Flag: Normal Track",
            ],
        },
        {
            "heading": "Page 3 - Field Visit Schedule",
            "lines": [
                "FULLTEXT-PAGE-3-MARKER",
                "1. Scheduled Visit Date: 10 November 2026 at 10:00 AM",
                "2. Survey Instrument: Total Station TS-620",
                "3. Field Book Reference: FB-2026-88-5B",
                "4. Witness Required: Yes (adjacent holder Survey 88/6)",
                "5. Expected Duration: 3 hours",
            ],
        },
        {
            "heading": "Page 4 - Boundary Measurement Data",
            "lines": [
                "FULLTEXT-PAGE-4-MARKER",
                "Northern Boundary: Survey 88/4 - boundary stone at 23.45 metres",
                "Southern Boundary: 6-metre internal road - length 41.20 metres",
                "Eastern Boundary: Survey 88/6A - length 18.90 metres",
                "Western Boundary: Municipal canal - length 41.20 metres",
                "Total Perimeter: 124.75 metres",
            ],
        },
        {
            "heading": "Page 5 - Fee Payment Records",
            "lines": [
                "FULLTEXT-PAGE-5-MARKER",
                "Receipt ID: CH-FEE-77341 | Amount: Rs. 1200 | Status: Paid",
                "Receipt ID: CH-FEE-77342 | Amount: Rs. 350 | Status: Paid",
                "Treasury Reference: SBI-TN-2026-77341",
                "Challan Date: 03 November 2026",
                "Verification Code: VCODE-FEE-2026-5B",
            ],
        },
        {
            "heading": "Page 6 - Previous Survey History",
            "lines": [
                "FULLTEXT-PAGE-6-MARKER",
                "Last Surveyed: 14 March 2019",
                "Previous Case ID: OLD-2019-ISD-882",
                "Sketch Reference: SK-2019-88-5B-REV2",
                "Change History: Sub-division approved 2019; no further changes until 2026.",
                "Archive Location: District Records Room, Shelf 4, Bundle 22",
            ],
        },
        {
            "heading": "Page 7 - Encumbrance and Ownership Details",
            "lines": [
                "FULLTEXT-PAGE-7-MARKER",
                "Registered Owner: Meenakshi Sundaram (Reg. Doc 2021/4512)",
                "Aadhaar Reference: Verified against Aadhaar portal (synthetic)",
                "No active encumbrances as of 01 November 2026",
                "Joint Holders: None",
                "CAN: TN-PORTAL-2026-88-5B",
            ],
        },
        {
            "heading": "Page 8 - Adjoiners and Witness Statements",
            "lines": [
                "FULLTEXT-PAGE-8-MARKER",
                "Adjoiner 1: Survey 88/4 - Holder: Rajan Krishnaswamy (fictional)",
                "Adjoiner 2: Survey 88/6A - Holder: Priya Venkataraman (fictional)",
                "Witness Confirmation: Both holders present during demarcation",
                "Dispute Status: No pending disputes as of field visit date",
                "Witness Slip Ref: WS-2026-88-5B",
            ],
        },
        {
            "heading": "Page 9 - SIS Recommendation and Sketch Details",
            "lines": [
                "FULLTEXT-PAGE-9-MARKER",
                "SIS Recommendation: Approve patta transfer - no subdivision involved",
                "Sketch Attached: FMB Sketch No. SK-9-88-5B-2026",
                "Stone Visibility: 4 of 4 corner stones visible and undamaged",
                "Traverse Closure Error: 0.012 metres (within tolerance of 0.05 m)",
                "Forwarded to DIS: 15 November 2026",
            ],
        },
        {
            "heading": "Page 10 - Final Approval and Order Generation",
            "lines": [
                "FULLTEXT-PAGE-10-MARKER",
                "Order Number: ORDER-TEN-2026-88-5B-FINAL",
                "Approved By: ZDT Chennai District (fictional)",
                "Approval Date: 20 November 2026",
                "Patta Transfer Effective: 20 November 2026",
                "Closing Audit Token: TENPAGE-AUDIT-END-2026",
            ],
        },
    ]

    pdf = FPDF()
    pdf.set_auto_page_break(True, margin=15)
    for page in pages:
        pdf.add_page()
        pdf.set_font("Helvetica", style="B", size=11)
        pdf.multi_cell(0, 7, page["heading"], new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", size=10)
        for ln in page["lines"]:
            pdf.multi_cell(0, 6, ln, new_x="LMARGIN", new_y="NEXT")
    pdf.output(str(HERE / "sis_ten_page_fulltext_pack.pdf"))


if __name__ == "__main__":
    write_five_page_pdf()
    write_table_and_bullets_docx()
    write_large_eight_page_pdf()
    write_ten_page_fulltext_pack()
    print("written:", sorted(p.name for p in HERE.glob("sis_*")))

