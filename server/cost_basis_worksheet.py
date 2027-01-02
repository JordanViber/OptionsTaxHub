"""Paid Form 8949 basis-correction worksheet as PDF and CSV."""

from __future__ import annotations

import csv
import io
from typing import Any, Optional

from models import CostBasisCheck, CostBasisCheckRow
from year_close_packet import _assemble_pdf, _page_streams_from_text

WORKSHEET_DISCLAIMER = (
    "Basis correction worksheet, not a filed Form 8949. Not tax advice."
)
CSV_LABEL = "Spreadsheet for your records"
CSV_ONLY_MARK = (
    "Prepared before your 1099-B. Upload your 1099-B when it arrives and download again."
)
IMPORT_FIRST = (
    "Import the Robinhood 1099 directly into TurboTax or H&R Block first, "
    "then edit the corresponding sale or enter it only if it's missing. "
    "Do not enter the same sale twice."
)
TURBOTAX_ONLINE = (
    "TurboTax Online: open Federal, then Wages & Income, then Investment Income, "
    "then Stocks, Mutual Funds, Bonds, Other. Find the matching sale and copy "
    "the worksheet values into that sale."
)
TURBOTAX_DESKTOP = (
    "TurboTax Desktop: open Federal Taxes, then Wages & Income, then Investment "
    "Income, then Stocks, Mutual Funds, Bonds, Other. Find the matching sale and "
    "copy the worksheet values into that sale."
)
HRBLOCK = (
    "H&R Block: open Income, then Investments, then Stocks and bonds. Find the "
    "matching sale and copy the worksheet values into that sale."
)


def worksheet_filename(tax_year: int, suffix: str) -> str:
    return f"basis-correction-worksheet-{int(tax_year)}.{suffix}"


def _fmt_money(value: Optional[float]) -> str:
    if value is None:
        return "Unknown"
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


def _fmt_date(value: Any) -> str:
    if value is None or value == "":
        return ""
    return str(value)[:10]


def _csv_text(value: Any) -> str:
    text = "" if value is None else str(value)
    if text[:1] in {"=", "+", "-", "@"}:
        return "'" + text
    return text


def worksheet_rows(check: CostBasisCheck) -> list[CostBasisCheckRow]:
    return list(check.rows)


def worksheet_plain_text(check: CostBasisCheck, tax_year: int) -> str:
    lines = [
        f"OptionsTaxHub {int(tax_year)} basis correction worksheet",
        WORKSHEET_DISCLAIMER,
        IMPORT_FIRST,
        TURBOTAX_ONLINE,
        TURBOTAX_DESKTOP,
        HRBLOCK,
        "",
    ]
    if check.csv_only:
        lines.append(CSV_ONLY_MARK)
        lines.append("")
    if check.incomplete:
        lines.append(
            f"Incomplete: {check.unresolved_count} unresolved row(s) excluded from the subtotal."
        )
        lines.append("")
    grouped: dict[str, list[CostBasisCheckRow]] = {}
    for row in worksheet_rows(check):
        grouped.setdefault(row.form_8949_box or "Unboxed", []).append(row)
    resolved_gain = 0.0
    resolved_count = 0
    for box in sorted(grouped):
        lines.append(f"Form 8949 box {box}")
        for row in grouped[box]:
            acquired = _fmt_date(row.date_acquired) or "Unknown"
            basis = (
                "Unknown"
                if row.unresolved or row.column_e_basis is None
                else _fmt_money(row.column_e_basis)
            )
            gain = (
                "Unknown"
                if row.unresolved or row.gain_loss is None
                else _fmt_money(row.gain_loss)
            )
            reported = (
                "Unknown"
                if row.reported_basis_blank or row.reported_basis is None
                else _fmt_money(row.reported_basis)
            )
            lines.append(
                f"{row.account} {row.description} qty {row.quantity:g} "
                f"acquired {acquired} sold {_fmt_date(row.date_sold)} "
                f"box {row.form_8949_box or 'Unknown'} "
                f"proceeds {_fmt_money(row.proceeds)} "
                f"column (e) {basis} code {row.adjustment_code or '-'} "
                f"adjustment {_fmt_money(row.adjustment_amount) if row.adjustment_amount is not None else 'Unknown'} "
                f"gain/loss {gain} source {row.basis_source or 'Unknown'} "
                f"reported basis {reported}"
            )
            if row.box_assumed:
                lines.append("Assumed: check your 1099-B")
            if not row.unresolved and row.gain_loss is not None:
                resolved_gain += row.gain_loss
                resolved_count += 1
        lines.append("")
    lines.append(
        f"Subtotal of resolved rows: {_fmt_money(round(resolved_gain, 2))} "
        f"({resolved_count} row(s))."
    )
    if check.unresolved_count:
        lines.append(
            f"{check.unresolved_count} unresolved row(s) excluded from the subtotal."
        )
    return "\n".join(lines)


def render_worksheet_pdf(check: CostBasisCheck, tax_year: int) -> bytes:
    return _assemble_pdf(_page_streams_from_text(worksheet_plain_text(check, tax_year)))


def render_worksheet_csv(check: CostBasisCheck, tax_year: int) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([CSV_LABEL])
    writer.writerow([WORKSHEET_DISCLAIMER])
    if check.csv_only:
        writer.writerow([CSV_ONLY_MARK])
    if check.incomplete:
        writer.writerow(
            [
                f"Incomplete: {check.unresolved_count} unresolved row(s) excluded from the subtotal."
            ]
        )
    writer.writerow(
        [
            "account",
            "description",
            "quantity",
            "date acquired",
            "date sold",
            "8949 box",
            "proceeds",
            "column (e) basis",
            "code",
            "adjustment",
            "gain/loss",
            "basis source",
        ]
    )
    resolved_gain = 0.0
    for row in worksheet_rows(check):
        acquired = _fmt_date(row.date_acquired)
        basis_cell: Any
        gain_cell: Any
        adj_cell: Any
        if row.unresolved or row.column_e_basis is None:
            basis_cell = "Unknown"
        else:
            basis_cell = row.column_e_basis
        if row.unresolved or row.gain_loss is None:
            gain_cell = "Unknown"
        else:
            gain_cell = row.gain_loss
            resolved_gain += row.gain_loss
        if row.adjustment_amount is None:
            adj_cell = "Unknown"
        else:
            adj_cell = row.adjustment_amount
        writer.writerow(
            [
                _csv_text(row.account),
                _csv_text(row.description),
                row.quantity,
                _csv_text(acquired),
                _csv_text(_fmt_date(row.date_sold)),
                _csv_text(row.form_8949_box),
                row.proceeds,
                basis_cell,
                _csv_text(row.adjustment_code),
                adj_cell,
                gain_cell,
                _csv_text(row.basis_source or "Unknown"),
            ]
        )
    writer.writerow([])
    writer.writerow(
        [
            "subtotal of resolved rows",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
            round(resolved_gain, 2),
            f"{check.unresolved_count} unresolved excluded"
            if check.unresolved_count
            else "",
        ]
    )
    return buffer.getvalue()
