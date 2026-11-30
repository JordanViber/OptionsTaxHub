"""Per-account 1099 vs export totals for labeled multi-account uploads.

A single-account upload returns no rows, so the compare stays as it is today.
Cross-account washes stay out of the wash column. They are not a mismatch.
"""

from __future__ import annotations

from csv_parser import RealizedEvent
from account_labels import account_display_name, is_ira_account
from models import (
    AccountReconcile,
    AccountReconcileKind,
    LotMatchReport,
    Supplemental1099Summary,
    WashSaleFlag,
)
from year_close_packet import UNKNOWN_1099_YEAR_COPY, export_realized_totals

_QTY_EPS = 1e-4
_CENTS = 0.02
_IRA_NOTE = "IRAs don't get a 1099-B"
_INCOMPLETE_NOTE = (
    "Not every taxable account has a 1099 for this year, so Combined is not scored."
)
_PREVIOUS_YEAR_NOTE = (
    "1099 tax year does not match this export; shown as a previous-year supplement."
)


def _broker_detail(
    summary: Supplemental1099Summary | None,
) -> tuple[float, float, float, float] | None:
    """Proceeds and the short-term / long-term wash split behind a broker total."""
    if summary is None:
        return None
    return (
        round(float(summary.short_term_proceeds), 2),
        round(float(summary.long_term_proceeds), 2),
        round(float(summary.short_term_wash_sale_disallowed), 2),
        round(float(summary.long_term_wash_sale_disallowed), 2),
    )


def _sum_details(
    summaries: list[Supplemental1099Summary],
) -> tuple[float, float, float, float] | None:
    if not summaries:
        return None
    totals = [0.0, 0.0, 0.0, 0.0]
    for summary in summaries:
        parts = _broker_detail(summary)
        if parts is None:
            continue
        for index, value in enumerate(parts):
            totals[index] += value
    return (
        round(totals[0], 2),
        round(totals[1], 2),
        round(totals[2], 2),
        round(totals[3], 2),
    )


def _broker_tuple(
    summary: Supplemental1099Summary | None,
) -> tuple[float, float, float] | None:
    if summary is None:
        return None
    wash = round(
        float(summary.short_term_wash_sale_disallowed)
        + float(summary.long_term_wash_sale_disallowed),
        2,
    )
    return (
        round(float(summary.short_term_net_gain), 2),
        round(float(summary.long_term_net_gain), 2),
        wash,
    )


def _sum_brokers(
    summaries: list[Supplemental1099Summary],
) -> tuple[float, float, float] | None:
    if not summaries:
        return None
    short_term = 0.0
    long_term = 0.0
    wash = 0.0
    for summary in summaries:
        parts = _broker_tuple(summary)
        if parts is None:
            continue
        short_term += parts[0]
        long_term += parts[1]
        wash += parts[2]
    return (round(short_term, 2), round(long_term, 2), round(wash, 2))


def _export_tuple(
    events: list[RealizedEvent],
    flags: list[WashSaleFlag],
    tax_year: int,
) -> tuple[float, float, float]:
    year_events = [
        event
        for event in events
        if event.sale_date.year == tax_year and not is_ira_account(event.account_label)
    ]
    net_st = round(sum(event.pnl for event in year_events if not event.is_long_term), 2)
    net_lt = round(sum(event.pnl for event in year_events if event.is_long_term), 2)
    dumped = []
    for flag in flags:
        if hasattr(flag, "model_dump"):
            dumped.append(flag.model_dump(mode="json"))
        elif isinstance(flag, dict):
            dumped.append(flag)
    totals = export_realized_totals(
        {
            "wash_sale_flags": dumped,
            "summary": {"realized_summary": {"net_st": net_st, "net_lt": net_lt}},
        }
    )
    return (
        float(totals["short_term_net"]),
        float(totals["long_term_net"]),
        float(totals["wash_sale_disallowed"]),
    )


def _status(
    broker: tuple[float, float, float] | None,
    export: tuple[float, float, float],
) -> str:
    if broker is None:
        return "no_1099"
    if all(abs(left - right) <= _CENTS for left, right in zip(broker, export)):
        return "matches"
    return "gap"


def _comparable(
    summary: Supplemental1099Summary | None,
    tax_year: int,
) -> Supplemental1099Summary | None:
    if summary is None or summary.tax_year != tax_year:
        return None
    return summary


def _supplement_note(
    summary: Supplemental1099Summary | None,
    tax_year: int,
) -> str:
    if summary is None or summary.tax_year == tax_year:
        return ""
    if summary.tax_year is None:
        return UNKNOWN_1099_YEAR_COPY
    return _PREVIOUS_YEAR_NOTE


def _accounts_touched(
    report: LotMatchReport | None,
    events: list[RealizedEvent],
) -> set[str]:
    if report is None:
        return set()
    rows = list(report.matched) + list(report.gap)
    found: set[str] = set()
    for row in rows:
        if row.export_trade_date is None:
            continue
        symbol = (row.symbol or "").upper()
        for event in events:
            if (event.symbol or "").upper() != symbol:
                continue
            if event.sale_date != row.export_trade_date:
                continue
            if abs(float(event.quantity) - float(row.quantity)) > _QTY_EPS:
                continue
            label = event.account_label or ""
            if label:
                found.add(label)
    return found


def _assign_summaries(
    order: list[str],
    legacy: Supplemental1099Summary | None,
    labeled: dict[str, Supplemental1099Summary],
    report: LotMatchReport | None,
    events: list[RealizedEvent],
    tax_year: int,
) -> dict[str, Supplemental1099Summary]:
    assigned = {
        label: summary
        for label, summary in labeled.items()
        if _comparable(summary, tax_year) is not None
    }
    comparable_legacy = _comparable(legacy, tax_year)
    if comparable_legacy is None:
        return assigned
    taxable = [label for label in order if not is_ira_account(label)]
    # Match against every taxable account first. Dropping covered accounts
    # before this check hides their sales and makes the leftover account
    # look like the only match.
    touched = [
        label
        for label in taxable
        if label in _accounts_touched(report, events)
    ]
    if len(touched) == 1 and touched[0] not in assigned:
        assigned[touched[0]] = comparable_legacy
        return assigned
    if touched:
        return assigned
    if len(taxable) == 1 and taxable[0] not in assigned:
        assigned[taxable[0]] = comparable_legacy
    return assigned


def _form_source(
    summaries: list[Supplemental1099Summary],
) -> tuple[str | None, int | None]:
    """Broker and year when every summary is the same form. Mixed forms stay blank."""
    if not summaries:
        return None, None
    names = {(summary.broker_name or "") for summary in summaries}
    years = {summary.tax_year for summary in summaries}
    if len(names) != 1 or len(years) != 1:
        return None, None
    return summaries[0].broker_name or "broker", summaries[0].tax_year


def _row(
    *,
    key: str,
    label: str | None,
    name: str,
    kind: AccountReconcileKind,
    broker: tuple[float, float, float] | None,
    export: tuple[float, float, float] | None,
    note: str = "",
    form_broker_name: str | None = None,
    form_tax_year: int | None = None,
    detail: tuple[float, float, float, float] | None = None,
) -> AccountReconcile:
    status = None
    if kind != "ira" and export is not None and not (broker is None and note):
        status = _status(broker, export)
    broker_values = broker if status != "no_1099" else None
    export_values = None if kind == "ira" else export
    detail_values = detail if broker_values is not None else None
    return AccountReconcile(
        key=key,
        account_label=label,
        account_name=name,
        kind=kind,
        status=status,
        note=note,
        broker_short_term=None if broker_values is None else broker_values[0],
        broker_long_term=None if broker_values is None else broker_values[1],
        broker_wash=None if broker_values is None else broker_values[2],
        export_short_term=None if export_values is None else export_values[0],
        export_long_term=None if export_values is None else export_values[1],
        export_wash=None if export_values is None else export_values[2],
        broker_short_term_proceeds=None if detail_values is None else detail_values[0],
        broker_long_term_proceeds=None if detail_values is None else detail_values[1],
        broker_short_term_wash=None if detail_values is None else detail_values[2],
        broker_long_term_wash=None if detail_values is None else detail_values[3],
        form_broker_name=None if broker_values is None else form_broker_name,
        form_tax_year=None if broker_values is None else form_tax_year,
    )


def build_account_reconciles(
    upload_labels: list[str | None] | None,
    realized_events: list[RealizedEvent],
    wash_flags: list[WashSaleFlag],
    tax_year: int,
    legacy_1099: Supplemental1099Summary | None,
    labeled_1099s: dict[str, Supplemental1099Summary] | None = None,
    lot_match_report: LotMatchReport | None = None,
    assigned_1099s: dict[str, Supplemental1099Summary] | None = None,
) -> list[AccountReconcile]:
    """Combined plus one tab per account. Empty unless two exports were labeled."""
    labels = [label for label in (upload_labels or []) if label]
    if len(labels) < 2:
        return []
    seen: list[str] = []
    for label in labels:
        if label not in seen:
            seen.append(label)
    taxable = [label for label in seen if not is_ira_account(label)]
    iras = [label for label in seen if is_ira_account(label)]
    order = taxable + iras
    labeled = labeled_1099s or {}
    if assigned_1099s is None:
        assigned = _assign_summaries(
            order,
            legacy_1099,
            labeled,
            lot_match_report,
            realized_events,
            tax_year,
        )
    else:
        # The merged report includes labeled matches and would drop this leftover.
        assigned = {
            label: summary
            for label, summary in assigned_1099s.items()
            if _comparable(summary, tax_year) is not None
        }
    taxable_summaries = [assigned[label] for label in taxable if label in assigned]
    missing_1099 = [label for label in taxable if label not in assigned]
    comparable_legacy = _comparable(legacy_1099, tax_year)
    combined_note = ""
    form_summaries: list[Supplemental1099Summary] = []
    if taxable_summaries and missing_1099:
        combined_broker = None
        combined_note = _INCOMPLETE_NOTE
    elif taxable_summaries:
        combined_broker = _sum_brokers(taxable_summaries)
        form_summaries = taxable_summaries
    else:
        combined_broker = _broker_tuple(comparable_legacy)
        if comparable_legacy is not None:
            form_summaries = [comparable_legacy]
    if combined_broker is None and not combined_note:
        sources: list[Supplemental1099Summary] = []
        if legacy_1099 is not None:
            sources.append(legacy_1099)
        sources.extend(labeled.values())
        if not any(_comparable(source, tax_year) for source in sources):
            for source in sources:
                combined_note = _supplement_note(source, tax_year)
                if combined_note:
                    break
    taxable_flags = [
        flag
        for flag in wash_flags
        if not is_ira_account(getattr(flag, "account_label", None))
    ]
    combined_export = _export_tuple(realized_events, taxable_flags, tax_year)
    combined_broker_name, combined_year = _form_source(form_summaries)
    rows = [
        _row(
            key="combined",
            label=None,
            name="Combined",
            kind="combined",
            broker=combined_broker,
            export=combined_export,
            note=combined_note,
            form_broker_name=combined_broker_name,
            form_tax_year=combined_year,
            detail=_sum_details(form_summaries),
        )
    ]
    for label in order:
        name = account_display_name(label) or label
        if is_ira_account(label):
            rows.append(
                _row(
                    key=label,
                    label=label,
                    name=name,
                    kind="ira",
                    broker=None,
                    export=None,
                    note=_IRA_NOTE,
                )
            )
            continue
        account_events = [
            event
            for event in realized_events
            if (event.account_label or "") == label
        ]
        account_flags = [
            flag
            for flag in wash_flags
            if (getattr(flag, "account_label", None) or "") == label
        ]
        raw = labeled.get(label)
        if raw is None and len(taxable) == 1:
            raw = legacy_1099
        note = "" if label in assigned else _supplement_note(raw, tax_year)
        form_name, form_year = _form_source(
            [assigned[label]] if label in assigned else []
        )
        rows.append(
            _row(
                key=label,
                label=label,
                name=name,
                kind="taxable",
                broker=_broker_tuple(assigned.get(label)),
                export=_export_tuple(account_events, account_flags, tax_year),
                note=note,
                form_broker_name=form_name,
                form_tax_year=form_year,
                detail=_broker_detail(assigned.get(label)),
            )
        )
    return rows
