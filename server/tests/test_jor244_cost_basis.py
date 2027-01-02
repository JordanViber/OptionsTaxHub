"""JOR-244 missing-basis check, blank vs zero basis, totals, and gating."""

from __future__ import annotations

import json
from datetime import date
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader

import db
import main
from auth import get_current_user, get_current_user_with_token, get_optional_user
from cost_basis_check import (
    _wash_for_row,
    apply_row_values,
    build_cost_basis_check,
)
from cost_basis_worksheet import render_worksheet_csv
from csv_parser import parse_csv
from models import (
    CostBasisCheck,
    CostBasisCheckRow,
    CostBasisCorrection,
    Form1099BLot,
    Supplemental1099Summary,
    WashSaleFlag,
)
from pdf_1099_parser import extract_1099b_lots, extract_text_from_pdf, parse_robinhood_1099_pdf
from db import PacketSnapshotYearConflict
from year_close_packet import PACKET_STORE, get_payload, mark_paid, render_packet_pdf, reset_packet_store

from tests.jor244_pdf import (
    aggregate_pdf_bytes,
    f2_da_pdf_bytes,
    f2_pdf_bytes,
    option_pdf_bytes,
    prior_year_pdf_bytes,
)

REPO = Path(__file__).resolve().parents[2]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
SAMPLE_CSV = REPO / "client" / "public" / "sample-robinhood-transactions.csv"
SAMPLE_PDF = REPO / "client" / "public" / "sample-robinhood-1099-2026.pdf"
JOR206_TAXABLE_COUNT = 1
JOR206_TAXABLE_NET = -100.0


def mock_user() -> str:
    return "test-user-123"


main.app.dependency_overrides[get_current_user] = mock_user
main.app.dependency_overrides[get_optional_user] = mock_user
main.app.dependency_overrides[get_current_user_with_token] = lambda: (
    "test-user-123",
    "token",
)
client = TestClient(main.app)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setattr(db, "get_supabase", lambda: None)
    monkeypatch.setattr(main, "get_supabase", lambda: None)
    monkeypatch.setattr(
        "main.fetch_current_prices",
        lambda symbols, fb=None, allow_network=True: ({}, []),
    )
    monkeypatch.setattr(
        "main.fetch_option_prices",
        lambda labels, fb=None, allow_network=True: ({}, []),
    )
    monkeypatch.setattr("main.prepare_positions_for_ai", lambda lots: [])
    monkeypatch.setattr("main._save_history_best_effort", lambda *a, **k: None)
    reset_packet_store()
    yield
    reset_packet_store()


def _analyze(csv_name: str, pdf_bytes: bytes | None = None, pdf_name: str = "1099.pdf"):
    files = {
        "file": (csv_name, (FIXTURES / csv_name).read_bytes(), "text/csv"),
    }
    if pdf_bytes is not None:
        files["supplemental_1099"] = (pdf_name, pdf_bytes, "application/pdf")
    response = client.post(
        "/api/portfolio/analyze?filing_status=single&estimated_income=75000&tax_year=2026",
        files=files,
    )
    assert response.status_code == 200, response.text
    return response


def test_f2_parser_keeps_blank_distinct_from_zero_through_pdf_extraction():
    pdf_bytes = f2_pdf_bytes()
    text = extract_text_from_pdf(pdf_bytes)
    assert "Proceeds from Broker and Barter Exchange Transactions" in text
    assert "OMB No. 1545-0715" in text
    assert "1a- Description of property/CUSIP/Symbol" in text
    assert "sh sold" not in text
    lots = extract_1099b_lots(text)
    by_symbol = {lot.symbol: lot for lot in lots}
    assert set(by_symbol) == {"DDD", "EEE", "FFF", "GGG"}
    assert by_symbol["DDD"].cost_basis is None
    assert by_symbol["DDD"].cost_basis_blank is True
    assert by_symbol["EEE"].cost_basis == pytest.approx(0.0)
    assert by_symbol["EEE"].cost_basis_blank is False
    assert by_symbol["FFF"].cost_basis == pytest.approx(0.0)
    assert by_symbol["GGG"].cost_basis == pytest.approx(100.0)
    dumped = parse_robinhood_1099_pdf(pdf_bytes, filename="f2.pdf").model_dump(mode="json")
    dumped_by = {lot["symbol"]: lot for lot in dumped["lots"]}
    assert dumped_by["DDD"]["cost_basis"] is None
    assert dumped_by["EEE"]["cost_basis"] == 0.0
    assert dumped_by["GGG"]["cost_basis"] == 100.0
    body = _analyze("jor244-f2.csv", pdf_bytes).json()
    stored_rows = {
        row["symbol"]: row
        for row in PACKET_STORE[body["analysis_id"]]["cost_basis_check"]["rows"]
    }
    assert stored_rows["DDD"]["reported_basis"] is None
    assert stored_rows["DDD"]["reported_basis_blank"] is True
    assert stored_rows["EEE"]["reported_basis"] == 0.0
    assert stored_rows["EEE"]["reported_basis_blank"] is False
    assert "GGG" not in stored_rows


def test_f1_csv_only_flags_bbb_and_partial_ccc():
    body = _analyze("jor244-f1.csv").json()
    check = body["cost_basis_check"]
    assert check["flagged_count"] == 2
    assert check["combined_proceeds"] == pytest.approx(116.0)
    assert check["rows"] == []
    raw = json.dumps(body)
    assert "Purchase not in your CSV" not in raw
    assert '"rows": []' in raw or check["rows"] == []

    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_jor244", "test-user-123")
    paid = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-check")
    assert paid.status_code == 200
    rows = paid.json()["cost_basis_check"]["rows"]
    by_symbol = {row["symbol"]: row for row in rows}
    assert set(by_symbol) == {"BBB", "CCC"}
    assert by_symbol["BBB"]["quantity"] == pytest.approx(5)
    assert by_symbol["BBB"]["proceeds"] == pytest.approx(100)
    assert by_symbol["BBB"]["reason"] == "Purchase not in your CSV"
    assert by_symbol["BBB"]["column_e_basis"] is None
    assert by_symbol["BBB"]["gain_loss"] is None
    assert by_symbol["CCC"]["quantity"] == pytest.approx(2)
    assert by_symbol["CCC"]["proceeds"] == pytest.approx(16)
    assert "AAA" not in by_symbol
    assert by_symbol["BBB"]["form_8949_box"] in {"A", "D"}
    assert by_symbol["BBB"]["box_assumed"] is True


def test_zero_purchase_is_flagged_and_can_be_confirmed():
    body = _analyze("jor244-zero-buy.csv").json()
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_jor244", "test-user-123")
    rows = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-check"
    ).json()["cost_basis_check"]["rows"]
    assert len(rows) == 1
    assert rows[0]["reason"] == "Purchase recorded at $0"
    confirmed = client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={"row_id": rows[0]["row_id"], "kind": "confirm_zero"},
    )
    assert confirmed.status_code == 200
    row = confirmed.json()["cost_basis_check"]["rows"][0]
    assert row["column_e_basis"] == 0.0
    assert row["unresolved"] is False


def test_ira_and_open_lots_do_not_flag():
    taxable = (FIXTURES / "jor206-taxable.csv").read_bytes()
    ira = (FIXTURES / "jor206-ira.csv").read_bytes()
    response = client.post(
        "/api/portfolio/analyze?tax_year=2026",
        files=[
            ("file", ("jor206-taxable.csv", taxable, "text/csv")),
            ("extra_files", ("jor206-ira.csv", ira, "text/csv")),
            ("account_labels", (None, "individual")),
            ("account_labels", (None, "ira_traditional")),
        ],
    )
    assert response.status_code == 200, response.text
    check = response.json()["cost_basis_check"]
    assert check["flagged_count"] == 0
    assert response.json()["summary"]["realized_summary"]["total_net"] == pytest.approx(-100)
    assert response.json()["summary"]["realized_summary"]["transactions_count"] == 1


def test_f2_card_flags_blank_and_zero_not_nonzero():
    body = _analyze("jor244-f2.csv", f2_pdf_bytes()).json()
    lots = body["supplemental_1099"]["lots"]
    # unpaid analyze strips lots
    assert lots == []
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_f2", "test-user-123")
    paid = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-check").json()
    rows = paid["cost_basis_check"]["rows"]
    by_symbol = {row["symbol"]: row for row in rows}
    assert set(by_symbol) == {"DDD", "EEE", "FFF"}
    assert by_symbol["DDD"]["reason"] == "Blank on your 1099-B"
    assert by_symbol["DDD"]["reported_basis"] is None
    assert by_symbol["EEE"]["reason"] == "$0.00 on your 1099-B"
    assert by_symbol["EEE"]["reported_basis"] == 0.0
    assert by_symbol["FFF"]["reason"] == "$0.00 on your 1099-B"
    assert by_symbol["DDD"]["offer_csv_basis"] is True
    assert by_symbol["EEE"]["offer_csv_basis"] is True
    assert by_symbol["DDD"]["correction"] is None


def test_f2_corrections_form_8949_values():
    body = _analyze("jor244-f2.csv", f2_pdf_bytes()).json()
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_f2", "test-user-123")
    rows = {
        row["symbol"]: row
        for row in client.get(
            f"/api/portfolio/analysis/{analysis_id}/cost-basis-check"
        ).json()["cost_basis_check"]["rows"]
    }
    ddd = client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={"row_id": rows["DDD"]["row_id"], "kind": "csv"},
    ).json()["cost_basis_check"]
    ddd_row = next(row for row in ddd["rows"] if row["symbol"] == "DDD")
    assert ddd_row["form_8949_box"] == "B"
    assert ddd_row["column_e_basis"] == pytest.approx(700)
    assert ddd_row["adjustment_code"] == ""
    assert ddd_row["adjustment_amount"] == pytest.approx(0)
    assert ddd_row["reported_basis"] is None

    eee = client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={"row_id": rows["EEE"]["row_id"], "kind": "csv"},
    ).json()["cost_basis_check"]
    eee_row = next(row for row in eee["rows"] if row["symbol"] == "EEE")
    assert eee_row["form_8949_box"] == "A"
    assert eee_row["column_e_basis"] == pytest.approx(0)
    assert eee_row["adjustment_code"] == "B"
    assert eee_row["adjustment_amount"] == pytest.approx(-500)
    assert eee_row["gain_loss"] == pytest.approx(400)

    fff = client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={
            "row_id": rows["FFF"]["row_id"],
            "kind": "manual",
            "total_basis": "250.00",
            "date_acquired": "2024-01-05",
        },
    ).json()["cost_basis_check"]
    fff_row = next(row for row in fff["rows"] if row["symbol"] == "FFF")
    assert fff_row["form_8949_box"] == "E"
    assert fff_row["column_e_basis"] == pytest.approx(250)


def test_manual_entry_rejects_invalid_values():
    body = _analyze("jor244-f1.csv").json()
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_f1", "test-user-123")
    row = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-check"
    ).json()["cost_basis_check"]["rows"][0]
    for payload, needle in (
        ({"total_basis": "-1", "date_acquired": "2026-01-01"}, "negative"),
        ({"total_basis": "abc", "date_acquired": "2026-01-01"}, "numeric"),
        ({"total_basis": "", "date_acquired": "2026-01-01"}, "total basis"),
        ({"total_basis": "10", "date_acquired": "2026-12-31"}, "after the sale"),
        ({"total_basis": "0", "date_acquired": "2026-01-01"}, "Confirm $0"),
        ({"total_basis": "NaN", "date_acquired": "2026-01-01"}, "numeric"),
        ({"total_basis": "Infinity", "date_acquired": "2026-01-01"}, "numeric"),
    ):
        response = client.post(
            f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
            json={"row_id": row["row_id"], "kind": "manual", **payload},
        )
        assert response.status_code == 400
        assert needle.lower() in response.json()["detail"].lower()


def test_aggregate_row_is_review_needed_and_not_dropped():
    csv = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        "06/01/2026,06/01/2026,06/02/2026,HHH,HHH Corp,Sell,10,100.00,1000.00\n"
    )
    response = client.post(
        "/api/portfolio/analyze?tax_year=2026",
        files={
            "file": ("hhh.csv", csv, "text/csv"),
            "supplemental_1099": ("agg.pdf", aggregate_pdf_bytes(), "application/pdf"),
        },
    )
    assert response.status_code == 200, response.text
    analysis_id = response.json()["analysis_id"]
    mark_paid(analysis_id, "cs_test_agg", "test-user-123")
    rows = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-check"
    ).json()["cost_basis_check"]["rows"]
    assert len(rows) == 1
    assert rows[0]["symbol"] == "HHH"
    assert rows[0]["review_needed"] is True
    assert rows[0]["offer_csv_basis"] is False


def test_combined_da_pdf_matches_1099b_only_in_both_orders():
    only = _analyze("jor244-f2.csv", f2_pdf_bytes(), "f2.pdf").json()
    after = _analyze("jor244-f2.csv", f2_da_pdf_bytes(da_first=False), "da-after.pdf").json()
    before = _analyze("jor244-f2.csv", f2_da_pdf_bytes(da_first=True), "da-before.pdf").json()
    for body in (after, before):
        assert body["supplemental_1099"]["short_term_proceeds"] == only["supplemental_1099"]["short_term_proceeds"]
        assert body["supplemental_1099"]["short_term_cost_basis"] == only["supplemental_1099"]["short_term_cost_basis"]
        assert body["supplemental_1099"]["long_term_proceeds"] == only["supplemental_1099"]["long_term_proceeds"]
        assert body["supplemental_1099"]["short_term_proceeds"] == pytest.approx(2020)
        assert body["supplemental_1099"]["short_term_cost_basis"] == pytest.approx(100)
        assert body["summary"]["realized_summary"]["total_net"] == pytest.approx(720)
        assert body["cost_basis_check"]["flagged_count"] == only["cost_basis_check"]["flagged_count"]
        assert body["cost_basis_check"]["combined_proceeds"] == only["cost_basis_check"]["combined_proceeds"]
        assert "1099-DA" in (body["cost_basis_check"].get("da_notice") or "")
    only_report = only.get("lot_match_report") or {}
    for body in (after, before):
        report = body.get("lot_match_report") or {}
        assert report.get("matched_count") == only_report.get("matched_count")
        assert report.get("gap_count") == only_report.get("gap_count")
        assert report.get("unmatched_count") == only_report.get("unmatched_count")
        only_payload = get_payload(only["analysis_id"]) or {}
        body_payload = get_payload(body["analysis_id"]) or {}
        assert body_payload.get("short_term_net_gain") == only_payload.get("short_term_net_gain")
        assert body_payload.get("export_short_term_net") == only_payload.get("export_short_term_net")
        assert body_payload.get("export_wash_sale_disallowed") == only_payload.get(
            "export_wash_sale_disallowed"
        )

    def paid_rows(body):
        mark_paid(body["analysis_id"], "cs_test_da", "test-user-123")
        rows = client.get(
            f"/api/portfolio/analysis/{body['analysis_id']}/cost-basis-check"
        ).json()["cost_basis_check"]["rows"]
        return [
            (row["symbol"], row["reason"], row["reported_basis"], row["reported_basis_blank"])
            for row in rows
        ]

    assert paid_rows(after) == paid_rows(only)
    assert paid_rows(before) == paid_rows(only)


def test_combined_da_section_never_flags_the_zero_basis_btc_row():
    only = _analyze("jor244-f2.csv", f2_pdf_bytes(), "f2.pdf").json()
    bodies = []
    for da_first, name in ((False, "da-after.pdf"), (True, "da-before.pdf")):
        pdf_bytes = f2_da_pdf_bytes(da_first=da_first)
        text = extract_text_from_pdf(pdf_bytes)
        assert "Symbol: BTC" in text
        assert "0.00" in text
        lots = extract_1099b_lots(text)
        assert {lot.symbol for lot in lots} == {"DDD", "EEE", "FFF", "GGG"}
        assert all(lot.symbol != "BTC" for lot in lots)
        body = _analyze("jor244-f2.csv", pdf_bytes, name).json()
        bodies.append(body)
        check = body["cost_basis_check"]
        assert check["flagged_count"] == only["cost_basis_check"]["flagged_count"] == 3
        assert check["combined_proceeds"] == only["cost_basis_check"]["combined_proceeds"]
        assert check["combined_proceeds"] == pytest.approx(2200)
        assert check["rows"] == []
        assert check["da_notice"] == (
            "This PDF also contains a 1099-DA section. Crypto is not included in this check."
        )
        assert "BTC" not in json.dumps(check)
        assert body["supplemental_1099"]["short_term_proceeds"] == only["supplemental_1099"]["short_term_proceeds"]
        assert body["supplemental_1099"]["long_term_proceeds"] == only["supplemental_1099"]["long_term_proceeds"]
        assert body["summary"]["realized_summary"]["total_net"] == only["summary"]["realized_summary"]["total_net"]
        only_report = only.get("lot_match_report") or {}
        report = body.get("lot_match_report") or {}
        assert report.get("matched_count") == only_report.get("matched_count")
        assert report.get("gap_count") == only_report.get("gap_count")
        assert report.get("unmatched_count") == only_report.get("unmatched_count")
    for body in bodies:
        mark_paid(body["analysis_id"], "cs_test_da_btc", "test-user-123")
        paid = client.get(
            f"/api/portfolio/analysis/{body['analysis_id']}/cost-basis-check"
        ).json()["cost_basis_check"]
        assert {row["symbol"] for row in paid["rows"]} == {"DDD", "EEE", "FFF"}
        assert all(row["symbol"] != "BTC" for row in paid["rows"])
        csv_text = client.get(
            f"/api/portfolio/analysis/{body['analysis_id']}/cost-basis-worksheet.csv"
        ).text
        assert "BTC" not in csv_text


def test_same_1099_and_csv_sale_is_counted_once():
    body = _analyze("jor244-f2.csv", f2_pdf_bytes()).json()
    free = body["cost_basis_check"]
    assert free["flagged_count"] == 3
    assert free["combined_proceeds"] == pytest.approx(2200)
    assert free["rows"] == []
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_dedupe", "test-user-123")
    paid = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-check"
    ).json()["cost_basis_check"]
    rows = paid["rows"]
    assert paid["flagged_count"] == 3
    assert paid["combined_proceeds"] == pytest.approx(2200)
    assert len(rows) == 3
    assert sum(row["proceeds"] for row in rows) == pytest.approx(2200)
    fff = [row for row in rows if row["symbol"] == "FFF"]
    assert len(fff) == 1
    assert fff[0]["quantity"] == pytest.approx(2)
    assert fff[0]["proceeds"] == pytest.approx(300)
    buckets = {}
    for row in rows:
        buckets[row["form_8949_box"]] = buckets.get(row["form_8949_box"], 0) + row["proceeds"]
    assert buckets == {"A": 900, "B": 1000, "E": 300}
    csv_text = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.csv"
    ).text
    assert csv_text.count("FFF") == 1
    pdf = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.pdf"
    )
    extracted = "\n".join(
        page.extract_text() or "" for page in PdfReader(BytesIO(pdf.content)).pages
    )
    assert extracted.count("FFF") == 1
    assert "3 unresolved" in extracted
    for symbol, payload in (
        ("DDD", {"kind": "csv"}),
        ("EEE", {"kind": "csv"}),
        (
            "FFF",
            {
                "kind": "manual",
                "total_basis": "250.00",
                "date_acquired": "2024-01-05",
            },
        ),
    ):
        row = next(item for item in rows if item["symbol"] == symbol)
        client.post(
            f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
            json={"row_id": row["row_id"], **payload},
        )
    resolved = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.csv"
    ).text
    assert resolved.count("FFF") == 1
    assert "subtotal of resolved rows" in resolved
    assert ",750" in resolved or ",750.0" in resolved or ",750.00" in resolved
    pdf_resolved = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.pdf"
    )
    resolved_text = "\n".join(
        page.extract_text() or ""
        for page in PdfReader(BytesIO(pdf_resolved.content)).pages
    )
    assert "Subtotal of resolved rows: $750.00 (3 row(s))." in resolved_text


def test_partial_1099_sale_counts_once_in_free_totals_and_worksheet():
    csv_bytes = (FIXTURES / "jor244-f1.csv").read_bytes()
    pdf_bytes = pdf_from_partial_ccc()
    response = client.post(
        "/api/portfolio/analyze?tax_year=2026",
        files={
            "file": ("jor244-f1.csv", csv_bytes, "text/csv"),
            "supplemental_1099": ("ccc.pdf", pdf_bytes, "application/pdf"),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    free = body["cost_basis_check"]
    # BBB stays a CSV gap. The CCC remainder and the 1099 lot are one sale.
    assert free["flagged_count"] == 2
    assert free["combined_proceeds"] == pytest.approx(148)
    assert free["rows"] == []
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_partial_dedupe", "test-user-123")
    paid = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-check"
    ).json()["cost_basis_check"]
    assert paid["flagged_count"] == 2
    assert paid["combined_proceeds"] == pytest.approx(148)
    ccc = [row for row in paid["rows"] if row["symbol"] == "CCC"]
    assert len(ccc) == 1
    assert ccc[0]["quantity"] == pytest.approx(6)
    assert ccc[0]["proceeds"] == pytest.approx(48)
    csv_text = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.csv"
    ).text
    assert csv_text.count("CCC") == 1


def pdf_from_partial_ccc() -> bytes:
    from tests.jor244_pdf import broker_1099_text, pdf_from_text

    text = broker_1099_text(
        tax_year=2026,
        lots=[
            "SHORT TERM TRANSACTIONS FOR NONCOVERED TAX LOTS",
            "Report on Form 8949, Part I with Box B checked. Basis is NOT provided to the IRS.",
            "CCC CORP / CUSIP: 666666666 / Symbol: CCC",
            "08/04/26 6.000 48.00 02/03/26 ... ... 48.00 Sale",
            "Security total: 48.00",
        ],
        short_proceeds="48.00",
        short_basis="0.00",
        short_gain="48.00",
    )
    return pdf_from_text(text)


def test_da_first_keeps_every_later_1099b_page():
    from pdf_1099_parser import split_1099b_text

    text = """
Form 1099-DA
Digital Asset Proceeds
Proceeds from Broker and Barter Exchange Transactions
ETH / CUSIP: 000000000 / Symbol: ETH
06/02/26 1.000 100.00 01/05/26 0.00 ... 100.00 Sale
2026 1099-B* OMB No. 1545-0715
1a- Description of property/CUSIP/Symbol
Proceeds from Broker and Barter Exchange Transactions
This page mentions BTC and Digital Asset beside the stock lots.
SHORT TERM TRANSACTIONS FOR NONCOVERED TAX LOTS
Report on Form 8949, Part I with Box B checked.
DDD CORP / CUSIP: 111111111 / Symbol: DDD
06/02/26 10.000 1,000.00 02/02/26 ... ... 1,000.00 Sale
Proceeds from Broker and Barter Exchange Transactions
2026 1099-B* OMB No. 1545-0715
1a- Description of property/CUSIP/Symbol
SHORT TERM TRANSACTIONS FOR COVERED TAX LOTS
Report on Form 8949, Part I with Box A checked.
EEE CORP / CUSIP: 222222222 / Symbol: EEE
06/02/26 10.000 900.00 03/02/26 0.00 ... 900.00 Sale
"""
    scoped, contains_da = split_1099b_text(text)
    assert contains_da is True
    assert "ETH" not in scoped
    lots = extract_1099b_lots(text)
    assert {lot.symbol for lot in lots} == {"DDD", "EEE"}


def test_prior_year_1099_is_not_used_for_the_card():
    body = _analyze("jor244-f2.csv", prior_year_pdf_bytes(), "2025.pdf").json()
    assert body["cost_basis_check"]["year_mismatch"] is False
    # CSV gaps still flag because the 2025 form is not a same-year compare.
    assert body["cost_basis_check"]["csv_only"] is True
    assert body["supplemental_1099"]["tax_year"] == 2025
    warnings = " ".join(body.get("warnings") or [])
    insights = " ".join((body.get("supplemental_1099") or {}).get("insights") or [])
    assert "tax year" in (warnings + insights).lower() or body["supplemental_1099"]["tax_year"] == 2025


def test_existing_sample_and_jor206_totals_unchanged():
    sample = client.post(
        "/api/portfolio/analyze?tax_year=2026",
        files={
            "file": (
                "sample-robinhood-transactions.csv",
                SAMPLE_CSV.read_bytes(),
                "text/csv",
            ),
            "supplemental_1099": (
                "sample-robinhood-1099-2026.pdf",
                SAMPLE_PDF.read_bytes(),
                "application/pdf",
            ),
        },
    )
    assert sample.status_code == 200, sample.text
    data = sample.json()
    form = data["supplemental_1099"]
    assert form["short_term_wash_sale_disallowed"] == pytest.approx(924)
    assert form["short_term_net_gain"] == pytest.approx(2699)
    assert data["summary"]["realized_summary"]["tax_year"] == 2026
    assert data["summary"]["realized_summary"]["total_net"] == pytest.approx(-924)
    check = data["cost_basis_check"]
    assert check["flagged_count"] >= 1
    rows = check.get("rows") or []
    spx = next((row for row in rows if row["symbol"] == "SPX"), None)
    assert spx is not None
    assert spx["review_needed"] is True
    assert spx["offer_csv_basis"] is False
    packet_text = "\n".join(
        page.extract_text() or ""
        for page in PdfReader(
            BytesIO(render_packet_pdf(get_payload(data["analysis_id"])))
        ).pages
    )
    assert "924" in packet_text

    taxable = _analyze("jor206-taxable.csv").json()
    taxable_realized = taxable["summary"]["realized_summary"]
    assert taxable_realized["transactions_count"] == JOR206_TAXABLE_COUNT
    assert taxable_realized["total_net"] == pytest.approx(JOR206_TAXABLE_NET)
    ira = client.post(
        "/api/portfolio/analyze?tax_year=2026",
        files=[
            ("file", ("jor206-ira.csv", (FIXTURES / "jor206-ira.csv").read_bytes(), "text/csv")),
            ("account_labels", (None, "ira_traditional")),
        ],
    ).json()
    assert ira["cost_basis_check"]["flagged_count"] == 0
    assert ira["summary"]["realized_summary"]["transactions_count"] == 0


def test_unpaid_and_guest_and_other_user_raw_bodies_hide_rows(monkeypatch):
    body = _analyze("jor244-f2.csv", f2_pdf_bytes()).json()
    analysis_id = body["analysis_id"]
    raw = json.dumps(body)
    check = body["cost_basis_check"]
    assert check["flagged_count"] == 3
    assert check["rows"] == []
    assert "Blank on your 1099-B" not in raw
    assert check.get("rows") == []
    assert "csv_total_basis" not in raw
    assert "column_e_basis" not in raw

    unpaid = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-check")
    assert unpaid.status_code in {401, 403, 404}
    assert "Blank on your 1099-B" not in unpaid.text
    assert "DDD" not in unpaid.text

    unpaid_fix = client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={"row_id": "x", "kind": "csv"},
    )
    assert unpaid_fix.status_code in {401, 403, 404}
    assert "column_e_basis" not in unpaid_fix.text

    pdf = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.pdf")
    csv = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.csv")
    assert pdf.status_code in {401, 403, 404}
    assert csv.status_code in {401, 403, 404}
    assert b"DDD" not in pdf.content
    assert "DDD" not in csv.text

    main.app.dependency_overrides[get_optional_user] = lambda: ""
    main.app.dependency_overrides[get_current_user] = lambda: ""
    guest_get = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-check")
    assert guest_get.status_code in {401, 403, 404}
    assert "Blank on your 1099-B" not in guest_get.text
    guest_pdf = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.pdf"
    )
    assert guest_pdf.status_code in {401, 403, 404}
    assert b"EEE" not in guest_pdf.content

    main.app.dependency_overrides[get_optional_user] = lambda: "other-user"
    main.app.dependency_overrides[get_current_user] = lambda: "other-user"
    other = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-check")
    assert other.status_code in {401, 403, 404}
    assert "FFF" not in other.text
    main.app.dependency_overrides[get_optional_user] = mock_user
    main.app.dependency_overrides[get_current_user] = mock_user


def test_foreign_history_cannot_overwrite_another_users_live_check(monkeypatch):
    body = _analyze("jor244-f2.csv", f2_pdf_bytes()).json()
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_owner", "test-user-123")
    before = json.dumps(PACKET_STORE[analysis_id]["cost_basis_check"], sort_keys=True)
    row_id = PACKET_STORE[analysis_id]["cost_basis_check"]["rows"][0]["row_id"]

    def attacker_history(requested_id, user_id):
        if user_id != "other-user" or requested_id != analysis_id:
            return None
        return {
            "id": "attacker-row",
            "user_id": "other-user",
            "result": {
                "analysis_id": analysis_id,
                "sample_run": True,
                "tax_profile": {"tax_year": 2026},
                "cost_basis_check": PACKET_STORE[analysis_id]["cost_basis_check"],
            },
        }

    monkeypatch.setattr(main, "get_analysis_by_id", attacker_history)
    monkeypatch.setattr(main, "is_packet_paid", lambda *a, **k: True)
    main.app.dependency_overrides[get_optional_user] = lambda: "other-user"
    main.app.dependency_overrides[get_current_user] = lambda: "other-user"
    detail = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-check")
    posted = client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={"row_id": row_id, "kind": "csv"},
    )
    pdf = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.pdf")
    main.app.dependency_overrides[get_optional_user] = mock_user
    main.app.dependency_overrides[get_current_user] = mock_user
    assert detail.status_code == 404
    assert posted.status_code == 404
    assert pdf.status_code == 404
    assert "DDD" not in detail.text
    assert "column_e_basis" not in posted.text
    assert b"DDD" not in pdf.content
    after = json.dumps(PACKET_STORE[analysis_id]["cost_basis_check"], sort_keys=True)
    assert after == before


def test_2025_unlock_does_not_open_2026_run(monkeypatch):
    body = _analyze("jor244-f1.csv").json()
    analysis_id = body["analysis_id"]
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda user_id, tax_year: ("cs_test_2025", True) if int(tax_year) == 2025 else (None, True),
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlement_for_tax_year",
        lambda user_id, tax_year, client=None: (
            {"packet_session_id": "cs_test_2025"} if int(tax_year) == 2025 else None,
            True,
        ),
    )
    response = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-check")
    assert response.status_code in {401, 403, 404}
    assert "BBB" not in response.text


def test_worksheet_download_csv_escapes_and_marks_incomplete():
    body = _analyze("jor244-f1.csv").json()
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_dl", "test-user-123")
    csv_response = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.csv"
    )
    pdf_response = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.pdf"
    )
    assert csv_response.status_code == 200
    assert pdf_response.status_code == 200
    assert "2026" in csv_response.headers["content-disposition"]
    assert "2026" in pdf_response.headers["content-disposition"]
    text = csv_response.text
    assert "Spreadsheet for your records" in text
    assert "Prepared before your 1099-B" in text
    assert "Unknown" in text
    assert "unresolved" in text.lower()
    extracted = "\n".join(
        page.extract_text() or "" for page in PdfReader(BytesIO(pdf_response.content)).pages
    )
    assert "Basis correction worksheet, not a filed Form 8949. Not tax advice." in extracted
    assert "TurboTax Online" in extracted
    assert "TurboTax Desktop" in extracted
    assert "H&R Block" in extracted
    assert "TXF" not in extracted


def test_option_total_basis_is_whole_contract():
    body = _analyze("jor244-option.csv", option_pdf_bytes()).json()
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_opt", "test-user-123")
    rows = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-check"
    ).json()["cost_basis_check"]["rows"]
    assert rows
    row = rows[0]
    assert row["is_option"] is True
    assert row["offer_csv_basis"] is True
    assert row["csv_total_basis"] == pytest.approx(150.0)


def test_blank_zero_and_nonzero_basis_survive_paid_pdf_and_csv():
    body = _analyze("jor244-f2.csv", f2_pdf_bytes()).json()
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_blank", "test-user-123")
    rows = {
        row["symbol"]: row
        for row in client.get(
            f"/api/portfolio/analysis/{analysis_id}/cost-basis-check"
        ).json()["cost_basis_check"]["rows"]
    }
    assert rows["DDD"]["reported_basis"] is None
    assert rows["EEE"]["reported_basis"] == 0.0
    csv_text = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.csv"
    ).text
    ddd_line = next(line for line in csv_text.splitlines() if ",DDD," in line or line.startswith("DDD") or "DDD" in line)
    eee_line = next(line for line in csv_text.splitlines() if "EEE" in line)
    assert "Unknown" in ddd_line
    assert "$0.00" not in ddd_line
    assert "0.0" in eee_line or "0.00" in eee_line
    pdf = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.pdf"
    )
    extracted = "\n".join(
        page.extract_text() or "" for page in PdfReader(BytesIO(pdf.content)).pages
    )
    assert "Unknown" in extracted
    assert "$0.00" in extracted
    assert "GGG" not in extracted


def test_guest_analyze_raw_body_hides_flagged_rows():
    main.app.dependency_overrides[get_optional_user] = lambda: ""
    main.app.dependency_overrides[get_current_user] = lambda: ""
    main.reset_guest_analyze_quota()
    response = client.post(
        "/api/portfolio/analyze?tax_year=2026",
        files={
            "file": (
                "jor244-f1.csv",
                (FIXTURES / "jor244-f1.csv").read_bytes(),
                "text/csv",
            )
        },
    )
    main.app.dependency_overrides[get_optional_user] = mock_user
    main.app.dependency_overrides[get_current_user] = mock_user
    assert response.status_code == 200, response.text
    raw = response.text
    check = response.json()["cost_basis_check"]
    assert check["flagged_count"] == 2
    assert check["combined_proceeds"] == pytest.approx(116)
    assert check["rows"] == []
    assert "Purchase not in your CSV" not in raw
    assert "column_e_basis" not in raw
    assert "csv_total_basis" not in raw


def test_corrections_persist_on_the_same_run_and_not_a_new_run(monkeypatch):
    monkeypatch.setattr(main, "_save_history_best_effort", lambda *a, **k: True)
    body = _analyze("jor244-f2.csv", f2_pdf_bytes()).json()
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_persist", "test-user-123")
    rows = {
        row["symbol"]: row
        for row in client.get(
            f"/api/portfolio/analysis/{analysis_id}/cost-basis-check"
        ).json()["cost_basis_check"]["rows"]
    }
    client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={"row_id": rows["DDD"]["row_id"], "kind": "csv"},
    )
    again = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-check").json()
    ddd = next(row for row in again["cost_basis_check"]["rows"] if row["symbol"] == "DDD")
    assert ddd["column_e_basis"] == pytest.approx(700)
    fresh = _analyze("jor244-f1.csv").json()
    assert fresh["analysis_id"] != analysis_id
    assert fresh["cost_basis_check"]["rows"] == []
    assert "column_e_basis" not in json.dumps(fresh)
    mark_paid(fresh["analysis_id"], "cs_test_persist2", "test-user-123")
    fresh_detail = client.get(
        f"/api/portfolio/analysis/{fresh['analysis_id']}/cost-basis-check"
    )
    assert fresh_detail.status_code == 200, fresh_detail.text
    fresh_rows = fresh_detail.json()["cost_basis_check"]["rows"]
    assert fresh_rows
    assert all(row.get("correction") is None for row in fresh_rows)
    assert "700" not in fresh_detail.text


def test_wash_code_bw_and_ambiguous_wash_review():
    row = CostBasisCheckRow(
        row_id="eee",
        symbol="EEE",
        quantity=10,
        proceeds=900,
        form_8949_box="A",
        reported_basis=0.0,
        reported_basis_blank=False,
        wash_amount=50,
        correction=CostBasisCorrection(kind="csv", total_basis=500),
    )
    apply_row_values(row)
    assert row.adjustment_code == "BW"
    assert row.adjustment_amount == pytest.approx(-450)
    assert row.gain_loss == pytest.approx(450)
    assert row.column_e_basis == pytest.approx(0)
    ambiguous = CostBasisCheckRow(
        row_id="amb",
        symbol="EEE",
        quantity=10,
        proceeds=900,
        form_8949_box="A",
        reported_basis=0.0,
        review_needed=True,
        review_reason="Review needed",
        wash_amount=None,
    )
    apply_row_values(ambiguous)
    assert ambiguous.gain_loss is None
    assert ambiguous.unresolved is True


def test_csv_formula_text_is_escaped_and_negative_amounts_stay_numeric():
    check = CostBasisCheck(
        flagged_count=1,
        combined_proceeds=100,
        rows=[
            CostBasisCheckRow(
                row_id="x",
                symbol="BBB",
                description="=CMD",
                account="+Taxable",
                quantity=5,
                proceeds=100,
                form_8949_box="A",
                column_e_basis=40,
                adjustment_amount=-10,
                gain_loss=-5,
                unresolved=False,
                basis_source="@csv",
            )
        ],
    )
    text = render_worksheet_csv(check, 2026)
    assert "'=CMD" in text
    assert "'+Taxable" in text
    assert "'@csv" in text
    assert ",-10" in text or ",-10.0" in text
    assert ",-5" in text or ",-5.0" in text


def test_bbb_only_run_counts_as_a_taxable_sale():
    body = _analyze("jor244-f1-bbb.csv").json()
    assert body["cost_basis_check"]["flagged_count"] == 1
    assert body["cost_basis_check"]["taxable_sale_count"] >= 1
    assert body["summary"]["realized_summary"]["transactions_count"] == 0


def test_history_get_redacts_unpaid_flagged_rows(monkeypatch):
    body = _analyze("jor244-f2.csv", f2_pdf_bytes()).json()
    analysis_id = body["analysis_id"]
    stored = {
        "id": analysis_id,
        "user_id": "test-user-123",
        "result": {
            **body,
            "analysis_id": analysis_id,
            "sample_run": False,
            "cost_basis_check": {
                "flagged_count": 3,
                "combined_proceeds": 2200,
                "rows": [
                    {
                        "row_id": "ddd",
                        "symbol": "DDD",
                        "reason": "Blank on your 1099-B",
                        "column_e_basis": 700,
                        "quantity": 10,
                        "proceeds": 1000,
                    }
                ],
            },
        },
    }
    monkeypatch.setattr(main, "get_supabase", lambda: object())
    monkeypatch.setattr(main, "get_analysis_by_id", lambda *a, **k: stored)
    response = client.get(f"/api/portfolio/analysis/{analysis_id}")
    assert response.status_code == 200, response.text
    raw = response.text
    check = response.json()["result"]["cost_basis_check"]
    assert check["flagged_count"] == 3
    assert check["rows"] == []
    assert "Blank on your 1099-B" not in raw
    assert "column_e_basis" not in raw


def test_guest_correction_and_csv_download_return_no_data():
    body = _analyze("jor244-f2.csv", f2_pdf_bytes()).json()
    analysis_id = body["analysis_id"]
    main.app.dependency_overrides[get_optional_user] = lambda: ""
    main.app.dependency_overrides[get_current_user] = lambda: ""
    posted = client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={"row_id": "x", "kind": "csv"},
    )
    csv = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.csv")
    main.app.dependency_overrides[get_optional_user] = mock_user
    main.app.dependency_overrides[get_current_user] = mock_user
    assert posted.status_code in {401, 403, 404}
    assert csv.status_code in {401, 403, 404}
    assert "DDD" not in posted.text
    assert "EEE" not in csv.text
    assert "column_e_basis" not in posted.text


def test_paid_reload_reads_snapshot_when_history_rows_are_redacted(monkeypatch):
    body = _analyze("jor244-f2.csv", f2_pdf_bytes()).json()
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_reload", "test-user-123")
    full = PACKET_STORE[analysis_id]["cost_basis_check"]
    assert full["rows"]
    PACKET_STORE.pop(analysis_id)
    redacted = {
        "result": {
            "sample_run": False,
            "tax_profile": {"tax_year": 2026},
            "cost_basis_check": {
                "flagged_count": full["flagged_count"],
                "combined_proceeds": full["combined_proceeds"],
                "rows": [],
            },
        }
    }
    monkeypatch.setattr(main, "get_analysis_by_id", lambda *a, **k: redacted)
    monkeypatch.setattr(
        main,
        "list_packet_snapshots_for_identity",
        lambda *a, **k: (
            [
                {
                    "packet_payload": {
                        "analysis_id": analysis_id,
                        "analysis_tax_year": 2026,
                        "sample_run": False,
                        "cost_basis_check": full,
                    },
                    "tax_year": 2026,
                }
            ],
            True,
        ),
    )
    monkeypatch.setattr(main, "is_packet_paid", lambda *a, **k: True)
    response = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-check")
    assert response.status_code == 200, response.text
    rows = response.json()["cost_basis_check"]["rows"]
    assert {row["symbol"] for row in rows} >= {"DDD", "EEE", "FFF"}
    assert "Re-analyze" not in response.text


def test_paid_reload_prefers_corrected_history_over_a_stale_snapshot(monkeypatch):
    body = _analyze("jor244-f2.csv", f2_pdf_bytes()).json()
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_stale", "test-user-123")
    stale = PACKET_STORE[analysis_id]["cost_basis_check"]
    rows = {row["symbol"]: row for row in stale["rows"]}
    corrected = client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={"row_id": rows["DDD"]["row_id"], "kind": "csv"},
    ).json()["cost_basis_check"]
    PACKET_STORE.pop(analysis_id)
    monkeypatch.setattr(
        main,
        "get_analysis_by_id",
        lambda *a, **k: {
            "result": {
                "sample_run": False,
                "tax_profile": {"tax_year": 2026},
                "cost_basis_check": corrected,
            }
        },
    )
    monkeypatch.setattr(
        main,
        "list_packet_snapshots_for_identity",
        lambda *a, **k: (
            [
                {
                    "packet_payload": {
                        "analysis_id": analysis_id,
                        "analysis_tax_year": 2026,
                        "sample_run": False,
                        "cost_basis_check": stale,
                    },
                    "tax_year": 2026,
                }
            ],
            True,
        ),
    )
    monkeypatch.setattr(main, "is_packet_paid", lambda *a, **k: True)
    response = client.get(f"/api/portfolio/analysis/{analysis_id}/cost-basis-check")
    assert response.status_code == 200, response.text
    ddd = next(
        row
        for row in response.json()["cost_basis_check"]["rows"]
        if row["symbol"] == "DDD"
    )
    assert ddd["column_e_basis"] == pytest.approx(700)


def test_clear_restores_the_original_acquisition_date():
    body = _analyze("jor244-f2.csv", f2_pdf_bytes()).json()
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_clear", "test-user-123")
    rows = {
        row["symbol"]: row
        for row in client.get(
            f"/api/portfolio/analysis/{analysis_id}/cost-basis-check"
        ).json()["cost_basis_check"]["rows"]
    }
    original = rows["FFF"]["date_acquired"]
    client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={
            "row_id": rows["FFF"]["row_id"],
            "kind": "manual",
            "total_basis": "250.00",
            "date_acquired": "2024-01-05",
        },
    )
    cleared = client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={"row_id": rows["FFF"]["row_id"], "kind": "clear"},
    ).json()["cost_basis_check"]
    fff = next(row for row in cleared["rows"] if row["symbol"] == "FFF")
    assert fff["date_acquired"] == original
    assert fff["correction"] is None


def test_csv_only_manual_date_recomputes_the_assumed_box():
    body = _analyze("jor244-f1.csv").json()
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_box", "test-user-123")
    row = next(
        item
        for item in client.get(
            f"/api/portfolio/analysis/{analysis_id}/cost-basis-check"
        ).json()["cost_basis_check"]["rows"]
        if item["symbol"] == "BBB"
    )
    assert row["box_assumed"] is True
    assert row["form_8949_box"] == "A"
    updated = client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={
            "row_id": row["row_id"],
            "kind": "manual",
            "total_basis": "40.00",
            "date_acquired": "2024-01-05",
        },
    ).json()["cost_basis_check"]
    bbb = next(item for item in updated["rows"] if item["symbol"] == "BBB")
    assert bbb["form_8949_box"] == "D"
    cleared = client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={"row_id": row["row_id"], "kind": "clear"},
    ).json()["cost_basis_check"]
    restored = next(item for item in cleared["rows"] if item["symbol"] == "BBB")
    assert restored["date_acquired"] is None
    assert restored["form_8949_box"] == "A"


def test_identical_sales_keep_separate_correction_ids():
    csv_text = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        "07/01/2026,07/01/2026,07/02/2026,BBB,BBB Corp,Sell,5,20.00,100.00\n"
        "07/01/2026,07/01/2026,07/02/2026,BBB,BBB Corp,Sell,5,20.00,100.00\n"
    )
    _lots, transactions, _warnings, realized = parse_csv(csv_text)
    check = build_cost_basis_check(
        transactions=transactions,
        realized_events=realized,
        supplemental=None,
        tax_year=2026,
    )
    ids = [row.row_id for row in check.rows]
    assert len(ids) == 2
    assert len(set(ids)) == 2


def test_partial_1099_sale_does_not_duplicate_the_csv_remainder():
    _lots, transactions, _warnings, realized = parse_csv(
        (FIXTURES / "jor244-f1.csv").read_text()
    )
    supplemental = Supplemental1099Summary(
        tax_year=2026,
        lots=[
            Form1099BLot(
                symbol="CCC",
                quantity=6,
                date_sold=date(2026, 8, 4),
                proceeds=48,
                cost_basis=None,
                cost_basis_blank=True,
                form_8949_box="B",
            )
        ],
    )
    check = build_cost_basis_check(
        transactions=transactions,
        realized_events=realized,
        supplemental=supplemental,
        tax_year=2026,
    )
    ccc = [row for row in check.rows if row.symbol == "CCC"]
    assert len(ccc) == 1
    assert ccc[0].quantity == pytest.approx(6)


def test_nearby_1099_lot_does_not_hide_a_different_csv_gap():
    csv_text = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        "08/03/2026,08/03/2026,08/04/2026,CCC,CCC Corp,Sell,2,8.00,16.00\n"
    )
    _lots, transactions, _warnings, realized = parse_csv(csv_text)
    supplemental = Supplemental1099Summary(
        tax_year=2026,
        lots=[
            Form1099BLot(
                symbol="CCC",
                quantity=6,
                date_sold=date(2026, 8, 5),
                proceeds=48,
                cost_basis=100,
                cost_basis_blank=False,
                form_8949_box="A",
            )
        ],
    )
    check = build_cost_basis_check(
        transactions=transactions,
        realized_events=realized,
        supplemental=supplemental,
        tax_year=2026,
    )
    ccc = [row for row in check.rows if row.symbol == "CCC"]
    assert len(ccc) == 1
    assert ccc[0].quantity == pytest.approx(2)
    assert ccc[0].reason == "Purchase not in your CSV"


def test_same_day_other_sale_does_not_hide_a_partial_remainder():
    csv_text = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        "08/01/2026,08/01/2026,08/02/2026,CCC,CCC Corp,Buy,4,5.00,-20.00\n"
        "08/03/2026,08/03/2026,08/04/2026,CCC,CCC Corp,Sell,6,8.00,48.00\n"
        "08/04/2026,08/04/2026,08/05/2026,CCC,CCC Corp,Buy,3,5.00,-15.00\n"
        "08/04/2026,08/04/2026,08/05/2026,CCC,CCC Corp,Sell,3,9.00,27.00\n"
    )
    _lots, transactions, _warnings, realized = parse_csv(csv_text)
    supplemental = Supplemental1099Summary(
        tax_year=2026,
        lots=[
            Form1099BLot(
                symbol="CCC",
                quantity=6,
                date_sold=date(2026, 8, 4),
                proceeds=48,
                cost_basis=None,
                cost_basis_blank=True,
                form_8949_box="B",
            )
        ],
    )
    check = build_cost_basis_check(
        transactions=transactions,
        realized_events=realized,
        supplemental=supplemental,
        tax_year=2026,
    )
    remainders = [
        row
        for row in check.rows
        if row.symbol == "CCC" and row.row_id.startswith("csv:")
    ]
    assert remainders == []
    flagged = [row for row in check.rows if row.symbol == "CCC"]
    assert len(flagged) == 1
    assert flagged[0].quantity == pytest.approx(6)


def test_zero_basis_slice_and_remainder_stay_one_1099_item():
    csv_text = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        "08/01/2026,08/01/2026,08/02/2026,CCC,CCC Corp,Buy,4,0.00,0.00\n"
        "08/03/2026,08/03/2026,08/04/2026,CCC,CCC Corp,Sell,6,8.00,48.00\n"
    )
    _lots, transactions, _warnings, realized = parse_csv(csv_text)
    supplemental = Supplemental1099Summary(
        tax_year=2026,
        lots=[
            Form1099BLot(
                symbol="CCC",
                quantity=6,
                date_sold=date(2026, 8, 4),
                proceeds=48,
                cost_basis=None,
                cost_basis_blank=True,
                form_8949_box="B",
            )
        ],
    )
    check = build_cost_basis_check(
        transactions=transactions,
        realized_events=realized,
        supplemental=supplemental,
        tax_year=2026,
    )
    ccc = [row for row in check.rows if row.symbol == "CCC"]
    assert len(ccc) == 1
    assert ccc[0].row_id.startswith("1099:")
    assert ccc[0].quantity == pytest.approx(6)


def test_same_day_subset_does_not_hide_an_unrelated_gap():
    csv_text = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        "08/01/2026,08/01/2026,08/02/2026,CCC,CCC Corp,Buy,4,5.00,-20.00\n"
        "08/03/2026,08/03/2026,08/04/2026,CCC,CCC Corp,Sell,6,8.00,48.00\n"
        "08/03/2026,08/04/2026,08/04/2026,CCC,CCC Corp,Sell,2,8.00,16.00\n"
    )
    _lots, transactions, _warnings, realized = parse_csv(csv_text)
    supplemental = Supplemental1099Summary(
        tax_year=2026,
        lots=[
            Form1099BLot(
                symbol="CCC",
                quantity=6,
                date_sold=date(2026, 8, 4),
                proceeds=48,
                cost_basis=None,
                cost_basis_blank=True,
                form_8949_box="B",
            )
        ],
    )
    check = build_cost_basis_check(
        transactions=transactions,
        realized_events=realized,
        supplemental=supplemental,
        tax_year=2026,
    )
    ccc = [row for row in check.rows if row.symbol == "CCC"]
    assert len(ccc) == 2
    assert any(row.row_id.startswith("1099:") and row.quantity == pytest.approx(6) for row in ccc)
    csv_rows = [row for row in ccc if row.row_id.startswith("csv:")]
    assert len(csv_rows) == 1
    assert csv_rows[0].quantity == pytest.approx(2)
    assert csv_rows[0].proceeds == pytest.approx(16)


def test_large_same_day_sale_does_not_duplicate_the_covered_remainder():
    buys = "".join(
        f"08/01/2026,08/01/2026,08/02/2026,CCC,CCC Corp,Buy,1,5.00,-5.00\n"
        for _ in range(13)
    )
    csv_text = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        + buys
        + "08/03/2026,08/03/2026,08/04/2026,CCC,CCC Corp,Sell,14,8.00,112.00\n"
    )
    _lots, transactions, _warnings, realized = parse_csv(csv_text)
    supplemental = Supplemental1099Summary(
        tax_year=2026,
        lots=[
            Form1099BLot(
                symbol="CCC",
                quantity=14,
                date_sold=date(2026, 8, 4),
                proceeds=112,
                cost_basis=None,
                cost_basis_blank=True,
                form_8949_box="B",
            )
        ],
    )
    check = build_cost_basis_check(
        transactions=transactions,
        realized_events=realized,
        supplemental=supplemental,
        tax_year=2026,
    )
    ccc = [row for row in check.rows if row.symbol == "CCC"]
    assert len(ccc) == 1
    assert ccc[0].row_id.startswith("1099:")
    assert ccc[0].quantity == pytest.approx(14)
    assert not any(row.row_id.startswith("csv:") for row in ccc)


def test_same_day_unmatched_sale_stays_flagged_beside_a_covered_remainder():
    csv_text = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        "08/01/2026,08/01/2026,08/02/2026,CCC,CCC Corp,Buy,4,5.00,-20.00\n"
        "08/03/2026,08/03/2026,08/04/2026,CCC,CCC Corp,Sell,6,8.00,48.00\n"
        "08/03/2026,08/04/2026,08/04/2026,CCC,CCC Corp,Sell,1,9.00,9.00\n"
    )
    _lots, transactions, _warnings, realized = parse_csv(csv_text)
    supplemental = Supplemental1099Summary(
        tax_year=2026,
        lots=[
            Form1099BLot(
                symbol="CCC",
                quantity=6,
                date_sold=date(2026, 8, 4),
                proceeds=48,
                cost_basis=None,
                cost_basis_blank=True,
                form_8949_box="B",
            )
        ],
    )
    check = build_cost_basis_check(
        transactions=transactions,
        realized_events=realized,
        supplemental=supplemental,
        tax_year=2026,
    )
    ccc = [row for row in check.rows if row.symbol == "CCC"]
    assert len(ccc) == 2
    assert any(row.row_id.startswith("1099:") and row.quantity == pytest.approx(6) for row in ccc)
    csv_rows = [row for row in ccc if row.row_id.startswith("csv:")]
    assert len(csv_rows) == 1
    assert csv_rows[0].quantity == pytest.approx(1)
    assert csv_rows[0].proceeds == pytest.approx(9)


def test_csv_basis_offer_requires_a_matching_sale_date():
    csv_text = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        "01/05/2026,01/05/2026,01/06/2026,DDD,DDD Corp,Buy,10,70.00,-700.00\n"
        "03/01/2026,03/01/2026,03/02/2026,DDD,DDD Corp,Sell,10,80.00,800.00\n"
    )
    _lots, transactions, _warnings, realized = parse_csv(csv_text)
    supplemental = Supplemental1099Summary(
        tax_year=2026,
        lots=[
            Form1099BLot(
                symbol="DDD",
                quantity=10,
                date_sold=date(2026, 6, 15),
                date_acquired=date(2026, 1, 6),
                proceeds=800,
                cost_basis=None,
                cost_basis_blank=True,
                form_8949_box="B",
            )
        ],
    )
    check = build_cost_basis_check(
        transactions=transactions,
        realized_events=realized,
        supplemental=supplemental,
        tax_year=2026,
    )
    ddd = next(row for row in check.rows if row.symbol == "DDD" and row.row_id.startswith("1099:"))
    assert ddd.offer_csv_basis is False
    assert ddd.csv_total_basis is None


def test_wash_flag_matches_the_csv_trade_date_when_the_1099_uses_settlement():
    amount, _permanent, ambiguous = _wash_for_row(
        symbol="EEE",
        sale_date=date(2026, 6, 16),
        settle_date=date(2026, 6, 15),
        quantity=10,
        wash_flags=[
            WashSaleFlag(
                symbol="EEE",
                sale_date=date(2026, 6, 15),
                sale_quantity=10,
                sale_loss=50,
                repurchase_date=date(2026, 6, 20),
                repurchase_quantity=10,
                disallowed_loss=50,
                adjusted_cost_basis=550,
            )
        ],
        wash_chains=[],
        lot_wash=None,
    )
    assert ambiguous is False
    assert amount == pytest.approx(50)


def test_unmatched_option_expiration_is_flagged():
    csv_text = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        "08/12/2026,08/12/2026,08/13/2026,XYZ,XYZ 12/18/2026 Call $15.00,OEXP,1,0.00,0.00\n"
    )
    _lots, transactions, _warnings, realized = parse_csv(csv_text)
    check = build_cost_basis_check(
        transactions=transactions,
        realized_events=realized,
        supplemental=None,
        tax_year=2026,
    )
    assert check.flagged_count == 1
    assert check.rows[0].symbol == "XYZ"
    assert check.rows[0].reason == "Purchase not in your CSV"


def test_snapshot_year_conflict_does_not_fail_a_saved_correction(monkeypatch):
    monkeypatch.setattr(main, "_save_history_best_effort", lambda *a, **k: True)
    body = _analyze("jor244-f1.csv").json()
    analysis_id = body["analysis_id"]
    mark_paid(analysis_id, "cs_test_conflict", "test-user-123")
    row = client.get(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-check"
    ).json()["cost_basis_check"]["rows"][0]

    def _conflict(*_a, **_k):
        raise PacketSnapshotYearConflict(analysis_id, 2025, 2026)

    monkeypatch.setattr(
        main,
        "list_packet_snapshots_for_identity",
        lambda *a, **k: (
            [{"packet_payload": {"cost_basis_check": {}}, "tax_year": 2025, "paid_at": "x"}],
            True,
        ),
    )
    monkeypatch.setattr(main, "save_packet_snapshot", _conflict)
    response = client.post(
        f"/api/portfolio/analysis/{analysis_id}/cost-basis-corrections",
        json={
            "row_id": row["row_id"],
            "kind": "manual",
            "total_basis": "40.00",
            "date_acquired": "2026-01-02",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["cost_basis_check"]["rows"][0]["column_e_basis"] == pytest.approx(40)
