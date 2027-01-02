"""2026 Robinhood missing-basis check and Form 8949 worksheet values.

Detection uses the CSV and an optional same-year 1099-B. Corrections stay on
this card and its worksheet. FIFO, wash-sale, dashboard, and year-close PDF
totals are not rewritten.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime
from itertools import groupby
from typing import Any, Optional

from account_labels import account_display_name, is_ira_account
from csv_parser import (
    RealizedEvent,
    _apply_stock_splits,
    _intraday_rank,
    _process_transaction,
)
from models import (
    AssetType,
    CostBasisCheck,
    CostBasisCheckRow,
    CostBasisCorrection,
    Form1099BLot,
    Supplemental1099Summary,
    TaxLot,
    Transaction,
    TransCode,
)
from year_close_packet import is_same_year_1099_compare

DA_NOTICE = (
    "This PDF also contains a 1099-DA section. Crypto is not included in this check."
)
REANALYZE_HINT = "Re-analyze to see the cost basis check"
ASSUMED_BOX_NOTE = "Assumed: check your 1099-B"
CENTS = 0.02
QTY_EPS = 1e-4


def _money(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), 2)


def _cents_close(left: Optional[float], right: Optional[float]) -> bool:
    if left is None or right is None:
        return False
    return abs(float(left) - float(right)) <= CENTS


def _iso(value: Optional[date]) -> Optional[str]:
    return value.isoformat() if value else None


def _parse_date(raw: Any) -> Optional[date]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    text = str(raw)[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def redact_cost_basis_check(check: Optional[CostBasisCheck]) -> Optional[CostBasisCheck]:
    """Unpaid/guest teaser: count and combined proceeds only."""
    if check is None:
        return None
    return CostBasisCheck(
        flagged_count=check.flagged_count,
        combined_proceeds=check.combined_proceeds,
        taxable_sale_count=check.taxable_sale_count,
        rows=[],
        csv_only=check.csv_only,
        contains_1099_da=check.contains_1099_da,
        da_notice=check.da_notice,
        incomplete=False,
        unresolved_count=0,
        year_mismatch=check.year_mismatch,
        corrections_apply_here_only=check.corrections_apply_here_only,
        reanalyze_hint=check.reanalyze_hint,
    )


def missing_cost_basis_check() -> CostBasisCheck:
    return CostBasisCheck(reanalyze_hint=REANALYZE_HINT)


class _CsvSlice:
    def __init__(
        self,
        *,
        symbol: str,
        description: str,
        quantity: float,
        proceeds: float,
        sale_date: date,
        settle_date: Optional[date],
        purchase_date: Optional[date],
        total_basis: Optional[float],
        unmatched: bool,
        zero_basis: bool,
        asset_type: AssetType,
        account_label: Optional[str],
        is_short_option: bool,
        long_term: bool,
    ):
        self.symbol = symbol
        self.description = description
        self.quantity = quantity
        self.proceeds = proceeds
        self.sale_date = sale_date
        self.settle_date = settle_date
        self.purchase_date = purchase_date
        self.total_basis = total_basis
        self.unmatched = unmatched
        self.zero_basis = zero_basis
        self.asset_type = asset_type
        self.account_label = account_label
        self.is_short_option = is_short_option
        self.long_term = long_term


def _sorted_transactions(transactions: list[Transaction]) -> list[Transaction]:
    return [
        txn
        for _, txn in sorted(
            enumerate(transactions),
            key=lambda item: (
                item[1].activity_date,
                item[1].process_date or item[1].activity_date,
                item[1].settle_date or item[1].activity_date,
                _intraday_rank(item[1]),
                -item[0],
            ),
        )
    ]


def scan_csv_slices(transactions: list[Transaction] | None) -> list[_CsvSlice]:
    """Replay FIFO and record matched closes plus unmatched sale remainders."""
    if not transactions:
        return []
    slices: list[_CsvSlice] = []
    grouped: dict[str, list[Transaction]] = defaultdict(list)
    for txn in transactions:
        grouped[txn.account_label or ""].append(txn)

    for account_label, group in grouped.items():
        if is_ira_account(account_label or None):
            continue
        open_lots: dict[str, list[TaxLot]] = {}
        warnings: list[str] = []
        unmatched_sells: list[tuple[str, str]] = []
        realized: list[RealizedEvent] = []
        sorted_txns = _sorted_transactions(group)
        for _day, day_txns in groupby(sorted_txns, key=lambda t: t.activity_date):
            day_list = list(day_txns)
            sprs = [t for t in day_list if t.trans_code == TransCode.SPR]
            rest = [t for t in day_list if t.trans_code != TransCode.SPR]
            _apply_stock_splits(open_lots, sprs, warnings)
            for txn in rest:
                before = len(realized)
                sell_codes = {
                    TransCode.SELL,
                    TransCode.STC,
                    TransCode.BTC,
                    TransCode.OEXP,
                    TransCode.OASGN,
                    TransCode.OEXCS,
                }
                remaining_before = None
                if txn.trans_code in sell_codes or (
                    txn.trans_code == TransCode.SELL
                ):
                    remaining_before = round(txn.quantity, 6)
                _process_transaction(
                    txn, open_lots, warnings, unmatched_sells, realized
                )
                new_events = realized[before:]
                closed_qty = sum(event.quantity for event in new_events)
                for event in new_events:
                    slices.append(
                        _CsvSlice(
                            symbol=event.symbol,
                            description=txn.description or event.symbol,
                            quantity=event.quantity,
                            proceeds=round(event.sale_proceeds, 2),
                            sale_date=event.sale_date,
                            settle_date=event.settle_date,
                            purchase_date=event.purchase_date,
                            total_basis=round(event.cost_basis, 2),
                            unmatched=False,
                            zero_basis=abs(event.cost_basis) <= CENTS,
                            asset_type=event.asset_type,
                            account_label=event.account_label,
                            is_short_option=txn.trans_code == TransCode.BTC,
                            long_term=event.is_long_term,
                        )
                    )
                if remaining_before is not None:
                    leftover = round(remaining_before - closed_qty, 6)
                    if leftover > 0.00001:
                        multiplier = (
                            100 if txn.asset_type == AssetType.OPTION else 1
                        )
                        proceeds = round(txn.price * leftover * multiplier, 2)
                        slices.append(
                            _CsvSlice(
                                symbol=txn.instrument,
                                description=txn.description or txn.instrument,
                                quantity=leftover,
                                proceeds=proceeds,
                                sale_date=txn.activity_date,
                                settle_date=txn.settle_date,
                                purchase_date=None,
                                total_basis=None,
                                unmatched=True,
                                zero_basis=False,
                                asset_type=txn.asset_type,
                                account_label=txn.account_label,
                                is_short_option=False,
                                long_term=False,
                            )
                        )
    return slices


def _account_name(label: Optional[str]) -> str:
    return account_display_name(label) or "Taxable"


def _assumed_box(acquired: Optional[date], sold: Optional[date]) -> str:
    if acquired and sold and (sold - acquired).days > 365:
        return "D"
    return "A"


def _is_option_lot(lot: Form1099BLot) -> bool:
    info = (lot.additional_info or "").lower()
    desc = (lot.description or "").upper()
    return (
        "option" in info
        or "CALL" in desc
        or "PUT" in desc
        or "index option" in info
    )


def _is_index_settlement(lot: Form1099BLot) -> bool:
    info = (lot.additional_info or "").lower()
    return "index option settlement" in info or (
        lot.symbol == "SPX" and (lot.cost_basis == 0.0) and not lot.cost_basis_blank
    )


def _basis_missing(lot: Form1099BLot) -> bool:
    if lot.cost_basis_blank or lot.cost_basis is None:
        return True
    return abs(float(lot.cost_basis)) <= CENTS


def _reason_for_lot(lot: Form1099BLot) -> str:
    if lot.cost_basis_blank or lot.cost_basis is None:
        return "Blank on your 1099-B"
    return "$0.00 on your 1099-B"


def _dates_near(lot: Form1099BLot, slice_: _CsvSlice) -> bool:
    sold = lot.date_sold
    if sold is None:
        return False
    return any(
        candidate and abs((candidate - sold).days) <= 2
        for candidate in (slice_.settle_date, slice_.sale_date)
    )


def _csv_gap_covered_by_1099(
    item: _CsvSlice,
    lots: list[Form1099BLot],
    year_slices: list[_CsvSlice],
) -> bool:
    """True when a same-year 1099 lot already represents this CSV gap."""
    for lot in lots:
        if (lot.symbol or "").upper() != item.symbol.upper():
            continue
        if not _dates_near(lot, item):
            continue
        same_sale = [
            other
            for other in year_slices
            if other.symbol.upper() == item.symbol.upper()
            and (other.account_label or "") == (item.account_label or "")
            and other.sale_date == item.sale_date
        ]
        if _slice_in_matching_subset(lot, same_sale, item):
            return True
    return False


def _slice_in_matching_subset(
    lot: Form1099BLot,
    candidates: list[_CsvSlice],
    item: _CsvSlice,
) -> bool:
    """True when some same-day subset matches the 1099 lot and includes item."""
    if not candidates or len(candidates) > 12:
        return False
    target_qty = float(lot.quantity)
    for mask in range(1, 1 << len(candidates)):
        chosen = [
            candidate
            for index, candidate in enumerate(candidates)
            if mask & (1 << index)
        ]
        if item not in chosen:
            continue
        qty = sum(candidate.quantity for candidate in chosen)
        proceeds = sum(candidate.proceeds for candidate in chosen)
        if abs(qty - target_qty) <= QTY_EPS and _cents_close(proceeds, lot.proceeds):
            return True
    return False


def _same_sale(
    lot: Form1099BLot,
    slice_: _CsvSlice,
) -> bool:
    if (lot.symbol or "").upper() != (slice_.symbol or "").upper():
        return False
    if abs(float(lot.quantity) - float(slice_.quantity)) > QTY_EPS:
        return False
    if not _cents_close(lot.proceeds, slice_.proceeds):
        return False
    sold = lot.date_sold
    if sold is None:
        return True
    if slice_.settle_date and sold == slice_.settle_date:
        return True
    if slice_.sale_date and sold == slice_.sale_date:
        return True
    if slice_.settle_date and abs((slice_.settle_date - sold).days) <= 2:
        return True
    if slice_.sale_date and abs((slice_.sale_date - sold).days) <= 2:
        return True
    return False


def _wash_for_row(
    *,
    symbol: str,
    sale_date: Optional[date],
    quantity: float,
    wash_flags: list[Any],
    wash_chains: list[Any],
    lot_wash: Optional[float],
    settle_date: Optional[date] = None,
) -> tuple[Optional[float], bool, bool]:
    """Return (amount, permanent, ambiguous)."""
    matches = []
    for flag in wash_flags or []:
        flag_symbol = getattr(flag, "symbol", None) or (
            flag.get("symbol") if isinstance(flag, dict) else None
        )
        flag_date = getattr(flag, "sale_date", None) or (
            flag.get("sale_date") if isinstance(flag, dict) else None
        )
        flag_qty = getattr(flag, "sale_quantity", None) or (
            flag.get("sale_quantity") if isinstance(flag, dict) else None
        )
        flag_date = _parse_date(flag_date)
        if (flag_symbol or "").upper() != (symbol or "").upper():
            continue
        sale_dates = {item for item in (sale_date, settle_date) if item is not None}
        if flag_date and sale_dates and flag_date not in sale_dates:
            continue
        if flag_qty is not None and abs(float(flag_qty) - float(quantity)) > QTY_EPS:
            continue
        matches.append(flag)
    permanent = False
    for chain in wash_chains or []:
        chain_symbol = getattr(chain, "symbol", None) or (
            chain.get("symbol") if isinstance(chain, dict) else None
        )
        if (chain_symbol or "").upper() != (symbol or "").upper():
            continue
        perm = getattr(chain, "permanent_disallowance", None)
        if perm is None and isinstance(chain, dict):
            perm = chain.get("permanent_disallowance")
        if perm:
            permanent = True
    if lot_wash and lot_wash > CENTS and not matches:
        return _money(lot_wash), permanent, False
    if len(matches) > 1:
        return None, permanent, True
    if len(matches) == 1:
        amount = getattr(matches[0], "disallowed_loss", None)
        if amount is None and isinstance(matches[0], dict):
            amount = matches[0].get("disallowed_loss")
        return _money(amount or 0.0), permanent, False
    return None, permanent, False


def _covered_box(box: str) -> bool:
    return (box or "").upper() in {"A", "D"}


def apply_row_values(row: CostBasisCheckRow) -> CostBasisCheckRow:
    """Fill Form 8949 columns from the original report plus any correction."""
    correction = row.correction
    reported = None if row.reported_basis_blank else row.reported_basis
    wash = row.wash_amount if row.wash_amount and row.wash_amount > CENTS else None
    codes: list[str] = []
    column_e: Optional[float] = reported
    adjustment: Optional[float] = 0.0
    gain: Optional[float] = None
    source = "Unknown"
    unresolved = True

    if correction is None:
        if row.original_date_acquired is not None or row.date_acquired is None:
            row.date_acquired = row.original_date_acquired
    elif correction.date_acquired:
        row.date_acquired = correction.date_acquired
    if row.box_assumed:
        row.form_8949_box = _assumed_box(row.date_acquired, row.date_sold)

    if row.review_needed and correction is None:
        row.column_e_basis = reported
        row.adjustment_code = ""
        row.adjustment_amount = None
        row.gain_loss = None
        row.basis_source = "Review needed"
        row.unresolved = True
        return row

    if correction is None:
        row.column_e_basis = reported
        row.adjustment_code = ""
        row.adjustment_amount = None
        row.gain_loss = None
        row.basis_source = "Unknown"
        row.unresolved = True
        return row

    corrected_basis = correction.total_basis
    if correction.kind == "confirm_zero":
        corrected_basis = 0.0
        source = "Confirmed $0 basis"
    elif correction.kind == "csv":
        source = "Basis from your CSV"
    else:
        source = "Entered total basis"

    if corrected_basis is None:
        row.unresolved = True
        row.basis_source = "Unknown"
        return row

    covered = _covered_box(row.form_8949_box) and not row.box_assumed
    reported_zero = reported is not None and abs(reported) <= CENTS
    if covered and reported_zero and abs(corrected_basis) > CENTS:
        column_e = 0.0
        codes.append("B")
        adjustment = _money(-corrected_basis)
    else:
        column_e = _money(corrected_basis)
        adjustment = 0.0

    if wash:
        codes.append("W")
        adjustment = _money((adjustment or 0.0) + wash)

    codes = sorted(set(codes))
    proceeds = row.proceeds
    if row.review_needed and "wash" in (row.review_reason or "").lower():
        gain = None
    elif column_e is None:
        gain = None
    else:
        # Gain uses corrected basis. Code B keeps reported $0 in column (e)
        # and puts the basis increase in column (g) as a negative adjustment.
        basis_for_gain = corrected_basis
        gain = _money(proceeds - basis_for_gain + (wash or 0.0))

    unresolved = False
    row.column_e_basis = column_e
    row.adjustment_code = "".join(codes)
    row.adjustment_amount = adjustment if codes else 0.0
    row.gain_loss = gain
    row.basis_source = source
    row.unresolved = unresolved
    return row


def _row_id(prefix: str, symbol: str, sold: Optional[date], qty: float, proceeds: float) -> str:
    sold_key = sold.isoformat() if sold else "none"
    return f"{prefix}:{symbol}:{sold_key}:{qty:.4f}:{proceeds:.2f}"


def _unique_row_id(base: str, used: set[str]) -> str:
    if base not in used:
        used.add(base)
        return base
    index = 2
    while f"{base}:{index}" in used:
        index += 1
    unique = f"{base}:{index}"
    used.add(unique)
    return unique


def build_cost_basis_check(
    *,
    transactions: list[Transaction] | None,
    realized_events: list[RealizedEvent] | None,
    supplemental: Supplemental1099Summary | None,
    tax_year: int,
    wash_flags: list[Any] | None = None,
    wash_chains: list[Any] | None = None,
    corrections: dict[str, Any] | None = None,
) -> CostBasisCheck:
    slices = scan_csv_slices(transactions)
    year_slices = [
        item
        for item in slices
        if item.sale_date.year == tax_year and not is_ira_account(item.account_label)
    ]
    taxable_sale_count = len(
        {
            (item.symbol, item.sale_date, item.quantity, item.proceeds)
            for item in year_slices
        }
    )

    used_row_ids: set[str] = set()
    same_year = bool(
        supplemental
        and is_same_year_1099_compare(supplemental.tax_year, tax_year)
    )
    expected_previous_year = tax_year - 1
    year_mismatch = bool(
        supplemental
        and supplemental.tax_year is not None
        and supplemental.tax_year not in (tax_year, expected_previous_year)
    )
    lots = list(supplemental.lots) if same_year and supplemental else []
    csv_only = not same_year
    contains_da = bool(supplemental and supplemental.contains_1099_da and same_year)

    used_slices: set[int] = set()
    rows: list[CostBasisCheckRow] = []

    def csv_match(lot: Form1099BLot) -> Optional[tuple[int, _CsvSlice]]:
        for index, item in enumerate(year_slices):
            if index in used_slices:
                continue
            if _same_sale(lot, item):
                return index, item
        return None

    if lots:
        for lot in lots:
            flagged = _basis_missing(lot)
            match = csv_match(lot)
            csv_slice = match[1] if match else None
            if match:
                used_slices.add(match[0])
            csv_gap = bool(csv_slice and (csv_slice.unmatched or csv_slice.zero_basis))
            if not flagged and not csv_gap:
                continue
            review = False
            review_reason = ""
            if lot.is_aggregate:
                review = True
                review_reason = "Review needed"
            if _is_index_settlement(lot):
                review = True
                review_reason = "Review needed"
            short_option = bool(csv_slice and csv_slice.is_short_option)
            if short_option:
                review = True
                review_reason = "Review needed"
            offer_csv = bool(
                csv_slice
                and not csv_slice.unmatched
                and csv_slice.total_basis is not None
                and not lot.is_aggregate
                and not _is_index_settlement(lot)
                and not short_option
            )
            wash_amount, wash_perm, wash_amb = _wash_for_row(
                symbol=lot.symbol,
                sale_date=lot.date_sold,
                quantity=lot.quantity,
                wash_flags=wash_flags or [],
                wash_chains=wash_chains or [],
                lot_wash=lot.wash_sale_disallowed,
                settle_date=csv_slice.settle_date if csv_slice else None,
            )
            if wash_amb:
                review = True
                review_reason = "Review needed"
            reason = _reason_for_lot(lot) if flagged else (
                "Purchase not in your CSV"
                if csv_slice and csv_slice.unmatched
                else "Purchase recorded at $0"
            )
            row = CostBasisCheckRow(
                row_id=_unique_row_id(
                    _row_id("1099", lot.symbol, lot.date_sold, lot.quantity, lot.proceeds),
                    used_row_ids,
                ),
                symbol=lot.symbol,
                description=lot.description or lot.symbol,
                account=_account_name(csv_slice.account_label if csv_slice else None),
                quantity=lot.quantity,
                proceeds=_money(lot.proceeds) or 0.0,
                date_sold=lot.date_sold,
                date_acquired=lot.date_acquired,
                original_date_acquired=lot.date_acquired,
                form_8949_box=lot.form_8949_box or "",
                box_assumed=False,
                reason="Review needed" if lot.is_aggregate else reason,
                reported_basis=None if lot.cost_basis_blank else lot.cost_basis,
                reported_basis_blank=bool(lot.cost_basis_blank or lot.cost_basis is None),
                csv_total_basis=csv_slice.total_basis if offer_csv else None,
                csv_date_acquired=csv_slice.purchase_date if offer_csv else None,
                offer_csv_basis=offer_csv,
                review_needed=review,
                review_reason=review_reason,
                is_option=_is_option_lot(lot),
                is_aggregate=lot.is_aggregate,
                wash_amount=wash_amount,
                wash_permanent=wash_perm,
            )
            rows.append(apply_row_values(row))

    for index, item in enumerate(year_slices):
        if index in used_slices:
            continue
        if not item.unmatched and not item.zero_basis:
            continue
        if lots and _csv_gap_covered_by_1099(item, lots, year_slices):
            continue
        assumed = _assumed_box(item.purchase_date, item.sale_date)
        reason = (
            "Purchase not in your CSV" if item.unmatched else "Purchase recorded at $0"
        )
        wash_amount, wash_perm, wash_amb = _wash_for_row(
            symbol=item.symbol,
            sale_date=item.sale_date,
            quantity=item.quantity,
            wash_flags=wash_flags or [],
            wash_chains=wash_chains or [],
            lot_wash=None,
            settle_date=item.settle_date,
        )
        review = wash_amb or item.is_short_option
        row = CostBasisCheckRow(
            row_id=_unique_row_id(
                _row_id("csv", item.symbol, item.sale_date, item.quantity, item.proceeds),
                used_row_ids,
            ),
            symbol=item.symbol,
            description=item.description or item.symbol,
            account=_account_name(item.account_label),
            quantity=item.quantity,
            proceeds=item.proceeds,
            date_sold=item.settle_date or item.sale_date,
            date_acquired=item.purchase_date,
            original_date_acquired=item.purchase_date,
            form_8949_box="" if lots else assumed,
            box_assumed=not lots,
            reason=reason,
            reported_basis=0.0 if item.zero_basis else None,
            reported_basis_blank=item.unmatched,
            csv_total_basis=item.total_basis if item.zero_basis else None,
            csv_date_acquired=item.purchase_date,
            offer_csv_basis=False,
            review_needed=review,
            review_reason="Review needed" if review else "",
            is_option=item.asset_type == AssetType.OPTION,
            wash_amount=wash_amount,
            wash_permanent=wash_perm,
        )
        if not lots:
            row.form_8949_box = assumed
        rows.append(apply_row_values(row))

    stored = corrections or {}
    rebuilt: list[CostBasisCheckRow] = []
    for row in rows:
        raw = stored.get(row.row_id)
        if raw:
            row.correction = (
                raw
                if isinstance(raw, CostBasisCorrection)
                else CostBasisCorrection.model_validate(raw)
            )
            row = apply_row_values(row)
        rebuilt.append(row)

    flagged_count = len(rebuilt)
    combined = round(sum(row.proceeds for row in rebuilt), 2)
    unresolved = sum(1 for row in rebuilt if row.unresolved)
    return CostBasisCheck(
        flagged_count=flagged_count,
        combined_proceeds=combined,
        taxable_sale_count=taxable_sale_count,
        rows=rebuilt,
        csv_only=csv_only,
        contains_1099_da=contains_da,
        da_notice=DA_NOTICE if contains_da else "",
        incomplete=unresolved > 0,
        unresolved_count=unresolved,
        year_mismatch=year_mismatch,
    )


def validate_manual_entry(
    *,
    total_basis_raw: Any,
    date_acquired_raw: Any,
    sale_date: Optional[date],
    confirm_zero: bool = False,
) -> tuple[Optional[float], Optional[date], Optional[str]]:
    if confirm_zero:
        acquired = _parse_date(date_acquired_raw)
        if date_acquired_raw not in (None, "") and acquired is None:
            return None, None, "Enter a valid acquisition date."
        if acquired and sale_date and acquired > sale_date:
            return None, None, "Acquisition date cannot be after the sale date."
        return 0.0, acquired, None
    if total_basis_raw is None or str(total_basis_raw).strip() == "":
        return None, None, "Enter a total basis."
    try:
        amount = float(str(total_basis_raw).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return None, None, "Enter a numeric total basis."
    if not math.isfinite(amount):
        return None, None, "Enter a numeric total basis."
    if amount < 0:
        return None, None, "Total basis cannot be negative."
    if abs(amount) <= CENTS:
        return None, None, "Use Confirm $0 basis to enter zero."
    acquired = _parse_date(date_acquired_raw)
    if date_acquired_raw in (None, "") or acquired is None:
        return None, None, "Enter an acquisition date."
    if sale_date and acquired > sale_date:
        return None, None, "Acquisition date cannot be after the sale date."
    return round(amount, 2), acquired, None


def apply_correction_to_check(
    check: CostBasisCheck,
    *,
    row_id: str,
    kind: str,
    total_basis: Any = None,
    date_acquired: Any = None,
) -> tuple[CostBasisCheck, Optional[str]]:
    row = next((item for item in check.rows if item.row_id == row_id), None)
    if row is None:
        return check, "That sale is not on this cost basis check."
    if row.review_needed and kind != "clear":
        return check, "This row needs review and cannot take an automatic correction."
    if kind == "clear":
        row.correction = None
        row.date_acquired = row.original_date_acquired
        apply_row_values(row)
    elif kind == "csv":
        if not row.offer_csv_basis or row.csv_total_basis is None:
            return check, "CSV basis is not available for this sale."
        row.correction = CostBasisCorrection(
            kind="csv",
            total_basis=row.csv_total_basis,
            date_acquired=row.csv_date_acquired,
        )
        apply_row_values(row)
    elif kind == "confirm_zero":
        amount, acquired, error = validate_manual_entry(
            total_basis_raw=0,
            date_acquired_raw=date_acquired or row.date_acquired,
            sale_date=row.date_sold,
            confirm_zero=True,
        )
        if error:
            return check, error
        row.correction = CostBasisCorrection(
            kind="confirm_zero",
            total_basis=0.0,
            date_acquired=acquired or row.date_acquired,
        )
        apply_row_values(row)
    elif kind == "manual":
        amount, acquired, error = validate_manual_entry(
            total_basis_raw=total_basis,
            date_acquired_raw=date_acquired,
            sale_date=row.date_sold,
        )
        if error:
            return check, error
        row.correction = CostBasisCorrection(
            kind="manual",
            total_basis=amount,
            date_acquired=acquired,
        )
        apply_row_values(row)
    else:
        return check, "Unknown correction."
    check.unresolved_count = sum(1 for item in check.rows if item.unresolved)
    check.incomplete = check.unresolved_count > 0
    return check, None


def corrections_from_check(check: CostBasisCheck) -> dict[str, Any]:
    stored: dict[str, Any] = {}
    for row in check.rows:
        if row.correction is None:
            continue
        stored[row.row_id] = row.correction.model_dump(mode="json")
    return stored
