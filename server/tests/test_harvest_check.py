"""Year-end harvest check. Display only: it does not change the $924 wash total."""

from __future__ import annotations

import random
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main
from csv_parser import parse_csv
from harvest_check import (
    SAMPLE_HARVEST_AS_OF,
    build_harvest_checks,
    redact_harvest_checks,
)
from year_close_packet import (
    harvest_checks_from_snapshot_payload,
    snapshot_payload_with_wash_sale_chains,
)
from harvesting import compute_lot_metrics
from ledger import SAMPLE_FIXTURE_PRICES
from models import (
    AssetType,
    HarvestCheck,
    PortfolioAnalysis,
    TaxLot,
    Transaction,
    TransCode,
    WashSaleFlag,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SAMPLE_CSV = REPO_ROOT / "client" / "public" / "sample-robinhood-transactions.csv"
SAMPLE_1099 = REPO_ROOT / "client" / "public" / "sample-robinhood-1099-2026.pdf"
AS_OF = date(2026, 8, 12)


def _lot(
    symbol: str,
    quantity: float,
    cost: float,
    price: float,
    purchased: date,
    *,
    account: str | None = None,
) -> TaxLot:
    loss = round((price - cost) * quantity, 2)
    return TaxLot(
        symbol=symbol,
        quantity=quantity,
        cost_basis_per_share=cost,
        total_cost_basis=round(cost * quantity, 2),
        purchase_date=purchased,
        current_price=price,
        unrealized_pnl=loss,
        account_label=account,
    )


def _buy(
    symbol: str,
    quantity: float,
    price: float,
    purchased: date,
    description: str = "",
    *,
    code: TransCode = TransCode.BUY,
    asset: AssetType = AssetType.STOCK,
    account: str | None = None,
) -> Transaction:
    return Transaction(
        activity_date=purchased,
        instrument=symbol,
        description=description,
        trans_code=code,
        quantity=quantity,
        price=price,
        amount=-(quantity * price),
        asset_type=asset,
        account_label=account,
    )


def _sofi_book() -> tuple[list[TaxLot], list[Transaction]]:
    lots = [
        _lot("SOFI", 10, 20, 10, date(2026, 6, 1)),
        _lot("SOFI", 2, 18, 10, date(2026, 8, 1)),
        _lot("SOFI", 0.5, 12, 10, date(2026, 8, 5)),
    ]
    txns = [
        _buy("SOFI", 10, 20, date(2026, 6, 1), "SoFi Technologies"),
        _buy("SOFI", 2, 18, date(2026, 8, 1), "Recurring investment"),
        _buy("SOFI", 0.5, 12, date(2026, 8, 5), "Dividend Reinvestment"),
        _buy(
            "SOFI",
            1,
            1.5,
            date(2026, 8, 10),
            "SOFI 12/18/2026 Call $15.00",
            code=TransCode.BTO,
            asset=AssetType.OPTION,
        ),
    ]
    return lots, txns


def test_sample_shape_disallows_the_june_lot_and_names_each_trap():
    lots, txns = _sofi_book()
    checks = build_harvest_checks(lots, txns, as_of=AS_OF)
    row = checks[0]
    assert row.symbol == "SOFI"
    assert row.clean is False
    assert row.open_loss == pytest.approx(100)
    assert row.disallowed_loss == pytest.approx(100)
    assert row.line == "$100 of your $100 loss may be disallowed"
    assert row.earliest_clean_sell_date == date(2026, 9, 10)
    assert row.safe_rebuy_date == date(2026, 10, 11)
    assert [(item.kind, item.disallowed_loss) for item in row.triggers] == [
        ("recurring_buy", 20),
        ("dividend_reinvestment", 5),
        ("bought_call", 75),
    ]
    assert "sell" not in row.line.lower()
    assert "harvest" not in row.line.lower()


def test_clean_when_nothing_sits_in_the_window():
    lots = [_lot("NVDA", 10, 50, 40, date(2026, 5, 1))]
    txns = [_buy("NVDA", 10, 50, date(2026, 5, 1))]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.clean is True
    assert row.trigger_count == 0
    assert row.line == (
        "No replacement buys found in the 30 days either side; "
        "may be clean to harvest."
    )
    assert row.earliest_clean_sell_date is None


def test_symbol_with_its_own_wash_does_not_say_clean_to_harvest():
    lots = [_lot("NVDA", 10, 50, 40, date(2026, 5, 1))]
    txns = [_buy("NVDA", 10, 50, date(2026, 5, 1))]
    flag = WashSaleFlag(
        symbol="NVDA",
        sale_date=date(2026, 2, 18),
        sale_quantity=12,
        sale_loss=384,
        repurchase_date=date(2026, 3, 4),
        repurchase_quantity=12,
        disallowed_loss=384,
        adjusted_cost_basis=3408,
    )
    row = build_harvest_checks(lots, txns, as_of=AS_OF, wash_flags=[flag])[0]
    assert row.clean is True
    assert row.trigger_count == 0
    assert row.line == (
        "No replacement buys found in the 30 days either side. "
        "This symbol has a wash sale in this book."
    )
    assert "harvest" not in row.line.lower()
    assert "sell" not in row.line.lower()
    other = build_harvest_checks(
        [_lot("AAPL", 10, 50, 40, date(2026, 5, 1))],
        [_buy("AAPL", 10, 50, date(2026, 5, 1))],
        as_of=AS_OF,
        wash_flags=[flag],
    )[0]
    assert "clean to harvest" in other.line


def test_sgov_does_not_replace_another_ticker_and_is_checked_on_its_own():
    lots = [
        _lot("AAPL", 10, 50, 40, date(2026, 5, 1)),
        _lot("SGOV", 10, 100, 90, date(2026, 5, 1)),
    ]
    txns = [
        _buy("AAPL", 10, 50, date(2026, 5, 1)),
        _buy("SGOV", 10, 100, date(2026, 5, 1)),
        _buy("SGOV", 2, 100, date(2026, 8, 1), "Recurring investment"),
    ]
    rows = {row.symbol: row for row in build_harvest_checks(lots, txns, as_of=AS_OF)}
    assert rows["AAPL"].clean is True
    assert rows["AAPL"].trigger_count == 0
    assert rows["SGOV"].clean is False
    assert rows["SGOV"].triggers[0].kind == "recurring_buy"
    assert rows["SGOV"].disallowed_loss == pytest.approx(20)


def test_only_a_bought_call_or_a_short_put_on_the_same_stock_counts():
    lots = [_lot("AMD", 10, 20, 10, date(2026, 5, 1))]
    txns = [
        _buy("AMD", 10, 20, date(2026, 5, 1)),
        _buy(
            "AMD",
            1,
            2,
            date(2026, 8, 2),
            "AMD 9/18/2026 Put $15.00",
            code=TransCode.BTO,
            asset=AssetType.OPTION,
        ),
        _buy(
            "AMD",
            1,
            2,
            date(2026, 8, 3),
            "AMD 9/18/2026 Call $15.00",
            code=TransCode.STO,
            asset=AssetType.OPTION,
        ),
        _buy(
            "NVDA",
            1,
            3,
            date(2026, 8, 4),
            "NVDA 9/18/2026 Call $100.00",
            code=TransCode.BTO,
            asset=AssetType.OPTION,
        ),
        _buy(
            "AMD",
            1,
            1,
            date(2026, 8, 5),
            "AMD 9/18/2026 Put $12.00",
            code=TransCode.STO,
            asset=AssetType.OPTION,
        ),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert [item.kind for item in row.triggers] == ["short_put"]
    assert row.disallowed_loss == pytest.approx(100)


def test_buy_31_days_before_is_outside_and_30_days_before_is_inside():
    lots = [_lot("MSFT", 10, 20, 10, date(2026, 1, 2))]
    inside = _buy("MSFT", 1, 15, date(2026, 7, 13), "Fractional")
    inside = inside.model_copy(update={"quantity": 1.5, "description": "MSFT"})
    outside = _buy("MSFT", 4, 15, date(2026, 7, 12))
    txns = [
        _buy("MSFT", 10, 20, date(2026, 1, 2)),
        outside,
        inside,
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.trigger_count == 1
    assert row.triggers[0].kind == "fractional_buy"
    assert row.triggers[0].activity_date == date(2026, 7, 13)


def test_same_day_buy_is_kept_only_when_it_is_another_account():
    lots = [_lot("QQQ", 10, 20, 10, date(2026, 1, 2), account="individual")]
    txns = [
        _buy("QQQ", 10, 20, date(2026, 1, 2), account="individual"),
        _buy("QQQ", 1, 12, AS_OF, account="individual"),
        _buy("QQQ", 2, 12, AS_OF, account="ira_roth"),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.trigger_count == 1
    assert row.triggers[0].permanent_disallowance is True
    assert row.permanent_disallowance is True
    assert row.triggers[0].account_name == "IRA (Roth)"
    assert row.disallowed_loss == pytest.approx(20)


def test_cross_account_taxable_buy_counts_and_is_not_permanent():
    lots = [_lot("META", 10, 20, 10, date(2026, 1, 2), account="individual")]
    txns = [
        _buy("META", 10, 20, date(2026, 1, 2), account="individual"),
        _buy("META", 4, 12, date(2026, 8, 1), account="other"),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.triggers[0].account_name == "Other/agentic"
    assert row.triggers[0].permanent_disallowance is False
    assert row.disallowed_loss == pytest.approx(40)


def test_ira_loss_is_not_a_harvest_row():
    lots = [_lot("QQQ", 4, 20, 10, date(2026, 1, 2), account="ira_traditional")]
    txns = [_buy("QQQ", 4, 20, date(2026, 1, 2), account="ira_traditional")]
    assert build_harvest_checks(lots, txns, as_of=AS_OF) == []


def test_tsla_and_spcx_are_omitted_and_other_tickers_keep_their_lines():
    lots = [
        _lot("TSLA", 4, 20, 10, date(2026, 1, 2)),
        _lot("SPCX", 4, 20, 10, date(2026, 1, 2)),
        _lot("NVDA", 10, 50, 40, date(2026, 5, 1)),
    ]
    txns = [
        _buy("TSLA", 4, 20, date(2026, 1, 2)),
        _buy("TSLA", 1, 12, date(2026, 8, 1)),
        _buy("SPCX", 4, 20, date(2026, 1, 2)),
        _buy("NVDA", 10, 50, date(2026, 5, 1)),
    ]
    rows = {row.symbol: row for row in build_harvest_checks(lots, txns, as_of=AS_OF)}
    assert "TSLA" not in rows
    assert "SPCX" not in rows
    assert rows["NVDA"].line == (
        "No replacement buys found in the 30 days either side; "
        "may be clean to harvest."
    )


def test_another_symbol_or_a_sell_does_not_take_the_lots_own_fill():
    lot = _lot("SHOP", 5, 20, 10, date(2026, 8, 1))
    txns = [
        _buy("AMD", 5, 20, date(2026, 8, 1)),
        _buy("SHOP", 5, 20, date(2026, 8, 1), code=TransCode.SELL),
        _buy("SHOP", 5, 20, date(2026, 8, 1)),
    ]
    row = build_harvest_checks([lot], txns, as_of=AS_OF)[0]
    assert row.clean is True
    assert row.trigger_count == 0


def test_same_day_buy_counts_against_the_other_taxable_account_only():
    lots = [
        _lot("QQQ", 10, 30, 10, date(2026, 1, 2), account="individual"),
        _lot("QQQ", 10, 20, 10, date(2026, 1, 2), account="other"),
    ]
    txns = [
        _buy("QQQ", 10, 30, date(2026, 1, 2), account="individual"),
        _buy("QQQ", 10, 20, date(2026, 1, 2), account="other"),
        _buy("QQQ", 2, 12, AS_OF, account="individual"),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.open_loss == pytest.approx(300)
    assert row.trigger_count == 1
    assert row.triggers[0].account_label == "individual"
    assert row.disallowed_loss == pytest.approx(20)


def test_ordinary_and_same_day_buys_disallow_each_lots_own_loss():
    """An IRA buy and a same-day taxable buy must not share a ticker average.

    The 10-share IRA buy replaces the $200 individual lot. The same-day
    individual buy replaces the $100 lot in the other account. The loss
    is $300, not the $250 blended figure.
    """
    lots = [
        _lot("QQQ", 10, 30, 10, date(2026, 1, 2), account="individual"),
        _lot("QQQ", 10, 20, 10, date(2026, 1, 2), account="other"),
    ]
    txns = [
        _buy("QQQ", 10, 30, date(2026, 1, 2), account="individual"),
        _buy("QQQ", 10, 20, date(2026, 1, 2), account="other"),
        _buy("QQQ", 10, 12, date(2026, 8, 1), account="ira_roth"),
        _buy("QQQ", 10, 12, AS_OF, account="individual"),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    by_account = {item.account_label: item.disallowed_loss for item in row.triggers}
    assert row.open_loss == pytest.approx(300)
    assert row.disallowed_loss == pytest.approx(300)
    assert by_account == {"ira_roth": 200, "individual": 100}
    ira = next(item for item in row.triggers if item.account_label == "ira_roth")
    assert ira.permanent_disallowance is True


def test_same_day_buys_in_two_accounts_cover_two_hundred():
    """Codex case: an ordinary buy must not steal a lot a same-day buy needs.

    10-share $100 lots in individual and other, a 10-share IRA buy, and
    same-day buys of 5 in individual and 10 in other. The maximum is $200.
    """
    lots = [
        _lot("QQQ", 10, 20, 10, date(2026, 1, 2), account="individual"),
        _lot("QQQ", 10, 20, 10, date(2026, 1, 2), account="other"),
    ]
    txns = [
        _buy("QQQ", 10, 12, date(2026, 8, 1), account="ira_roth"),
        _buy("QQQ", 5, 12, AS_OF, account="individual"),
        _buy("QQQ", 10, 12, AS_OF, account="other"),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.disallowed_loss == pytest.approx(200)
    ira = next(item for item in row.triggers if item.account_label == "ira_roth")
    assert ira.permanent_disallowance is True


def _brute_max_disallowed(
    lots: list[tuple[int, int]],
    buys: list[tuple[int, tuple[int, ...]]],
) -> int:
    """Maximum dollars from assigning whole shares. lots are (qty, loss)."""
    per_share = [loss / qty for qty, loss in lots]
    opening = tuple(qty for qty, _loss in lots)

    def spreads(qty: int, eligible: tuple[int, ...], remaining: tuple[int, ...]):
        found: list[tuple[int, tuple[int, ...]]] = []

        def walk(index: int, left: int, gained: int, current: list[int]) -> None:
            if index == len(eligible):
                found.append((gained, tuple(current)))
                return
            lot_index = eligible[index]
            for take in range(min(left, current[lot_index]) + 1):
                current[lot_index] -= take
                walk(
                    index + 1,
                    left - take,
                    gained + per_share[lot_index] * take,
                    current,
                )
                current[lot_index] += take

        walk(0, qty, 0, list(remaining))
        return found

    cache: dict[tuple[int, tuple[int, ...]], int] = {}

    def best(buy_index: int, remaining: tuple[int, ...]) -> int:
        key = (buy_index, remaining)
        if key in cache:
            return cache[key]
        if buy_index == len(buys):
            cache[key] = 0
            return 0
        qty, eligible = buys[buy_index]
        total = 0
        for gained, nxt in spreads(qty, eligible, remaining):
            total = max(total, gained + best(buy_index + 1, nxt))
        cache[key] = total
        return total

    return best(0, opening)


def test_disallowed_loss_matches_the_maximum_assignment():
    """Small multi-account books never understate a brute-force maximum."""
    rng = random.Random(170)
    accounts = ["individual", "other", "joint"]
    cases = 48
    for case in range(cases):
        count = rng.randint(1, 3)
        chosen = accounts[:count]
        book: list[TaxLot] = []
        brute_lots: list[tuple[int, int]] = []
        for account in chosen:
            qty = rng.randint(1, 3)
            per_share = rng.choice([1, 5, 10, 20])
            book.append(
                _lot("QQQ", qty, 10 + per_share, 10, date(2026, 1, 2), account=account)
            )
            brute_lots.append((qty, per_share * qty))
        txns: list[Transaction] = []
        brute_buys: list[tuple[int, tuple[int, ...]]] = []
        for _ in range(rng.randint(0, 2)):
            qty = rng.randint(1, 3)
            account = "ira_roth" if rng.random() < 0.5 else rng.choice(chosen)
            txns.append(_buy("QQQ", qty, 12, date(2026, 8, 1), account=account))
            brute_buys.append((qty, tuple(range(count))))
        for index, account in enumerate(chosen):
            if rng.random() < 0.6:
                qty = rng.randint(1, 3)
                txns.append(_buy("QQQ", qty, 12, AS_OF, account=account))
                brute_buys.append(
                    (qty, tuple(lot for lot in range(count) if lot != index))
                )
        row = build_harvest_checks(book, txns, as_of=AS_OF)[0]
        expected = _brute_max_disallowed(brute_lots, brute_buys)
        got = 0 if row.clean else row.disallowed_loss
        assert got == pytest.approx(expected), (case, got, expected, brute_lots, brute_buys)
        for trigger in row.triggers:
            if trigger.account_label == "ira_roth":
                assert trigger.permanent_disallowance is True


def test_same_day_buy_is_capped_at_the_other_accounts_shares():
    lots = [
        _lot("QQQ", 10, 20, 10, date(2026, 1, 2), account="individual"),
        _lot("QQQ", 2, 30, 10, date(2026, 1, 2), account="other"),
    ]
    txns = [
        _buy("QQQ", 10, 20, date(2026, 1, 2), account="individual"),
        _buy("QQQ", 2, 30, date(2026, 1, 2), account="other"),
        _buy("QQQ", 10, 12, AS_OF, account="individual"),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.triggers[0].share_equivalent == pytest.approx(2)
    assert row.disallowed_loss == pytest.approx(40)


def test_a_recent_lot_is_not_a_wash_against_its_own_purchase():
    lots = [_lot("SHOP", 5, 20, 10, date(2026, 8, 1))]
    txns = [_buy("SHOP", 5, 20, date(2026, 8, 1))]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.clean is True
    assert row.trigger_count == 0


def test_sold_shares_on_the_original_buy_are_not_a_replacement():
    lot = _lot("SHOP", 4, 18, 10, date(2026, 8, 1))
    txns = [_buy("SHOP", 10, 18, date(2026, 8, 1))]
    row = build_harvest_checks([lot], txns, as_of=AS_OF)[0]
    assert row.clean is True
    assert row.trigger_count == 0


def test_fully_sold_window_buy_is_not_a_replacement_for_the_remaining_lot():
    """Codex case, through the CSV lot builder.

    Buy 10 SHOP on Aug 1, buy 5 on Aug 2, sell 12 on Aug 5. Three shares
    remain from the Aug 2 fill. At $10 on Aug 12 that $30 loss is clean:
    the Aug 1 buy is already closed, and the Aug 2 fill is the lot itself.
    """
    csv_text = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        "08/01/2026,08/01/2026,08/03/2026,SHOP,Shopify,Buy,10,20.00,-200.00\n"
        "08/02/2026,08/02/2026,08/04/2026,SHOP,Shopify,Buy,5,20.00,-100.00\n"
        "08/05/2026,08/05/2026,08/07/2026,SHOP,Shopify,Sell,12,25.00,300.00\n"
    )
    lots, txns, _warnings, _realized = parse_csv(csv_text)
    assert [(lot.purchase_date, lot.quantity) for lot in lots] == [
        (date(2026, 8, 2), 3),
    ]
    for lot in lots:
        lot.current_price = 10
    priced = compute_lot_metrics(lots, reference_date=AS_OF)
    row = build_harvest_checks(priced, txns, as_of=AS_OF)[0]
    assert row.open_loss == pytest.approx(30)
    assert row.clean is True
    assert row.disallowed_loss == 0
    assert row.trigger_count == 0
    assert row.triggers == []
    assert [txn.activity_date for txn in txns if txn.trans_code == TransCode.BUY] == [
        date(2026, 8, 1),
        date(2026, 8, 2),
    ]
    assert row.line == (
        "No replacement buys found in the 30 days either side; "
        "may be clean to harvest."
    )


def test_partly_sold_window_buy_counts_only_surviving_shares():
    """Six of an Aug 1 buy are already sold, so only four shares replace the loss.

    The harvested lot is a different Aug 2 fill, $20 a share under water.
    Four surviving shares disallow $80, not the original ten shares' $200.
    """
    lots = [_lot("SHOP", 10, 30, 10, date(2026, 8, 2))]
    txns = [
        _buy("SHOP", 10, 10, date(2026, 8, 1)),
        _buy("SHOP", 10, 30, date(2026, 8, 2)),
        _buy("SHOP", 6, 25, date(2026, 8, 5), code=TransCode.SELL),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.open_loss == pytest.approx(200)
    assert row.disallowed_loss == pytest.approx(80)
    assert row.trigger_count == 1
    assert row.triggers[0].activity_date == date(2026, 8, 1)
    assert row.triggers[0].share_equivalent == pytest.approx(4)
    assert row.triggers[0].disallowed_loss == pytest.approx(80)
    assert row.line == "$80 of your $200 loss may be disallowed"


def test_partly_sold_buy_in_another_account_scales_to_surviving_shares():
    """FIFO stays inside the account that sold.

    The individual lot is still open. The other account bought 10 in the
    window and sold 6, so 4 shares disallow $40 of the $100 loss.
    """
    lots = [_lot("SHOP", 10, 20, 10, date(2026, 6, 1), account="individual")]
    txns = [
        _buy("SHOP", 10, 20, date(2026, 6, 1), account="individual"),
        _buy("SHOP", 10, 15, date(2026, 8, 1), account="other"),
        _buy("SHOP", 6, 18, date(2026, 8, 5), account="other", code=TransCode.SELL),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.open_loss == pytest.approx(100)
    assert row.disallowed_loss == pytest.approx(40)
    assert row.trigger_count == 1
    assert row.triggers[0].activity_date == date(2026, 8, 1)
    assert row.triggers[0].account_label == "other"
    assert row.triggers[0].share_equivalent == pytest.approx(4)
    assert row.triggers[0].disallowed_loss == pytest.approx(40)


def test_a_post_split_sale_does_not_eat_the_later_replacement():
    """A 2-for-1 split is applied before the later sale, per the lot builder.

    10 pre-split shares become 20. Selling 15 leaves 5 of that lot. The
    10-share buy after the split is still entirely open.
    """
    split_out = _buy("XYZ", 10, 0, date(2026, 6, 15), code=TransCode.SPR).model_copy(
        update={"is_quantity_out": True}
    )
    split_in = _buy("XYZ", 20, 0, date(2026, 6, 15), code=TransCode.SPR)
    lots = [_lot("XYZ", 5, 10, 5, date(2026, 1, 2))]
    txns = [
        _buy("XYZ", 10, 20, date(2026, 1, 2)),
        split_out,
        split_in,
        _buy("XYZ", 10, 12, date(2026, 8, 1)),
        _buy("XYZ", 15, 8, date(2026, 8, 5), code=TransCode.SELL),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.trigger_count == 1
    assert row.triggers[0].activity_date == date(2026, 8, 1)
    assert row.triggers[0].share_equivalent == pytest.approx(10)
    assert row.disallowed_loss == pytest.approx(25)


def test_a_buy_after_the_sale_date_still_counts_in_full():
    """A later window buy is not reduced by a sale after the harvest date."""
    lots = [_lot("SHOP", 10, 20, 10, date(2026, 6, 1))]
    txns = [
        _buy("SHOP", 10, 20, date(2026, 6, 1)),
        _buy("SHOP", 3, 12, date(2026, 8, 20)),
        _buy("SHOP", 3, 12, date(2026, 8, 25), code=TransCode.SELL),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.trigger_count == 1
    assert row.triggers[0].activity_date == date(2026, 8, 20)
    assert row.triggers[0].share_equivalent == pytest.approx(3)
    assert row.disallowed_loss == pytest.approx(30)


def test_fully_closed_bought_call_is_not_a_replacement():
    """A call sold, exercised, or expired before the sale date is not a replacement."""
    lots = [_lot("AMD", 10, 20, 10, date(2026, 5, 1))]
    call = "AMD 9/18/2026 Call $15.00"
    for code in (TransCode.STC, TransCode.OEXP, TransCode.OEXCS):
        txns = [
            _buy("AMD", 10, 20, date(2026, 5, 1)),
            _buy(
                "AMD",
                1,
                2,
                date(2026, 8, 1),
                call,
                code=TransCode.BTO,
                asset=AssetType.OPTION,
            ),
            _buy(
                "AMD",
                1,
                1,
                date(2026, 8, 5),
                call,
                code=code,
                asset=AssetType.OPTION,
            ),
        ]
        row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
        assert row.clean is True, code
        assert row.trigger_count == 0, code
        assert row.disallowed_loss == 0, code
        assert row.triggers == [], code
        assert row.line == (
            "No replacement buys found in the 30 days either side; "
            "may be clean to harvest."
        )


def test_robinhood_expiration_prefix_closes_the_bought_call():
    """OEXP text is 'Option Expiration for {contract}', not the bare label.

    A different strike under that same prefix stays open. The underlying
    alone is not the contract.
    """
    lots = [_lot("AMD", 10, 20, 10, date(2026, 5, 1))]
    call = "AMD 9/18/2026 Call $15.00"
    opened = _buy(
        "AMD",
        1,
        2,
        date(2026, 8, 1),
        call,
        code=TransCode.BTO,
        asset=AssetType.OPTION,
    )
    stock = _buy("AMD", 10, 20, date(2026, 5, 1))
    expired = build_harvest_checks(
        lots,
        [
            stock,
            opened,
            _buy(
                "AMD",
                1,
                0,
                date(2026, 8, 5),
                f"Option Expiration for {call}",
                code=TransCode.OEXP,
                asset=AssetType.OPTION,
            ),
        ],
        as_of=AS_OF,
    )[0]
    assert expired.clean is True
    assert expired.trigger_count == 0
    assert expired.disallowed_loss == 0
    assert expired.triggers == []

    other_strike = build_harvest_checks(
        lots,
        [
            stock,
            opened,
            _buy(
                "AMD",
                1,
                0,
                date(2026, 8, 5),
                "Option Expiration for AMD 9/18/2026 Call $20.00",
                code=TransCode.OEXP,
                asset=AssetType.OPTION,
            ),
        ],
        as_of=AS_OF,
    )[0]
    assert other_strike.clean is False
    assert other_strike.trigger_count == 1
    assert other_strike.triggers[0].share_equivalent == pytest.approx(100)
    assert other_strike.disallowed_loss == pytest.approx(100)


def test_same_day_close_listed_first_still_closes_the_bought_call():
    """Newest-first rows open the call before the same-day STC."""
    lots = [_lot("AMD", 10, 20, 10, date(2026, 5, 1))]
    call = "AMD 9/18/2026 Call $15.00"
    day = date(2026, 8, 1)
    txns = [
        _buy("AMD", 10, 20, date(2026, 5, 1)),
        _buy("AMD", 1, 1, day, call, code=TransCode.STC, asset=AssetType.OPTION),
        _buy("AMD", 1, 2, day, call, code=TransCode.BTO, asset=AssetType.OPTION),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.clean is True
    assert row.trigger_count == 0
    assert row.disallowed_loss == 0


def test_partly_closed_short_put_counts_only_the_remaining_share_equivalent():
    """One of two short puts is closed. Only 100 shares remain open.

    Two contracts would be 200 shares. The loss is $10 a share on 300
    shares, so the open contract disallows $1,000, not $2,000.
    """
    lots = [_lot("AMD", 300, 20, 10, date(2026, 5, 1))]
    put = "AMD 9/18/2026 Put $12.00"
    for code in (TransCode.BTC, TransCode.OASGN):
        txns = [
            _buy("AMD", 300, 20, date(2026, 5, 1)),
            _buy(
                "AMD",
                2,
                1.5,
                date(2026, 8, 1),
                put,
                code=TransCode.STO,
                asset=AssetType.OPTION,
            ),
            _buy(
                "AMD",
                1,
                0.4,
                date(2026, 8, 5),
                put,
                code=code,
                asset=AssetType.OPTION,
            ),
        ]
        row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
        assert row.open_loss == pytest.approx(3000), code
        assert row.trigger_count == 1, code
        assert row.triggers[0].kind == "short_put", code
        assert row.triggers[0].activity_date == date(2026, 8, 1), code
        assert row.triggers[0].quantity == pytest.approx(2), code
        assert row.triggers[0].share_equivalent == pytest.approx(100), code
        assert row.disallowed_loss == pytest.approx(1000), code
        assert row.line == "$1,000 of your $3,000 loss may be disallowed", code


def test_option_opened_after_the_sale_date_still_counts_in_full():
    """A later close does not reduce a call opened after the sale date."""
    lots = [_lot("AMD", 200, 20, 10, date(2026, 5, 1))]
    call = "AMD 9/18/2026 Call $15.00"
    txns = [
        _buy("AMD", 200, 20, date(2026, 5, 1)),
        _buy(
            "AMD",
            1,
            2,
            date(2026, 8, 20),
            call,
            code=TransCode.BTO,
            asset=AssetType.OPTION,
        ),
        _buy(
            "AMD",
            1,
            1,
            date(2026, 8, 25),
            call,
            code=TransCode.STC,
            asset=AssetType.OPTION,
        ),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.trigger_count == 1
    assert row.triggers[0].activity_date == date(2026, 8, 20)
    assert row.triggers[0].quantity == pytest.approx(1)
    assert row.triggers[0].share_equivalent == pytest.approx(100)
    assert row.disallowed_loss == pytest.approx(1000)


def test_a_close_of_another_contract_leaves_the_bought_call_open():
    lots = [_lot("AMD", 200, 20, 10, date(2026, 1, 2))]
    txns = [
        _buy("AMD", 200, 20, date(2026, 1, 2)),
        _buy(
            "AMD",
            1,
            2,
            date(2026, 8, 1),
            "AMD 9/18/2026 Call $15.00",
            code=TransCode.BTO,
            asset=AssetType.OPTION,
        ),
        _buy(
            "AMD",
            1,
            1,
            date(2026, 8, 5),
            "AMD 9/18/2026 Call $20.00",
            code=TransCode.STC,
            asset=AssetType.OPTION,
        ),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.trigger_count == 1
    assert row.triggers[0].activity_date == date(2026, 8, 1)
    assert row.triggers[0].share_equivalent == pytest.approx(100)
    assert row.disallowed_loss == pytest.approx(1000)


def test_an_earlier_open_of_the_same_call_absorbs_the_close():
    """FIFO closes the May call. The August call is still open."""
    lots = [_lot("AMD", 200, 20, 10, date(2026, 1, 2))]
    call = "AMD 9/18/2026 Call $15.00"
    txns = [
        _buy("AMD", 200, 20, date(2026, 1, 2)),
        _buy(
            "AMD",
            1,
            3,
            date(2026, 5, 1),
            call,
            code=TransCode.BTO,
            asset=AssetType.OPTION,
        ),
        _buy(
            "AMD",
            1,
            2,
            date(2026, 8, 1),
            call,
            code=TransCode.BTO,
            asset=AssetType.OPTION,
        ),
        _buy(
            "AMD",
            1,
            1,
            date(2026, 8, 5),
            call,
            code=TransCode.STC,
            asset=AssetType.OPTION,
        ),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.trigger_count == 1
    assert row.triggers[0].activity_date == date(2026, 8, 1)
    assert row.triggers[0].share_equivalent == pytest.approx(100)
    assert row.disallowed_loss == pytest.approx(1000)


def test_a_close_in_another_account_does_not_close_the_bought_call():
    lots = [_lot("AMD", 200, 20, 10, date(2026, 1, 2), account="individual")]
    call = "AMD 9/18/2026 Call $15.00"
    txns = [
        _buy("AMD", 200, 20, date(2026, 1, 2), account="individual"),
        _buy(
            "AMD",
            1,
            2,
            date(2026, 8, 1),
            call,
            code=TransCode.BTO,
            asset=AssetType.OPTION,
            account="individual",
        ),
        _buy(
            "AMD",
            1,
            1,
            date(2026, 8, 5),
            call,
            code=TransCode.STC,
            asset=AssetType.OPTION,
            account="other",
        ),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.trigger_count == 1
    assert row.triggers[0].account_label == "individual"
    assert row.triggers[0].share_equivalent == pytest.approx(100)
    assert row.disallowed_loss == pytest.approx(1000)


def test_a_same_day_extra_buy_still_counts_after_a_partial_sale():
    lot = _lot("SHOP", 4, 20, 10, date(2026, 8, 1))
    txns = [
        _buy("SHOP", 10, 20, date(2026, 8, 1)),
        _buy("SHOP", 2, 20, date(2026, 8, 1)),
    ]
    row = build_harvest_checks([lot], txns, as_of=AS_OF)[0]
    assert row.clean is False
    assert row.trigger_count == 1
    assert row.disallowed_loss == pytest.approx(20)
    assert row.triggers[0].quantity == pytest.approx(2)


def test_wash_adjusted_basis_still_excludes_the_lots_own_buy():
    lot = _lot("SHOP", 10, 28, 10, date(2026, 8, 1))
    lot.wash_sale_disallowed = 100
    txns = [_buy("SHOP", 10, 18, date(2026, 8, 1))]
    row = build_harvest_checks([lot], txns, as_of=AS_OF)[0]
    assert row.clean is True
    assert row.trigger_count == 0
    assert row.disallowed_loss == 0


def test_an_older_split_keeps_the_post_split_replacement():
    lots = [_lot("XYZ", 20, 10, 5, date(2026, 1, 2))]
    txns = [
        _buy("XYZ", 10, 20, date(2026, 1, 2)),
        _buy("XYZ", 10, 12, date(2026, 8, 1)),
        _buy("XYZ", 10, 0, date(2026, 6, 15), code=TransCode.SPR),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.disallowed_loss == pytest.approx(50)
    assert row.trigger_count == 1


def test_a_pre_split_buy_inside_the_window_is_left_out():
    lots = [_lot("XYZ", 20, 10, 5, date(2026, 7, 20))]
    txns = [
        _buy("XYZ", 10, 20, date(2026, 7, 20)),
        _buy("XYZ", 10, 0, date(2026, 8, 1), code=TransCode.SPR),
    ]
    assert build_harvest_checks(lots, txns, as_of=AS_OF) == []


def test_a_corporate_action_does_not_hide_the_harvest_row():
    lots = [_lot("XYZ", 10, 20, 10, date(2026, 6, 1))]
    txns = [
        _buy("XYZ", 10, 20, date(2026, 6, 1)),
        _buy("XYZ", 2, 12, date(2026, 8, 1), "Recurring investment"),
        _buy("XYZ", 1, 0, date(2026, 3, 1), code=TransCode.OCA),
    ]
    row = build_harvest_checks(lots, txns, as_of=AS_OF)[0]
    assert row.trigger_count == 1
    assert row.disallowed_loss == pytest.approx(20)


def test_snapshot_keeps_full_harvest_rows_for_a_later_unlock():
    lots, txns = _sofi_book()
    full = build_harvest_checks(lots, txns, as_of=AS_OF)
    stored = [row.model_dump(mode="json") for row in full]
    payload = snapshot_payload_with_wash_sale_chains(
        {"analysis_id": "a"},
        [],
        stored,
    )
    restored = harvest_checks_from_snapshot_payload(payload)
    assert restored[0]["disallowed_loss"] == pytest.approx(100)
    assert restored[0]["triggers"]
    assert harvest_checks_from_snapshot_payload({"analysis_id": "a"}) == []


def test_redact_keeps_the_count_and_drops_dollars_and_dates():
    lots, txns = _sofi_book()
    full = build_harvest_checks(lots, txns, as_of=AS_OF)
    hidden = redact_harvest_checks(full)[0]
    assert hidden.trigger_count == 3
    assert hidden.clean is False
    assert hidden.symbol == "SOFI"
    assert hidden.line == ""
    assert hidden.open_loss is None
    assert hidden.disallowed_loss is None
    assert hidden.earliest_clean_sell_date is None
    assert hidden.triggers == []
    assert hidden.permanent_disallowance is False


def test_public_analysis_gate_matches_sample_and_season_unlock():
    lots, txns = _sofi_book()
    checks = build_harvest_checks(lots, txns, as_of=AS_OF)
    analysis = PortfolioAnalysis(harvest_checks=checks)
    stripped = main._public_analysis(analysis)
    assert stripped.harvest_checks[0].line == ""
    assert stripped.harvest_checks[0].trigger_count == 3

    opened = main._public_analysis(analysis, filing_detail=True)
    assert opened.harvest_checks[0].disallowed_loss == pytest.approx(100)
    assert opened.season_detail is True

    closed = main._public_analysis(
        analysis.model_copy(update={"packet_unlocked": True}),
        filing_detail=False,
    )
    assert closed.harvest_checks[0].disallowed_loss is None
    assert closed.season_detail is False

    sample = main._public_analysis(
        analysis.model_copy(update={"sample_run": True}),
        keep_lot_rows=True,
    )
    assert sample.harvest_checks[0].line.startswith("$100 of your $100")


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


def test_sample_analyze_keeps_924_amd_chain_and_shows_sofi(monkeypatch):
    _stub_prices(monkeypatch)
    main.reset_guest_analyze_quota()
    client = TestClient(main.app)
    response = client.post(
        "/api/portfolio/analyze?filing_status=single&estimated_income=75000&tax_year=2026",
        files={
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
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    flags = body["wash_sale_flags"]
    assert round(sum(float(flag["disallowed_loss"]) for flag in flags), 2) == 924
    assert {flag["symbol"] for flag in flags} == {"AMD", "NVDA", "TSLA"}
    amd = next(chain for chain in body["wash_sale_chains"] if chain["symbol"] == "AMD")
    assert amd["hops"][0]["replacement_buys"][0]["activity_date"] == "2026-07-24"
    assert amd["hops"][0]["disallowed_loss"] == pytest.approx(300)
    sell_prompts = [
        row["symbol"]
        for row in body["suggestions"]
        if row.get("action") == "SELL"
    ]
    assert "TSLA" not in sell_prompts
    assert "SPCX" not in sell_prompts

    sofi = next(row for row in body["harvest_checks"] if row["symbol"] == "SOFI")
    assert sofi["as_of"] == SAMPLE_HARVEST_AS_OF.isoformat()
    assert sofi["open_loss"] == pytest.approx(100)
    assert sofi["disallowed_loss"] == pytest.approx(100)
    assert sofi["line"] == "$100 of your $100 loss may be disallowed"
    assert sofi["earliest_clean_sell_date"] == "2026-09-10"
    assert sofi["safe_rebuy_date"] == "2026-10-11"
    assert [item["kind"] for item in sofi["triggers"]] == [
        "recurring_buy",
        "dividend_reinvestment",
        "bought_call",
    ]
    assert [item["disallowed_loss"] for item in sofi["triggers"]] == [20, 5, 75]

    symbols = {row["symbol"] for row in body["harvest_checks"]}
    assert "TSLA" not in symbols
    assert "SPCX" not in symbols
    assert "SOFI" in symbols
    assert all(row["symbol"] != "SGOV" for row in body["harvest_checks"])
    nvda = next(row for row in body["harvest_checks"] if row["symbol"] == "NVDA")
    assert "clean to harvest" not in nvda["line"]
    assert "wash sale" in nvda["line"].lower()
    assert "sell" not in nvda["line"].lower()


def test_custom_csv_harvest_detail_stays_counted_until_season_unlock(monkeypatch):
    monkeypatch.setattr("main.harvest_as_of", lambda _sample: date(2026, 8, 12))
    _stub_prices(monkeypatch)
    main.reset_guest_analyze_quota()
    csv_text = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,Trans Code,Quantity,Price,Amount\n"
        "06/01/2026,06/01/2026,06/03/2026,SOFI,SoFi Technologies,Buy,10,20.00,-200.00\n"
        "08/01/2026,08/01/2026,08/04/2026,SOFI,Recurring investment,Buy,2,18.00,-36.00\n"
    )
    monkeypatch.setattr(
        "main.fetch_current_prices",
        lambda symbols, fb=None, allow_network=True: (
            {symbol.upper(): 10.0 for symbol in symbols},
            [],
        ),
    )
    client = TestClient(main.app)
    response = client.post(
        "/api/portfolio/analyze?tax_year=2026",
        files={"file": ("book.csv", csv_text.encode(), "text/csv")},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    row = body["harvest_checks"][0]
    assert row["symbol"] == "SOFI"
    assert row["trigger_count"] == 1
    assert row["line"] == ""
    assert row["disallowed_loss"] is None
    assert row["triggers"] == []
    assert "season_detail" not in body


def test_parsed_sample_rows_feed_the_same_check():
    _lots, transactions, _warnings, _realized = parse_csv(SAMPLE_CSV.read_text(encoding="utf-8"))
    priced = []
    for txn in transactions:
        if txn.instrument != "SOFI" or txn.asset_type != AssetType.STOCK:
            continue
        if txn.trans_code != TransCode.BUY:
            continue
        lot = TaxLot(
            symbol="SOFI",
            quantity=txn.quantity,
            cost_basis_per_share=txn.price,
            total_cost_basis=txn.price * txn.quantity,
            purchase_date=txn.activity_date,
            current_price=10,
        )
        priced.append(lot)
    priced = compute_lot_metrics(priced, reference_date=SAMPLE_HARVEST_AS_OF)
    rows = build_harvest_checks(priced, transactions, as_of=SAMPLE_HARVEST_AS_OF)
    sofi = next(row for row in rows if row.symbol == "SOFI")
    assert isinstance(sofi, HarvestCheck)
    assert sofi.disallowed_loss == pytest.approx(100)
    assert sofi.earliest_clean_sell_date == date(2026, 9, 10)
