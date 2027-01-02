"""Year-close packet: $49 one-time reconciliation download.

Builds a PDF from analysis JSON already returned by /api/portfolio/analyze.
Does not re-parse 1099 PDFs or rebuild wash-sale lots.

This is a reconciliation packet, not a filed Form 8949. Lot-matched 1099-B
is a worksheet for this run.
"""

from __future__ import annotations

import logging
import os
import time
from copy import deepcopy
from datetime import date, datetime
from io import BytesIO
from typing import Any, Optional

from code_w import packet_code_w_lines
from db import (
    _canonical_analysis_id,
    _canonical_analysis_uuid,
    lookup_packet_entitlement_for_tax_year,
)

logger = logging.getLogger(__name__)

PACKET_AMOUNT_CENTS = 4900
# Display-only snapshot field. PDF text, lot-count checks, and guest-claim
# equality ignore it. A paid snapshot saved before this key existed asks the
# client to re-analyze instead of erroring.
WASH_SALE_CHAINS_SNAPSHOT_KEY = "wash_sale_chains"
# Full harvest rows for a later season unlock. The public analyze body
# may only have counts. PDF text ignores this key.
HARVEST_CHECKS_SNAPSHOT_KEY = "harvest_checks"
WASH_SALE_CHAINS_REANALYZE_HINT = "Re-analyze to see wash-sale chains"
OPEN_LOTS_REANALYZE_HINT = "Re-analyze to see the lot table"
PACKET_PRODUCT_NAME = "Year-close packet"
PACKET_METADATA_PRODUCT = "year_close_packet"
PACKET_CHECKOUT_SUBMIT_MESSAGE = (
    "One payment. Your year-close PDF is ready when you return to OptionsTaxHub."
)


def packet_checkout_name(tax_year: int) -> str:
    """Stripe Checkout product name for this run's tax year."""
    return f"OptionsTaxHub {int(tax_year)} Season Unlock"


def packet_checkout_description(tax_year: int) -> str:
    """Stripe Checkout product description aimed at DIY filers."""
    year = int(tax_year)
    return (
        f"Robinhood {year} year-close for doing your own taxes: lot table, "
        "wash-sale chains, and 1099-B reconciliation to check against "
        "TurboTax, H&R Block, or FreeTaxUSA. Not tax advice. "
        "Share it with your tax pro if you use one."
    )

PACKET_DISCLAIMER = (
    "This is a reconciliation packet, not a filed Form 8949. "
    "The $49 buys this downloadable year-close PDF: lot-level 1099 "
    "reconciliation (Lot-matched 1099-B), wash chains, and harvest notes, "
    "plus updates for that tax year. It does not change the free 1099 totals, "
    "harvest queue, or wash-sale radar."
)

SETTLEMENT_DATE_FAQ = (
    "Robinhood 1099 uses settlement date. Matched lots still show both dates "
    "so the split is visible."
)

HARVEST_TITLE = "Harvest queue"
HARVEST_INTRO = (
    "Open lots with unrealized losses and estimated federal tax savings "
    "for this run. Not a filed Form 8949."
)
WASH_EVENTS_TITLE = "Wash-sale radar"

LOT_MATCH_TITLE = "Lot-matched 1099-B"
LOT_MATCH_INTRO = (
    "Reconciliation worksheet, not a filed Form 8949. "
    "Matched: paired lots whose 1099 sold date equals the export trade date. "
    "Gap: paired lots with a settlement vs trade-date split. "
    "Unmatched: 1099 only (on the 1099, not in the export) and export only "
    "(in the export, not on the 1099)."
)
OPEN_LOTS_TITLE = "Lot table"
WASH_CHAINS_TITLE = "Wash-sale chains"
SUMMARY_TOTALS_TITLE = "Summary totals"
PARTIAL_1099_ACCOUNTS_ONLY_LABEL = "1099 accounts only"
LOT_STATUS_LABELS = {
    "matched": "Matched",
    "matched_settlement_gap": "Settlement gap",
    "1099_only": "1099 only",
    "csv_only": "Export only",
}
WASH_CHAIN_STATUS_LABELS = {
    "matches": "Matches",
    "differs": "Differs",
    "not_on_1099": "Not on your 1099",
    "on_1099_only": "On your 1099 only",
    "not_compared": "Not compared",
}
LINES_PER_PDF_PAGE = 42
PDF_WRAP_WIDTH = 96

OPTIONS_WASH_SALE_FAQ = (
    "Options and credit-spread wash-sale treatment can differ from the "
    "broker 1099. We show the 1099 wash-sale disallowed figure as reported."
)

COMPARE_TITLE = "1099 vs your export"
WASH_ADJUSTED_NETS_COPY = (
    "Short-term and long-term nets include wash-sale disallowed "
    "(1099 definition); wash is also shown separately."
)
COMPARE_INTRO = (
    "Two columns, totals only. Broker 1099 uses settlement date; "
    "this export uses trade date. " + WASH_ADJUSTED_NETS_COPY
)
OPEN_LOT_OPTION_MULTIPLIER = 100
UNKNOWN_1099_YEAR_COPY = (
    "1099 tax year could not be determined; shown as a supplement — "
    "not a previous-year mismatch and not a same-year compare."
)
PREVIOUS_YEAR_SUPPLEMENT_COPY = (
    "1099 tax year does not match this export; shown as a previous-year supplement."
)
COMPARE_BROKER_HEADER = "Broker 1099 (settlement date)"
COMPARE_EXPORT_HEADER = "This export (trade date)"
COMPARE_GAP_COPY = (
    "The 1099 uses settlement date and the export uses trade date. "
    "That is not a software bug."
)

# Process-local cache for guest rows and same-worker tests. Signed-in
# checkout, confirm, and download read year_close_packet_snapshots.
# Download renders that owner-year snapshot only.
# Unpaid durable rows expire after 24h. Paid rows keep packet_payload
# until the user deletes the source analysis, which nulls the payload
# and keeps the receipt. A cleared paid snapshot is a recoverable error.
# Guest rows here: 1h unpaid, 24h after pay, cap 64.
PACKET_STORE: dict[str, dict[str, Any]] = {}


def _same_packet_owner(stored: Any, user_id: str) -> bool:
    """True only when both sides are the same owner.

    Blank guest state matches another blank caller. It does not match a
    signed-in user; adopting that snapshot requires an exact payload match.
    """
    return (stored or "") == (user_id or "")


def _claim_packet_owner(rec: dict[str, Any], user_id: str) -> None:
    """No-op. Blank guest rows are adopted only by adopt_guest_packet."""
    return None

# Guest analyses are stored under an empty user_id. Without TTL + a cap this
# dict grows without bound on every unauthenticated POST /analyze.
ANON_PACKET_TTL_SECONDS = 60 * 60
ANON_PAID_PACKET_TTL_SECONDS = 24 * 60 * 60
ANON_PACKET_STORE_MAX = 64


def reset_packet_store() -> None:
    """Clear entitlements (tests only)."""
    PACKET_STORE.clear()


def _packet_is_anonymous(rec: dict[str, Any]) -> bool:
    return not rec.get("user_id")


def _packet_created_at(rec: dict[str, Any]) -> float:
    created = rec.get("created_at")
    try:
        return float(created)
    except (TypeError, ValueError):
        return 0.0


def _packet_is_expired(rec: dict[str, Any], now: float) -> bool:
    ttl = (
        ANON_PAID_PACKET_TTL_SECONDS
        if rec.get("paid")
        else ANON_PACKET_TTL_SECONDS
    )
    created = rec.get("created_at")
    if created is None:
        return True
    return now - _packet_created_at(rec) > ttl


def purge_packet_store(now: float | None = None) -> None:
    """Expire and cap anonymous PACKET_STORE entries so memory cannot grow unbounded."""
    current = time.time() if now is None else now
    expired = [
        key
        for key, rec in list(PACKET_STORE.items())
        if _packet_is_anonymous(rec) and _packet_is_expired(rec, current)
    ]
    for key in expired:
        PACKET_STORE.pop(key, None)

    anon_keys = [
        key for key, rec in PACKET_STORE.items() if _packet_is_anonymous(rec)
    ]
    overflow = len(anon_keys) - ANON_PACKET_STORE_MAX
    if overflow <= 0:
        return

    def eviction_order(key: str) -> tuple[int, float]:
        rec = PACKET_STORE[key]
        paid = 1 if rec.get("paid") else 0
        return (paid, _packet_created_at(rec))

    anon_keys.sort(key=eviction_order)
    for key in anon_keys[:overflow]:
        PACKET_STORE.pop(key, None)


def _new_packet_record(
    user_id: str,
    *,
    payload: dict[str, Any] | None,
    paid: bool,
    session_ids: set[str],
    created_at: float | None = None,
) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "payload": payload,
        "paid": paid,
        "session_ids": session_ids,
        "created_at": created_at if created_at is not None else time.time(),
    }


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any) -> Optional[int]:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _money(value: float) -> str:
    return f"${value:,.2f}"


def combined_1099_wash_sale_disallowed(supplemental: dict[str, Any] | None) -> float:
    if not supplemental:
        return 0.0
    return round(
        _as_float(supplemental.get("short_term_wash_sale_disallowed"))
        + _as_float(supplemental.get("long_term_wash_sale_disallowed")),
        2,
    )


def is_same_year_1099_compare(
    form_1099_tax_year: Any,
    analysis_tax_year: Any,
) -> bool:
    """True only when 1099 tax year equals the dashboard/analysis tax year.

    A 2024 fixture against a 2026 sample is a previous-year supplement, not a
    same-year compare. Missing years never fake a match.
    """
    form_year = _as_int(form_1099_tax_year)
    analysis_year = _as_int(analysis_tax_year)
    return form_year is not None and analysis_year is not None and form_year == analysis_year


def csv_wash_sale_disallowed_total(analysis: dict[str, Any]) -> float:
    """Wash-sale disallowed as reported on CSV flags (trade date), not 1099 lots."""
    return round(
        sum(
            _as_float(flag.get("disallowed_loss"))
            for flag in analysis.get("wash_sale_flags") or []
        ),
        2,
    )


def export_net_matching_1099(raw_fifo_net: float, wash_disallowed: float) -> float:
    """Fold classified CSV wash into FIFO net so it matches 1099 net.

    1099 net = (proceeds − basis) + wash-sale disallowed. Export net_st from
    _compute_realized_summary is raw FIFO. Adding CSV wash_sale_flags
    disallowed_loss aligns the export column with that definition. Do not use
    1099 wash here — those lots are a different universe.
    """
    return round(_as_float(raw_fifo_net) + _as_float(wash_disallowed), 2)


# Same threshold as csv_parser / harvesting: held more than 365 days = long-term.
LONG_TERM_HOLDING_DAYS = 365


def _as_date(value: Any) -> Optional[date]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def wash_flag_is_long_term(flag: dict[str, Any]) -> bool:
    """True when the washed sale was held more than 365 days.

    Holding term uses purchase_date vs sale_date, falling back to repurchase
    on the existing flag object. Missing dates default to short-term so we
    never invent a long-term bucket.
    """
    start = _as_date(flag.get("purchase_date"))
    end = _as_date(flag.get("sale_date")) or _as_date(flag.get("repurchase_date"))
    if start is None or end is None:
        return False
    return (end - start).days > LONG_TERM_HOLDING_DAYS


def classified_csv_wash(analysis: dict[str, Any]) -> tuple[float, float]:
    """Split CSV wash into ST/LT from each flag's underlying sale term.

    Do not allocate to ST losses first. A long-term disallowed sale stays LT
    even when short-term loss buckets have room.
    """
    short_term = 0.0
    long_term = 0.0
    for flag in analysis.get("wash_sale_flags") or []:
        amount = max(_as_float(flag.get("disallowed_loss")), 0.0)
        if amount <= 0:
            continue
        if wash_flag_is_long_term(flag):
            long_term += amount
        else:
            short_term += amount
    return round(short_term, 2), round(long_term, 2)


def _realized_summary(analysis: dict[str, Any]) -> dict[str, Any] | None:
    summary = analysis.get("summary")
    if not isinstance(summary, dict):
        return None
    realized = summary.get("realized_summary")
    if not isinstance(realized, dict):
        return None
    return realized


def _has_realized_nets(realized: dict[str, Any] | None) -> bool:
    if not realized:
        return False
    return realized.get("net_st") is not None or realized.get("net_lt") is not None


def export_realized_totals(analysis: dict[str, Any]) -> dict[str, float]:
    realized = _realized_summary(analysis)
    wash = csv_wash_sale_disallowed_total(analysis)
    if not _has_realized_nets(realized):
        # Missing/null realized_summary must stay $0, not leftover wash as +ST.
        return {
            "short_term_net": 0.0,
            "long_term_net": 0.0,
            "wash_sale_disallowed": wash,
        }
    assert realized is not None
    st_wash, lt_wash = classified_csv_wash(analysis)
    return {
        "short_term_net": export_net_matching_1099(realized.get("net_st"), st_wash),
        "long_term_net": export_net_matching_1099(realized.get("net_lt"), lt_wash),
        "wash_sale_disallowed": wash,
    }


def packet_summary_export_totals_present(payload: dict[str, Any]) -> bool:
    return (
        payload.get("summary_export_short_term_net") is not None
        and payload.get("summary_export_long_term_net") is not None
        and payload.get("summary_export_wash_sale_disallowed") is not None
    )


def legacy_partial_1099_summary(payload: dict[str, Any]) -> bool:
    """True when a stored packet lacks whole-export summary fields and only
    1099-covered accounts were stored in the export_* totals.
    """
    if packet_summary_export_totals_present(payload):
        return False
    return bool(
        payload.get("coverage_note")
        and payload.get("form_1099_applied")
        and payload.get("same_year_compare")
    )


def _combined_account_export_totals(
    analysis: dict[str, Any],
) -> dict[str, float] | None:
    combined = next(
        (row for row in _account_rows(analysis) if row.get("kind") == "combined"),
        None,
    )
    if combined is None:
        return None
    if (
        combined.get("export_short_term") is None
        or combined.get("export_long_term") is None
        or combined.get("export_wash") is None
    ):
        return None
    return {
        "short_term_net": _as_float(combined.get("export_short_term")),
        "long_term_net": _as_float(combined.get("export_long_term")),
        "wash_sale_disallowed": _as_float(combined.get("export_wash")),
    }


def whole_export_totals_from_analysis(
    analysis: dict[str, Any],
    *,
    tax_year: int | None = None,
) -> dict[str, float] | None:
    """Whole-export totals from a saved analysis. Same calculation as new packets."""
    realized = _realized_summary(analysis)
    realized_year = _as_int((realized or {}).get("tax_year"))
    if _has_realized_nets(realized) and (
        tax_year is None or realized_year is None or realized_year == tax_year
    ):
        return export_realized_totals(analysis)
    return _combined_account_export_totals(analysis)


def payload_with_recomputed_summary_totals(
    payload: dict[str, Any],
    analysis: dict[str, Any] | None,
    *,
    tax_year: int | None = None,
) -> dict[str, Any]:
    """Render copy with whole-export summary totals. Does not mutate payload."""
    if not legacy_partial_1099_summary(payload) or not isinstance(analysis, dict):
        return payload
    totals = whole_export_totals_from_analysis(analysis, tax_year=tax_year)
    if totals is None:
        return payload
    rendered = dict(payload)
    rendered["summary_export_short_term_net"] = totals["short_term_net"]
    rendered["summary_export_long_term_net"] = totals["long_term_net"]
    rendered["summary_export_wash_sale_disallowed"] = totals["wash_sale_disallowed"]
    return rendered


def csv_wash_sale_lots(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    """One wash-sale event per CSV flag. Do not also dump replacement tax lots."""
    lots: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()

    for flag in analysis.get("wash_sale_flags") or []:
        amount = round(_as_float(flag.get("disallowed_loss")), 2)
        if amount <= 0:
            continue
        row = {
            "symbol": flag.get("symbol") or "",
            "sale_date": str(flag.get("sale_date") or ""),
            "repurchase_date": str(flag.get("repurchase_date") or ""),
            "disallowed_loss": amount,
            "sale_quantity": _as_float(flag.get("sale_quantity")),
            "explanation": flag.get("explanation") or "",
            "source": "csv_wash_sale_flag",
        }
        key = (
            row["symbol"],
            row["sale_date"],
            row["repurchase_date"],
            row["disallowed_loss"],
        )
        if key in seen:
            continue
        seen.add(key)
        lots.append(row)

    return lots


def harvest_opportunities(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    """Harvest rows from existing suggestions. No engine rewrite."""
    rows: list[dict[str, Any]] = []
    for suggestion in analysis.get("suggestions") or []:
        if not isinstance(suggestion, dict):
            if hasattr(suggestion, "model_dump"):
                suggestion = suggestion.model_dump(mode="json")
            else:
                continue
        savings = round(_as_float(suggestion.get("tax_savings_estimate")), 2)
        loss = round(_as_float(suggestion.get("estimated_loss")), 2)
        if savings <= 0 and loss <= 0:
            continue
        ticker = suggestion.get("symbol") or "UNKNOWN"
        label = suggestion.get("display_label") or ticker
        suggestion_id = str(suggestion.get("suggestion_id") or "")
        rows.append(
            {
                "symbol": ticker,
                "display_label": label,
                "suggestion_id": suggestion_id,
                "lot_details": str(suggestion.get("lot_details") or ""),
                "quantity": _as_float(suggestion.get("quantity")),
                "purchase_date": _purchase_date_from_row(suggestion),
                "cost_basis_per_share": _as_float(
                    suggestion.get("cost_basis_per_share")
                ),
                "term": "LT" if suggestion.get("is_long_term") else "ST",
                "estimated_federal_savings": savings,
                "estimated_loss": loss,
                "wash_sale_risk": bool(suggestion.get("wash_sale_risk")),
                "wash_sale_explanation": str(
                    suggestion.get("wash_sale_explanation") or ""
                ),
            }
        )
    return rows


def _account_rows(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    rows = analysis.get("account_reconciles") or []
    dumped: list[dict[str, Any]] = []
    for raw in rows:
        if hasattr(raw, "model_dump"):
            raw = raw.model_dump(mode="json")
        if isinstance(raw, dict):
            dumped.append(raw)
    return dumped


def _account_compares(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Taxable tabs whose broker totals came from a 1099."""
    return [
        row
        for row in rows
        if row.get("kind") == "taxable" and row.get("broker_wash") is not None
    ]


def _sum_account_field(rows: list[dict[str, Any]], key: str) -> float:
    return round(sum(_as_float(row.get(key)) for row in rows), 2)


def _form_year_from_rows(
    rows: list[dict[str, Any]],
    fallback: int | None,
) -> int | None:
    years = {
        year
        for row in rows
        if (year := _as_int(row.get("form_tax_year"))) is not None
    }
    if len(years) == 1:
        return next(iter(years))
    return fallback


def _broker_name_from_rows(rows: list[dict[str, Any]]) -> str:
    names = {
        str(row.get("form_broker_name") or "")
        for row in rows
        if row.get("form_broker_name")
    }
    if len(names) == 1:
        return next(iter(names))
    return ""


def _account_comparison(
    rows: list[dict[str, Any]],
    supplemental: dict[str, Any] | None,
    analysis_tax_year: int | None,
) -> dict[str, Any] | None:
    """1099 compare taken from the dashboard's account rows.

    None means there is no per-account view, so the single supplemental 1099
    stays the source. Rows win even when that single file is also present.
    """
    if not rows:
        return None
    taxable = [row for row in rows if row.get("kind") == "taxable"]
    covered = [row for row in taxable if row.get("broker_wash") is not None]
    combined = next((row for row in rows if row.get("kind") == "combined"), None)
    source = list(covered)
    if not source and combined is not None and combined.get("broker_wash") is not None:
        source = [combined]
    coverage_note = ""
    if covered and len(covered) < len(taxable) and combined is not None:
        coverage_note = str(combined.get("note") or "")
    notes: list[str] = []
    if not source:
        for row in rows:
            if row.get("kind") == "ira":
                continue
            note = str(row.get("note") or "").strip()
            if note and note not in notes:
                notes.append(note)
    export_rows = source or taxable
    form_year = _form_year_from_rows(source, analysis_tax_year) if source else None
    legacy_year = _as_int((supplemental or {}).get("tax_year"))
    prior_year = bool(
        source
        and legacy_year is not None
        and legacy_year != analysis_tax_year
        and legacy_year != form_year
    )
    return {
        "form_applied": bool(source),
        "form_1099_tax_year": form_year,
        "same_year": is_same_year_1099_compare(form_year, analysis_tax_year),
        "unknown_year": False,
        "broker_name": _broker_name_from_rows(source),
        "short_term_proceeds": _sum_account_field(source, "broker_short_term_proceeds"),
        "long_term_proceeds": _sum_account_field(source, "broker_long_term_proceeds"),
        "short_term_net": _sum_account_field(source, "broker_short_term"),
        "long_term_net": _sum_account_field(source, "broker_long_term"),
        "short_term_wash": _sum_account_field(source, "broker_short_term_wash"),
        "long_term_wash": _sum_account_field(source, "broker_long_term_wash"),
        "wash_1099": _sum_account_field(source, "broker_wash"),
        "export_totals": {
            "short_term_net": _sum_account_field(export_rows, "export_short_term"),
            "long_term_net": _sum_account_field(export_rows, "export_long_term"),
            "wash_sale_disallowed": _sum_account_field(export_rows, "export_wash"),
        },
        "coverage_note": coverage_note,
        "account_notes": notes,
        "prior_year_supplement": prior_year,
    }


def build_packet_payload(
    analysis: dict[str, Any],
    *,
    analysis_id: str = "",
) -> dict[str, Any]:
    """Structured year-close packet from existing analysis JSON (no re-parse)."""
    supplemental = analysis.get("supplemental_1099") or None
    tax_profile = analysis.get("tax_profile") or {}
    wash_lots = csv_wash_sale_lots(analysis)
    account_rows = _account_rows(analysis)
    compares = _account_compares(account_rows)
    whole_export = export_realized_totals(analysis)
    st_proceeds = _as_float((supplemental or {}).get("short_term_proceeds"))
    lt_proceeds = _as_float((supplemental or {}).get("long_term_proceeds"))
    wash_1099 = combined_1099_wash_sale_disallowed(supplemental)
    analysis_tax_year = _as_int(tax_profile.get("tax_year"))
    form_1099_tax_year = _as_int((supplemental or {}).get("tax_year"))
    same_year = bool(supplemental) and is_same_year_1099_compare(
        form_1099_tax_year, analysis_tax_year
    )
    unknown_year = bool(supplemental) and form_1099_tax_year is None
    export_totals = whole_export
    broker_name = (supplemental or {}).get("broker_name") or ""
    short_term_net = _as_float((supplemental or {}).get("short_term_net_gain"))
    long_term_net = _as_float((supplemental or {}).get("long_term_net_gain"))
    short_term_wash = _as_float(
        (supplemental or {}).get("short_term_wash_sale_disallowed")
    )
    long_term_wash = _as_float(
        (supplemental or {}).get("long_term_wash_sale_disallowed")
    )
    form_applied = bool(supplemental)
    coverage_note = ""
    account_notes: list[str] = []
    prior_year_supplement = False
    account_view = _account_comparison(account_rows, supplemental, analysis_tax_year)
    if account_view is not None:
        # Per-account rows are the dashboard's source. A leftover single 1099
        # does not replace them, including when it is a prior year or covers
        # only one of the accounts.
        form_applied = account_view["form_applied"]
        form_1099_tax_year = account_view["form_1099_tax_year"]
        same_year = account_view["same_year"]
        unknown_year = account_view["unknown_year"]
        broker_name = account_view["broker_name"]
        st_proceeds = account_view["short_term_proceeds"]
        lt_proceeds = account_view["long_term_proceeds"]
        short_term_net = account_view["short_term_net"]
        long_term_net = account_view["long_term_net"]
        short_term_wash = account_view["short_term_wash"]
        long_term_wash = account_view["long_term_wash"]
        wash_1099 = account_view["wash_1099"]
        export_totals = account_view["export_totals"]
        coverage_note = account_view["coverage_note"]
        account_notes = account_view["account_notes"]
        prior_year_supplement = account_view["prior_year_supplement"]
    lot_report = _lot_match_payload(analysis.get("lot_match_report"))
    harvest = harvest_opportunities(analysis)
    realized = _realized_summary(analysis) or {}
    return {
        "analysis_id": analysis_id or analysis.get("analysis_id") or "",
        "product_name": PACKET_PRODUCT_NAME,
        "price_cents": PACKET_AMOUNT_CENTS,
        "disclaimer": PACKET_DISCLAIMER,
        "analysis_tax_year": analysis_tax_year,
        "form_1099_tax_year": form_1099_tax_year,
        "form_1099_applied": form_applied,
        "same_year_compare": same_year,
        "unknown_1099_year": unknown_year,
        "broker_name": broker_name,
        "short_term_proceeds": st_proceeds,
        "long_term_proceeds": lt_proceeds,
        "short_term_net_gain": short_term_net,
        "long_term_net_gain": long_term_net,
        "short_term_wash_sale_disallowed": short_term_wash,
        "long_term_wash_sale_disallowed": long_term_wash,
        "account_compares": compares,
        "coverage_note": coverage_note,
        "account_notes": account_notes,
        "prior_year_supplement": prior_year_supplement,
        "wash_sale_disallowed_1099": wash_1099,
        "export_short_term_net": export_totals["short_term_net"],
        "export_long_term_net": export_totals["long_term_net"],
        "export_wash_sale_disallowed": export_totals["wash_sale_disallowed"],
        "summary_export_short_term_net": whole_export["short_term_net"],
        "summary_export_long_term_net": whole_export["long_term_net"],
        "summary_export_wash_sale_disallowed": whole_export["wash_sale_disallowed"],
        "csv_wash_sale_lots": wash_lots,
        "harvest_opportunities": harvest,
        "lot_match_report": lot_report,
        "open_lots": open_lots_from_analysis(analysis),
        "export_transactions_count": _as_int(realized.get("transactions_count")) or 0,
        "settlement_date_faq": SETTLEMENT_DATE_FAQ,
        "options_wash_sale_faq": OPTIONS_WASH_SALE_FAQ,
        "compare_gap_copy": COMPARE_GAP_COPY if same_year else "",
    }


def _human_status_label(status: Any, labels: dict[str, str]) -> str:
    key = str(status or "").strip()
    if key in labels:
        return labels[key]
    if "_" in key:
        return key.replace("_", " ")
    return key


def lot_status_label(status: Any) -> str:
    return _human_status_label(status, LOT_STATUS_LABELS) or "Lot"


def wash_chain_status_label(
    status: Any,
    difference: Any = None,
    cross_account: bool = False,
) -> str:
    key = str(status or "").strip()
    if cross_account and key == "not_on_1099":
        return "Not on your 1099: cross-account"
    if key == "differs":
        return f"Differs by {_money(_as_float(difference))}"
    return _human_status_label(key, WASH_CHAIN_STATUS_LABELS) or "Not compared"


def open_lots_from_analysis(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    """Compact open-lot rows for a paid packet that has no 1099 lot match."""
    rows: list[dict[str, Any]] = []
    for raw in analysis.get("tax_lots") or []:
        if hasattr(raw, "model_dump"):
            raw = raw.model_dump(mode="json")
        if not isinstance(raw, dict):
            continue
        symbol = str(raw.get("symbol") or raw.get("description") or "").strip()
        if not symbol:
            continue
        pnl = raw.get("unrealized_pnl")
        rows.append(
            {
                "symbol": symbol,
                "description": str(raw.get("description") or "").strip(),
                "contract_label": str(raw.get("contract_label") or "").strip(),
                "asset_type": str(raw.get("asset_type") or "").strip(),
                "is_short_position": bool(raw.get("is_short_position")),
                "price_kind": str(raw.get("price_kind") or "").strip() or None,
                "quantity": _as_float(raw.get("quantity")),
                "purchase_date": str(raw.get("purchase_date") or "")[:10],
                "cost_basis_per_share": _as_float(raw.get("cost_basis_per_share")),
                "total_cost_basis": _as_float(raw.get("total_cost_basis")),
                "unrealized_pnl": None if pnl is None else _as_float(pnl),
                "wash_sale_disallowed": _as_float(raw.get("wash_sale_disallowed")),
            }
        )
    if rows:
        return rows
    for raw in analysis.get("positions") or []:
        if hasattr(raw, "model_dump"):
            raw = raw.model_dump(mode="json")
        if not isinstance(raw, dict):
            continue
        symbol = str(raw.get("symbol") or raw.get("display_label") or "").strip()
        if not symbol:
            continue
        pnl = raw.get("unrealized_pnl")
        rows.append(
            {
                "symbol": symbol,
                "description": str(raw.get("display_label") or "").strip(),
                "contract_label": str(raw.get("contract_label") or "").strip(),
                "asset_type": str(raw.get("asset_type") or "").strip(),
                "is_short_position": bool(raw.get("is_short_position")),
                "price_kind": str(raw.get("price_kind") or "").strip() or None,
                "quantity": _as_float(raw.get("quantity")),
                "purchase_date": str(raw.get("earliest_purchase_date") or "")[:10],
                "cost_basis_per_share": _as_float(raw.get("avg_cost_basis")),
                "total_cost_basis": _as_float(raw.get("total_cost_basis")),
                "unrealized_pnl": None if pnl is None else _as_float(pnl),
                "wash_sale_disallowed": 0.0,
            }
        )
    return rows


def _lot_match_payload(raw: Any) -> dict[str, Any] | None:
    if raw is None:
        return None
    if hasattr(raw, "model_dump"):
        dumped = raw.model_dump(mode="json")
        return dumped if isinstance(dumped, dict) else None
    if isinstance(raw, dict):
        return raw
    return None


def _report_rows(report: dict[str, Any] | None, key: str) -> list[dict[str, Any]]:
    if not report:
        return []
    rows = report.get(key) or []
    return [row for row in rows if isinstance(row, dict)]


def _fmt_date(value: Any) -> str:
    if value is None or value == "":
        return "-"
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    return text[:10] if text else "—"


def _wash_event_line(lot: dict[str, Any]) -> str:
    symbol = lot.get("symbol") or "UNKNOWN"
    return (
        f"{symbol} {_money(lot.get('disallowed_loss') or 0)} disallowed  "
        f"sale {_fmt_date(lot.get('sale_date'))}  "
        f"repurchase {_fmt_date(lot.get('repurchase_date'))}"
    )


def _iso_date_token(value: Any) -> str:
    token = str(value or "").strip()[:10]
    if len(token) != 10:
        return ""
    try:
        date.fromisoformat(token)
        return token
    except ValueError:
        return ""


def _purchase_date_from_row(row: dict[str, Any]) -> str:
    """ISO purchase date from compact JSON or suggestion_id. No engine rewrite."""
    explicit = _iso_date_token(row.get("purchase_date"))
    if explicit:
        return explicit
    sid = str(row.get("suggestion_id") or "").strip()
    parts = [part for part in sid.split("::") if part]
    if len(parts) >= 4:
        return _iso_date_token(parts[3])
    return ""


def _harvest_lot_key(row: dict[str, Any]) -> str:
    """lot_details when present, else suggestion_id — one unique lot token."""
    details = str(row.get("lot_details") or "").strip()
    if details:
        return details
    return str(row.get("suggestion_id") or "").strip()


def _harvest_symbol_term_key(row: dict[str, Any]) -> tuple[str, str]:
    label = str(row.get("display_label") or row.get("symbol") or "UNKNOWN")
    term = str(row.get("term") or "ST")
    return (label, term)


def _harvest_collision_keys(rows: list[dict[str, Any]]) -> set[tuple[str, str]]:
    counts: dict[tuple[str, str], int] = {}
    for row in rows:
        key = _harvest_symbol_term_key(row)
        counts[key] = counts.get(key, 0) + 1
    return {key for key, count in counts.items() if count > 1}


def _harvest_lines(row: dict[str, Any], *, colliding: bool = False) -> list[str]:
    """Each harvest row keeps qty + purchase date + lot_details/suggestion_id.

    Purchase date stays on the first line so two AMD ST qty-10 lots cannot
    wrap into identical symbol/term/qty lines. Explanation is never appended
    onto the savings/risk phrase.
    """
    label = row.get("display_label") or row.get("symbol") or "UNKNOWN"
    term = row.get("term") or "ST"
    qty = _as_float(row.get("quantity"))
    identity = f"{label}  {term}  qty {qty:g}"
    opened = _purchase_date_from_row(row)
    if opened:
        identity = f"{identity}  {opened}"
    elif colliding:
        basis = _as_float(row.get("cost_basis_per_share"))
        if basis:
            identity = f"{identity}  basis {_money(basis)}"
    lot_key = _harvest_lot_key(row)
    lot_key_on_identity = False
    if lot_key and len(f"{identity}  {lot_key}") <= PDF_WRAP_WIDTH:
        identity = f"{identity}  {lot_key}"
        lot_key_on_identity = True
    savings = _money(row.get("estimated_federal_savings") or 0)
    money = (
        f"wash-sale risk - not clean federal savings {savings}"
        if row.get("wash_sale_risk")
        else f"estimated federal savings {savings}"
    )
    combined = f"{identity}  {money}"
    lines = (
        [combined]
        if len(combined) <= PDF_WRAP_WIDTH
        else [identity, money]
    )
    if lot_key and not lot_key_on_identity:
        lines.insert(1, lot_key)
    if row.get("wash_sale_risk"):
        explanation = str(row.get("wash_sale_explanation") or "").strip()
        if explanation:
            lines.append(explanation)
    return lines


def harvest_plain_text(payload: dict[str, Any]) -> str:
    rows = payload.get("harvest_opportunities") or []
    lines = [HARVEST_TITLE, HARVEST_INTRO, ""]
    if rows:
        collisions = _harvest_collision_keys(rows)
        for row in rows:
            colliding = _harvest_symbol_term_key(row) in collisions
            lines.extend(_harvest_lines(row, colliding=colliding))
    else:
        lines.append("None this run.")
    return "\n".join(lines)


def _lot_line(row: dict[str, Any]) -> str:
    symbol = row.get("symbol") or row.get("description") or "UNKNOWN"
    qty = _as_float(row.get("quantity"))
    status = lot_status_label(row.get("status"))
    return (
        f"{status} {symbol} qty {qty:g}  "
        f"1099 {_fmt_date(row.get('date_sold_1099'))} {_money(row.get('proceeds_1099') or 0)}  "
        f"export {_fmt_date(row.get('export_trade_date'))} {_money(row.get('proceeds_export') or 0)}"
    )


def _open_lot_label(row: dict[str, Any]) -> str:
    symbol = str(row.get("symbol") or "UNKNOWN").strip() or "UNKNOWN"
    contract = str(row.get("contract_label") or row.get("description") or "").strip()
    asset_type = str(row.get("asset_type") or "").strip().lower()
    label = contract if asset_type == "option" and contract else symbol
    if row.get("is_short_position"):
        return f"short {label}"
    return label


def _open_lot_is_option(row: dict[str, Any]) -> bool:
    return str(row.get("asset_type") or "").strip().lower() == "option"


def _open_lot_per_share_basis(row: dict[str, Any]) -> Optional[float]:
    raw = row.get("cost_basis_per_share")
    if raw is None or raw == "":
        return None
    try:
        basis = float(raw)
    except (TypeError, ValueError):
        return None
    if basis == 0:
        return None
    return basis


def _open_lot_total_basis(row: dict[str, Any]) -> Optional[float]:
    """Per-share basis times quantity, times 100 for options. Wash is not added again."""
    basis = _open_lot_per_share_basis(row)
    if basis is None:
        return None
    qty = _as_float(row.get("quantity"))
    multiplier = OPEN_LOT_OPTION_MULTIPLIER if _open_lot_is_option(row) else 1
    return round(basis * qty * multiplier, 2)


def _open_lot_line(row: dict[str, Any]) -> str:
    qty = _as_float(row.get("quantity"))
    opened = _fmt_date(row.get("purchase_date"))
    total_basis = _open_lot_total_basis(row)
    parts = [f"{_open_lot_label(row)}  qty {qty:g}"]
    if opened and opened not in ("-", "—"):
        parts.append(opened)
    if total_basis is None:
        parts.append("total basis unknown")
    else:
        parts.append(f"total basis {_money(total_basis)}")
    if str(row.get("price_kind") or "").strip() == "fill":
        parts.append("unrealized unknown")
    else:
        pnl = row.get("unrealized_pnl")
        if pnl is not None:
            parts.append(f"unrealized {_money(_as_float(pnl))}")
    wash = _as_float(row.get("wash_sale_disallowed"))
    if wash:
        parts.append(f"wash {_money(wash)}")
    return "  ".join(parts)


def open_lots_plain_text(payload: dict[str, Any]) -> str:
    lines = [OPEN_LOTS_TITLE, "Open lots from this export.", ""]
    if "open_lots" not in payload:
        lines.append(OPEN_LOTS_REANALYZE_HINT)
        return "\n".join(lines)
    rows = [row for row in (payload.get("open_lots") or []) if isinstance(row, dict)]
    if rows:
        lines.extend(_open_lot_line(row) for row in rows)
    else:
        lines.append("None this run.")
    return "\n".join(lines)


def _chain_get(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _wash_chain_lines(chain: Any) -> list[str]:
    symbol = _chain_get(chain, "symbol") or "UNKNOWN"
    status = wash_chain_status_label(
        _chain_get(chain, "reconcile_status"),
        _chain_get(chain, "difference"),
        bool(_chain_get(chain, "cross_account")),
    )
    lines = [f"{symbol}  {status}"]
    english = str(_chain_get(chain, "plain_english") or "").strip()
    if english:
        lines.append(english)
    hops = _chain_get(chain, "hops") or []
    for hop in hops:
        sale = _fmt_date(_chain_get(hop, "sale_date"))
        qty = _as_float(_chain_get(hop, "sale_quantity"))
        disallowed = _as_float(_chain_get(hop, "disallowed_loss"))
        hop_bits = [f"sale {sale}", f"qty {qty:g}"]
        if disallowed:
            hop_bits.append(f"disallowed {_money(disallowed)}")
        hop_status = wash_chain_status_label(
            _chain_get(hop, "reconcile_status"),
            _chain_get(hop, "difference"),
            bool(_chain_get(hop, "cross_account")),
        )
        if hop_status:
            hop_bits.append(hop_status)
        lines.append("  " + "  ".join(hop_bits))
        for buy in _chain_get(hop, "replacement_buys") or []:
            allocated = _chain_get(buy, "allocated_quantity")
            if allocated is None:
                buy_qty = _as_float(_chain_get(buy, "quantity"))
            else:
                buy_qty = _as_float(allocated)
                if buy_qty <= 0:
                    continue
            buy_date = _fmt_date(_chain_get(buy, "activity_date"))
            lines.append(f"  repurchase {buy_date}  qty {buy_qty:g}")
    return lines


def wash_chain_plain_text(payload: dict[str, Any]) -> str:
    """Wash-sale chain section for the paid PDF."""
    lines = [WASH_CHAINS_TITLE, ""]
    if WASH_SALE_CHAINS_SNAPSHOT_KEY not in payload:
        lines.append(WASH_SALE_CHAINS_REANALYZE_HINT)
        return "\n".join(lines)
    chains = payload.get(WASH_SALE_CHAINS_SNAPSHOT_KEY)
    if not isinstance(chains, list):
        lines.append(WASH_SALE_CHAINS_REANALYZE_HINT)
        return "\n".join(lines)
    if not chains:
        lines.append("None this run.")
        return "\n".join(lines)
    for chain in chains:
        lines.extend(_wash_chain_lines(chain))
        lines.append("")
    return "\n".join(lines).rstrip()


def lot_match_plain_text(payload: dict[str, Any]) -> str:
    """Paid packet page: matched / gap / unmatched 1099-B lots."""
    report = payload.get("lot_match_report") or {}
    matched = _report_rows(report, "matched")
    gap = _report_rows(report, "gap")
    unmatched = _report_rows(report, "unmatched")
    lines = [
        LOT_MATCH_TITLE,
        LOT_MATCH_INTRO,
        "",
        f"Matched ({len(matched)})",
    ]
    if matched:
        lines.extend(_lot_line(row) for row in matched)
    else:
        lines.append("None.")
    lines.extend(["", f"Gap ({len(gap)})"])
    if gap:
        lines.extend(_lot_line(row) for row in gap)
    else:
        lines.append("None.")
    lines.extend(["", f"Unmatched ({len(unmatched)})"])
    if unmatched:
        lines.extend(_lot_line(row) for row in unmatched)
    else:
        lines.append("None.")
    lines.extend(["", "FAQ", SETTLEMENT_DATE_FAQ])
    return "\n".join(lines)


def _without_wash_sale_chains(payload: dict[str, Any]) -> dict[str, Any]:
    """Drop display chains and harvest rows so PDF text sees the prior shape."""
    if (
        WASH_SALE_CHAINS_SNAPSHOT_KEY not in payload
        and HARVEST_CHECKS_SNAPSHOT_KEY not in payload
    ):
        return payload
    trimmed = dict(payload)
    trimmed.pop(WASH_SALE_CHAINS_SNAPSHOT_KEY, None)
    trimmed.pop(HARVEST_CHECKS_SNAPSHOT_KEY, None)
    return trimmed


def snapshot_payload_with_wash_sale_chains(
    payload: dict[str, Any],
    chains: Any,
    harvest_checks: Any = None,
) -> dict[str, Any]:
    """Copy display chains onto the durable snapshot. Does not mutate the PDF payload."""
    if not isinstance(payload, dict) or not isinstance(chains, list):
        return payload
    merged = deepcopy(payload)
    merged[WASH_SALE_CHAINS_SNAPSHOT_KEY] = deepcopy(chains)
    if isinstance(harvest_checks, list):
        merged[HARVEST_CHECKS_SNAPSHOT_KEY] = deepcopy(harvest_checks)
    return merged


def harvest_checks_from_snapshot_payload(payload: Any) -> list[Any]:
    """Full harvest rows stored beside the chains. A missing key stays empty."""
    if not isinstance(payload, dict):
        return []
    checks = payload.get(HARVEST_CHECKS_SNAPSHOT_KEY)
    if not isinstance(checks, list):
        return []
    return deepcopy(checks)


def wash_sale_chains_from_snapshot_payload(
    payload: Any,
) -> tuple[list[Any], str | None]:
    """Chains stored on a paid snapshot, plus a hint when the key was never saved.

    A list, including an empty one, is authoritative. A missing or non-list
    value is a legacy snapshot: empty chains and a re-analyze hint, not an error.
    """
    if not isinstance(payload, dict) or WASH_SALE_CHAINS_SNAPSHOT_KEY not in payload:
        return [], WASH_SALE_CHAINS_REANALYZE_HINT
    chains = payload.get(WASH_SALE_CHAINS_SNAPSHOT_KEY)
    if not isinstance(chains, list):
        return [], WASH_SALE_CHAINS_REANALYZE_HINT
    return deepcopy(chains), None


def _account_compare_lines(payload: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for row in payload.get("account_compares") or []:
        if not isinstance(row, dict) or row.get("broker_wash") is None:
            continue
        name = str(row.get("account_name") or "Account")
        lines.append(
            f"{name}: short-term {_money(_as_float(row.get('broker_short_term')))}, "
            f"long-term {_money(_as_float(row.get('broker_long_term')))}, "
            f"wash {_money(_as_float(row.get('broker_wash')))}."
        )
    return lines


def packet_plain_text(payload: dict[str, Any]) -> str:
    """Plain-text rendering used in the PDF and in content assertions."""
    payload = _without_wash_sale_chains(payload)
    lines = [
        PACKET_PRODUCT_NAME,
        PACKET_DISCLAIMER,
    ]
    if payload.get("form_1099_applied"):
        year = payload.get("form_1099_tax_year")
        lines.append(f"1099 tax year: {year if year is not None else 'unknown'}")
        scope = ", listed accounts only" if payload.get("coverage_note") else ""
        lines.append(
            "Short-term proceeds"
            f"{scope}: {_money(payload.get('short_term_proceeds') or 0)}"
        )
        lines.append(
            "Long-term proceeds"
            f"{scope}: {_money(payload.get('long_term_proceeds') or 0)}"
        )
        lines.append(
            "Wash-sale disallowed (1099)"
            f"{scope}: {_money(payload.get('wash_sale_disallowed_1099') or 0)}"
        )
        lines.extend(_account_compare_lines(payload))
        if payload.get("coverage_note"):
            lines.append(str(payload["coverage_note"]))
    else:
        notes = [
            str(note)
            for note in (payload.get("account_notes") or [])
            if str(note).strip()
        ]
        if notes:
            lines.extend(notes)
        else:
            lines.append("No supplemental 1099 was applied to this analysis.")

    analysis_year = payload.get("analysis_tax_year")
    if analysis_year is not None:
        lines.append(f"CSV analysis tax year: {analysis_year}")

    trade_count = _as_int(payload.get("export_transactions_count")) or 0
    trade_word = "trade" if trade_count == 1 else "trades"
    summary_st = payload.get("summary_export_short_term_net")
    summary_lt = payload.get("summary_export_long_term_net")
    summary_wash = payload.get("summary_export_wash_sale_disallowed")
    if summary_st is None:
        summary_st = payload.get("export_short_term_net")
    if summary_lt is None:
        summary_lt = payload.get("export_long_term_net")
    if summary_wash is None:
        summary_wash = payload.get("export_wash_sale_disallowed")
    summary_title = SUMMARY_TOTALS_TITLE
    if legacy_partial_1099_summary(payload):
        summary_title = (
            f"{SUMMARY_TOTALS_TITLE} ({PARTIAL_1099_ACCOUNTS_ONLY_LABEL})"
        )
    lines.append(summary_title)
    lines.append(f"Short-term net (export): {_money(summary_st or 0)}")
    lines.append(f"Long-term net (export): {_money(summary_lt or 0)}")
    lines.append(
        f"Wash-sale disallowed (export): {_money(summary_wash or 0)}"
    )
    if trade_count:
        lines.append(f"Realized {trade_count} {trade_word}")
    if not payload.get("same_year_compare"):
        lines.append(WASH_ADJUSTED_NETS_COPY)

    if payload.get("same_year_compare"):
        lines.append("1099 vs your export is included below.")
    elif payload.get("unknown_1099_year") or (
        payload.get("form_1099_applied") and payload.get("form_1099_tax_year") is None
    ):
        lines.append(UNKNOWN_1099_YEAR_COPY)
    elif payload.get("form_1099_applied"):
        lines.append(PREVIOUS_YEAR_SUPPLEMENT_COPY)
    if payload.get("same_year_compare") and payload.get("prior_year_supplement"):
        lines.append(PREVIOUS_YEAR_SUPPLEMENT_COPY)

    lines.append(WASH_EVENTS_TITLE + ":")
    lots = payload.get("csv_wash_sale_lots") or []
    if not lots:
        lines.append("None flagged.")
    else:
        for lot in lots:
            lines.append(_wash_event_line(lot))

    report = payload.get("lot_match_report")
    if report:
        lines.append(
            f"{LOT_MATCH_TITLE}: "
            f"{_as_int(report.get('matched_count')) or len(_report_rows(report, 'matched'))} matched, "
            f"{_as_int(report.get('gap_count')) or len(_report_rows(report, 'gap'))} gap, "
            f"{_as_int(report.get('unmatched_count')) or len(_report_rows(report, 'unmatched'))} unmatched."
        )

    lines.append("FAQ")
    lines.append(SETTLEMENT_DATE_FAQ)
    lines.append(OPTIONS_WASH_SALE_FAQ)
    return "\n".join(lines)


def _escape_pdf(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _wrap_pdf_line(line: str, width: int = PDF_WRAP_WIDTH) -> list[str]:
    if len(line) <= width:
        return [line]
    words = line.split(" ")
    rows: list[str] = []
    current = ""
    for word in words:
        trial = word if not current else f"{current} {word}"
        if len(trial) <= width:
            current = trial
            continue
        if current:
            rows.append(current)
        current = word
    if current:
        rows.append(current)
    return rows or [""]


def _two_col_row(label: str, left_value: str, right_value: str) -> str:
    return f"{label:<24}{left_value:>16}{right_value:>22}"


def same_year_compare_plain_text(payload: dict[str, Any]) -> str:
    """Dedicated two-column page body for same-year 1099 vs export."""
    return "\n".join(
        [
            COMPARE_TITLE,
            COMPARE_INTRO,
            "",
            f"{COMPARE_BROKER_HEADER:40}{COMPARE_EXPORT_HEADER}",
            _two_col_row(
                "Short-term",
                _money(payload.get("short_term_net_gain") or 0),
                _money(payload.get("export_short_term_net") or 0),
            ),
            _two_col_row(
                "Long-term",
                _money(payload.get("long_term_net_gain") or 0),
                _money(payload.get("export_long_term_net") or 0),
            ),
            _two_col_row(
                "Wash-sale disallowed",
                _money(payload.get("wash_sale_disallowed_1099") or 0),
                _money(payload.get("export_wash_sale_disallowed") or 0),
            ),
            "",
            COMPARE_GAP_COPY,
            *_account_compare_lines(payload),
            *([str(payload["coverage_note"])] if payload.get("coverage_note") else []),
        ]
    )


def _wrapped_pdf_lines(text: str) -> list[str]:
    lines: list[str] = []
    for raw in text.split("\n"):
        lines.extend(_wrap_pdf_line(raw))
    return lines or [""]


def _page_content_stream(text: str) -> bytes:
    lines = _wrapped_pdf_lines(text)
    y = 720
    commands = ["BT", "/F1 11 Tf"]
    first = True
    for line in lines:
        escaped = _escape_pdf(line)
        if first:
            commands.append(f"50 {y} Td ({escaped}) Tj")
            first = False
        else:
            commands.append(f"0 -16 Td ({escaped}) Tj")
        y -= 16
        if y < 48:
            break
    commands.append("ET")
    return "\n".join(commands).encode("latin-1", errors="replace")


def _page_streams_from_text(text: str) -> list[bytes]:
    lines = _wrapped_pdf_lines(text)
    chunks: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if len(current) >= LINES_PER_PDF_PAGE:
            chunks.append(current)
            current = []
        current.append(line)
    if current:
        chunks.append(current)
    return [_page_content_stream("\n".join(chunk)) for chunk in chunks] or [
        _page_content_stream("")
    ]


def _assemble_pdf(page_streams: list[bytes]) -> bytes:
    if not page_streams:
        page_streams = [_page_content_stream("")]
    n = len(page_streams)
    page_ids = [3 + i * 2 for i in range(n)]
    content_ids = [4 + i * 2 for i in range(n)]
    font_id = 3 + n * 2
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)

    objects: dict[int, bytes] = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode("ascii"),
        font_id: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    }
    for page_id, content_id, stream in zip(page_ids, content_ids, page_streams):
        objects[page_id] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Contents {content_id} 0 R /Resources << /Font << /F1 {font_id} 0 R >> >> >>"
        ).encode("ascii")
        objects[content_id] = (
            b"<< /Length "
            + str(len(stream)).encode("ascii")
            + b" >>\nstream\n"
            + stream
            + b"\nendstream"
        )

    ordered = [objects[i] for i in range(1, font_id + 1)]
    out = BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = [0]
    for index, obj in enumerate(ordered, start=1):
        offsets.append(out.tell())
        out.write(f"{index} 0 obj\n".encode("ascii"))
        out.write(obj)
        out.write(b"\nendobj\n")
    xref_pos = out.tell()
    out.write(f"xref\n0 {len(ordered) + 1}\n".encode("ascii"))
    out.write(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.write(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.write(
        (
            f"trailer\n<< /Size {len(ordered) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return out.getvalue()


def code_w_plain_text(payload: dict[str, Any]) -> str:
    """Code W rows stored beside the chains. Empty when there are none."""
    lines = packet_code_w_lines(payload.get(WASH_SALE_CHAINS_SNAPSHOT_KEY))
    if not lines:
        return ""
    return "Form 8949 code W\n" + "\n".join(lines)


def packet_document_plain_text(payload: dict[str, Any]) -> str:
    """Full paid-packet text. Sections flow onto shared pages."""
    sections = [packet_plain_text(payload)]
    if payload.get("harvest_opportunities"):
        sections.append(harvest_plain_text(payload))
    if payload.get("same_year_compare"):
        sections.append(same_year_compare_plain_text(payload))
    if payload.get("lot_match_report"):
        sections.append(lot_match_plain_text(payload))
    else:
        sections.append(open_lots_plain_text(payload))
    sections.append(wash_chain_plain_text(payload))
    code_page = code_w_plain_text(payload)
    if code_page:
        sections.append(code_page)
    return "\n\n".join(section for section in sections if section)


def render_packet_pdf(payload: dict[str, Any]) -> bytes:
    """Server-side PDF from the structured payload (no extra PDF library)."""
    return _assemble_pdf(_page_streams_from_text(packet_document_plain_text(payload)))


def _lot_report_has_rows(report: Any) -> bool:
    if not isinstance(report, dict):
        return False
    return bool(report.get("matched") or report.get("gap") or report.get("unmatched"))


def packet_payload_rows_match_counts(payload: Any) -> bool:
    """True when lot-list lengths are not shorter than the stored counts.

    A missing lot report has nothing to contradict. A positive matched, gap,
    or unmatched count with fewer dict rows is a counts-only teaser and must
    not be sold or rendered as the paid packet. Bool counts are rejected.
    A count key that is present but not a real int (string, float, or None)
    is rejected. A count key that is absent is left alone; cover text falls
    back to len(rows).
    """
    if not isinstance(payload, dict):
        return False
    # wash_sale_chains is display metadata on the snapshot. It is not a lot
    # row and must not change this completeness result.
    payload = _without_wash_sale_chains(payload)
    report = payload.get("lot_match_report")
    if not isinstance(report, dict):
        return True
    for list_key, count_key in (
        ("matched", "matched_count"),
        ("gap", "gap_count"),
        ("unmatched", "unmatched_count"),
    ):
        if count_key not in report:
            continue
        count = report[count_key]
        if isinstance(count, bool) or not isinstance(count, int):
            return False
        rows = report.get(list_key) or []
        if not isinstance(rows, list):
            return False
        dict_rows = sum(1 for row in rows if isinstance(row, dict))
        if count > dict_rows:
            return False
    return True


def _analysis_preserving_lot_rows(
    existing_payload: dict[str, Any] | None,
    analysis: dict[str, Any],
) -> dict[str, Any]:
    """Do not let a counts-only client payload wipe server-side lot rows."""
    incoming = analysis.get("lot_match_report")
    if _lot_report_has_rows(incoming):
        return analysis
    stored = (existing_payload or {}).get("lot_match_report")
    if not _lot_report_has_rows(stored):
        return analysis
    merged = dict(analysis)
    merged["lot_match_report"] = stored
    return merged


def _payload_preserving_harvest(
    existing_payload: dict[str, Any] | None,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Do not let compact client JSON wipe harvest rows rebuilt from suggestions."""
    if payload.get("harvest_opportunities"):
        return payload
    stored = (existing_payload or {}).get("harvest_opportunities")
    if not stored:
        return payload
    merged = dict(payload)
    merged["harvest_opportunities"] = stored
    return merged


def _open_lot_keys(rows: Any) -> list[tuple[Any, ...]]:
    keys: list[tuple[Any, ...]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        keys.append(
            (
                row.get("symbol"),
                _as_float(row.get("quantity")),
                str(row.get("purchase_date") or "")[:10],
            )
        )
    return keys


def _compact_open_lots(rows: Any) -> list[dict[str, Any]]:
    compact: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        compact.append(
            {
                "symbol": row.get("symbol"),
                "quantity": _as_float(row.get("quantity")),
                "purchase_date": str(row.get("purchase_date") or "")[:10],
                "wash_sale_disallowed": _as_float(row.get("wash_sale_disallowed")),
            }
        )
    return compact


def _payload_preserving_open_lots(
    existing_payload: dict[str, Any] | None,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Do not let compact client JSON wipe open-lot rows stored for the PDF."""
    stored = (existing_payload or {}).get("open_lots")
    if not stored:
        return payload
    incoming = payload.get("open_lots") or []
    if incoming and _open_lot_keys(incoming) != _open_lot_keys(stored):
        return payload
    merged = dict(payload)
    merged["open_lots"] = stored
    return merged


def _packet_store_id(analysis_id: str) -> str:
    """PACKET_STORE key. UUIDs are canonical; other ids are stripped only."""
    if not isinstance(analysis_id, str):
        return ""
    return _canonical_analysis_id(analysis_id) or ""


def remember_analysis(analysis_id: str, user_id: str, analysis: dict[str, Any]) -> None:
    analysis_id = _packet_store_id(analysis_id)
    if not analysis_id:
        return
    existing = PACKET_STORE.get(analysis_id) or {}
    if existing and not _same_packet_owner(existing.get("user_id"), user_id):
        logger.warning("Refusing to replace packet snapshot owned by another user")
        return
    existing_payload = existing.get("payload")
    if not isinstance(existing_payload, dict):
        existing_payload = None
    preserved = _analysis_preserving_lot_rows(existing_payload, analysis)
    payload = _payload_preserving_open_lots(
        existing_payload,
        _payload_preserving_harvest(
            existing_payload,
            build_packet_payload(preserved, analysis_id=analysis_id),
        ),
    )
    # Signed-in analyses attach chains when the durable snapshot is saved.
    # A guest has no snapshot yet. Keep the chains on this in-memory payload
    # so claiming the analysis on sign-in persists them. A missing key stays
    # missing and the PDF asks the reader to re-analyze. An empty list is kept.
    if not str(user_id or "").strip():
        chains = analysis.get(WASH_SALE_CHAINS_SNAPSHOT_KEY)
        checks = analysis.get(HARVEST_CHECKS_SNAPSHOT_KEY)
        if isinstance(chains, list) or isinstance(checks, list):
            payload = dict(payload)
        if isinstance(chains, list):
            payload[WASH_SALE_CHAINS_SNAPSHOT_KEY] = deepcopy(chains)
        if isinstance(checks, list):
            payload[HARVEST_CHECKS_SNAPSHOT_KEY] = deepcopy(checks)
    record = _new_packet_record(
        user_id,
        payload=payload,
        paid=bool(existing.get("paid")),
        session_ids=set(existing.get("session_ids") or []),
        created_at=existing.get("created_at"),
    )
    PACKET_STORE[analysis_id] = record
    purge_packet_store()


def upsert_payload(analysis_id: str, user_id: str, analysis: dict[str, Any] | None) -> dict[str, Any]:
    analysis_id = _packet_store_id(analysis_id)
    rec = PACKET_STORE.get(analysis_id)
    if rec and not _same_packet_owner(rec.get("user_id"), user_id):
        logger.warning("Refusing to reuse packet snapshot owned by another user")
        payload = build_packet_payload(analysis, analysis_id=analysis_id) if analysis else None
        return _new_packet_record(
            user_id,
            payload=payload,
            paid=False,
            session_ids=set(),
        )
    if rec and rec.get("payload"):
        purge_packet_store()
        return PACKET_STORE.get(analysis_id) or rec
    if analysis:
        remember_analysis(analysis_id, user_id, analysis)
        return PACKET_STORE[analysis_id]
    if rec:
        purge_packet_store()
        return PACKET_STORE.get(analysis_id) or rec
    PACKET_STORE[analysis_id] = _new_packet_record(
        user_id,
        payload=None,
        paid=False,
        session_ids=set(),
    )
    purge_packet_store()
    return PACKET_STORE[analysis_id]


def upsert_packet_payload(
    analysis_id: str,
    user_id: str,
    payload: dict[str, Any],
) -> bool:
    """Cache a packet built from server-owned data without rebuilding client JSON."""
    analysis_id = _packet_store_id(analysis_id)
    if not analysis_id or not user_id or not isinstance(payload, dict):
        return False
    rec = PACKET_STORE.get(analysis_id)
    if rec and not _same_packet_owner(rec.get("user_id"), user_id):
        return False
    if rec and isinstance(rec.get("payload"), dict):
        return True
    PACKET_STORE[analysis_id] = _new_packet_record(
        user_id,
        payload=deepcopy(payload),
        paid=bool(rec and rec.get("paid")),
        session_ids=set(rec.get("session_ids") or []) if rec else set(),
        created_at=rec.get("created_at") if rec else None,
    )
    purge_packet_store()
    return True


def packet_store_belongs_to_user(analysis_id: str, user_id: str) -> bool:
    """Return false when a globally keyed memory record belongs to another owner.

    A blank guest row is not this caller's document. Checkout may still adopt
    it after claimable_guest_packet_payload matches.
    """
    analysis_id = _packet_store_id(analysis_id)
    rec = PACKET_STORE.get(analysis_id)
    return rec is None or _same_packet_owner(rec.get("user_id"), user_id)


def packet_store_owner(analysis_id: str) -> str | None:
    """Return the cached record owner; an empty string denotes guest state."""
    analysis_id = _packet_store_id(analysis_id)
    rec = PACKET_STORE.get(analysis_id)
    if rec is None:
        return None
    return str(rec.get("user_id") or "")


_PACKET_LOT_LIST_KEYS = ("matched", "gap", "unmatched")


def _public_packet_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Compare shape shared by a private snapshot and a redacted client body.

    Unpaid analyze JSON drops lot row lists (counts and totals stay) and may
    also clear supplemental lots and activity transactions. Those row lists are
    not required for a same-run match, so both sides are redacted before compare.
    """
    public = deepcopy(payload)
    # Display chains are not part of the guest-claim or counts comparison.
    public.pop(WASH_SALE_CHAINS_SNAPSHOT_KEY, None)
    public.pop(HARVEST_CHECKS_SNAPSHOT_KEY, None)
    public.pop("cost_basis_check", None)
    if "open_lots" in public:
        public["open_lots"] = _compact_open_lots(public.get("open_lots"))
    report = public.get("lot_match_report")
    if isinstance(report, dict):
        for key in _PACKET_LOT_LIST_KEYS:
            report[key] = []
    supplemental = public.get("supplemental_1099")
    if isinstance(supplemental, dict) and "lots" in supplemental:
        supplemental["lots"] = []
    book = public.get("activity_book")
    if isinstance(book, dict) and "transactions" in book:
        book["transactions"] = []
    return public


def claimable_guest_packet_payload(
    analysis_id: str,
    user_id: str,
    analysis: dict[str, Any],
) -> dict[str, Any] | None:
    """Return an exact server snapshot match without transferring its owner yet."""
    analysis_id = _packet_store_id(analysis_id)
    if not analysis_id or not user_id or not isinstance(analysis, dict):
        return None
    record = PACKET_STORE.get(analysis_id)
    if not record:
        return None
    owner = str(record.get("user_id") or "")
    # Blank guest rows are claimable only when the caller's analysis matches.
    # A non-empty owner never transfers. An id alone is not a match.
    if owner and owner != user_id:
        return None
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None
    expected = build_packet_payload(analysis, analysis_id=analysis_id)
    if _public_packet_payload(payload) != _public_packet_payload(expected):
        return None
    return deepcopy(payload)


def adopt_guest_packet(analysis_id: str, user_id: str, payload: dict[str, Any]) -> bool:
    """Transfer a blank-owner snapshot only when payload is the exact stored document."""
    analysis_id = _packet_store_id(analysis_id)
    if not analysis_id or not user_id or not isinstance(payload, dict):
        return False
    record = PACKET_STORE.get(analysis_id)
    if not record:
        return False
    owner = str(record.get("user_id") or "")
    if owner and owner != user_id:
        return False
    stored = record.get("payload")
    if not isinstance(stored, dict) or stored != payload:
        return False
    record["user_id"] = user_id
    return True


def mark_paid(analysis_id: str, session_id: str, user_id: str = "") -> bool:
    analysis_id = _packet_store_id(analysis_id)
    if not analysis_id or not user_id:
        return False
    rec = PACKET_STORE.get(analysis_id)
    if rec is None:
        PACKET_STORE[analysis_id] = _new_packet_record(
            user_id,
            payload=None,
            paid=True,
            session_ids={session_id} if session_id else set(),
        )
        purge_packet_store()
        return True
    if not _same_packet_owner(rec.get("user_id"), user_id):
        return False
    rec["paid"] = True
    if session_id:
        rec.setdefault("session_ids", set()).add(session_id)
    purge_packet_store()
    return True


def is_packet_paid(analysis_id: str, user_id: str | None = None) -> bool:
    analysis_id = _packet_store_id(analysis_id)
    purge_packet_store()
    rec = PACKET_STORE.get(analysis_id)
    if not rec or not rec.get("paid"):
        return False
    return bool(user_id) and rec.get("user_id") == user_id


def paid_session_for_user_year(user_id: str, tax_year: int | None = None) -> str | None:
    """Reuse a paid Stripe session for later analyses in the same tax year."""
    if not user_id:
        return None
    purge_packet_store()
    for rec in PACKET_STORE.values():
        if rec.get("user_id") != user_id or not rec.get("paid"):
            continue
        # A cache entry with no year-bound analysis is not evidence that this
        # user paid for every tax year.
        if tax_year is None:
            continue
        payload = rec.get("payload") or {}
        year = None
        if isinstance(payload, dict):
            year = payload.get("analysis_tax_year")
            profile = payload.get("tax_profile")
            if year is None and isinstance(profile, dict):
                year = profile.get("tax_year")
        if year is None:
            continue
        try:
            if int(year) != int(tax_year):
                continue
        except (TypeError, ValueError):
            continue
        session_ids = rec.get("session_ids") or set()
        for session_id in session_ids:
            if isinstance(session_id, str) and session_id.startswith("cs_"):
                return session_id
    return None


def get_payload(analysis_id: str) -> dict[str, Any] | None:
    analysis_id = _packet_store_id(analysis_id)
    purge_packet_store()
    rec = PACKET_STORE.get(analysis_id)
    if not rec:
        return None
    payload = rec.get("payload")
    return payload if isinstance(payload, dict) else None


def _comparable_packet_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Drop display-only chain keys and compact open lots for snapshot copy."""
    comparable = dict(_without_wash_sale_chains(payload))
    if "open_lots" in comparable:
        comparable["open_lots"] = _compact_open_lots(comparable.get("open_lots"))
    return comparable


def copy_packet_payload_to_id(
    source_analysis_id: str,
    target_analysis_id: str,
    user_id: str,
    analysis: dict[str, Any] | None = None,
) -> bool:
    """Copy an owner-validated local snapshot onto a fresh canonical ID."""
    source_analysis_id = _packet_store_id(source_analysis_id)
    target_analysis_id = _packet_store_id(target_analysis_id)
    if not source_analysis_id or not target_analysis_id or not user_id:
        return False
    source = PACKET_STORE.get(source_analysis_id)
    # A blank owner is shared guest state, not proof that this signed-in caller
    # owns it. Never let a caller adopt a process-global guest alias.
    if not source or source.get("user_id") != user_id:
        return False
    payload = source.get("payload")
    if not isinstance(payload, dict):
        return False
    if analysis is not None:
        expected = build_packet_payload(
            analysis,
            analysis_id=str(payload.get("analysis_id") or source_analysis_id),
        )
        # Chains are display metadata. A rebuilt analysis omits them, and
        # that must not block copying the stored document, chains included.
        if _comparable_packet_payload(expected) != _comparable_packet_payload(payload):
            return False
    existing_target = PACKET_STORE.get(target_analysis_id)
    if existing_target and not _same_packet_owner(
        existing_target.get("user_id"), user_id
    ):
        return False
    if existing_target and isinstance(existing_target.get("payload"), dict):
        return True

    canonical_payload = deepcopy(payload)
    canonical_payload["analysis_id"] = target_analysis_id
    PACKET_STORE[target_analysis_id] = _new_packet_record(
        user_id,
        payload=canonical_payload,
        paid=False,
        session_ids=set(),
    )
    purge_packet_store()
    return True


def forget_packet_payload(analysis_id: str, user_id: str) -> bool:
    """Erase private in-memory packet data while retaining any paid year grant."""
    analysis_id = _packet_store_id(analysis_id)
    record = PACKET_STORE.get(analysis_id)
    if not record or record.get("user_id") != user_id:
        return False
    if record.get("paid"):
        record["payload"] = None
    else:
        PACKET_STORE.pop(analysis_id, None)
    return True


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def season_unlock_enabled() -> bool:
    """SEASON_UNLOCK is off unless the env var is 1, true, or yes."""
    return _env_flag("SEASON_UNLOCK")


def _season_unlock_session_prefix() -> str:
    """cs_test_ on staging and local; cs_live_ only on the production service."""
    if packet_requires_test_stripe():
        return "cs_test_"
    return "cs_live_"


def has_season_unlock(
    user_id: str,
    tax_year: int,
    client=None,
) -> tuple[bool, bool]:
    """Whether a non-conflict receipt unlocks this user for the tax year.

    Uses lookup_packet_entitlement_for_tax_year, which skips conflict: rows
    and is not tied to the current analysis. The session prefix must match
    this server's Stripe mode. Returns (unlocked, lookup_ok).
    """
    if not user_id or tax_year is None:
        return False, False
    row, ok = lookup_packet_entitlement_for_tax_year(
        user_id,
        int(tax_year),
        client=client,
    )
    if not ok:
        return False, False
    if not isinstance(row, dict):
        return False, True
    analysis_id = row.get("analysis_id")
    if isinstance(analysis_id, str) and analysis_id.startswith("conflict:"):
        return False, True
    session_id = row.get("packet_session_id")
    prefix = _season_unlock_session_prefix()
    if not isinstance(session_id, str) or not session_id.startswith(prefix):
        return False, True
    return True, True


def season_filing_detail_open(
    user_id: str,
    tax_year: int | None,
) -> bool | None:
    """None while SEASON_UNLOCK is off, so lots and chains stay on the packet gate.

    True when the flag is on and has_season_unlock is true. False when the
    flag is on and this user has no matching receipt, including a lookup
    outage, a guest, or a missing year. The in-app sample does not call this.
    """
    if not season_unlock_enabled():
        return None
    if not user_id or tax_year is None:
        return False
    unlocked, lookup_ok = has_season_unlock(user_id, int(tax_year))
    if not lookup_ok:
        logger.warning(
            "Season unlock lookup failed for user=%s year=%s",
            user_id,
            tax_year,
        )
        return False
    return unlocked


def packet_requires_test_stripe() -> bool:
    """True when live Stripe keys must not be used for this accept path.

    Staging, local, and anything that is not the production Render service
    must run Checkout in TEST mode so Mira can pay with a test card.
    """
    if _env_flag("STRIPE_FORCE_TEST_MODE"):
        return True
    frontend = (os.environ.get("FRONTEND_URL") or "").lower()
    render_service = (os.environ.get("RENDER_SERVICE_NAME") or "").lower()
    environment = (os.environ.get("ENVIRONMENT") or "").lower()
    if "staging" in frontend or "staging" in render_service:
        return True
    if "localhost" in frontend or "127.0.0.1" in frontend:
        return True
    if environment in ("development", "test", "staging"):
        return True
    if (
        "client-prod" in frontend
        or "server-prod" in render_service
        or "optionstaxhub.com" in frontend
    ):
        return False
    # Ambiguous environment: never live-charge the packet by accident.
    return True


def resolve_packet_stripe_secret_key(primary_key: str | None) -> tuple[str | None, str]:
    """Pick the Stripe secret key for year-close packet Checkout.

    Returns (key, reason). Key is None when checkout must be refused rather
    than risk a live charge on staging/local.
    """
    test_key = os.environ.get("STRIPE_SECRET_KEY_TEST") or ""
    primary = primary_key or os.environ.get("STRIPE_SECRET_KEY") or ""
    if packet_requires_test_stripe():
        candidate = test_key or primary
        if not candidate:
            return None, "missing_test_key"
        if candidate.startswith("sk_live_"):
            return None, "refused_live_key"
        return candidate, "test"
    if not primary:
        return None, "missing_key"
    return primary, "live"


def _plain_mapping(value: Any) -> dict[str, Any] | None:
    """Best-effort dict from dicts, StripeObject.to_dict(), or .items()."""
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        try:
            converted = to_dict()
            if isinstance(converted, dict):
                return converted
        except Exception:
            pass
    items = getattr(value, "items", None)
    if callable(items):
        try:
            return dict(items())
        except Exception:
            pass
    return None


def _session_attr(session: Any, name: str) -> Any:
    """Read a field off dict, SimpleNamespace, or StripeObject-like retrieve."""
    if session is None:
        return None
    if isinstance(session, dict):
        return session.get(name)
    value = getattr(session, name, None)
    if value is not None:
        return value
    mapping = _plain_mapping(session)
    if mapping is not None:
        return mapping.get(name)
    return None


def _session_metadata(session: Any) -> dict[str, str]:
    """Metadata from a real Stripe retrieve object, not only dict/SimpleNamespace.

    stripe>=13 StripeObject is not a dict, has no .items()/.get(), and dict()
    raises. Empty metadata here made product look unset and 403'd paid TEST
    Checkout sessions.
    """
    raw = _session_attr(session, "metadata")
    mapping = _plain_mapping(raw)
    if mapping is None and raw is not None:
        out: dict[str, str] = {}
        for key in (
            "product",
            "analysis_id",
            "packet_analysis",
            "user_id",
            "tax_year",
        ):
            val = getattr(raw, key, None)
            if val is not None:
                out[key] = str(val)
        return out
    if not mapping:
        return {}
    return {str(k): str(v) for k, v in mapping.items() if v is not None}


def packet_session_id(session: Any) -> str:
    return str(_session_attr(session, "id") or "")


def packet_user_id_from_session(session: Any) -> str:
    """Authenticated owner recorded in signed Stripe Checkout metadata."""
    return str(_session_metadata(session).get("user_id") or "").strip()


def packet_analysis_id_from_session(session: Any, *fallbacks: str) -> str:
    """Canonical analysis id: session metadata first, then caller fallbacks."""
    metadata = _session_metadata(session)
    candidates = [
        metadata.get("analysis_id") or "",
        metadata.get("packet_analysis") or "",
        *fallbacks,
    ]
    for value in candidates:
        text = str(value or "").strip()
        if not text:
            continue
        canonical = _canonical_analysis_id(text)
        if canonical:
            return canonical
    return ""


def _coerce_amount_cents(amount: Any) -> Optional[int]:
    if amount is None or amount == "":
        return None
    try:
        return int(amount)
    except (TypeError, ValueError):
        return None


def session_is_settled_packet(session: Any) -> bool:
    """Validate paid packet attributes without deciding which analysis it unlocks."""
    if session is None:
        return False
    metadata = _session_metadata(session)
    product = str(metadata.get("product") or "")
    payment_status = str(_session_attr(session, "payment_status") or "").lower()
    status = str(_session_attr(session, "status") or "").lower()
    amount = _session_attr(session, "amount_total")
    amount_cents = _coerce_amount_cents(amount)

    currency = str(_session_attr(session, "currency") or "").lower()
    mode = str(_session_attr(session, "mode") or "").lower()
    livemode = _session_attr(session, "livemode")
    expected_livemode = not packet_requires_test_stripe()
    paid_ok = payment_status == "paid"
    amount_is_packet = amount_cents == PACKET_AMOUNT_CENTS
    return (
        product == PACKET_METADATA_PRODUCT
        and paid_ok
        and status == "complete"
        and amount_is_packet
        and currency == "usd"
        and mode == "payment"
        and isinstance(livemode, bool)
        and livemode == expected_livemode
    )


def _analysis_ids_match(left: str, right: str) -> bool:
    """Hyphenated UUIDs match in any letter case. Other ids stay exact.

    ``uuid.UUID`` also folds braces, ``urn:uuid:``, and 32-hex. Those stay
    distinct keys on the write path, so they do not match a hyphenated id.
    """
    if left == right:
        return True
    left_uuid = _canonical_analysis_uuid(left)
    right_uuid = _canonical_analysis_uuid(right)
    if left_uuid is not None and right_uuid is not None:
        return left_uuid == right_uuid
    return False


def session_grants_packet(session: Any, analysis_id: str = "") -> bool:
    """True only for a settled packet session bound to the requested analysis."""
    session_analysis = packet_analysis_id_from_session(session)
    requested_analysis = str(analysis_id or "").strip()
    analysis_matches = (
        bool(requested_analysis)
        and bool(session_analysis)
        and session_analysis != "local-analysis"
        and requested_analysis != "local-analysis"
        and _analysis_ids_match(requested_analysis, session_analysis)
    )
    granted = analysis_matches and session_is_settled_packet(session)
    if not granted:
        metadata = _session_metadata(session)
        logger.info(
            "year-close packet session rejected product=%s payment_status=%s "
            "status=%s amount=%s analysis_id=%s",
            str(metadata.get("product") or "-"),
            str(_session_attr(session, "payment_status") or "-"),
            str(_session_attr(session, "status") or "-"),
            _coerce_amount_cents(_session_attr(session, "amount_total")) or "-",
            session_analysis or "-",
        )
    return granted


def packet_checkout_line_items(tax_year: int) -> list[dict[str, Any]]:
    """Inline price_data so TEST and LIVE do not share TipJar price IDs."""
    year = int(tax_year)
    return [
        {
            "price_data": {
                "currency": "usd",
                "unit_amount": PACKET_AMOUNT_CENTS,
                "product_data": {
                    "name": packet_checkout_name(year),
                    "description": packet_checkout_description(year),
                },
            },
            "quantity": 1,
        }
    ]


def packet_checkout_custom_text() -> dict[str, Any]:
    """Copy shown near the Stripe Pay button (right rail)."""
    return {"submit": {"message": PACKET_CHECKOUT_SUBMIT_MESSAGE}}
