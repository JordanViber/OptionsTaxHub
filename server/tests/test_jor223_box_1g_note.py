"""Box 1g note when no 1099 was uploaded.

The no_1099 reason is also used when a 1099 exists but was not compared.
Only the no-upload state changes copy. Code W stays off for that wash.
"""

from __future__ import annotations

import os
import sys
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from code_w import annotate_code_w, code_w_line, needs_code_w
from models import (
    AssetType,
    LotMatchReport,
    LotMatchRow,
    Supplemental1099Summary,
    Transaction,
    TransCode,
    WashSaleFlag,
)
from wash_sale import detect_wash_sales
from wash_sale_chain import build_wash_sale_chains

BOX_1G_LINE = (
    "Same-account washes should already be on the Robinhood 1099-B (box 1g)."
)
SHARED_LINE = "No same-year 1099-B was compared for this sale."
UNKNOWN_LINE = "This 1099 sale has no quantity, so it was not compared."
AMBIGUOUS_LINE = (
    "More than one 1099 grouping fits this sale, so no wash total was chosen."
)


def _txn(symbol, code, when, quantity, price):
    signed = -1 if code in (TransCode.BUY, TransCode.BTO) else 1
    return Transaction(
        activity_date=when,
        process_date=when,
        settle_date=when,
        instrument=symbol,
        description="",
        trans_code=code,
        quantity=quantity,
        price=price,
        amount=signed * quantity * price,
        asset_type=AssetType.STOCK,
    )


def _amd_book():
    txns = [
        _txn("AMD", TransCode.BUY, date(2026, 6, 1), 10, 150),
        _txn("AMD", TransCode.SELL, date(2026, 7, 15), 10, 120),
        _txn("AMD", TransCode.BUY, date(2026, 7, 24), 10, 125),
    ]
    flags = detect_wash_sales(txns, tax_year=2026)
    return txns, flags


def _chains(**kwargs):
    payload = {
        "transactions": [],
        "wash_sale_flags": [],
        "realized_events": [],
        "tax_lots": [],
        "supplemental": None,
        "lot_match_report": None,
        "tax_year": 2026,
    }
    payload.update(kwargs)
    return build_wash_sale_chains(**payload)


def _row(**overrides) -> LotMatchRow:
    payload = {
        "status": "matched",
        "symbol": "AAPL",
        "quantity": 10,
        "date_sold_1099": date(2026, 6, 3),
        "export_trade_date": date(2026, 6, 1),
        "proceeds_1099": 1500.0,
        "cost_basis_1099": 2000.0,
        "wash_sale_disallowed": 0.0,
    }
    payload.update(overrides)
    return LotMatchRow(**payload)


def _report(*rows: LotMatchRow) -> LotMatchReport:
    return LotMatchReport(gap=list(rows))


def test_no_1099_upload_shows_one_box_1g_line():
    txns, flags = _amd_book()
    assert len(flags) == 1
    chains = _chains(transactions=txns, wash_sale_flags=flags)
    assert len(chains) == 1
    hop = chains[0].hops[0]
    assert chains[0].reconcile_status == "not_compared"
    assert hop.not_compared_reason == "no_1099"
    assert chains[0].plain_english.count(BOX_1G_LINE) == 1
    assert hop.plain_english.count(BOX_1G_LINE) == 1
    assert SHARED_LINE not in chains[0].plain_english
    assert "\n" not in BOX_1G_LINE


def test_box_1g_line_has_no_tickers_or_imperatives():
    txns, flags = _amd_book()
    text = _chains(transactions=txns, wash_sale_flags=flags)[0].plain_english
    assert BOX_1G_LINE in text
    line = BOX_1G_LINE
    folded = line.casefold()
    assert "sell" not in folded
    assert "buy" not in folded
    assert "harvest" not in folded
    assert "tsla" not in folded
    assert "spcx" not in folded
    assert line == (
        "Same-account washes should already be on the Robinhood 1099-B (box 1g)."
    )


def test_other_not_compared_reasons_keep_their_copy():
    sale = date(2026, 6, 1)
    txns = [
        _txn("AAPL", TransCode.BUY, date(2026, 1, 1), 10, 20),
        _txn("AAPL", TransCode.SELL, sale, 10, 10),
        _txn("AAPL", TransCode.BUY, date(2026, 6, 5), 10, 12),
    ]
    flag = WashSaleFlag(
        symbol="AAPL",
        sale_date=sale,
        sale_quantity=10,
        sale_loss=100,
        repurchase_date=date(2026, 6, 5),
        repurchase_quantity=10,
        disallowed_loss=100,
        adjusted_cost_basis=220,
    )
    unknown = _chains(
        transactions=txns,
        wash_sale_flags=[flag],
        supplemental=Supplemental1099Summary(tax_year=2026),
        lot_match_report=_report(
            _row(
                symbol="AAPL",
                quantity=0,
                export_trade_date=sale,
                date_sold_1099=sale,
                proceeds_1099=100,
                cost_basis_1099=200,
                wash_sale_disallowed=40,
            )
        ),
    )
    assert unknown[0].hops[0].not_compared_reason == "unknown"
    assert unknown[0].plain_english == UNKNOWN_LINE
    assert BOX_1G_LINE not in unknown[0].plain_english

    ambiguous_flag = WashSaleFlag(
        symbol="AAPL",
        sale_date=sale,
        sale_quantity=100,
        sale_loss=500,
        repurchase_date=date(2026, 6, 6),
        repurchase_quantity=100,
        disallowed_loss=500,
        adjusted_cost_basis=1500,
    )
    ambiguous_txns = [
        _txn("AAPL", TransCode.BUY, date(2026, 1, 1), 100, 20),
        _txn("AAPL", TransCode.SELL, sale, 100, 15),
        _txn("AAPL", TransCode.BUY, date(2026, 6, 6), 100, 16),
    ]
    ambiguous = _chains(
        transactions=ambiguous_txns,
        wash_sale_flags=[ambiguous_flag],
        supplemental=Supplemental1099Summary(tax_year=2026),
        lot_match_report=_report(
            _row(
                symbol="AAPL",
                quantity=10,
                export_trade_date=sale,
                proceeds_1099=150,
                wash_sale_disallowed=10,
            ),
            _row(
                symbol="AAPL",
                quantity=60,
                export_trade_date=sale,
                proceeds_1099=900,
                wash_sale_disallowed=200,
            ),
            _row(
                symbol="AAPL",
                quantity=50,
                export_trade_date=sale,
                proceeds_1099=750,
                wash_sale_disallowed=40,
            ),
            _row(
                symbol="AAPL",
                quantity=40,
                export_trade_date=sale,
                proceeds_1099=600,
                wash_sale_disallowed=80,
            ),
        ),
    )
    engine = next(
        chain
        for chain in ambiguous
        if chain.hops[0].engine_disallowed_loss is not None
    )
    assert engine.hops[0].not_compared_reason == "ambiguous"
    assert AMBIGUOUS_LINE in engine.plain_english
    assert BOX_1G_LINE not in engine.plain_english
    assert SHARED_LINE not in engine.plain_english

    totals_only = _chains(
        transactions=txns,
        wash_sale_flags=[flag],
        supplemental=Supplemental1099Summary(
            tax_year=2026,
            short_term_proceeds=1200,
            short_term_wash_sale_disallowed=300,
        ),
        lot_match_report=None,
    )
    assert totals_only[0].hops[0].not_compared_reason == "no_1099"
    assert SHARED_LINE in totals_only[0].plain_english
    assert BOX_1G_LINE not in totals_only[0].plain_english

    partial = _chains(
        transactions=txns,
        wash_sale_flags=[flag],
        supplemental=Supplemental1099Summary(tax_year=2026),
        lot_match_report=LotMatchReport(totals_ok=False),
    )
    assert partial[0].hops[0].not_compared_reason == "no_1099"
    assert partial[0].reconcile_status == "not_compared"
    assert SHARED_LINE in partial[0].plain_english
    assert BOX_1G_LINE not in partial[0].plain_english


def test_same_account_no_1099_wash_has_no_code_w_line():
    txns, flags = _amd_book()
    chains = _chains(transactions=txns, wash_sale_flags=flags)
    chain = chains[0]
    assert chain.cross_account is False
    assert chain.hops[0].not_compared_reason == "no_1099"
    assert needs_code_w(chain) is False
    assert code_w_line(chain) == ""
    updated, count = annotate_code_w(chains)
    assert count == 0
    assert updated[0].code_w_line == ""
    assert "code W" not in updated[0].plain_english
    assert BOX_1G_LINE in updated[0].plain_english
