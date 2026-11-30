"""Weekly bulletin PDF and Excel export: content, scoping and audit."""
import io
from datetime import date

from sqlalchemy import create_engine, text

from corridorwatch.services.reports import bulletin_week

from .conftest import A2

ADMIN = create_engine("postgresql+psycopg://corridor:corridor_dev_only@localhost:5434/corridorwatch")


def _audits(action):
    with ADMIN.connect() as c:
        return c.execute(text("SELECT count(*) FROM governance.audit_log WHERE action_type = :a"), {"a": action}).scalar_one()


def test_bulletin_week_is_last_complete_monday_to_sunday():
    assert bulletin_week(date(2026, 10, 1), None) == (date(2026, 9, 21), date(2026, 9, 28))     # data ends Wed 30 Sep
    assert bulletin_week(date(2026, 10, 1), date(2026, 9, 6)) == (date(2026, 8, 31), date(2026, 9, 7))
    assert bulletin_week(date(2026, 9, 28), None) == (date(2026, 9, 21), date(2026, 9, 28))     # data ends on a Sunday


def test_bulletin_pdf_contents_and_audit(client):
    assert client.get("/bulletin/weekly.pdf", headers={"X-Analyst-Id": ""}).status_code == 401
    before = _audits("BULLETIN_PDF")
    r = client.get("/bulletin/weekly.pdf", headers=A2)
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    assert r.content[:5] == b"%PDF-" and len(r.content) > 50_000
    assert _audits("BULLETIN_PDF") == before + 1
    from pypdf import PdfReader
    txt = " ".join(p.extract_text() for p in PdfReader(io.BytesIO(r.content)).pages)
    for s in ("Weekly Crime Bulletin", "Gi*", "Knox", "crime series", "Forecast alerts", "911 CAD high-call areas",
              "Notable CAD calls", "SYNTHETIC"):
        assert s in txt, s


def test_excel_export_sheets_and_audit(client):
    from openpyxl import load_workbook
    before = _audits("EXPORT_XLSX")
    r = client.get("/export/analytics.xlsx")
    assert r.status_code == 200 and r.content[:2] == b"PK"
    assert _audits("EXPORT_XLSX") == before + 1
    wb = load_workbook(io.BytesIO(r.content), read_only=True)
    names = set(wb.sheetnames)
    for s in ("README", "GiStar_AT_12mo", "GiStar_BE_12mo", "Knox_BE", "Forecast_AT", "WeeklyControl_BE", "Profile_AT",
              "Series_12mo", "CAD_HourDow", "CAD_Windows", "CAD_PowerFew", "CAD_Notable"):
        assert s in names, s
    knox = list(wb["Knox_BE"].iter_rows(min_row=4, values_only=True))
    assert len(knox) == 25 and all(r[3] > 0 for r in knox)          # 5 x 5 bands, expected pairs > 0
    hd = list(wb["CAD_HourDow"].iter_rows(min_row=4, values_only=True))
    assert [r[0] for r in hd] == ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"] and sum(sum(r[1:]) for r in hd) > 3000
