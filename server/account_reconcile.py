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
from year_close_packet import export_realized_totals

_QTY_EPS = 1e-4
_CENTS = 0.02
_IRA_NOTE = "IRAs don't get a 1099-B"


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


def _accounts_touched(
    report: LotMatchReport | None,
    events: list[RealizedEvent],
) -> set[str]:
    if report is None:
        return set()
    rows = list(report.matched) + list(report.gap) + list(report.unmatched)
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
) -> dict[str, Supplemental1099Summary]:
    assigned = dict(labeled)
    if legacy is None:
        return assigned
    taxable = [label for label in order if not is_ira_account(label)]
    open_taxable = [label for label in taxable if label not in assigned]
    if not open_taxable:
        return assigned
    touched = [
        label
        for label in open_taxable
        if label in _accounts_touched(report, events)
    ]
    if len(touched) == 1:
        assigned[touched[0]] = legacy
        return assigned
    if len(open_taxable) == 1:
        assigned[open_taxable[0]] = legacy
    return assigned


def _row(
    *,
    key: str,
    label: str | None,
    name: str,
    kind: AccountReconcileKind,
    broker: tuple[float, float, float] | None,
    export: tuple[float, float, float] | None,
    note: str = "",
) -> AccountReconcile:
    status = None
    if kind != "ira" and export is not None:
        status = _status(broker, export)
    broker_values = broker if status != "no_1099" else None
    export_values = None if kind == "ira" else export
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
    )


def build_account_reconciles(
    upload_labels: list[str | None] | None,
    realized_events: list[RealizedEvent],
    wash_flags: list[WashSaleFlag],
    tax_year: int,
    legacy_1099: Supplemental1099Summary | None,
    labeled_1099s: dict[str, Supplemental1099Summary] | None = None,
    lot_match_report: LotMatchReport | None = None,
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
    assigned = _assign_summaries(
        order,
        legacy_1099,
        labeled_1099s or {},
        lot_match_report,
        realized_events,
    )
    taxable_summaries = [assigned[label] for label in taxable if label in assigned]
    if taxable_summaries:
        combined_broker = _sum_brokers(taxable_summaries)
    else:
        combined_broker = _broker_tuple(legacy_1099)
    taxable_flags = [
        flag
        for flag in wash_flags
        if not is_ira_account(getattr(flag, "account_label", None))
    ]
    combined_export = _export_tuple(realized_events, taxable_flags, tax_year)
    rows = [
        _row(
            key="combined",
            label=None,
            name="Combined",
            kind="combined",
            broker=combined_broker,
            export=combined_export,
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
        rows.append(
            _row(
                key=label,
                label=label,
                name=name,
                kind="taxable",
                broker=_broker_tuple(assigned.get(label)),
                export=_export_tuple(account_events, account_flags, tax_year),
            )
        )
    return rows
