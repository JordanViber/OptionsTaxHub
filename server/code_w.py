"""Form 8949 code W copy for wash chains the 1099 did not report.

Display only. Does not change wash flags, lot basis, or tax totals.
"""

from __future__ import annotations

from typing import Any

from models import WashSaleChain

CODE_W_UNREPORTED = (
    "Form 8949 may use code W in column (f) and the disallowed amount "
    "as a positive adjustment in column (g)."
)
CODE_W_REPORTED = "Your broker already applied this wash."
CODE_W_PERMANENT = (
    "The loss is disallowed and does not carry into the IRA's basis."
)
CODE_W_MAY = "This may apply, ask a tax pro."

_BROKER_STATUSES = frozenset({"matches", "differs", "on_1099_only"})


def _get(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _hops(chain: Any) -> list[Any]:
    hops = _get(chain, "hops", None) or []
    return list(hops)


def needs_code_w(chain: Any) -> bool:
    """True when the 1099 did not report this wash (cross-account or no 1099)."""
    if _get(chain, "cross_account"):
        return True
    if _get(chain, "reconcile_status") == "not_on_1099":
        return True
    for hop in _hops(chain):
        if _get(hop, "cross_account"):
            return True
        if _get(hop, "reconcile_status") == "not_on_1099":
            return True
        if _get(hop, "not_compared_reason") == "no_1099":
            return True
    return False


def _broker_reported(chain: Any) -> bool:
    if _get(chain, "cross_account"):
        return False
    if any(_get(hop, "cross_account") for hop in _hops(chain)):
        return False
    return _get(chain, "reconcile_status") in _BROKER_STATUSES


def _permanent(chain: Any) -> bool:
    if _get(chain, "permanent_disallowance"):
        return True
    return any(_get(hop, "permanent_disallowance") for hop in _hops(chain))


def code_w_line(chain: Any) -> str:
    parts: list[str] = []
    if needs_code_w(chain):
        parts.append(CODE_W_UNREPORTED)
    elif _broker_reported(chain):
        parts.append(CODE_W_REPORTED)
    if _permanent(chain):
        parts.append(CODE_W_PERMANENT)
    if not parts:
        return ""
    parts.append(CODE_W_MAY)
    return " ".join(parts)


def annotate_code_w(
    chains: list[WashSaleChain],
) -> tuple[list[WashSaleChain], int]:
    updated: list[WashSaleChain] = []
    count = 0
    for chain in chains:
        if needs_code_w(chain):
            count += 1
        line = code_w_line(chain)
        if line != chain.code_w_line:
            chain = chain.model_copy(update={"code_w_line": line})
        updated.append(chain)
    return updated, count


def packet_code_w_lines(chains: Any) -> list[str]:
    """Rows the year-close packet prints. Broker-applied chains stay off this list."""
    if not isinstance(chains, list):
        return []
    lines: list[str] = []
    for chain in chains:
        if not needs_code_w(chain) and not _permanent(chain):
            continue
        line = _get(chain, "code_w_line") or code_w_line(chain)
        if not line:
            continue
        hops = _hops(chain)
        hop = hops[0] if hops else {}
        symbol = _get(chain, "symbol") or ""
        sale = _get(hop, "sale_date") or ""
        account = _get(hop, "account_name") or ""
        amount = _get(hop, "disallowed_loss")
        where = f"{symbol} {sale}".strip()
        if account:
            where = f"{where} ({account})"
        try:
            dollars = f"${float(amount):,.2f}"
        except (TypeError, ValueError):
            dollars = ""
        prefix = f"{where} disallowed {dollars}".strip()
        lines.append(f"{prefix}. {line}" if dollars else f"{prefix}. {line}")
    return lines
