"""JOR-221 locks. These numbers and statuses must stay put."""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main
from account_reconcile import build_account_reconciles
from auth import get_optional_user
from db import ActivityBookLookup
from code_w import (
    CODE_W_MAY,
    CODE_W_PERMANENT,
    CODE_W_UNREPORTED,
    code_w_line,
    needs_code_w,
    packet_code_w_lines,
)
from cross_account_wash import build_cross_account_chains
from csv_parser import RealizedEvent, parse_labeled_exports
from ledger import SAMPLE_FIXTURE_PRICES
from models import (
    AssetType,
    LotMatchReport,
    LotMatchRow,
    Supplemental1099Summary,
    TransCode,
    Transaction,
    WashSaleFlag,
)
from wash_sale import detect_wash_sales
from year_close_packet import (
    build_packet_payload,
    code_w_plain_text,
    export_realized_totals,
    get_payload,
    packet_plain_text,
    render_packet_pdf,
    same_year_compare_plain_text,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SAMPLE_CSV = REPO_ROOT / "client" / "public" / "sample-robinhood-transactions.csv"
SAMPLE_TAXABLE = REPO_ROOT / "client" / "public" / "sample-cross-account-taxable.csv"
SAMPLE_IRA = REPO_ROOT / "client" / "public" / "sample-robinhood-ira.csv"
SAMPLE_1099 = REPO_ROOT / "client" / "public" / "sample-robinhood-1099-2026.pdf"
FIXTURES = Path(__file__).parent / "fixtures"
MATRIX = json.loads(
    (FIXTURES / "wash-sale-scenario-matrix.json").read_text(encoding="utf-8")
)


def _stub_prices(monkeypatch):
    monkeypatch.setattr(
        "main.fetch_current_prices",
        lambda symbols, fb=None, allow_network=True: (
            {
                symbol.upper(): SAMPLE_FIXTURE_PRICES[symbol.upper()]
                for symbol in symbols
            },
            [],
        ),
    )
    monkeypatch.setattr(
        "main.fetch_option_prices",
        lambda labels, fb=None, allow_network=True: ({}, []),
    )
    monkeypatch.setattr("main.prepare_positions_for_ai", lambda lots: [])
    monkeypatch.setattr("main._save_history_best_effort", lambda *args, **kwargs: None)


def _analyze(files):
    main.reset_guest_analyze_quota()
    client = TestClient(main.app)
    response = client.post(
        "/api/portfolio/analyze?filing_status=single&estimated_income=75000&tax_year=2026",
        files=files,
    )
    assert response.status_code == 200, response.text
    return response.json()


def _flag_totals(flags):
    totals: dict[str, float] = {}
    for flag in flags:
        symbol = flag["symbol"]
        totals[symbol] = totals.get(symbol, 0.0) + float(flag["disallowed_loss"])
    return totals


def test_sample_stays_924_and_amd_matches_with_no_switcher(monkeypatch):
    _stub_prices(monkeypatch)
    body = _analyze(
        {
            "file": (
                "sample-robinhood-transactions.csv",
                SAMPLE_CSV.read_bytes(),
                "text/csv",
            ),
            "supplemental_1099": (
                "sample-robinhood-1099-2026.pdf",
                SAMPLE_1099.read_bytes(),
                "application/pdf",
            ),
        }
    )
    totals = _flag_totals(body["wash_sale_flags"])
    assert round(sum(totals.values()), 2) == 924
    assert totals["NVDA"] == pytest.approx(384)
    assert totals["TSLA"] == pytest.approx(240)
    assert totals["AMD"] == pytest.approx(300)
    amd = next(chain for chain in body["wash_sale_chains"] if chain["symbol"] == "AMD")
    assert amd["reconcile_status"] == "matches"
    assert "already applied" in amd["code_w_line"]
    assert CODE_W_MAY in amd["code_w_line"]
    assert body["account_reconciles"] == []


def test_sample_plus_cross_account_keeps_qqq_ira_120_permanent(monkeypatch):
    _stub_prices(monkeypatch)
    body = _analyze(
        [
            ("file", ("sample-robinhood-transactions.csv", SAMPLE_CSV.read_bytes(), "text/csv")),
            ("extra_files", ("sample-cross-account-taxable.csv", SAMPLE_TAXABLE.read_bytes(), "text/csv")),
            ("extra_files", ("sample-robinhood-ira.csv", SAMPLE_IRA.read_bytes(), "text/csv")),
            ("supplemental_1099", ("sample-robinhood-1099-2026.pdf", SAMPLE_1099.read_bytes(), "application/pdf")),
            ("account_labels", (None, "individual")),
            ("account_labels", (None, "individual")),
            ("account_labels", (None, "ira_traditional")),
        ]
    )
    totals = _flag_totals(body["wash_sale_flags"])
    assert round(sum(totals.values()), 2) == 924
    assert "QQQ" not in totals
    qqq = next(chain for chain in body["wash_sale_chains"] if chain.get("cross_account"))
    assert qqq["symbol"] == "QQQ"
    assert qqq["permanent_disallowance"] is True
    assert qqq["hops"][0]["disallowed_loss"] == pytest.approx(120)
    assert qqq["reconcile_status"] == "not_on_1099"
    assert CODE_W_UNREPORTED in qqq["code_w_line"]
    assert CODE_W_PERMANENT in qqq["code_w_line"]
    assert CODE_W_MAY in qqq["code_w_line"]
    assert body["code_w_count"] >= 1
    by_key = {row["key"]: row for row in body["account_reconciles"]}
    assert set(by_key) == {"combined", "individual", "ira_traditional"}
    assert by_key["ira_traditional"]["note"] == "IRAs don't get a 1099-B"
    assert by_key["ira_traditional"]["status"] is None
    assert by_key["individual"]["export_wash"] == pytest.approx(
        sum(totals.values())
    )


def test_free_tier_keeps_the_code_w_count_and_hides_the_rows(monkeypatch):
    monkeypatch.setattr(
        "main.fetch_current_prices",
        lambda symbols, fb=None, allow_network=True: ({}, []),
    )
    monkeypatch.setattr(
        "main.fetch_option_prices",
        lambda labels, fb=None, allow_network=True: ({}, []),
    )
    monkeypatch.setattr("main.prepare_positions_for_ai", lambda lots: [])
    monkeypatch.setattr("main._save_history_best_effort", lambda *args, **kwargs: None)
    individual = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        "01/06/2026,01/06/2026,01/08/2026,QQQ,Invesco QQQ Trust,Buy,4,500.00,-2000.00\n"
        "02/10/2026,02/10/2026,02/12/2026,QQQ,Invesco QQQ Trust,Sell,4,470.00,1880.00\n"
    )
    ira = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        "02/20/2026,02/20/2026,02/24/2026,QQQ,Invesco QQQ Trust,Buy,4,480.00,-1920.00\n"
    )
    body = _analyze(
        [
            ("file", ("individual.csv", individual.encode(), "text/csv")),
            ("extra_files", ("ira.csv", ira.encode(), "text/csv")),
            ("account_labels", (None, "individual")),
            ("account_labels", (None, "ira_traditional")),
        ]
    )
    assert body["wash_sale_chains"] == []
    assert body["code_w_count"] == 1
    assert body["cross_account_wash_count"] == 1
    ira_row = next(row for row in body["account_reconciles"] if row["kind"] == "ira")
    assert ira_row["note"] == "IRAs don't get a 1099-B"


def test_sofi_harvest_line_stays(monkeypatch):
    _stub_prices(monkeypatch)
    body = _analyze(
        {
            "file": (
                "sample-robinhood-transactions.csv",
                SAMPLE_CSV.read_bytes(),
                "text/csv",
            ),
            "supplemental_1099": (
                "sample-robinhood-1099-2026.pdf",
                SAMPLE_1099.read_bytes(),
                "application/pdf",
            ),
        }
    )
    sofi = next(row for row in body["harvest_checks"] if row["symbol"] == "SOFI")
    assert sofi["line"] == "$100 of your $100 loss may be disallowed"


def test_jor206_xle_is_50_permanent_on_5_shares_and_radar_is_0():
    taxable = (FIXTURES / "jor206-taxable.csv").read_text(encoding="utf-8")
    ira = (FIXTURES / "jor206-ira.csv").read_text(encoding="utf-8")
    _lots, transactions, errors, _realized = parse_labeled_exports(
        [(taxable, "individual"), (ira, "ira_traditional")]
    )
    assert not any("Unrecognized" in error for error in errors)
    flags = detect_wash_sales(transactions, tax_year=2026)
    assert flags == []
    assert sum(flag.disallowed_loss for flag in flags) == 0
    chains = build_cross_account_chains(transactions, flags, tax_year=2026)
    assert len(chains) == 1
    hop = chains[0].hops[0]
    assert chains[0].permanent_disallowance is True
    assert hop.disallowed_loss == pytest.approx(50)
    assert hop.replacement_buys[0].allocated_quantity == pytest.approx(5)


def test_s06_partial_close_of_the_same_lot_is_not_a_wash():
    row = next(item for item in MATRIX["rows"] if item["id"] == "S06")
    transactions = []
    for item in row["inputs"]["transactions"]:
        quantity = float(item["qty"])
        price = float(item["price"])
        code = TransCode.BUY if item["side"] == "buy" else TransCode.SELL
        signed = -1 if code == TransCode.BUY else 1
        when = datetime.strptime(item["date"], "%Y-%m-%d").date()
        transactions.append(
            Transaction(
                activity_date=when,
                process_date=when,
                settle_date=when,
                instrument=item["symbol"],
                description=item["symbol"],
                trans_code=code,
                quantity=quantity,
                price=price,
                amount=signed * quantity * price,
                asset_type=AssetType.STOCK,
                account_label=item["account_label"],
            )
        )
    flags = detect_wash_sales(transactions, tax_year=2026)
    assert flags == []
    assert build_cross_account_chains(transactions, flags, tax_year=2026) == []


def test_one_labeled_export_has_no_reconcile_rows():
    assert build_account_reconciles(["individual"], [], [], 2026, None) == []
    assert build_account_reconciles([], [], [], 2026, None) == []


def test_two_accounts_keep_cross_account_loss_out_of_the_wash_column():
    summary = Supplemental1099Summary(
        source_filename="1099.pdf",
        broker_name="Robinhood",
        tax_year=2026,
        short_term_net_gain=0,
        long_term_net_gain=0,
        short_term_wash_sale_disallowed=100,
        long_term_wash_sale_disallowed=0,
    )
    events = [
        RealizedEvent(
            sale_date=date(2026, 2, 10),
            symbol="QQQ",
            quantity=4,
            cost_basis=2000,
            sale_proceeds=1900,
            pnl=-100,
            is_long_term=False,
            account_label="individual",
        )
    ]
    flags = [
        WashSaleFlag(
            symbol="QQQ",
            sale_date=date(2026, 2, 10),
            sale_quantity=4,
            sale_loss=100,
            repurchase_date=date(2026, 2, 12),
            repurchase_quantity=4,
            disallowed_loss=100,
            adjusted_cost_basis=2000,
            account_label="individual",
        )
    ]
    rows = build_account_reconciles(
        ["individual", "ira_traditional"],
        events,
        flags,
        2026,
        summary,
    )
    by_key = {row.key: row for row in rows}
    assert by_key["individual"].status == "matches"
    assert by_key["individual"].export_wash == pytest.approx(100)
    assert by_key["ira_traditional"].note == "IRAs don't get a 1099-B"
    assert by_key["combined"].export_wash == pytest.approx(100)


def _summary(**overrides) -> Supplemental1099Summary:
    values = dict(
        source_filename="1099.pdf",
        broker_name="Robinhood",
        tax_year=2026,
        short_term_net_gain=0,
        long_term_net_gain=0,
        short_term_wash_sale_disallowed=100,
        long_term_wash_sale_disallowed=0,
    )
    values.update(overrides)
    return Supplemental1099Summary(**values)


def test_previous_year_1099_is_a_supplement_not_a_compare():
    summary = _summary(tax_year=2024)
    rows = build_account_reconciles(
        ["individual", "ira_traditional"],
        [],
        [],
        2026,
        summary,
    )
    by_key = {row.key: row for row in rows}
    assert by_key["individual"].status is None
    assert by_key["individual"].broker_wash is None
    assert "previous-year supplement" in by_key["individual"].note
    assert by_key["combined"].status is None
    assert "previous-year supplement" in by_key["combined"].note
    split = build_account_reconciles(
        ["individual", "other"],
        [],
        [],
        2026,
        summary,
    )
    split_by_key = {row.key: row for row in split}
    assert split_by_key["individual"].status == "no_1099"
    assert split_by_key["combined"].broker_wash is None
    assert "previous-year supplement" in split_by_key["combined"].note


def test_csv_only_rows_do_not_claim_the_other_account():
    report = LotMatchReport(
        matched=[
            LotMatchRow(
                status="matched",
                symbol="QQQ",
                quantity=4,
                export_trade_date=date(2026, 2, 10),
            )
        ],
        unmatched=[
            LotMatchRow(
                status="csv_only",
                symbol="AMD",
                quantity=1,
                export_trade_date=date(2026, 3, 1),
            )
        ],
    )
    events = [
        RealizedEvent(
            sale_date=date(2026, 2, 10),
            symbol="QQQ",
            quantity=4,
            cost_basis=100,
            sale_proceeds=100,
            pnl=0,
            is_long_term=False,
            account_label="individual",
        ),
        RealizedEvent(
            sale_date=date(2026, 3, 1),
            symbol="AMD",
            quantity=1,
            cost_basis=100,
            sale_proceeds=100,
            pnl=0,
            is_long_term=False,
            account_label="other",
        ),
    ]
    rows = build_account_reconciles(
        ["individual", "other"],
        events,
        [],
        2026,
        _summary(),
        lot_match_report=report,
    )
    by_key = {row.key: row for row in rows}
    assert by_key["individual"].broker_wash == pytest.approx(100)
    assert by_key["other"].status == "no_1099"
    assert by_key["other"].broker_wash is None


def _sale(label: str, pnl: float, symbol: str = "AAPL") -> RealizedEvent:
    return RealizedEvent(
        sale_date=date(2026, 3, 2),
        symbol=symbol,
        quantity=10,
        cost_basis=1000,
        sale_proceeds=1000 + pnl,
        pnl=pnl,
        is_long_term=False,
        account_label=label,
    )


def _matched(symbol: str) -> LotMatchReport:
    return LotMatchReport(
        matched=[
            LotMatchRow(
                status="matched",
                symbol=symbol,
                quantity=10,
                export_trade_date=date(2026, 3, 2),
            )
        ]
    )


def _reconcile(events, legacy, labeled=None, report=None):
    return build_account_reconciles(
        ["individual", "other"],
        events,
        [],
        2026,
        legacy,
        labeled,
        report,
    )


def _packet_for(rows, legacy):
    return build_packet_payload(
        {
            "account_reconciles": [row.model_dump() for row in rows],
            "tax_profile": {"tax_year": 2026},
            "supplemental_1099": legacy.model_dump(),
            "summary": {"realized_summary": {"net_st": 0, "net_lt": 0}},
            "wash_sale_flags": [],
        }
    )


def test_general_slot_1099_assigns_only_the_one_uncovered_account():
    legacy = _summary(short_term_net_gain=-100, short_term_wash_sale_disallowed=0)
    other_pdf = _summary(short_term_net_gain=-40, short_term_wash_sale_disallowed=0)
    rows = _reconcile(
        [_sale("individual", -100), _sale("other", -40, "SOFI")],
        legacy,
        {"other": other_pdf},
        _matched("AAPL"),
    )
    by_key = {row.key: row for row in rows}
    assert by_key["individual"].status == "matches"
    assert by_key["individual"].broker_short_term == pytest.approx(-100)
    assert by_key["individual"].form_broker_name == "Robinhood"
    assert by_key["other"].status == "matches"
    assert by_key["other"].broker_short_term == pytest.approx(-40)
    assert by_key["combined"].status == "matches"
    assert by_key["combined"].broker_short_term == pytest.approx(-140)
    payload = _packet_for(rows, legacy)
    assert payload["short_term_net_gain"] == pytest.approx(-140)
    assert payload["coverage_note"] == ""


def test_general_slot_1099_that_duplicates_a_labeled_pdf_is_dropped():
    form = _summary(short_term_net_gain=-100, short_term_wash_sale_disallowed=0)
    rows = _reconcile(
        [_sale("individual", -100), _sale("other", -200, "SOFI")],
        form,
        {"individual": form},
        _matched("AAPL"),
    )
    by_key = {row.key: row for row in rows}
    assert by_key["individual"].status == "matches"
    assert by_key["individual"].broker_short_term == pytest.approx(-100)
    assert by_key["other"].status == "no_1099"
    assert by_key["other"].broker_short_term is None
    assert by_key["other"].form_broker_name is None
    assert by_key["combined"].status is None
    assert by_key["combined"].broker_short_term is None
    assert by_key["combined"].note == _INCOMPLETE
    assert by_key["combined"].export_short_term == pytest.approx(-300)
    payload = _packet_for(rows, form)
    assert payload["short_term_net_gain"] == pytest.approx(-100)
    assert payload["coverage_note"] == _INCOMPLETE
    assert "other" not in {row["key"] for row in payload["account_compares"]}


def test_ambiguous_general_slot_1099_stays_unassigned():
    legacy = _summary(short_term_net_gain=-100, short_term_wash_sale_disallowed=0)
    report = LotMatchReport(
        matched=[
            LotMatchRow(
                status="matched",
                symbol="AAPL",
                quantity=10,
                export_trade_date=date(2026, 3, 2),
            ),
            LotMatchRow(
                status="matched",
                symbol="SOFI",
                quantity=10,
                export_trade_date=date(2026, 3, 2),
            ),
        ]
    )
    rows = _reconcile(
        [_sale("individual", -100), _sale("other", -50, "SOFI")],
        legacy,
        None,
        report,
    )
    by_key = {row.key: row for row in rows}
    assert by_key["individual"].status == "no_1099"
    assert by_key["individual"].broker_short_term is None
    assert by_key["other"].status == "no_1099"
    assert by_key["other"].broker_short_term is None
    assert by_key["combined"].broker_short_term == pytest.approx(-100)
    assert by_key["combined"].export_short_term == pytest.approx(-150)
    assert by_key["combined"].status == "gap"
    payload = _packet_for(rows, legacy)
    assert payload["account_compares"] == []
    assert payload["short_term_net_gain"] == pytest.approx(-100)


def test_same_1099_uploaded_twice_is_not_applied_to_the_other_account():
    """Individual's PDF in both slots must not score Other's same-day sale."""
    form = _summary(short_term_net_gain=-100, short_term_wash_sale_disallowed=0)
    rows = _reconcile(
        [_sale("individual", -100), _sale("other", -200)],
        form,
        {"individual": form},
        _matched("AAPL"),
    )
    by_key = {row.key: row for row in rows}
    assert by_key["individual"].status == "matches"
    assert by_key["individual"].broker_short_term == pytest.approx(-100)
    assert by_key["individual"].form_broker_name == "Robinhood"
    assert by_key["other"].status == "no_1099"
    assert by_key["other"].broker_short_term is None
    assert by_key["other"].form_broker_name is None
    assert by_key["combined"].status is None
    assert by_key["combined"].broker_short_term is None
    assert by_key["combined"].note == _INCOMPLETE
    assert by_key["combined"].export_short_term == pytest.approx(-300)
    payload = _packet_for(rows, form)
    assert payload["short_term_net_gain"] == pytest.approx(-100)
    assert payload["coverage_note"] == _INCOMPLETE
    assert {row["key"] for row in payload["account_compares"]} == {"individual"}
    text = packet_plain_text(payload)
    assert "Not every taxable account" in text
    assert "Short-term proceeds, listed accounts only:" in text
    assert "Short-term proceeds:" not in text


def test_legacy_pdf_is_not_copied_onto_a_leftover_account():
    rows = build_account_reconciles(
        ["individual", "other"],
        [],
        [],
        2026,
        _summary(short_term_wash_sale_disallowed=300),
        {"individual": _summary(short_term_wash_sale_disallowed=100)},
    )
    by_key = {row.key: row for row in rows}
    assert by_key["individual"].broker_wash == pytest.approx(100)
    assert by_key["other"].status == "no_1099"
    assert by_key["combined"].status is None
    assert by_key["combined"].broker_wash is None
    assert "not scored" in by_key["combined"].note


def test_code_w_follows_the_1099_wash_amount():
    exact = {
        "reconcile_status": "matches",
        "hops": [{"form_1099_wash": 100, "disallowed_loss": 100}],
    }
    assert needs_code_w(exact) is False
    assert "already applied" in code_w_line(exact)
    only_on_1099 = {"reconcile_status": "on_1099_only", "hops": []}
    assert needs_code_w(only_on_1099) is False
    assert "already applied" in code_w_line(only_on_1099)

    zero = {
        "reconcile_status": "differs",
        "hops": [{"form_1099_wash": 0, "disallowed_loss": 100}],
    }
    zero_line = code_w_line(zero)
    assert needs_code_w(zero) is True
    assert "The 1099 shows $0.00 of this $100.00 disallowance." in zero_line
    assert "unreported remainder, $100.00" in zero_line
    assert "already applied" not in zero_line

    partial = {
        "reconcile_status": "differs",
        "hops": [{"form_1099_wash": 40, "disallowed_loss": 100}],
    }
    partial_line = code_w_line(partial)
    assert needs_code_w(partial) is True
    assert "The 1099 shows $40.00 of this $100.00 disallowance." in partial_line
    assert "unreported remainder, $60.00" in partial_line
    assert "already applied" not in partial_line


def test_packet_line_omits_disallowed_when_the_amount_is_missing():
    lines = packet_code_w_lines(
        [
            {
                "symbol": "QQQ",
                "reconcile_status": "not_on_1099",
                "hops": [
                    {
                        "sale_date": "2026-02-10",
                        "account_name": "Individual",
                    }
                ],
            }
        ]
    )
    assert lines[0].startswith("QQQ 2026-02-10 (Individual).")
    assert " (Individual) disallowed" not in lines[0]


def test_account_1099_warning_names_the_account():
    summary, warning = main._summary_from_pdf_bytes(
        b"not a pdf",
        "form.pdf",
        set(),
        2026,
        "individual",
    )
    assert summary is None
    assert warning is not None
    assert warning.startswith("1099-B PDF for Individual ")
    assert "Supplemental" not in warning


def _wash_flag(label: str) -> WashSaleFlag:
    return WashSaleFlag(
        symbol="AMD",
        sale_date=date(2026, 4, 1),
        sale_quantity=10,
        sale_loss=100,
        repurchase_date=date(2026, 4, 2),
        repurchase_quantity=10,
        disallowed_loss=100,
        adjusted_cost_basis=0,
        account_label=label,
    )


def test_combined_is_not_scored_when_a_taxable_account_has_no_1099():
    rows = build_account_reconciles(
        ["individual", "other"],
        [],
        [_wash_flag("individual"), _wash_flag("other")],
        2026,
        None,
        {"individual": _summary()},
    )
    by_key = {row.key: row for row in rows}
    assert by_key["individual"].broker_wash == pytest.approx(100)
    assert by_key["other"].status == "no_1099"
    assert by_key["combined"].status is None
    assert by_key["combined"].broker_wash is None
    assert "not scored" in by_key["combined"].note


def test_incomplete_1099_compare_is_not_code_w():
    chain = {
        "reconcile_status": "not_compared",
        "hops": [
            {
                "reconcile_status": "not_compared",
                "not_compared_reason": "no_1099",
            }
        ],
    }
    assert needs_code_w(chain) is False
    assert code_w_line(chain) == ""


def test_account_1099_does_not_replace_the_csv_name(monkeypatch):
    _stub_prices(monkeypatch)
    seen: dict[str, str] = {}

    def capture(_user_id, name, _summary, _result):
        seen["name"] = name
        return False

    monkeypatch.setattr("main._save_history_best_effort", capture)
    captured: dict[str, object] = {}
    real_build = main.build_wash_sale_chains

    def spy_build(**kwargs):
        captured["supplemental"] = kwargs.get("supplemental")
        return real_build(**kwargs)

    monkeypatch.setattr("main.build_wash_sale_chains", spy_build)
    _analyze(
        [
            ("file", ("book.csv", SAMPLE_CSV.read_bytes(), "text/csv")),
            ("extra_files", ("ira.csv", SAMPLE_IRA.read_bytes(), "text/csv")),
            ("account_labels", (None, "individual")),
            ("account_labels", (None, "ira_traditional")),
            (
                "account_1099s",
                ("form-1099.pdf", SAMPLE_1099.read_bytes(), "application/pdf"),
            ),
            ("account_1099_labels", (None, "individual")),
        ]
    )
    assert seen["name"] == "book.csv"
    supplemental = captured["supplemental"]
    assert supplemental is not None
    assert supplemental.tax_year == 2026


_OTHER_WASH = b"""Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount
03/02/2026,03/02/2026,03/04/2026,SOFI,SoFi,Buy,10,20.00,-200.00
04/01/2026,04/01/2026,04/03/2026,SOFI,SoFi,Sell,10,10.00,100.00
04/02/2026,04/02/2026,04/04/2026,SOFI,SoFi,Buy,10,10.00,-100.00
"""


def test_partial_account_1099_does_not_call_the_other_book_unreported(monkeypatch):
    _stub_prices(monkeypatch)
    built: list = []
    real_build = main.build_wash_sale_chains

    def spy_build(**kwargs):
        chains = real_build(**kwargs)
        built.extend(chains)
        return chains

    monkeypatch.setattr("main.build_wash_sale_chains", spy_build)
    body = _analyze(
        [
            ("file", ("book.csv", SAMPLE_CSV.read_bytes(), "text/csv")),
            ("extra_files", ("other.csv", _OTHER_WASH, "text/csv")),
            ("account_labels", (None, "individual")),
            ("account_labels", (None, "other")),
            (
                "account_1099s",
                ("form-1099.pdf", SAMPLE_1099.read_bytes(), "application/pdf"),
            ),
            ("account_1099_labels", (None, "individual")),
        ]
    )
    sofi = [chain for chain in built if chain.symbol == "SOFI"]
    amd = [chain for chain in built if chain.symbol == "AMD"]
    assert sofi
    assert all(chain.reconcile_status != "not_on_1099" for chain in sofi)
    assert all(needs_code_w(chain) is False for chain in sofi)
    assert any(chain.reconcile_status == "matches" for chain in amd)
    report = body["lot_match_report"]
    assert report is not None
    assert (
        report["matched_count"] + report["gap_count"] + report["unmatched_count"]
    ) >= 1
    listed = report["matched"] + report["gap"] + report["unmatched"]
    assert all(row.get("symbol") != "SOFI" for row in listed)


def _books_with_both_1099s(supplemental_name: str):
    return [
        ("file", ("book.csv", SAMPLE_CSV.read_bytes(), "text/csv")),
        ("extra_files", ("other.csv", _OTHER_WASH, "text/csv")),
        ("account_labels", (None, "individual")),
        ("account_labels", (None, "other")),
        (
            "supplemental_1099",
            (supplemental_name, SAMPLE_1099.read_bytes(), "application/pdf"),
        ),
        (
            "account_1099s",
            ("form-1099.pdf", SAMPLE_1099.read_bytes(), "application/pdf"),
        ),
        ("account_1099_labels", (None, "individual")),
    ]


def _chains_for(monkeypatch, files, build):
    built: list = []

    def spy_build(**kwargs):
        chains = build(**kwargs)
        built.extend(chains)
        return chains

    monkeypatch.setattr("main.build_wash_sale_chains", spy_build)
    body = _analyze(files)
    return body, built


def test_labeled_1099_is_not_overridden_by_a_single_1099(monkeypatch):
    """A single 1099 must not replace labeled PDFs during wash matching."""
    _stub_prices(monkeypatch)
    real_parse = main._parse_supplemental_1099_summary

    def parse_prior_name(data, filename, symbols, expected_previous_year):
        summary = real_parse(data, filename, symbols, expected_previous_year)
        if str(filename or "").startswith("prior-"):
            return summary.model_copy(update={"tax_year": 2025})
        return summary

    monkeypatch.setattr("main._parse_supplemental_1099_summary", parse_prior_name)
    build = main.build_wash_sale_chains

    def assert_individual_keeps_its_pdf(body, built):
        sofi = [chain for chain in built if chain.symbol == "SOFI"]
        amd = [chain for chain in built if chain.symbol == "AMD"]
        assert sofi
        assert all(chain.reconcile_status != "not_on_1099" for chain in sofi)
        assert all(needs_code_w(chain) is False for chain in sofi)
        assert any(chain.reconcile_status == "matches" for chain in amd)
        by_key = {row["key"]: row for row in body["account_reconciles"]}
        assert by_key["individual"]["broker_wash"] is not None
        assert by_key["other"]["status"] == "no_1099"

    current_body, current_built = _chains_for(
        monkeypatch,
        _books_with_both_1099s("form-1099.pdf"),
        build,
    )
    assert_individual_keeps_its_pdf(current_body, current_built)

    prior_body, prior_built = _chains_for(
        monkeypatch,
        _books_with_both_1099s("prior-1099.pdf"),
        build,
    )
    assert_individual_keeps_its_pdf(prior_body, prior_built)
    assert all(
        chain.reconcile_status != "not_compared"
        for chain in prior_built
        if chain.symbol == "AMD"
    )


_HOOD_WASH = b"""Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount
03/02/2026,03/02/2026,03/04/2026,HOOD,Robinhood Markets,Buy,10,40.00,-400.00
04/01/2026,04/01/2026,04/03/2026,HOOD,Robinhood Markets,Sell,10,30.00,300.00
04/02/2026,04/02/2026,04/04/2026,HOOD,Robinhood Markets,Buy,10,30.00,-300.00
"""


def test_unmapped_single_1099_still_covers_the_book(monkeypatch):
    """Off-year labeled PDFs must not drop a same-year single 1099."""
    _stub_prices(monkeypatch)
    monkeypatch.setattr(
        "main.fetch_current_prices",
        lambda symbols, fb=None, allow_network=True: (
            {
                symbol.upper(): SAMPLE_FIXTURE_PRICES.get(symbol.upper(), 10.0)
                for symbol in symbols
            },
            [],
        ),
    )
    real_parse = main._parse_supplemental_1099_summary

    def parse_prior_name(data, filename, symbols, expected_previous_year):
        summary = real_parse(data, filename, symbols, expected_previous_year)
        if str(filename or "").startswith("prior-"):
            return summary.model_copy(update={"tax_year": 2025})
        return summary

    monkeypatch.setattr("main._parse_supplemental_1099_summary", parse_prior_name)
    body, built = _chains_for(
        monkeypatch,
        [
            ("file", ("book.csv", _OTHER_WASH, "text/csv")),
            ("extra_files", ("other.csv", _HOOD_WASH, "text/csv")),
            ("account_labels", (None, "individual")),
            ("account_labels", (None, "other")),
            (
                "supplemental_1099",
                ("current-1099.pdf", SAMPLE_1099.read_bytes(), "application/pdf"),
            ),
            (
                "account_1099s",
                ("prior-1099.pdf", SAMPLE_1099.read_bytes(), "application/pdf"),
            ),
            ("account_1099_labels", (None, "individual")),
        ],
        main.build_wash_sale_chains,
    )
    sofi = [chain for chain in built if chain.symbol == "SOFI"]
    assert sofi
    assert all(chain.reconcile_status == "not_on_1099" for chain in sofi)
    assert body["lot_match_report"] is not None
    by_key = {row["key"]: row for row in body["account_reconciles"]}
    assert by_key["combined"]["form_broker_name"] == "Robinhood"
    assert by_key["combined"]["form_tax_year"] == 2026
    assert by_key["individual"]["form_broker_name"] is None
    assert by_key["other"]["form_broker_name"] is None


def test_packet_prints_a_per_account_only_1099(monkeypatch):
    _stub_prices(monkeypatch)
    body = _analyze(
        [
            ("file", ("book.csv", SAMPLE_CSV.read_bytes(), "text/csv")),
            ("extra_files", ("other.csv", _OTHER_WASH, "text/csv")),
            ("account_labels", (None, "individual")),
            ("account_labels", (None, "other")),
            (
                "account_1099s",
                ("form-1099.pdf", SAMPLE_1099.read_bytes(), "application/pdf"),
            ),
            ("account_1099_labels", (None, "individual")),
            (
                "account_1099s",
                ("other-1099.pdf", SAMPLE_1099.read_bytes(), "application/pdf"),
            ),
            ("account_1099_labels", (None, "other")),
        ]
    )
    assert body["supplemental_1099"]["tax_year"] == 2026
    payload = build_packet_payload(body)
    text = packet_plain_text(payload)
    assert "No supplemental 1099 was applied" not in text
    assert "Individual:" in text
    assert "Other/agentic:" in text
    assert payload["form_1099_applied"] is True
    assert payload["same_year_compare"] is True
    assert payload["wash_sale_disallowed_1099"] > 0
    compare = same_year_compare_plain_text(payload)
    assert "Individual:" in compare
    assert "Other/agentic:" in compare
    assert b"No supplemental 1099 was applied" not in render_packet_pdf(payload)


_IRA_WASH = b"""Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount
02/02/2026,02/02/2026,02/04/2026,QQQ,Invesco QQQ Trust,Buy,4,480.00,-1920.00
03/02/2026,03/02/2026,03/04/2026,QQQ,Invesco QQQ Trust,Sell,4,450.00,1800.00
03/03/2026,03/03/2026,03/05/2026,QQQ,Invesco QQQ Trust,Buy,4,450.00,-1800.00
"""
_INCOMPLETE = (
    "Not every taxable account has a 1099 for this year, so Combined is not scored."
)


def _two_taxable_uploads():
    return [
        ("file", ("book.csv", SAMPLE_CSV.read_bytes(), "text/csv")),
        ("extra_files", ("other.csv", _OTHER_WASH, "text/csv")),
        ("account_labels", (None, "individual")),
        ("account_labels", (None, "other")),
    ]


def _pdf(name, label):
    return [
        ("account_1099s", (name, SAMPLE_1099.read_bytes(), "application/pdf")),
        ("account_1099_labels", (None, label)),
    ]


def _rows_by_key(body):
    return {row["key"]: row for row in body["account_reconciles"]}


def _force_prior_filename(monkeypatch):
    real_parse = main._parse_supplemental_1099_summary

    def parse_prior_name(data, filename, symbols, expected_previous_year):
        summary = real_parse(data, filename, symbols, expected_previous_year)
        if str(filename or "").startswith("prior-"):
            return summary.model_copy(update={"tax_year": 2025})
        return summary

    monkeypatch.setattr("main._parse_supplemental_1099_summary", parse_prior_name)


def test_packet_partial_coverage_uses_the_covered_1099(monkeypatch):
    _stub_prices(monkeypatch)
    body = _analyze(_two_taxable_uploads() + _pdf("form-1099.pdf", "individual"))
    individual = _rows_by_key(body)["individual"]
    payload = build_packet_payload(body)
    text = packet_plain_text(payload)
    assert individual["broker_short_term_proceeds"] > 0
    assert payload["short_term_proceeds"] == pytest.approx(
        individual["broker_short_term_proceeds"]
    )
    assert payload["long_term_proceeds"] == pytest.approx(
        individual["broker_long_term_proceeds"]
    )
    assert payload["short_term_wash_sale_disallowed"] == pytest.approx(
        individual["broker_short_term_wash"]
    )
    assert payload["long_term_wash_sale_disallowed"] == pytest.approx(
        individual["broker_long_term_wash"]
    )
    assert (
        payload["short_term_wash_sale_disallowed"]
        + payload["long_term_wash_sale_disallowed"]
        > 0
    )
    assert payload["export_short_term_net"] == pytest.approx(
        individual["export_short_term"]
    )
    assert payload["export_wash_sale_disallowed"] == pytest.approx(
        individual["export_wash"]
    )
    assert _INCOMPLETE in text
    assert "Short-term proceeds, listed accounts only:" in text
    assert "Long-term proceeds, listed accounts only:" in text
    assert "Short-term proceeds:" not in text
    assert "Wash-sale disallowed (1099), listed accounts only:" in text
    assert "Wash-sale disallowed (1099):" not in text
    assert _INCOMPLETE in same_year_compare_plain_text(payload)
    assert "Individual:" in text
    assert "Other/agentic:" not in text
    pdf = render_packet_pdf(payload)
    assert b"Not every taxable account has a 1099" in pdf
    assert b"Short-term proceeds, listed accounts only:" in pdf
    assert b"Wash-sale disallowed \\(1099\\), listed accounts only:" in pdf
    assert b"Wash-sale disallowed \\(1099\\):" not in pdf


def test_packet_export_excludes_ira_loss(monkeypatch):
    _stub_prices(monkeypatch)
    body = _analyze(
        [
            ("file", ("book.csv", SAMPLE_CSV.read_bytes(), "text/csv")),
            ("extra_files", ("other.csv", _OTHER_WASH, "text/csv")),
            ("extra_files", ("ira.csv", _IRA_WASH, "text/csv")),
            ("account_labels", (None, "individual")),
            ("account_labels", (None, "other")),
            ("account_labels", (None, "ira_traditional")),
            *_pdf("form-1099.pdf", "individual"),
            *_pdf("other-1099.pdf", "other"),
        ]
    )
    taxable = [
        row for row in body["account_reconciles"] if row["kind"] == "taxable"
    ]
    assert len(taxable) == 2
    assert all(row["broker_wash"] is not None for row in taxable)
    payload = build_packet_payload(body)
    assert payload["export_short_term_net"] == pytest.approx(
        sum(row["export_short_term"] for row in taxable)
    )
    assert payload["export_long_term_net"] == pytest.approx(
        sum(row["export_long_term"] for row in taxable)
    )
    assert payload["export_wash_sale_disallowed"] == pytest.approx(
        sum(row["export_wash"] for row in taxable)
    )
    combined = next(
        row for row in body["account_reconciles"] if row["kind"] == "combined"
    )
    assert payload["export_short_term_net"] == pytest.approx(
        combined["export_short_term"]
    )
    ira_lot = next(
        lot
        for lot in body["tax_lots"]
        if lot.get("account_label") == "ira_traditional" and lot.get("symbol") == "QQQ"
    )
    assert ira_lot["quantity"] == pytest.approx(4)
    # The IRA sale is outside the dashboard total. Moving the whole-book
    # figure must not move the packet.
    body["summary"]["realized_summary"]["net_st"] -= 120
    shifted = build_packet_payload(body)
    assert shifted["export_short_term_net"] == pytest.approx(
        payload["export_short_term_net"]
    )
    assert export_realized_totals(body)["short_term_net"] != pytest.approx(
        shifted["export_short_term_net"]
    )


def test_packet_prior_year_single_keeps_the_current_compare(monkeypatch):
    _stub_prices(monkeypatch)
    _force_prior_filename(monkeypatch)
    body = _analyze(
        _two_taxable_uploads()
        + [
            (
                "supplemental_1099",
                ("prior-1099.pdf", SAMPLE_1099.read_bytes(), "application/pdf"),
            ),
        ]
        + _pdf("form-1099.pdf", "individual")
        + _pdf("other-1099.pdf", "other")
    )
    rows = _rows_by_key(body)
    payload = build_packet_payload(body)
    text = packet_plain_text(payload)
    covered = (
        rows["individual"]["broker_short_term_proceeds"]
        + rows["other"]["broker_short_term_proceeds"]
    )
    assert payload["form_1099_tax_year"] == 2026
    assert payload["same_year_compare"] is True
    assert payload["short_term_proceeds"] == pytest.approx(covered)
    assert payload["short_term_proceeds"] > body["supplemental_1099"]["short_term_proceeds"]
    assert "1099 tax year: 2026" in text
    assert "previous-year supplement" in text


def test_packet_same_year_single_does_not_cover_the_other_account(monkeypatch):
    _stub_prices(monkeypatch)
    body = _analyze(
        _two_taxable_uploads()
        + [
            (
                "supplemental_1099",
                ("current-1099.pdf", SAMPLE_1099.read_bytes(), "application/pdf"),
            ),
        ]
        + _pdf("other-1099.pdf", "other")
    )
    rows = _rows_by_key(body)
    assert rows["individual"]["broker_wash"] is not None
    assert rows["other"]["broker_wash"] is not None
    payload = build_packet_payload(body)
    covered = (
        rows["individual"]["broker_short_term_proceeds"]
        + rows["other"]["broker_short_term_proceeds"]
    )
    assert payload["short_term_proceeds"] == pytest.approx(covered)
    assert payload["short_term_proceeds"] == pytest.approx(
        body["supplemental_1099"]["short_term_proceeds"] * 2
    )
    assert payload["export_short_term_net"] == pytest.approx(
        rows["individual"]["export_short_term"] + rows["other"]["export_short_term"]
    )
    assert payload["export_long_term_net"] == pytest.approx(
        rows["individual"]["export_long_term"] + rows["other"]["export_long_term"]
    )
    assert payload["form_1099_tax_year"] == 2026
    assert payload["same_year_compare"] is True
    assert "previous-year supplement" not in packet_plain_text(payload)


def test_more_than_six_account_1099s_is_rejected(monkeypatch):
    _stub_prices(monkeypatch)
    main.reset_guest_analyze_quota()
    client = TestClient(main.app)
    files = [
        ("file", ("book.csv", b"symbol,quantity\nAMD,1\n", "text/csv")),
    ]
    for index in range(7):
        files.append(
            (
                "account_1099s",
                (f"form-{index}.pdf", b"%PDF-1.4", "application/pdf"),
            )
        )
        files.append(("account_1099_labels", (None, "individual")))
    response = client.post("/api/portfolio/analyze?tax_year=2026", files=files)
    assert response.status_code == 400
    assert "6" in response.text


def test_packet_includes_code_w_rows_and_skips_an_empty_book():
    chain = {
        "symbol": "QQQ",
        "cross_account": True,
        "permanent_disallowance": True,
        "reconcile_status": "not_on_1099",
        "hops": [
            {
                "sale_date": "2026-02-10",
                "account_name": "Individual",
                "disallowed_loss": 120,
            }
        ],
    }
    text = code_w_plain_text({"wash_sale_chains": [chain]})
    assert text.startswith("Form 8949 code W")
    assert "code W" in text
    assert CODE_W_MAY in text
    pdf = render_packet_pdf({"wash_sale_chains": [chain]})
    assert b"Form 8949 code W" in pdf
    assert packet_code_w_lines([]) == []
    assert b"Form 8949 code W" not in render_packet_pdf({})


_INDIVIDUAL_WASH = b"""Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount
01/05/2026,01/05/2026,01/07/2026,AMD,AMD,Buy,10,100.00,-1000.00
02/02/2026,02/02/2026,02/04/2026,AMD,AMD,Sell,10,50.00,500.00
02/10/2026,02/10/2026,02/12/2026,AMD,AMD,Buy,10,55.00,-550.00
"""


def test_saved_other_account_is_not_checked_against_the_new_1099(monkeypatch):
    """A saved Other book stays its own uncovered tab when this upload is Individual+IRA."""
    _stub_prices(monkeypatch)
    _lots, saved, errors, _events = parse_labeled_exports(
        [(_OTHER_WASH.decode(), "other")]
    )
    assert not errors and saved
    book = {
        "filename": "saved-other.csv",
        "transactions": [txn.model_dump(mode="json") for txn in saved],
    }
    monkeypatch.setattr(
        "main.load_activity_book_for_merge",
        lambda *args, **kwargs: ActivityBookLookup(book=book, ok=True),
    )
    monkeypatch.setattr(
        "main.upsert_activity_book",
        lambda *args, **kwargs: {"ok": True},
    )
    monkeypatch.setattr(
        "main.lookup_packet_grant_for_tax_year",
        lambda *args, **kwargs: (None, True),
    )
    monkeypatch.setattr(
        "main.lookup_packet_entitlement_for_tax_year",
        lambda *args, **kwargs: (None, True),
    )
    packet = {}

    def capture_snapshot(analysis_id, user_id, tax_year, packet_payload, **kwargs):
        packet["payload"] = packet_payload
        return {"analysis_id": analysis_id}

    monkeypatch.setattr("main.save_packet_snapshot", capture_snapshot)
    monkeypatch.setitem(
        main.app.dependency_overrides,
        get_optional_user,
        lambda: "user-saved-other",
    )
    body = _analyze(
        [
            ("file", ("book-2026.csv", _INDIVIDUAL_WASH, "text/csv")),
            ("extra_files", ("ira.csv", SAMPLE_IRA.read_bytes(), "text/csv")),
            ("account_labels", (None, "individual")),
            ("account_labels", (None, "ira_traditional")),
            (
                "account_1099s",
                ("form-1099.pdf", SAMPLE_1099.read_bytes(), "application/pdf"),
            ),
            ("account_1099_labels", (None, "individual")),
        ]
    )
    by_key = {row["key"]: row for row in body["account_reconciles"]}
    assert set(by_key) == {"combined", "individual", "other", "ira_traditional"}
    assert by_key["other"]["kind"] == "taxable"
    assert by_key["other"]["status"] == "no_1099"
    assert by_key["other"]["broker_wash"] is None
    assert by_key["combined"]["status"] is None
    assert by_key["combined"]["note"] == _INCOMPLETE
    assert by_key["ira_traditional"]["note"] == "IRAs don't get a 1099-B"
    sofi = [
        flag for flag in body["wash_sale_flags"] if flag["symbol"] == "SOFI"
    ]
    assert sofi
    assert all(flag.get("account_label") == "other" for flag in sofi)
    assert body["wash_sale_chains"] == []
    # Individual's AMD sale is the only code W. Other's SOFI wash is not compared.
    assert body["code_w_count"] == 1

    payload = packet["payload"]
    sofi_chains = [
        chain
        for chain in payload["wash_sale_chains"]
        if chain.get("symbol") == "SOFI"
    ]
    assert sofi_chains
    assert all(chain["reconcile_status"] == "not_compared" for chain in sofi_chains)
    assert all(not needs_code_w(chain) for chain in sofi_chains)
    assert all(not chain.get("code_w_line") for chain in sofi_chains)
    assert payload["coverage_note"] == _INCOMPLETE
    text = packet_plain_text(payload)
    assert _INCOMPLETE in text
    assert "Short-term proceeds, listed accounts only:" in text
    assert "Short-term proceeds:" not in text
    assert _INCOMPLETE in same_year_compare_plain_text(payload)
    compared = {row["key"] for row in payload["account_compares"]}
    assert "other" not in compared
    assert "individual" in compared
    code_page = code_w_plain_text(payload)
    assert "SOFI" not in code_page
    assert "Other" not in code_page
    pdf = render_packet_pdf(payload)
    assert _INCOMPLETE.encode() in pdf
    assert b"SOFI" not in pdf.split(b"Form 8949 code W")[-1]


def _text_pdf(text: str) -> bytes:
    lines = text.split("\n")
    commands = ["BT", "/F1 10 Tf", "36 760 Td"]
    for index, line in enumerate(lines):
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        if index:
            commands.append("0 -14 Td")
        commands.append(f"({escaped}) Tj")
    commands.append("ET")
    stream = "\n".join(commands).encode("latin-1")
    bodies = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>"
        ),
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(bodies, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(bodies) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer << /Size {len(bodies) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


def _form_1099(symbol: str, proceeds: str, cost: str, wash: str, net: str) -> bytes:
    return _text_pdf(
        "\n".join(
            [
                "Enclosed is your 2026 Consolidated Tax Statement",
                "Robinhood",
                f"Total Short-term {proceeds} {cost} 0.00 {wash} {net}",
                "Total Long-term 0.00 0.00 0.00 0.00 0.00",
                (
                    f"{symbol} 10 sh sold 03/02/2026 settled 03/04/2026 "
                    f"proceeds {proceeds} cost {cost} wash {wash}"
                ),
            ]
        )
    )


_AAPL_BOOK = b"""Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount
03/02/2026,03/02/2026,03/04/2026,AAPL,Apple,Buy,10,100.00,-1000.00
03/02/2026,03/02/2026,03/04/2026,AAPL,Apple,Sell,10,90.00,900.00
"""

_SOFI_BOOK = b"""Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount
03/02/2026,03/02/2026,03/04/2026,SOFI,SoFi,Buy,10,100.00,-1000.00
03/02/2026,03/02/2026,03/04/2026,SOFI,SoFi,Sell,10,96.00,960.00
"""


def test_leftover_general_1099_stays_on_the_packet_proceeds_line(monkeypatch):
    """Other's own PDF plus Individual's general-slot 1099 is $1,860, not $960."""
    _stub_prices(monkeypatch)
    monkeypatch.delenv("SEASON_UNLOCK", raising=False)
    body = _analyze(
        [
            ("file", ("individual.csv", _AAPL_BOOK, "text/csv")),
            ("extra_files", ("other.csv", _SOFI_BOOK, "text/csv")),
            ("account_labels", (None, "individual")),
            ("account_labels", (None, "other")),
            (
                "supplemental_1099",
                ("individual-1099.pdf", _form_1099("AAPL", "900.00", "1,000.00", "0.00", "(100.00)"), "application/pdf"),
            ),
            (
                "account_1099s",
                ("other-1099.pdf", _form_1099("SOFI", "960.00", "1,000.00", "0.00", "(40.00)"), "application/pdf"),
            ),
            ("account_1099_labels", (None, "other")),
        ]
    )
    rows = _rows_by_key(body)
    assert rows["individual"]["status"] == "matches"
    assert rows["individual"]["broker_short_term"] == pytest.approx(-100)
    assert rows["other"]["status"] == "matches"
    assert rows["other"]["broker_short_term"] == pytest.approx(-40)
    assert rows["combined"]["status"] == "matches"
    assert rows["combined"]["broker_short_term"] == pytest.approx(-140)
    assert rows["combined"]["note"] == ""
    payload = build_packet_payload(body)
    text = packet_plain_text(payload)
    assert "Short-term proceeds: $1,860.00" in text
    assert "Short-term proceeds: $960.00" not in text
    assert "listed accounts only" not in text
    assert "Wash-sale disallowed (1099):" in text
    assert "Wash-sale disallowed (1099), listed accounts only" not in text
    assert "Individual:" in text
    assert "Other/agentic:" in text
    pdf = render_packet_pdf(payload)
    assert b"Short-term proceeds: $1,860.00" in pdf
    assert b"Wash-sale disallowed \\(1099\\):" in pdf
    assert b"Wash-sale disallowed \\(1099\\), listed accounts only" not in pdf


def test_sample_plus_account_pdf_does_not_return_paid_detail(monkeypatch):
    """A free user who adds their own account 1099 is not the in-app sample."""
    _stub_prices(monkeypatch)
    monkeypatch.delenv("SEASON_UNLOCK", raising=False)
    # A signed-in user stores chains on the durable snapshot, not this payload.
    previous_user = main.app.dependency_overrides.get(get_optional_user)
    main.app.dependency_overrides[get_optional_user] = lambda: None
    try:
        account_pdf = _text_pdf(
            "\n".join(
                [
                    "Enclosed is your 2026 Consolidated Tax Statement",
                    "Robinhood",
                    "Total Short-term 1,200.00 1,500.00 0.00 111.00 (189.00)",
                    "Total Long-term 0.00 0.00 0.00 0.00 0.00",
                    (
                        "AMD 10 sh sold 07/15/2026 settled 07/17/2026 "
                        "proceeds 1,200.00 cost 1,500.00 wash 111.00"
                    ),
                ]
            )
        )
        main.reset_guest_analyze_quota()
        client = TestClient(main.app)
        response = client.post(
            "/api/portfolio/analyze?filing_status=single&estimated_income=75000&tax_year=2026",
            files=[
                ("file", ("sample-robinhood-transactions.csv", SAMPLE_CSV.read_bytes(), "text/csv")),
                ("account_labels", (None, "individual")),
                (
                    "supplemental_1099",
                    ("sample-robinhood-1099-2026.pdf", SAMPLE_1099.read_bytes(), "application/pdf"),
                ),
                ("account_1099s", ("account-1099.pdf", account_pdf, "application/pdf")),
                ("account_1099_labels", (None, "individual")),
            ],
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["sample_run"] is False
        assert body["packet_unlocked"] is False
        report = body["lot_match_report"]
        assert report["matched"] == []
        assert report["gap"] == []
        assert report["unmatched"] == []
        assert (
            report["matched_count"] + report["gap_count"] + report["unmatched_count"]
            >= 1
        )
        assert body["wash_sale_chains"] == []
        assert (body.get("supplemental_1099") or {}).get("lots") == []
        assert "The 1099 shows $111.00" not in response.text
        assert "form_1099_wash" not in response.text
        stored = get_payload(body["analysis_id"])
        assert stored is not None
        amd = next(
            chain
            for chain in stored["wash_sale_chains"]
            if chain.get("symbol") == "AMD"
        )
        assert amd["hops"][0]["form_1099_wash"] == pytest.approx(111)
        assert "The 1099 shows $111.00" in amd["code_w_line"]
    finally:
        if previous_user is None:
            main.app.dependency_overrides.pop(get_optional_user, None)
        else:
            main.app.dependency_overrides[get_optional_user] = previous_user
