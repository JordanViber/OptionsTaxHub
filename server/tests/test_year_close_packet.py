"""Year-close packet: unpaid block, $49 checkout (not tips), webhook unlock, PDF contents."""

from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import logging
import threading
import time
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader

import db
import main
import year_close_packet
from auth import get_current_user, get_current_user_with_token
from stripe import StripeObject

from year_close_packet import (
    COMPARE_GAP_COPY,
    COMPARE_TITLE,
    HARVEST_TITLE,
    LOT_MATCH_TITLE,
    OPTIONS_WASH_SALE_FAQ,
    PACKET_AMOUNT_CENTS,
    PACKET_CHECKOUT_SUBMIT_MESSAGE,
    packet_checkout_description,
    packet_checkout_line_items,
    packet_checkout_name,
    PACKET_DISCLAIMER,
    PACKET_METADATA_PRODUCT,
    PACKET_STORE,
    PARTIAL_1099_ACCOUNTS_ONLY_LABEL,
    SETTLEMENT_DATE_FAQ,
    UNKNOWN_1099_YEAR_COPY,
    WASH_ADJUSTED_NETS_COPY,
    _two_col_row,
    adopt_guest_packet,
    build_packet_payload,
    claimable_guest_packet_payload,
    classified_csv_wash,
    export_net_matching_1099,
    export_realized_totals,
    is_same_year_1099_compare,
    wash_flag_is_long_term,
    _harvest_lines,
    harvest_plain_text,
    packet_plain_text,
    packet_requires_test_stripe,
    purge_packet_store,
    get_payload,
    packet_payload_rows_match_counts,
    remember_analysis,
    render_packet_pdf,
    reset_packet_store,
    upsert_payload,
    resolve_packet_stripe_secret_key,
    same_year_compare_plain_text,
    snapshot_payload_with_wash_sale_chains,
    session_grants_packet,
    paid_session_for_user_year,
    mark_paid,
)


def mock_get_current_user() -> str:
    return "test-user-123"


def mock_get_current_user_with_token() -> tuple[str, str]:
    return "test-user-123", "test-token-123"


main.app.dependency_overrides[get_current_user] = mock_get_current_user
main.app.dependency_overrides[get_current_user_with_token] = mock_get_current_user_with_token

client = TestClient(main.app)
_FAKE_PACKET_SNAPSHOTS = {}
_FAKE_PACKET_ENTITLEMENTS = {}


class _FakeEntitlementQuery:
    def __init__(self, data):
        self.data = data

    def upsert(self, *_args, **_kwargs):
        return self

    def insert(self, *_args, **_kwargs):
        return self

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, *_args, **_kwargs):
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def execute(self):
        return SimpleNamespace(data=self.data)


class _FakeEntitlementDatabase:
    def __init__(self, *results):
        self.results = list(results)

    def table(self, name):
        assert name == "year_close_packet_entitlements"
        data = self.results.pop(0) if self.results else []
        return _FakeEntitlementQuery(data)

SAMPLE_ANALYSIS = {
    "analysis_id": "analysis-sample-1",
    "tax_profile": {"tax_year": 2025, "filing_status": "single"},
    "supplemental_1099": {
        "source_filename": "c15f7458-e9d5-4dfb-a985-351df5a36cde.pdf",
        "broker_name": "Robinhood",
        "tax_year": 2024,
        "short_term_proceeds": 281823.83,
        "short_term_cost_basis": 264439.89,
        "short_term_wash_sale_disallowed": 17409.64,
        "short_term_net_gain": 34793.58,
        "long_term_proceeds": 108.56,
        "long_term_cost_basis": 141.72,
        "long_term_wash_sale_disallowed": 33.16,
        "long_term_net_gain": 0.0,
    },
    "wash_sale_flags": [
        {
            "symbol": "AMD",
            "sale_date": "2025-07-15",
            "sale_quantity": 10,
            "sale_loss": 300.0,
            "repurchase_date": "2025-07-25",
            "repurchase_quantity": 10,
            "disallowed_loss": 300.0,
            "adjusted_cost_basis": 1550.0,
            "explanation": "Wash sale on AMD",
        }
    ],
    "tax_lots": [
        {
            "symbol": "AMD",
            "quantity": 10,
            "purchase_date": "2025-07-25",
            "wash_sale_disallowed": 300.0,
        }
    ],
}


def _pdf_text(pdf_bytes: bytes) -> str:
    reader = PdfReader(BytesIO(pdf_bytes))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def _pdf_text_normalized(pdf_bytes: bytes) -> str:
    return " ".join(_pdf_text(pdf_bytes).split())


def _expected_packet_pdf_pages(payload: dict) -> int:
    """Match render_packet_pdf: flowing sections packed onto shared pages."""
    from year_close_packet import (
        _page_streams_from_text,
        packet_document_plain_text,
    )

    return len(_page_streams_from_text(packet_document_plain_text(payload)))


def _assert_three_identity(
    row: dict,
    pdf_text: str,
    *,
    qty: float,
    opened: str,
    suggestion_id: str,
    lot_details: str = "",
) -> None:
    """quantity, purchase date, and suggestion_id/lot_details all present."""
    assert row["quantity"] == qty
    assert row["purchase_date"] == opened
    assert row["suggestion_id"] == suggestion_id
    assert str(row.get("lot_details") or "") == lot_details
    assert f"qty {qty:g}  {opened}" in pdf_text
    lot_key = lot_details or suggestion_id
    pdf_norm = " ".join(pdf_text.split())
    assert lot_key in pdf_text or lot_key in pdf_norm


@pytest.fixture(autouse=True)
def _clean_store(monkeypatch):
    reset_packet_store()
    _FAKE_PACKET_SNAPSHOTS.clear()
    _FAKE_PACKET_ENTITLEMENTS.clear()
    monkeypatch.setattr(db, "get_supabase", lambda: None)
    monkeypatch.setattr(main, "get_supabase", lambda: None)

    def save_snapshot(analysis_id, user_id, tax_year, payload, *, session_id=None, paid=False):
        key = (user_id, analysis_id)
        previous = _FAKE_PACKET_SNAPSHOTS.get(key, {})
        if previous.get("paid_at"):
            if int(previous["tax_year"]) != int(tax_year):
                raise db.PacketSnapshotYearConflict(
                    previous.get("analysis_id") or analysis_id,
                    previous.get("tax_year"),
                    tax_year,
                )
            tax_year = previous["tax_year"]
            payload = previous.get("packet_payload")
            session_id = previous.get("packet_session_id")
            paid_at = previous["paid_at"]
        else:
            # Unpaid, including another year: replace tax_year and payload on
            # this same key. Do not mint a second row.
            paid_at = "now" if paid and session_id else None
        _FAKE_PACKET_SNAPSHOTS[key] = {
            "analysis_id": previous.get("analysis_id") or analysis_id,
            "user_id": user_id,
            "tax_year": tax_year,
            "packet_payload": payload,
            "packet_session_id": session_id or previous.get("packet_session_id"),
            "paid_at": paid_at,
        }
        return {"analysis_id": _FAKE_PACKET_SNAPSHOTS[key]["analysis_id"]}

    def get_snapshot(analysis_id, user_id, client=None, *, tax_year=None):
        row = _FAKE_PACKET_SNAPSHOTS.get((user_id, analysis_id))
        if row is None:
            return None, True
        if tax_year is not None and int(row.get("tax_year")) != int(tax_year):
            return None, True
        return row, True

    def save_entitlement(analysis_id, user_id, tax_year, session_id, client=None, **_kwargs):
        row = {
            "analysis_id": analysis_id,
            "user_id": user_id,
            "tax_year": int(tax_year),
            "packet_session_id": session_id,
        }
        _FAKE_PACKET_ENTITLEMENTS[(user_id, int(tax_year), session_id)] = row
        if _kwargs.get("conflict_receipt"):
            return db._InsertedPacketEntitlement(row)
        return row

    def lookup_entitlement(user_id, tax_year):
        rows = [
            row
            for (owner, year, _session), row in _FAKE_PACKET_ENTITLEMENTS.items()
            if owner == user_id
            and year == int(tax_year)
            and not str(row.get("analysis_id") or "").startswith("conflict:")
        ]
        return (rows[-1] if rows else None), True

    def mark_snapshot_paid(analysis_id, user_id, tax_year, session_id):
        row = _FAKE_PACKET_SNAPSHOTS.get((user_id, analysis_id))
        if not row or int(row["tax_year"]) != int(tax_year):
            return False
        if row.get("paid_at"):
            return True
        row["packet_session_id"] = session_id
        row["paid_at"] = "now"
        return True

    def lookup_analysis(analysis_id, user_id):
        record = PACKET_STORE.get(analysis_id)
        if not record or not main.packet_store_belongs_to_user(analysis_id, user_id):
            return None, True
        payload = record.get("payload")
        return {
            "id": analysis_id,
            "user_id": user_id,
            "result": {
                "analysis_id": analysis_id,
                "analysis_tax_year": payload.get("analysis_tax_year") if isinstance(payload, dict) else None,
                "tax_profile": payload.get("tax_profile") if isinstance(payload, dict) else {},
            },
        }, True

    def _fake_identity_rows(analysis_id, user_id):
        rows = []
        for (owner, stored_id), row in _FAKE_PACKET_SNAPSHOTS.items():
            if owner != user_id:
                continue
            if stored_id == analysis_id or main._analysis_ids_match(stored_id, analysis_id):
                rows.append(row)
        return rows

    def list_snapshots(analysis_id, user_id, client=None):
        return _fake_identity_rows(analysis_id, user_id), True

    def lookup_entitlements_for_analysis(user_id, analysis_id, client=None):
        rows = []
        for (owner, _year, _session), row in _FAKE_PACKET_ENTITLEMENTS.items():
            if owner != user_id:
                continue
            stored_id = str(row.get("analysis_id") or "")
            if stored_id.startswith("conflict:"):
                continue
            if stored_id == analysis_id or main._analysis_ids_match(stored_id, analysis_id):
                rows.append(row)
        return rows, True

    monkeypatch.setattr(main, "save_packet_snapshot", save_snapshot)
    monkeypatch.setattr(main, "get_packet_snapshot", get_snapshot)
    monkeypatch.setattr(main, "save_packet_entitlement", save_entitlement)
    monkeypatch.setattr(main, "lookup_packet_entitlement_for_tax_year", lookup_entitlement)
    monkeypatch.setattr(main, "lookup_packet_entitlements_for_analysis", lookup_entitlements_for_analysis)
    monkeypatch.setattr(main, "list_packet_snapshots_for_identity", list_snapshots)
    monkeypatch.setattr(main, "mark_packet_snapshot_paid", mark_snapshot_paid)
    monkeypatch.setattr(main, "lookup_packet_grant_for_tax_year", lambda *_args, **_kwargs: (None, True))
    def patch_result(analysis_id, user_id, patch):
        # Year alignment and unlock flags must not depend on a live database
        # in these tests. Callers that need a failure replace this stub.
        return True

    monkeypatch.setattr(main, "patch_analysis_result", patch_result)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lookup_analysis)
    monkeypatch.setattr(
        main,
        "lookup_packet_session_entitlement",
        lambda *_args, **_kwargs: (None, True),
    )
    monkeypatch.setattr(
        main,
        "save_analysis_history",
        lambda user_id, filename, summary, *, result_data: {
            "id": result_data["analysis_id"],
            "user_id": user_id,
            "filename": filename,
            "summary": summary,
            "result": result_data,
        },
    )
    yield
    _FAKE_PACKET_SNAPSHOTS.clear()
    _FAKE_PACKET_ENTITLEMENTS.clear()
    reset_packet_store()


def _test_stripe_env(monkeypatch, *, frontend="https://options-tax-hub-client-staging.onrender.com"):
    monkeypatch.setenv("FRONTEND_URL", frontend)
    monkeypatch.setenv("STRIPE_FORCE_TEST_MODE", "true")
    monkeypatch.setenv("STRIPE_SECRET_KEY_TEST", "sk_test_packet_key")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_should_not_be_used")
    monkeypatch.setattr(main, "STRIPE_SECRET_KEY", "sk_live_should_not_be_used")
    monkeypatch.setattr(main, "FRONTEND_URL", frontend)


class FakeCheckoutSession:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.id = "cs_test_packet_abc"
        self.url = "https://checkout.stripe.com/c/pay/cs_test_packet_abc"
        self.payment_status = "unpaid"
        self.amount_total = PACKET_AMOUNT_CENTS
        self.metadata = kwargs.get("metadata") or {}

def _stripe_object_session(**fields):
    """Real stripe.checkout.Session.retrieve shape (StripeObject, not dict)."""
    payload = {
        "object": "checkout.session",
        "id": "cs_test_retrieve",
        "status": "complete",
        "payment_status": "paid",
        "amount_total": PACKET_AMOUNT_CENTS,
        "currency": "usd",
        "mode": "payment",
        "livemode": False,
    }
    metadata = {
        "product": PACKET_METADATA_PRODUCT,
        "analysis_id": "analysis-sample-1",
        "user_id": "test-user-123",
    }
    metadata.update(fields.pop("metadata", {}) or {})
    payload["metadata"] = metadata
    payload.update(fields)
    return StripeObject.construct_from(payload, "sk_test")


def _signed_webhook_payload(event, secret="whsec_packet_test_secret"):
    payload = json.dumps(event, separators=(",", ":")).encode()
    timestamp = int(time.time())
    signed = f"{timestamp}.".encode() + payload
    signature = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return payload, f"t={timestamp},v1={signature}"


def _post_signed_webhook(event, *, secret="whsec_packet_test_secret"):
    payload, signature = _signed_webhook_payload(event, secret)
    return client.post(
        "/api/year-close-packet/webhook",
        content=payload,
        headers={"Stripe-Signature": signature, "Content-Type": "application/json"},
    )


def _packet_checkout_event(
    *,
    event_type="checkout.session.completed",
    payment_status="paid",
    event_id="evt_packet",
    livemode=False,
    user_id="test-user-123",
    analysis_id="analysis-sample-1",
    tax_year=None,
    session_id="cs_test_paid_1",
):
    metadata = {
        "product": PACKET_METADATA_PRODUCT,
        "analysis_id": analysis_id,
    }
    if user_id:
        metadata["user_id"] = user_id
    if tax_year is not None:
        metadata["tax_year"] = str(tax_year)
    return {
        "id": event_id,
        "object": "event",
        "type": event_type,
        "data": {
            "object": {
                "object": "checkout.session",
                "id": session_id,
                "status": "complete",
                "payment_status": payment_status,
                "amount_total": PACKET_AMOUNT_CENTS,
                "currency": "usd",
                "mode": "payment",
                "livemode": livemode,
                "metadata": metadata,
            }
        },
    }


def test_payload_and_pdf_contain_1099_totals_amd_and_faqs():
    payload = build_packet_payload(SAMPLE_ANALYSIS, analysis_id="analysis-sample-1")
    text = packet_plain_text(payload)
    assert "1099 tax year: 2024" in text
    assert "$281,823.83" in text
    assert "$17,442.80" in text
    assert "AMD $300.00 disallowed" in text
    assert text.count("AMD $300.00 disallowed") == 1
    assert "sale 2025-07-15" in text
    assert "repurchase 2025-07-25" in text
    assert "Replacement lot with wash-sale disallowed" not in text
    assert SETTLEMENT_DATE_FAQ in text
    assert OPTIONS_WASH_SALE_FAQ in text
    assert PACKET_DISCLAIMER in text
    assert "not a filed Form 8949" in text
    assert "Lot-matched 1099-B" in PACKET_DISCLAIMER
    assert "we do not parse settlement-date lots" not in text.lower()

    pdf_bytes = render_packet_pdf(payload)
    pdf_text = _pdf_text(pdf_bytes)
    assert "2024" in pdf_text
    assert "281,823.83" in pdf_text
    assert "17,442.80" in pdf_text
    assert "AMD" in pdf_text
    assert "300.00" in pdf_text
    assert "settlement date" in pdf_text.lower()
    assert "credit-spread" in pdf_text.lower() or "credit spread" in pdf_text.lower()


def test_analysis_with_history_suggestions_finds_embedded_analysis_id(monkeypatch):
    monkeypatch.setattr(main, "get_analysis_by_id", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        main,
        "get_analysis_by_result_analysis_id",
        lambda *_args, **_kwargs: {
            "result": {"suggestions": [{"symbol": "AMD"}]}
        },
    )

    result = main._analysis_with_history_suggestions(
        "analysis-uuid", "test-user-123", {"positions": []}
    )

    assert result["suggestions"] == [{"symbol": "AMD"}]


def test_unpaid_download_is_403(monkeypatch):
    _test_stripe_env(monkeypatch)
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    response = client.get("/api/year-close-packet/download?analysis_id=analysis-sample-1")
    assert response.status_code == 403
    assert "payment" in response.json()["detail"].lower()


def test_checkout_session_is_4900_cents_year_close_packet_not_tips(monkeypatch):
    _test_stripe_env(monkeypatch)
    remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    captured = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return FakeCheckoutSession(**kwargs)

    monkeypatch.setattr(main.stripe.checkout.Session, "create", fake_create)

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": "analysis-sample-1", "analysis": SAMPLE_ANALYSIS},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["amount"] == 4900
    assert body["product"] == "Year-close packet"
    assert body["stripe_mode"] == "test"
    assert "checkout.stripe.com" in body["checkout_url"]

    line_items = captured["line_items"]
    price_data = line_items[0]["price_data"]
    assert price_data["unit_amount"] == 4900
    assert price_data["currency"] == "usd"
    assert price_data["product_data"]["name"] == packet_checkout_name(2025)
    assert price_data["product_data"]["description"] == packet_checkout_description(2025)
    assert "2025" in price_data["product_data"]["name"]
    assert "2025" in price_data["product_data"]["description"]
    assert "2026" not in price_data["product_data"]["name"]
    assert "2026" not in price_data["product_data"]["description"]
    assert "ready for your CPA" not in price_data["product_data"]["name"]
    assert "CPA-ready" not in price_data["product_data"]["description"]
    assert captured["custom_text"]["submit"]["message"] == PACKET_CHECKOUT_SUBMIT_MESSAGE
    assert captured["mode"] == "payment"
    assert captured["metadata"]["product"] == PACKET_METADATA_PRODUCT
    assert captured["metadata"]["tax_year"] == "2025"
    # Must not reuse TipJar price IDs
    assert "price" not in line_items[0]
    assert captured["success_url"].startswith(
        "https://options-tax-hub-client-staging.onrender.com/dashboard"
    )
    assert "packet_session={CHECKOUT_SESSION_ID}" in captured["success_url"]
    assert captured["cancel_url"] == (
        "https://options-tax-hub-client-staging.onrender.com/dashboard?packet_canceled=1"
    )
    assert captured["api_key"] == "sk_test_packet_key"
    assert captured["idempotency_key"] == (
        "year-close-packet:test-user-123:analysis-sample-1:2025:diy1"
    )
    assert captured["idempotency_key"] != (
        "year-close-packet:test-user-123:analysis-sample-1:2025"
    )
    packet_source = Path(main.__file__).read_text(encoding="utf-8")
    assert "stripe.api_key =" not in packet_source
    assert "stripe.api_key=" not in packet_source


_FORBIDDEN_CHECKOUT_PHRASES = (
    "ready for your CPA",
    "CPA-ready",
)
_REMOVED_PREVIEW_PHRASES = (
    "sell instructions",
    "what to wait on",
    "harvest instructions",
    "Unlock harvest plan",
    "Harvest plan is in the $49 packet",
    "Harvest preview",
)
_CHECKOUT_COPY_BANNED = (
    "TXF",
    "TurboTax import",
    "auto-import",
    "harvest",
    "sell",
    "trade",
    "TSLA",
    "SPCX",
)


def _assert_diy_checkout_copy(name: str, description: str, tax_year: int) -> None:
    year = str(tax_year)
    other_year = "2025" if tax_year == 2026 else "2026"
    assert name == packet_checkout_name(tax_year)
    assert description == packet_checkout_description(tax_year)
    assert year in name
    assert year in description
    assert other_year not in name
    assert other_year not in description
    lowered_name = name.lower()
    lowered_description = description.lower()
    for phrase in _FORBIDDEN_CHECKOUT_PHRASES:
        assert phrase.lower() not in lowered_name
        assert phrase.lower() not in lowered_description
    for phrase in _CHECKOUT_COPY_BANNED:
        assert phrase.lower() not in lowered_name
        assert phrase.lower() not in lowered_description
    assert "TurboTax" in description
    assert "H&R Block" in description
    assert "FreeTaxUSA" in description
    assert "doing your own taxes" in description
    assert "Not tax advice" in description


def test_packet_checkout_copy_uses_run_year_not_a_hardcoded_year():
    source = inspect.getsource(packet_checkout_name) + inspect.getsource(
        packet_checkout_description
    )
    assert "2025" not in source
    assert "2026" not in source
    assert "tax_year" in source

    _assert_diy_checkout_copy(
        packet_checkout_name(2026),
        packet_checkout_description(2026),
        2026,
    )
    _assert_diy_checkout_copy(
        packet_checkout_name(2025),
        packet_checkout_description(2025),
        2025,
    )
    line_2026 = packet_checkout_line_items(2026)[0]["price_data"]
    line_2025 = packet_checkout_line_items(2025)[0]["price_data"]
    assert line_2026["unit_amount"] == PACKET_AMOUNT_CENTS
    assert line_2025["unit_amount"] == PACKET_AMOUNT_CENTS
    assert line_2026["currency"] == "usd"
    assert line_2025["currency"] == "usd"
    _assert_diy_checkout_copy(
        line_2026["product_data"]["name"],
        line_2026["product_data"]["description"],
        2026,
    )
    _assert_diy_checkout_copy(
        line_2025["product_data"]["name"],
        line_2025["product_data"]["description"],
        2025,
    )


def test_checkout_session_copy_for_2026_run_uses_run_year(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis = deepcopy(SAMPLE_ANALYSIS)
    analysis["analysis_id"] = "analysis-sample-2026"
    analysis["tax_profile"] = {"tax_year": 2026, "filing_status": "single"}
    remember_analysis("analysis-sample-2026", "test-user-123", analysis)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    captured = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return FakeCheckoutSession(**kwargs)

    monkeypatch.setattr(main.stripe.checkout.Session, "create", fake_create)

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": "analysis-sample-2026", "analysis": analysis},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["amount"] == 4900
    assert body["product"] == "Year-close packet"
    assert body["stripe_mode"] == "test"
    assert captured["mode"] == "payment"
    assert captured["metadata"]["tax_year"] == "2026"
    price_data = captured["line_items"][0]["price_data"]
    assert price_data["unit_amount"] == 4900
    assert price_data["currency"] == "usd"
    _assert_diy_checkout_copy(
        price_data["product_data"]["name"],
        price_data["product_data"]["description"],
        2026,
    )
    assert captured["success_url"].startswith(
        "https://options-tax-hub-client-staging.onrender.com/dashboard"
    )
    assert "packet_session={CHECKOUT_SESSION_ID}" in captured["success_url"]
    assert captured["cancel_url"] == (
        "https://options-tax-hub-client-staging.onrender.com/dashboard?packet_canceled=1"
    )
    assert captured["idempotency_key"] == (
        "year-close-packet:test-user-123:analysis-sample-2026:2026:diy1"
    )


def test_cpa_ready_phrases_are_absent_from_checkout_app_and_pdf_strings():
    repo_root = Path(__file__).resolve().parents[2]
    scan_roots = [
        repo_root / "server",
        repo_root / "client" / "app",
        repo_root / "client" / "lib",
    ]
    skip_parts = {"tests", "node_modules", "venv", ".venv", "__pycache__", ".next"}
    hits = []
    for root in scan_roots:
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            if path.suffix not in {".py", ".ts", ".tsx", ".js", ".jsx"}:
                continue
            if skip_parts.intersection(path.parts):
                continue
            text = path.read_text(encoding="utf-8")
            lowered = text.lower()
            for phrase in _FORBIDDEN_CHECKOUT_PHRASES:
                if phrase.lower() in lowered:
                    hits.append(f"{path.relative_to(repo_root)}: {phrase}")
    payload = build_packet_payload(SAMPLE_ANALYSIS, analysis_id="analysis-sample-1")
    pdf_text = _pdf_text(render_packet_pdf(payload)).lower()
    plain = packet_plain_text(payload).lower()
    for phrase in _FORBIDDEN_CHECKOUT_PHRASES:
        assert phrase.lower() not in pdf_text
        assert phrase.lower() not in plain
        assert phrase.lower() not in packet_checkout_name(2026).lower()
        assert phrase.lower() not in packet_checkout_description(2026).lower()
        assert phrase.lower() not in PACKET_CHECKOUT_SUBMIT_MESSAGE.lower()
    preview_roots = [
        repo_root / "client" / "app",
        repo_root / "client" / "lib",
    ]
    for root in preview_roots:
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            if path.suffix not in {".ts", ".tsx", ".js", ".jsx"}:
                continue
            lowered = path.read_text(encoding="utf-8").lower()
            for phrase in _REMOVED_PREVIEW_PHRASES:
                if phrase.lower() in lowered:
                    hits.append(f"{path.relative_to(repo_root)}: {phrase}")
    for phrase in _REMOVED_PREVIEW_PHRASES:
        assert phrase.lower() not in packet_checkout_name(2026).lower()
        assert phrase.lower() not in packet_checkout_description(2026).lower()
        assert phrase.lower() not in PACKET_CHECKOUT_SUBMIT_MESSAGE.lower()
    assert hits == []


def test_checkout_keeps_client_analysis_id_when_history_is_missing(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "11111111-1111-4111-8111-111111111111"
    analysis = {**SAMPLE_ANALYSIS, "analysis_id": analysis_id}
    remember_analysis(analysis_id, "test-user-123", analysis)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    captured = {}
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: captured.update(kwargs) or FakeCheckoutSession(**kwargs),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": analysis},
    )

    assert response.status_code == 200
    assert response.json()["analysis_id"] == analysis_id
    assert captured["metadata"]["analysis_id"] == analysis_id
    assert captured["success_url"].endswith(f"packet_analysis={analysis_id}")


class _UuidSnapshotQuery:
    """Returns a snapshot only when a UUID key is matched case-insensitively."""

    def __init__(self, rows):
        self.rows = rows
        self.eqs = []
        self.filters = []

    def select(self, *_args, **_kwargs):
        return self

    def update(self, *_args, **_kwargs):
        return self

    def eq(self, column, value):
        self.eqs.append((column, value))
        return self

    def filter(self, column, operator, value):
        self.filters.append((column, operator, value))
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def order(self, *_args, **_kwargs):
        return self

    def execute(self):
        matched = []
        for row in self.rows:
            if any(row.get(column) != value for column, value in self.eqs):
                continue
            kept = True
            for column, operator, value in self.filters:
                if operator != "ilike" or str(row.get(column) or "").lower() != str(value).lower():
                    kept = False
                    break
            if kept:
                matched.append(dict(row))
        return SimpleNamespace(data=matched[:1])


class _UuidSnapshotClient:
    def __init__(self, rows):
        self.rows = rows

    def rpc(self, *_args, **_kwargs):
        raise RuntimeError("cleanup unavailable")

    def table(self, name):
        assert name == "year_close_packet_snapshots"
        return _UuidSnapshotQuery(self.rows)


def _year_scoped_order_key(row, column, desc, nullsfirst):
    value = row.get(column)
    is_null = value is None
    nulls_first = bool(desc) if nullsfirst is None else bool(nullsfirst)
    null_rank = 0 if is_null == nulls_first else 1
    if is_null:
        ordered = ""
    elif desc:
        ordered = _YearScopedDesc(value)
    else:
        ordered = value
    return (null_rank, ordered)


class _YearScopedDesc:
    def __init__(self, value):
        self.value = value

    def __lt__(self, other):
        return self.value > other.value


class _YearScopedSnapshotClient:
    """eq/ilike/is_ snapshot store. order() sorts before limit.

    Entitlement inserts stay off the snapshot list so a conflict receipt
    cannot look like a second snapshot row.
    """

    def __init__(self, rows):
        self.rows = [dict(row) for row in rows]
        self.entitlements = []
        self.entitlement_writes = []

    def rpc(self, *_args, **_kwargs):
        raise RuntimeError("cleanup unavailable")

    def table(self, name):
        source = self.entitlements if name == "year_close_packet_entitlements" else self.rows
        return _YearScopedSnapshotQuery(self, source)


class _YearScopedSnapshotQuery:
    def __init__(self, client, rows):
        self.client = client
        self.rows = rows
        self.op = "select"
        self.payload = None
        self.eqs = []
        self.filters = []
        self.neqs = []
        self.isnull = []
        self.orders = []
        self.limit_n = None

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, column, value):
        self.eqs.append((column, value))
        return self

    def neq(self, column, value):
        self.neqs.append((column, value))
        return self

    def filter(self, column, operator, value):
        self.filters.append((column, operator, value))
        return self

    def is_(self, column, value):
        self.isnull.append((column, value))
        return self

    def order(self, column, desc=False, nullsfirst=None, **_kwargs):
        self.orders.append((column, desc, nullsfirst))
        return self

    def limit(self, count):
        self.limit_n = count
        return self

    def update(self, row):
        self.op = "update"
        self.payload = dict(row)
        return self

    def insert(self, row):
        self.op = "insert"
        self.payload = dict(row)
        return self

    def upsert(self, row, on_conflict=None, **_kwargs):
        self.op = "upsert"
        self.payload = dict(row)
        self.on_conflict = on_conflict
        return self

    def _matches(self, row):
        for column, value in self.eqs:
            if row.get(column) != value:
                return False
        for column, value in self.neqs:
            if row.get(column) == value:
                return False
        for column, operator, value in self.filters:
            if operator != "ilike" or str(row.get(column) or "").lower() != str(value).lower():
                return False
        for column, value in self.isnull:
            if value == "null" and row.get(column) is not None:
                return False
        return True

    def delete(self):
        self.op = "delete"
        return self

    def execute(self):
        if self.op in {"insert", "upsert"} and (
            self.rows is self.client.entitlements
            and getattr(self.client, "fail_entitlement_insert", False)
        ):
            raise RuntimeError("entitlement insert failed")
        if self.op == "upsert":
            conflict_cols = [
                part.strip()
                for part in str(
                    getattr(self, "on_conflict", None) or "user_id,tax_year,packet_session_id"
                ).split(",")
                if part.strip()
            ]
            stored = dict(self.payload)
            if self.rows is self.client.entitlements:
                self.client.entitlement_writes.append({
                    "op": "upsert",
                    "on_conflict": getattr(self, "on_conflict", None),
                    "row": dict(stored),
                })
            for row in self.rows:
                if all(row.get(column) == stored.get(column) for column in conflict_cols):
                    row.update(stored)
                    return SimpleNamespace(data=[dict(row)])
            self.rows.append(stored)
            return SimpleNamespace(data=[dict(stored)])
        if self.op == "insert":
            stored = dict(self.payload)
            self.rows.append(stored)
            return SimpleNamespace(data=[stored])
        if self.op == "delete":
            kept = []
            removed = []
            for row in self.rows:
                if self._matches(row):
                    removed.append(dict(row))
                else:
                    kept.append(row)
            self.rows[:] = kept
            return SimpleNamespace(data=removed)
        matched = [row for row in self.rows if self._matches(row)]
        if self.op == "select" and self.orders:
            for column, desc, nullsfirst in reversed(self.orders):
                matched.sort(
                    key=lambda row, column=column, desc=desc, nullsfirst=nullsfirst: (
                        _year_scoped_order_key(row, column, desc, nullsfirst)
                    )
                )
        if self.op == "select" and self.limit_n is not None:
            matched = matched[: self.limit_n]
        if self.op == "update":
            if (
                self.rows is self.client.entitlements
                and getattr(self.client, "fail_entitlement_insert", False)
            ):
                raise RuntimeError("entitlement insert failed")
            if self.rows is self.client.entitlements:
                self.client.entitlement_writes.append({
                    "op": "update",
                    "eqs": list(self.eqs),
                    "row": dict(self.payload or {}),
                })
            for row in matched:
                row.update(self.payload)
            return SimpleNamespace(data=[dict(row) for row in matched])
        return SimpleNamespace(data=[dict(row) for row in matched])


def test_history_restore_finds_private_packet_for_uuid_case_variant(monkeypatch):
    canonical = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    requested = canonical.upper()
    payload = {
        "analysis_id": canonical,
        "tax_profile": {"tax_year": 2025},
        "summary": {},
    }
    monkeypatch.setattr(
        db,
        "get_supabase",
        lambda: _UuidSnapshotClient([{
            "analysis_id": canonical,
            "user_id": "test-user-123",
            "tax_year": 2025,
            "packet_payload": payload,
            "packet_session_id": None,
            "paid_at": None,
            "expires_at": "2099-01-01T00:00:00+00:00",
        }]),
    )
    monkeypatch.setattr(main, "get_packet_snapshot", db.get_packet_snapshot)
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: ({
            "id": "history-row",
            "user_id": "test-user-123",
            "result": {"analysis_id": canonical},
        }, True),
    )

    response = client.post(
        "/api/portfolio/history",
        json={
            "filename": "guest.csv",
            "analysis": {"analysis_id": requested, "summary": {}, "tax_profile": {"tax_year": 2025}},
        },
    )

    assert response.status_code == 200, response.text
    assert "missing its private packet data" not in response.text
    assert response.json()["id"] == "history-row"


def test_checkout_accepts_uuid_case_variant_and_keeps_stored_spelling(monkeypatch):
    _test_stripe_env(monkeypatch)
    stored = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
    requested = stored.lower()
    payload = {
        **SAMPLE_ANALYSIS,
        "analysis_id": requested,
        "tax_profile": {"tax_year": 2025},
    }
    remember_analysis(stored, "test-user-123", payload)
    snapshot_client = _wire_real_snapshot_client(monkeypatch, [])
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: ({
            "id": "history-row",
            "user_id": "test-user-123",
            "result": {"analysis_id": stored, "tax_profile": {"tax_year": 2025}},
        }, True),
    )
    captured = {}
    captured_keys = []

    def _create_checkout(**kwargs):
        captured.update(kwargs)
        captured_keys.append(kwargs["idempotency_key"])
        return FakeCheckoutSession(**kwargs)

    monkeypatch.setattr(main.stripe.checkout.Session, "create", _create_checkout)
    panel_analysis = {**SAMPLE_ANALYSIS, "analysis_id": requested}
    paid_session = SimpleNamespace(
        id="cs_test_packet_abc",
        payment_status="paid",
        amount_total=4900,
        status="complete",
        currency="usd",
        mode="payment",
        livemode=False,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": stored,
            "user_id": "test-user-123",
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args, **_kwargs: True)

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": requested, "analysis": panel_analysis},
    )

    assert response.status_code == 200, response.text
    canonical_key = main._packet_checkout_idempotency_key(
        "test-user-123", requested, 2025
    )
    assert captured["metadata"]["analysis_id"] == requested
    assert response.json()["analysis_id"] == requested
    assert captured["idempotency_key"] == canonical_key

    replay = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": stored, "analysis": {**SAMPLE_ANALYSIS, "analysis_id": stored}},
    )
    assert replay.status_code == 200, replay.text
    assert captured_keys == [canonical_key, canonical_key]
    assert len(snapshot_client.rows) == 1
    assert snapshot_client.rows[0]["analysis_id"] == requested

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={
            "analysis_id": stored,
            "packet_analysis": requested,
            "session_id": "cs_test_packet_abc",
            "analysis": panel_analysis,
        },
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["paid"] is True
    assert confirm.json()["analysis_id"] == requested
    assert snapshot_client.rows[0]["paid_at"]
    assert snapshot_client.rows[0]["analysis_id"] == requested

    downloaded = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": stored,
            "session_id": "cs_test_packet_abc",
            "analysis": panel_analysis,
        },
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.headers["content-type"] == "application/pdf"
    assert downloaded.content.startswith(b"%PDF")
    assert len(snapshot_client.rows) == 1
    assert snapshot_client.rows[0]["analysis_id"] == requested


def test_checkout_claims_guest_snapshot_and_keeps_its_full_payload(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "guest-with-private-lots"
    private_analysis = {
        **SAMPLE_ANALYSIS,
        "analysis_id": analysis_id,
        "lot_match_report": {
            "matched": [{"symbol": "AAPL", "quantity": 10}],
            "gap": [{"symbol": "NVDA", "quantity": 2}],
            "unmatched": [],
            "matched_count": 1,
            "gap_count": 1,
            "unmatched_count": 0,
        },
    }
    public_analysis = {
        **private_analysis,
        "lot_match_report": {
            **private_analysis["lot_match_report"],
            "matched": [],
            "gap": [],
        },
    }
    remember_analysis(analysis_id, "", private_analysis)
    original = PACKET_STORE[analysis_id]["payload"]
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: ({"result": private_analysis}, True),
    )
    captured = {}
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: captured.update(kwargs) or FakeCheckoutSession(**kwargs),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": public_analysis},
    )

    assert response.status_code == 200
    assert response.json()["analysis_id"] == analysis_id
    assert captured["metadata"]["analysis_id"] == analysis_id
    assert PACKET_STORE[analysis_id]["user_id"] == "test-user-123"
    assert PACKET_STORE[analysis_id]["payload"] == original
    assert PACKET_STORE[analysis_id]["payload"]["lot_match_report"]["matched"] == [
        {"symbol": "AAPL", "quantity": 10}
    ]
    assert _FAKE_PACKET_SNAPSHOTS[("test-user-123", analysis_id)]["packet_payload"] == original


def _compact_client_analysis(analysis: dict) -> dict:
    """Mirror YearClosePacketPanel.compactAnalysis. Do not loosen the server matcher."""

    def purchase_date(suggestion_id: str) -> str | None:
        parts = [part for part in (suggestion_id or "").split("::") if part]
        token = parts[3] if len(parts) > 3 else ""
        if len(token) == 10 and token[4] == "-" and token[7] == "-":
            return token
        return None

    summary = analysis.get("summary") if isinstance(analysis.get("summary"), dict) else {}
    suggestions = []
    for suggestion in analysis.get("suggestions") or []:
        suggestions.append(
            {
                "symbol": suggestion.get("symbol"),
                "display_label": suggestion.get("display_label"),
                "suggestion_id": suggestion.get("suggestion_id"),
                "lot_details": suggestion.get("lot_details"),
                "quantity": suggestion.get("quantity"),
                "purchase_date": purchase_date(str(suggestion.get("suggestion_id") or "")),
                "cost_basis_per_share": suggestion.get("cost_basis_per_share"),
                "estimated_loss": suggestion.get("estimated_loss"),
                "tax_savings_estimate": suggestion.get("tax_savings_estimate"),
                "is_long_term": suggestion.get("is_long_term"),
                "wash_sale_risk": suggestion.get("wash_sale_risk"),
                "wash_sale_explanation": suggestion.get("wash_sale_explanation"),
            }
        )
    return {
        "analysis_id": analysis.get("analysis_id"),
        "tax_profile": analysis.get("tax_profile"),
        "supplemental_1099": analysis.get("supplemental_1099"),
        "wash_sale_flags": analysis.get("wash_sale_flags"),
        "summary": {"realized_summary": summary.get("realized_summary")},
        "tax_lots": [
            {
                "symbol": lot.get("symbol"),
                "quantity": lot.get("quantity"),
                "purchase_date": lot.get("purchase_date"),
                "wash_sale_disallowed": lot.get("wash_sale_disallowed"),
            }
            for lot in (analysis.get("tax_lots") or [])
        ],
        "lot_match_report": analysis.get("lot_match_report"),
        "suggestions": suggestions,
    }


def test_guest_compact_analysis_checkout_claims_snapshot_in_test_mode(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "11111111-1111-4111-8111-111111111111"
    full = {
        **SAMPLE_ANALYSIS,
        "analysis_id": analysis_id,
        "sample_run": True,
        "tax_profile": {"tax_year": 2026, "filing_status": "single", "state": "CA"},
        "supplemental_1099": {
            **SAMPLE_ANALYSIS["supplemental_1099"],
            "tax_year": 2026,
            "lots": [{"symbol": "AMD", "quantity": 10, "private": True}],
        },
        "summary": {
            "total_market_value": 1000,
            "realized_summary": {"net_st": -300.0, "net_lt": 0.0},
            "positions_count": 1,
        },
        "tax_lots": [
            {
                **SAMPLE_ANALYSIS["tax_lots"][0],
                "cost_basis_per_share": 155,
                "current_price": 125,
                "is_long_term": False,
            }
        ],
        "lot_match_report": {
            "matched": [{"symbol": "AMD", "quantity": 10, "lot_id": "private-row"}],
            "gap": [{"symbol": "NVDA", "quantity": 2}],
            "unmatched": [],
            "matched_count": 1,
            "gap_count": 1,
            "unmatched_count": 0,
        },
        "suggestions": [
            {
                "symbol": "AMD",
                "display_label": "AMD",
                "suggestion_id": "AMD::stock::stock-lot::2025-01-02::155::10",
                "lot_details": "Tax lot opened Jan 02, 2025 at $155.00/share",
                "action": "SELL",
                "quantity": 10,
                "current_price": 125,
                "cost_basis_per_share": 155,
                "estimated_loss": 300,
                "tax_savings_estimate": 66,
                "holding_period_days": 120,
                "is_long_term": False,
                "wash_sale_risk": True,
                "wash_sale_explanation": "Recent AMD buy inside 30 days.",
                "replacement_candidates": [{"symbol": "QQQ"}],
                "ai_explanation": "drop me",
                "ai_generated": False,
                "priority": 1,
            }
        ],
        "wash_sale_chains": [{"symbol": "AMD", "private": True}],
        "activity_book": {"transactions": [{"symbol": "AMD", "private": True}]},
    }
    remember_analysis(analysis_id, "", full)
    original = PACKET_STORE[analysis_id]["payload"]
    captured = {}
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: captured.update(kwargs) or FakeCheckoutSession(**kwargs),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": _compact_client_analysis(full)},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["amount"] == 4900
    assert body["stripe_mode"] == "test"
    assert body["checkout_url"].startswith("https://checkout.stripe.com/")
    assert captured["api_key"] == "sk_test_packet_key"
    assert "sk_live" not in captured["api_key"]
    assert "packet_session={CHECKOUT_SESSION_ID}" in captured["success_url"]
    assert "packet_analysis=" in captured["success_url"]
    assert captured["cancel_url"].endswith("/dashboard?packet_canceled=1")
    assert "resume_checkout" not in captured["success_url"]
    assert "resume_checkout" not in captured["cancel_url"]
    assert PACKET_STORE[analysis_id]["user_id"] == "test-user-123"
    assert PACKET_STORE[analysis_id]["payload"] == original
    assert PACKET_STORE[analysis_id]["payload"]["lot_match_report"]["matched"]


def test_checkout_rejects_guest_snapshot_claimed_with_only_an_id(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = SAMPLE_ANALYSIS["analysis_id"]
    remember_analysis(analysis_id, "", SAMPLE_ANALYSIS)
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: (None, True),
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **_kwargs: pytest.fail("unverified guest claims cannot open Checkout"),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": {"analysis_id": analysis_id}},
    )

    assert response.status_code == 409
    assert PACKET_STORE[analysis_id]["user_id"] == ""
    assert ("test-user-123", analysis_id) not in _FAKE_PACKET_SNAPSHOTS


def test_entitlement_endpoint_reports_paid_year_without_creating_a_session(monkeypatch):
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args: ("cs_test_paid_year", True),
    )

    response = client.get(
        "/api/year-close-packet/entitlement",
        params={"tax_year": 2026},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "paid": True,
        "tax_year": 2026,
        "session_id": "cs_test_paid_year",
    }
    assert created == []


def test_entitlement_endpoint_uses_durable_row_without_creating_a_session(monkeypatch):
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args: (None, True),
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args: (
            {"packet_session_id": "cs_test_deleted_source", "analysis_id": "gone"},
            True,
        ),
    )

    response = client.get(
        "/api/year-close-packet/entitlement",
        params={"tax_year": 2026},
    )

    assert response.status_code == 200, response.text
    assert response.json()["paid"] is True
    assert response.json()["session_id"] == "cs_test_deleted_source"
    assert created == []


def test_entitlement_endpoint_reports_unpaid_without_creating_a_session(monkeypatch):
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args: (None, True),
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args: (None, True),
    )
    monkeypatch.setattr(main, "paid_session_for_user_year", lambda *_args: None)

    response = client.get(
        "/api/year-close-packet/entitlement",
        params={"tax_year": 2026},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"paid": False, "tax_year": 2026}
    assert created == []


def test_has_season_unlock_honors_cs_test_receipt(monkeypatch):
    monkeypatch.setattr(year_close_packet, "packet_requires_test_stripe", lambda: True)
    monkeypatch.setattr(
        year_close_packet,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args, **_kwargs: (
            {"analysis_id": "aid", "packet_session_id": "cs_test_kept"},
            True,
        ),
    )
    assert year_close_packet.has_season_unlock("user-1", 2026) == (True, True)


def test_has_season_unlock_skips_conflict_and_live_receipt_in_test_mode(monkeypatch):
    monkeypatch.setattr(year_close_packet, "packet_requires_test_stripe", lambda: True)
    monkeypatch.setattr(
        year_close_packet,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args, **_kwargs: (
            {"analysis_id": "conflict:aid", "packet_session_id": "cs_test_refund"},
            True,
        ),
    )
    assert year_close_packet.has_season_unlock("user-1", 2026) == (False, True)

    monkeypatch.setattr(
        year_close_packet,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args, **_kwargs: (
            {"analysis_id": "aid", "packet_session_id": "cs_live_prod"},
            True,
        ),
    )
    assert year_close_packet.has_season_unlock("user-1", 2026) == (False, True)


def test_has_season_unlock_honors_cs_live_only_in_live_mode(monkeypatch):
    monkeypatch.setattr(year_close_packet, "packet_requires_test_stripe", lambda: False)
    monkeypatch.setattr(
        year_close_packet,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args, **_kwargs: (
            {"analysis_id": "aid", "packet_session_id": "cs_live_kept"},
            True,
        ),
    )
    assert year_close_packet.has_season_unlock("user-1", 2026) == (True, True)

    monkeypatch.setattr(
        year_close_packet,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args, **_kwargs: (
            {"analysis_id": "aid", "packet_session_id": "cs_test_staging"},
            True,
        ),
    )
    assert year_close_packet.has_season_unlock("user-1", 2026) == (False, True)


def test_has_season_unlock_miss_and_outage(monkeypatch):
    monkeypatch.setattr(
        year_close_packet,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args, **_kwargs: (None, True),
    )
    assert year_close_packet.has_season_unlock("user-1", 2026) == (False, True)
    assert year_close_packet.has_season_unlock("", 2026) == (False, False)

    monkeypatch.setattr(
        year_close_packet,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args, **_kwargs: (None, False),
    )
    assert year_close_packet.has_season_unlock("user-1", 2026) == (False, False)


def test_entitlement_omits_season_unlocked_when_flag_off(monkeypatch):
    monkeypatch.delenv("SEASON_UNLOCK", raising=False)
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args, **_kwargs: (None, True),
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args, **_kwargs: (
            {"packet_session_id": "cs_test_year", "analysis_id": "aid"},
            True,
        ),
    )
    called = []
    monkeypatch.setattr(
        main,
        "has_season_unlock",
        lambda *_args, **_kwargs: called.append("called") or (True, True),
    )

    response = client.get(
        "/api/year-close-packet/entitlement",
        params={"tax_year": 2026},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["paid"] is True
    assert body["session_id"] == "cs_test_year"
    assert "season_unlocked" not in body
    assert called == []


def test_entitlement_reports_season_unlocked_when_flag_on(monkeypatch):
    monkeypatch.setenv("SEASON_UNLOCK", "1")
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args, **_kwargs: (None, True),
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args, **_kwargs: (
            {"packet_session_id": "cs_test_year", "analysis_id": "aid"},
            True,
        ),
    )
    monkeypatch.setattr(main, "has_season_unlock", lambda *_args, **_kwargs: (True, True))

    response = client.get(
        "/api/year-close-packet/entitlement",
        params={"tax_year": 2026},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["paid"] is True
    assert body["season_unlocked"] is True
    assert body["analysis_id"] == "aid"


def test_entitlement_season_unlocked_false_when_unpaid(monkeypatch):
    monkeypatch.setenv("SEASON_UNLOCK", "1")
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args, **_kwargs: (None, True),
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args, **_kwargs: (None, True),
    )
    monkeypatch.setattr(main, "has_season_unlock", lambda *_args, **_kwargs: (False, True))

    response = client.get(
        "/api/year-close-packet/entitlement",
        params={"tax_year": 2026},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {
        "paid": False,
        "tax_year": 2026,
        "season_unlocked": False,
    }


def test_entitlement_season_unlock_outage_is_503(monkeypatch):
    monkeypatch.setenv("SEASON_UNLOCK", "1")
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args, **_kwargs: (None, True),
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args, **_kwargs: (None, True),
    )
    monkeypatch.setattr(main, "has_season_unlock", lambda *_args, **_kwargs: (False, False))

    response = client.get(
        "/api/year-close-packet/entitlement",
        params={"tax_year": 2026},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Could not verify existing packet access. Please retry."


def test_season_filing_detail_open_is_none_when_flag_off(monkeypatch):
    monkeypatch.delenv("SEASON_UNLOCK", raising=False)
    called = []
    monkeypatch.setattr(
        year_close_packet,
        "has_season_unlock",
        lambda *_args, **_kwargs: called.append("called") or (True, True),
    )
    assert year_close_packet.season_filing_detail_open("user-1", 2026) is None
    assert called == []


def test_season_filing_detail_open_follows_the_receipt(monkeypatch):
    monkeypatch.setenv("SEASON_UNLOCK", "1")
    monkeypatch.setattr(
        year_close_packet,
        "has_season_unlock",
        lambda *_args, **_kwargs: (True, True),
    )
    assert year_close_packet.season_filing_detail_open("user-1", 2026) is True
    monkeypatch.setattr(
        year_close_packet,
        "has_season_unlock",
        lambda *_args, **_kwargs: (False, True),
    )
    assert year_close_packet.season_filing_detail_open("user-1", 2026) is False
    assert year_close_packet.season_filing_detail_open("", 2026) is False
    assert year_close_packet.season_filing_detail_open("user-1", None) is False
    monkeypatch.setattr(
        year_close_packet,
        "has_season_unlock",
        lambda *_args, **_kwargs: (False, False),
    )
    assert year_close_packet.season_filing_detail_open("user-1", 2026) is False


def test_entitlement_get_ignores_memory_when_grant_and_row_are_empty(monkeypatch):
    """Process memory is not payment when the durable grant and row are empty.

    Checkout uses that same pair. A memory cs_ must not make GET paid or
    make POST return already_paid.
    """
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-sample-1"
    remember_analysis(analysis_id, "test-user-123", SAMPLE_ANALYSIS)
    assert mark_paid(analysis_id, "cs_test_memory_only", user_id="test-user-123") is True
    assert paid_session_for_user_year("test-user-123", 2025) == "cs_test_memory_only"
    assert _FAKE_PACKET_ENTITLEMENTS == {}
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs) or FakeCheckoutSession(**kwargs),
    )

    entitlement = client.get(
        "/api/year-close-packet/entitlement",
        params={"tax_year": 2025},
    )
    assert entitlement.status_code == 200, entitlement.text
    assert entitlement.json() == {"paid": False, "tax_year": 2025}

    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": SAMPLE_ANALYSIS},
    )
    assert checkout.status_code == 200, checkout.text
    body = checkout.json()
    assert body.get("already_paid") is not True
    assert body["session_id"] == "cs_test_packet_abc"
    assert body["checkout_url"].startswith("https://checkout.stripe.com/")
    assert created[0]["metadata"]["analysis_id"] == analysis_id
    assert len(created) == 1


def test_entitlement_endpoint_is_503_when_lookup_fails_and_does_not_call_stripe(monkeypatch):
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args: (None, False),
    )

    response = client.get(
        "/api/year-close-packet/entitlement",
        params={"tax_year": 2026},
    )

    assert response.status_code == 503
    assert created == []


def test_checkout_reuses_durable_same_year_entitlement_without_charging_again(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-second-upload"
    analysis = {**SAMPLE_ANALYSIS, "analysis_id": analysis_id}
    remember_analysis(analysis_id, "test-user-123", analysis)
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args: ("cs_test_prior_year", True),
    )
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs) or FakeCheckoutSession(**kwargs),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": analysis},
    )

    assert response.status_code == 200, response.text
    assert response.json()["already_paid"] is True
    assert response.json()["session_id"] == "cs_test_prior_year"
    assert created == []
    assert _FAKE_PACKET_SNAPSHOTS[("test-user-123", analysis_id)]["paid_at"]


def test_paid_year_checkout_promotes_a_new_analysis_without_a_new_entitlement(monkeypatch):
    """A later analysis in a paid year is promoted and downloadable.

    Session.create is not called, and the original receipt row is not rewritten
    or joined by a second entitlement.
    """
    _test_stripe_env(monkeypatch)
    user_id = "test-user-123"
    original_id = "analysis-paid-original"
    new_id = "analysis-paid-later"
    session_id = "cs_test_paid_year"
    original_row = {
        "analysis_id": original_id,
        "user_id": user_id,
        "tax_year": 2025,
        "packet_session_id": session_id,
    }
    _FAKE_PACKET_ENTITLEMENTS[(user_id, 2025, session_id)] = dict(original_row)
    inserts = []

    def save_entitlement(analysis_id, user_id, tax_year, packet_session_id, client=None, **_kwargs):
        key = (user_id, int(tax_year), packet_session_id)
        existing = _FAKE_PACKET_ENTITLEMENTS.get(key)
        if isinstance(existing, dict):
            return dict(existing)
        inserts.append(analysis_id)
        row = {
            "analysis_id": analysis_id,
            "user_id": user_id,
            "tax_year": int(tax_year),
            "packet_session_id": packet_session_id,
        }
        _FAKE_PACKET_ENTITLEMENTS[key] = row
        return row

    monkeypatch.setattr(main, "save_packet_entitlement", save_entitlement)
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args: (session_id, True),
    )
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs) or FakeCheckoutSession(**kwargs),
    )
    analysis = {**SAMPLE_ANALYSIS, "analysis_id": new_id}
    remember_analysis(new_id, user_id, analysis)

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": new_id, "analysis": analysis},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["already_paid"] is True
    assert body["session_id"] == session_id
    assert body["analysis_id"] == new_id
    assert created == []
    assert inserts == []
    assert list(_FAKE_PACKET_ENTITLEMENTS) == [(user_id, 2025, session_id)]
    assert _FAKE_PACKET_ENTITLEMENTS[(user_id, 2025, session_id)]["analysis_id"] == original_id
    snapshot = _FAKE_PACKET_SNAPSHOTS[(user_id, new_id)]
    assert snapshot["paid_at"]
    assert snapshot["packet_session_id"] == session_id

    downloaded = client.get(f"/api/year-close-packet/download?analysis_id={new_id}")
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.headers["content-type"].startswith("application/pdf")


def test_checkout_promotes_a2_when_grant_names_a1_and_receipt_lookup_fails(monkeypatch):
    """Grant on A1 still promotes A2 when the receipt lookup fails.

    That failure is why the entitlement body omits analysis_id. Checkout must
    return already_paid without Session.create. A2's download stays 403 until
    the promotion writes A2's paid snapshot.
    """
    _test_stripe_env(monkeypatch)
    user_id = "test-user-123"
    analysis_a1 = "analysis-grant-a1"
    analysis_a2 = "analysis-grant-a2"
    session_id = "cs_test_grant_a1"
    _FAKE_PACKET_SNAPSHOTS[(user_id, analysis_a1)] = {
        "analysis_id": analysis_a1,
        "user_id": user_id,
        "tax_year": 2025,
        "packet_session_id": session_id,
        "paid_at": "now",
        "packet_payload": {"analysis_id": analysis_a1, "marker": "grant-a1"},
    }

    def failing_receipt(*_args, **_kwargs):
        return None, False

    def grant_naming_a1(owner, tax_year):
        for (stored_owner, stored_id), row in _FAKE_PACKET_SNAPSHOTS.items():
            if stored_owner != owner or int(row.get("tax_year")) != int(tax_year):
                continue
            if (
                row.get("paid_at")
                and isinstance(row.get("packet_session_id"), str)
                and row["packet_session_id"].startswith("cs_")
            ):
                assert stored_id == analysis_a1
                return row["packet_session_id"], True
        return None, True

    monkeypatch.setattr(main, "lookup_packet_entitlement_for_tax_year", failing_receipt)
    monkeypatch.setattr(main, "lookup_packet_grant_for_tax_year", grant_naming_a1)
    created = []

    def fail_create(**kwargs):
        created.append(kwargs)
        raise AssertionError("stripe.checkout.Session.create must not run")

    monkeypatch.setattr(main.stripe.checkout.Session, "create", fail_create)
    analysis = {**SAMPLE_ANALYSIS, "analysis_id": analysis_a2}
    remember_analysis(analysis_a2, user_id, analysis)

    before = client.get(f"/api/year-close-packet/download?analysis_id={analysis_a2}")
    assert before.status_code == 403, before.text

    entitlement = client.get(
        "/api/year-close-packet/entitlement",
        params={"tax_year": 2025},
    )
    assert entitlement.status_code == 200, entitlement.text
    assert entitlement.json()["paid"] is True
    assert entitlement.json()["session_id"] == session_id
    assert "analysis_id" not in entitlement.json()

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_a2, "analysis": analysis},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["already_paid"] is True
    assert body["session_id"] == session_id
    assert body["analysis_id"] == analysis_a2
    assert created == []
    assert _FAKE_PACKET_SNAPSHOTS[(user_id, analysis_a1)]["analysis_id"] == analysis_a1

    after = client.get(f"/api/year-close-packet/download?analysis_id={analysis_a2}")
    assert after.status_code == 200, after.text
    assert after.headers["content-type"].startswith("application/pdf")


def test_entitlement_pairs_grant_session_with_that_payments_analysis_only(monkeypatch):
    """Grant session S1 must not borrow analysis B from a newer S2 receipt.

    The analysis id is included only when the receipt for S1 itself names it.
    A later miss omits the id and still returns paid. Stripe is not called.
    """
    grant_session = "cs_s1"
    other_session = "cs_s2"
    analysis_a = "analysis-a"
    analysis_b = "analysis-b"
    holder = {
        "session_row": {
            "packet_session_id": grant_session,
            "analysis_id": analysis_a,
            "tax_year": 2026,
        }
    }
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args: (grant_session, True),
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlement_for_tax_year",
        lambda *_args: (
            {"packet_session_id": other_session, "analysis_id": analysis_b},
            True,
        ),
    )

    def session_lookup(_user_id, _tax_year, session_id):
        row = holder["session_row"]
        if row is None or session_id != grant_session:
            return None, True
        return dict(row), True

    monkeypatch.setattr(main, "lookup_packet_session_entitlement", session_lookup)
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )

    first = client.get(
        "/api/year-close-packet/entitlement",
        params={"tax_year": 2026},
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["paid"] is True
    assert body["session_id"] == grant_session
    assert body["analysis_id"] == analysis_a
    assert body["analysis_id"] != analysis_b

    holder["session_row"] = None
    second = client.get(
        "/api/year-close-packet/entitlement",
        params={"tax_year": 2026},
    )
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert second_body["paid"] is True
    assert second_body["session_id"] == grant_session
    assert "analysis_id" not in second_body
    assert created == []


def test_checkout_restores_private_snapshot_after_worker_restart(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-cold-checkout"
    analysis = {**SAMPLE_ANALYSIS, "analysis_id": analysis_id}
    remember_analysis(analysis_id, "test-user-123", analysis)
    packet_payload = PACKET_STORE[analysis_id]["payload"]
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_payload": packet_payload,
        "paid_at": None,
    }
    reset_packet_store()
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs) or FakeCheckoutSession(**kwargs),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": analysis},
    )

    assert response.status_code == 200, response.text
    assert response.json()["analysis_id"] == analysis_id
    assert created[0]["metadata"]["analysis_id"] == analysis_id
    assert created[0]["metadata"]["tax_year"] == "2025"
    assert PACKET_STORE[analysis_id]["payload"] == packet_payload


def test_cold_checkout_recognizes_paid_year_without_creating_another_session(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-cold-paid-year"
    analysis = {**SAMPLE_ANALYSIS, "analysis_id": analysis_id}
    remember_analysis(analysis_id, "test-user-123", analysis)
    packet_payload = PACKET_STORE[analysis_id]["payload"]
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_payload": packet_payload,
        "packet_session_id": "cs_test_prior_year",
        "paid_at": "now",
    }
    reset_packet_store()
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args: ("cs_test_prior_year", True),
    )
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": analysis},
    )

    assert response.status_code == 200, response.text
    assert response.json()["already_paid"] is True
    assert response.json()["session_id"] == "cs_test_prior_year"
    assert created == []
    assert PACKET_STORE[analysis_id]["payload"] == packet_payload


def test_checkout_retrieves_deleted_document_entitlement_before_reuse(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-new-for-paid-year"
    analysis = {**SAMPLE_ANALYSIS, "analysis_id": analysis_id}
    remember_analysis(analysis_id, "test-user-123", analysis)
    source_id = "analysis-deleted-source"
    _FAKE_PACKET_ENTITLEMENTS[(
        "test-user-123", 2025, "cs_test_deleted_source"
    )] = {
        "analysis_id": source_id,
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_session_id": "cs_test_deleted_source",
    }
    original_receipt = {
        "analysis_id": source_id,
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_session_id": "cs_test_deleted_source",
    }
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    monkeypatch.setattr(
        db,
        "get_supabase",
        lambda: _FakeEntitlementDatabase([], [original_receipt]),
    )
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    prior_session = _stripe_object_session(
        id="cs_test_deleted_source",
        metadata={"analysis_id": source_id, "tax_year": "2025"},
    )
    retrieved = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda session_id, **_kwargs: retrieved.append(session_id) or prior_session,
    )
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": analysis},
    )

    assert response.status_code == 200, response.text
    assert response.json()["already_paid"] is True
    assert response.json()["session_id"] == "cs_test_deleted_source"
    assert response.json()["analysis_id"] == analysis_id
    assert retrieved == ["cs_test_deleted_source"]
    assert created == []


def test_checkout_and_grant_ignore_paid_other_year_case_variant(monkeypatch):
    """One canonical paid year blocks checkout and a second grant."""
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    canonical = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    user = "test-user-123"
    paid_payload = {
        "analysis_id": canonical,
        "marker": "paid-2024",
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
    }
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [{
            "analysis_id": canonical,
            "user_id": user,
            "tax_year": 2024,
            "packet_payload": paid_payload,
            "packet_session_id": "cs_other_year",
            "paid_at": "2026-01-01T00:00:00+00:00",
            "expires_at": None,
        }],
    )
    year_2025 = {
        **SAMPLE_ANALYSIS,
        "analysis_id": canonical,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
    }
    remember_analysis(canonical, user, year_2025)
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs) or FakeCheckoutSession(**kwargs),
    )

    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": canonical.upper(), "analysis": year_2025},
    )

    assert checkout.status_code == 409, checkout.text
    assert checkout.json()["detail"] == _PAID_OTHER_YEAR_DETAIL
    assert created == []
    assert len(snapshot_client.rows) == 1
    assert snapshot_client.rows[0]["analysis_id"] == canonical
    assert snapshot_client.rows[0]["tax_year"] == 2024
    assert snapshot_client.rows[0]["packet_session_id"] == "cs_other_year"
    assert snapshot_client.rows[0]["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert snapshot_client.rows[0]["packet_payload"]["marker"] == "paid-2024"

    granted = _post_signed_webhook(
        _packet_checkout_event(
            analysis_id=canonical.upper(),
            tax_year="2025",
            event_id="evt_second_year_blocked",
        )
    )
    assert granted.status_code == 200, granted.text
    assert granted.json()["granted"] is False
    assert len(snapshot_client.rows) == 1
    assert snapshot_client.rows[0]["tax_year"] == 2024
    assert snapshot_client.rows[0]["packet_session_id"] == "cs_other_year"
    receipt = _FAKE_PACKET_ENTITLEMENTS[(user, 2025, "cs_test_paid_1")]
    assert receipt["analysis_id"] == f"conflict:{canonical}"
    assert receipt["tax_year"] == 2025


def test_checkout_already_paid_accepts_entitlement_analysis_id_case_variant(monkeypatch):
    _test_stripe_env(monkeypatch)
    stored = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
    other = stored.lower()
    analysis = {**SAMPLE_ANALYSIS, "analysis_id": other}
    remember_analysis(other, "test-user-123", analysis)
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", other)] = {
        "analysis_id": other,
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_payload": analysis,
        "packet_session_id": None,
        "paid_at": None,
    }
    _FAKE_PACKET_ENTITLEMENTS[(
        "test-user-123", 2025, "cs_test_case_variant"
    )] = {
        "analysis_id": other,
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_session_id": "cs_test_case_variant",
    }
    prior_session = _stripe_object_session(
        id="cs_test_case_variant",
        metadata={
            "analysis_id": other,
            "user_id": "test-user-123",
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: prior_session,
    )
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": stored, "analysis": {**analysis, "analysis_id": stored}},
    )

    assert response.status_code == 200, response.text
    assert response.json()["already_paid"] is True
    assert response.json()["session_id"] == "cs_test_case_variant"
    assert created == []


def test_checkout_rejects_deleted_document_entitlement_for_wrong_tax_year(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-2026-for-2025-payment"
    analysis = {
        **SAMPLE_ANALYSIS,
        "analysis_id": analysis_id,
        "tax_profile": {"tax_year": 2026, "filing_status": "single"},
    }
    remember_analysis(analysis_id, "test-user-123", analysis)
    _FAKE_PACKET_ENTITLEMENTS[(
        "test-user-123", 2026, "cs_test_wrong_year"
    )] = {
        "analysis_id": "analysis-2025-source",
        "user_id": "test-user-123",
        "tax_year": 2026,
        "packet_session_id": "cs_test_wrong_year",
    }
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    prior_session = _stripe_object_session(
        id="cs_test_wrong_year",
        metadata={"analysis_id": "analysis-2025-source", "tax_year": "2025"},
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: prior_session,
    )
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": analysis},
    )

    assert response.status_code == 503
    assert created == []


def test_download_does_not_serve_cached_packet_after_durable_payload_delete(monkeypatch):
    remember_analysis("analysis-deleted-document", "test-user-123", SAMPLE_ANALYSIS)
    assert mark_paid(
        "analysis-deleted-document",
        "cs_test_deleted_document",
        user_id="test-user-123",
    )
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", "analysis-deleted-document")] = {
        "analysis_id": "analysis-deleted-document",
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_payload": None,
        "packet_session_id": "cs_test_deleted_document",
        "paid_at": "now",
    }

    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": "analysis-deleted-document"},
    )

    assert response.status_code == 409
    assert "source document" in response.json()["detail"]


def test_checkout_does_not_insert_history_for_idless_analysis_key(monkeypatch):
    _test_stripe_env(monkeypatch)
    inserted = []
    monkeypatch.setattr(
        main,
        "save_analysis_history",
        lambda *args, **kwargs: inserted.append((args, kwargs)),
    )
    analysis = {key: value for key, value in SAMPLE_ANALYSIS.items() if key != "analysis_id"}

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": "local-deadbeef", "analysis": analysis},
    )

    assert response.status_code == 400
    assert inserted == []


def test_checkout_stops_before_stripe_when_history_lookup_fails(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, False))
    created = []
    monkeypatch.setattr(main.stripe.checkout.Session, "create", lambda **kwargs: created.append(kwargs))

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": "analysis-sample-1", "analysis": SAMPLE_ANALYSIS},
    )

    assert response.status_code == 503
    assert created == []


def test_checkout_rejects_analysis_snapshot_owned_by_another_user(monkeypatch):
    _test_stripe_env(monkeypatch)
    remember_analysis("analysis-sample-1", "user-A", SAMPLE_ANALYSIS)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    created = []
    monkeypatch.setattr(main.stripe.checkout.Session, "create", lambda **kwargs: created.append(kwargs))

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": "analysis-sample-1", "analysis": SAMPLE_ANALYSIS},
    )

    assert response.status_code == 409
    assert created == []
    assert PACKET_STORE["analysis-sample-1"]["user_id"] == "user-A"


def test_checkout_claims_guest_snapshot_after_durable_copy(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    remember_analysis("analysis-sample-1", "", SAMPLE_ANALYSIS)
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs) or FakeCheckoutSession(**kwargs),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": "analysis-sample-1", "analysis": SAMPLE_ANALYSIS},
    )
    assert response.status_code == 200, response.text
    assert created
    assert PACKET_STORE["analysis-sample-1"]["user_id"] == "test-user-123"


def test_checkout_rekeys_local_analysis_per_user(monkeypatch):
    _test_stripe_env(monkeypatch)
    remember_analysis("local-analysis", "user-A", SAMPLE_ANALYSIS)
    monkeypatch.setitem(main.app.dependency_overrides, get_current_user, lambda: "user-B")
    captured = {}

    def create(**kwargs):
        captured.update(kwargs)
        return FakeCheckoutSession(**kwargs)

    monkeypatch.setattr(main.stripe.checkout.Session, "create", create)
    analysis_without_id = {
        key: value for key, value in SAMPLE_ANALYSIS.items() if key != "analysis_id"
    }
    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": "local-analysis", "analysis": analysis_without_id},
    )

    assert response.status_code == 409
    assert "owner-scoped private snapshot" in response.json()["detail"]
    assert captured == {}
    assert PACKET_STORE["local-analysis"]["user_id"] == "user-A"
    assert PACKET_STORE["local-analysis"]["paid"] is False


def test_checkout_copies_same_users_local_snapshot_to_canonical_id(monkeypatch):
    _test_stripe_env(monkeypatch)
    remember_analysis("local-analysis", "test-user-123", LOT_MATCH_ANALYSIS)
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: FakeCheckoutSession(**kwargs),
    )
    analysis_without_id = {
        key: value for key, value in LOT_MATCH_ANALYSIS.items() if key != "analysis_id"
    }

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": "local-analysis", "analysis": analysis_without_id},
    )

    assert response.status_code == 200, response.text
    canonical_id = response.json()["analysis_id"]
    assert canonical_id != "local-analysis"
    assert PACKET_STORE[canonical_id]["user_id"] == "test-user-123"
    assert PACKET_STORE[canonical_id]["payload"]["analysis_id"] == canonical_id
    report = PACKET_STORE[canonical_id]["payload"]["lot_match_report"]
    assert [row["symbol"] for row in report["matched"]] == ["AMD"]
    assert [row["symbol"] for row in report["gap"]] == ["NVDA"]
    assert {row["symbol"] for row in report["unmatched"]} == {"SPX", "META"}
    assert PACKET_STORE["local-analysis"]["paid"] is False
    saved_snapshot = _FAKE_PACKET_SNAPSHOTS[("test-user-123", canonical_id)]
    assert saved_snapshot["packet_payload"]["lot_match_report"] == report


def test_checkout_rejects_local_alias_when_analysis_does_not_match_snapshot(monkeypatch):
    _test_stripe_env(monkeypatch)
    remember_analysis("local-analysis", "test-user-123", LOT_MATCH_ANALYSIS)
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )
    mismatched_analysis = {
        key: value for key, value in LOT_MATCH_ANALYSIS.items() if key != "analysis_id"
    }
    mismatched_analysis["tax_profile"] = {
        **mismatched_analysis["tax_profile"],
        "tax_year": 2025,
    }

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": "local-analysis", "analysis": mismatched_analysis},
    )

    assert response.status_code == 409
    assert created == []
    assert "local-analysis" not in PACKET_STORE or not PACKET_STORE["local-analysis"].get("paid")


def test_checkout_does_not_create_paid_checkout_without_deletable_history(monkeypatch):
    _test_stripe_env(monkeypatch)
    remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    monkeypatch.setattr(main, "save_analysis_history", lambda *_args, **_kwargs: None)
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": "analysis-sample-1", "analysis": SAMPLE_ANALYSIS},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == (
        "Could not save this analysis before checkout. Please retry."
    )
    assert created == []
    # The unpaid snapshot is saved before history ensure. A failed ensure must
    # not open Stripe or mark that row paid.
    assert _FAKE_PACKET_SNAPSHOTS
    assert all(not row.get("paid_at") for row in _FAKE_PACKET_SNAPSHOTS.values())


def test_checkout_refuses_to_adopt_unowned_local_snapshot(monkeypatch):
    _test_stripe_env(monkeypatch)
    remember_analysis("local-analysis", "", LOT_MATCH_ANALYSIS)
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )
    analysis = {key: value for key, value in LOT_MATCH_ANALYSIS.items() if key != "analysis_id"}

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": "local-analysis", "analysis": analysis},
    )

    assert response.status_code == 409
    assert created == []
    assert PACKET_STORE["local-analysis"]["user_id"] == ""


def test_checkout_refuses_live_key_on_staging(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://options-tax-hub-client-staging.onrender.com")
    monkeypatch.setenv("STRIPE_FORCE_TEST_MODE", "true")
    monkeypatch.delenv("STRIPE_SECRET_KEY_TEST", raising=False)
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_fake_live_key")
    monkeypatch.setattr(main, "STRIPE_SECRET_KEY", "sk_live_fake_live_key")
    monkeypatch.setattr(
        main, "FRONTEND_URL", "https://options-tax-hub-client-staging.onrender.com"
    )
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": "analysis-sample-1", "analysis": SAMPLE_ANALYSIS},
    )
    assert response.status_code == 503
    assert "TEST" in response.json()["detail"]


def test_webhook_unlocks_download(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: True)
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    receipt = {
        "analysis_id": "analysis-sample-1",
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_session_id": "cs_test_paid_1",
    }
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    monkeypatch.setattr(
        db,
        "get_supabase",
        lambda: _FakeEntitlementDatabase([receipt], [], [receipt]),
    )

    unpaid = client.get("/api/year-close-packet/download?analysis_id=analysis-sample-1")
    assert unpaid.status_code == 403

    webhook = _post_signed_webhook(_packet_checkout_event())
    assert webhook.status_code == 200
    assert webhook.json()["granted"] is True
    duplicate = _post_signed_webhook(_packet_checkout_event())
    assert duplicate.status_code == 200
    assert duplicate.json()["granted"] is True
    assert PACKET_STORE["analysis-sample-1"]["session_ids"] == {"cs_test_paid_1"}

    paid = client.get("/api/year-close-packet/download?analysis_id=analysis-sample-1")
    assert paid.status_code == 200
    assert paid.headers["content-type"].startswith("application/pdf")
    pdf_text = _pdf_text(paid.content)
    assert "281,823.83" in pdf_text
    assert "AMD" in pdf_text
    assert "300.00" in pdf_text


def test_confirm_session_unlocks_download(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: True)
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)

    paid_session = SimpleNamespace(
        id="cs_test_paid_confirm",
        payment_status="paid",
        amount_total=4900,
        status="complete",
        currency="usd",
        mode="payment",
        livemode=False,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
            "user_id": "test-user-123",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda session_id, **_kwargs: paid_session,
    )

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={
            "analysis_id": "analysis-sample-1",
            "session_id": "cs_test_paid_confirm",
        },
    )
    assert confirm.status_code == 200
    assert confirm.json()["paid"] is True

    paid = client.get(
        "/api/year-close-packet/download",
        params={
            "analysis_id": "analysis-sample-1",
            "session_id": "cs_test_paid_confirm",
        },
    )
    assert paid.status_code == 200
    assert "year-close-packet.pdf" in paid.headers.get("content-disposition", "")


def test_confirm_does_not_grant_transient_access_when_persistence_fails(monkeypatch):
    _test_stripe_env(monkeypatch)
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: None)
    monkeypatch.setattr(main, "mark_packet_snapshot_paid", lambda *_args: None)
    paid_session = _stripe_object_session(
        id="cs_test_paid_persistence_failure",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
            "user_id": "test-user-123",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )

    response = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": paid_session.id, "analysis_id": "analysis-sample-1"},
    )

    assert response.status_code == 503
    assert PACKET_STORE["analysis-sample-1"]["paid"] is False


def test_confirm_retry_keeps_original_entitlement_analysis_id(monkeypatch):
    """A second confirm stays paid and does not replace the stored analysis id."""
    _test_stripe_env(monkeypatch)
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    session = _stripe_object_session(
        id="cs_test_confirm_retry",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
            "user_id": "test-user-123",
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )

    class _MemoryEntitlements:
        def __init__(self):
            self.rows = []
            self._mode = "read"
            self._filters = {}
            self._pending = None
            self._table = None

        def table(self, name):
            self._table = name
            self._mode = "read"
            self._filters = {}
            self._pending = None
            return self

        def select(self, *_args):
            if self._mode != "insert":
                self._mode = "read"
            return self

        def eq(self, key, value):
            self._filters[key] = value
            return self

        def limit(self, *_args):
            return self

        def insert(self, row):
            self._mode = "insert"
            self._pending = dict(row)
            return self

        def execute(self):
            if self._table != "year_close_packet_entitlements":
                return SimpleNamespace(data=[])
            if self._mode == "insert":
                pending = self._pending
                for row in self.rows:
                    if (
                        row["user_id"] == pending["user_id"]
                        and int(row["tax_year"]) == int(pending["tax_year"])
                        and row["packet_session_id"] == pending["packet_session_id"]
                    ):
                        error = Exception(
                            "duplicate key value violates unique constraint"
                        )
                        error.code = "23505"
                        raise error
                self.rows.append(pending)
                self._mode = "read"
                return SimpleNamespace(data=[dict(pending)])
            matched = [
                dict(row)
                for row in self.rows
                if all(row.get(key) == value for key, value in self._filters.items())
            ]
            return SimpleNamespace(data=matched[:1])

    store = _MemoryEntitlements()
    monkeypatch.setattr(db, "get_supabase", lambda: store)
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)

    body = {"session_id": session.id, "analysis_id": "analysis-sample-1"}
    first = client.post("/api/year-close-packet/confirm", json=body)
    second = client.post("/api/year-close-packet/confirm", json=body)

    assert first.status_code == 200, first.text
    assert first.json()["paid"] is True
    assert second.status_code == 200, second.text
    assert second.json()["paid"] is True
    kept = db.save_packet_entitlement(
        "followup-analysis",
        "test-user-123",
        2025,
        session.id,
    )
    assert kept["analysis_id"] == "analysis-sample-1"
    assert len(store.rows) == 1
    assert store.rows[0]["analysis_id"] == "analysis-sample-1"


def test_confirm_returns_open_checkout_to_client_for_resume(monkeypatch):
    _test_stripe_env(monkeypatch)
    session = _stripe_object_session(
        id="cs_test_open_checkout",
        status="open",
        payment_status="unpaid",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
            "user_id": "test-user-123",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )

    response = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session.id, "analysis_id": "analysis-sample-1"},
    )

    assert response.status_code == 409
    assert "still open" in response.json()["detail"].lower()


def test_confirm_retires_expired_checkout_session(monkeypatch):
    _test_stripe_env(monkeypatch)
    session = _stripe_object_session(
        id="cs_test_expired_checkout",
        status="expired",
        payment_status="unpaid",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
            "user_id": "test-user-123",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )

    response = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session.id, "analysis_id": "analysis-sample-1"},
    )

    assert response.status_code == 410


def test_confirm_rejects_checkout_session_owned_by_another_user(monkeypatch):
    _test_stripe_env(monkeypatch)
    remember_analysis("victim-analysis", "user-A", SAMPLE_ANALYSIS)
    monkeypatch.setitem(main.app.dependency_overrides, get_current_user, lambda: "user-B")
    paid_session = _stripe_object_session(
        id="cs_test_wrong_owner",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "victim-analysis",
            "user_id": "user-A",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )

    response = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": paid_session.id, "analysis_id": "victim-analysis"},
    )

    assert response.status_code == 403
    assert PACKET_STORE["victim-analysis"]["user_id"] == "user-A"
    assert PACKET_STORE["victim-analysis"]["paid"] is False


def test_download_uses_owner_snapshot_when_packet_cache_belongs_to_another_user(monkeypatch):
    _test_stripe_env(monkeypatch)
    remember_analysis("victim-analysis", "user-A", SAMPLE_ANALYSIS)
    monkeypatch.setitem(main.app.dependency_overrides, get_current_user, lambda: "user-B")
    _FAKE_PACKET_SNAPSHOTS[("user-B", "victim-analysis")] = {
        "analysis_id": "victim-analysis",
        "user_id": "user-B",
        "tax_year": 2025,
        "packet_payload": build_packet_payload(
            {**SAMPLE_ANALYSIS, "analysis_id": "victim-analysis"},
            analysis_id="victim-analysis",
        ),
        "packet_session_id": None,
        "paid_at": None,
    }
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda analysis_id, user_id: (
            {
                "id": "user-b-history-row",
                "user_id": user_id,
                "result": {
                    "analysis_id": analysis_id,
                    "tax_profile": {"tax_year": 2025},
                },
            },
            True,
        ),
    )
    paid_session = _stripe_object_session(
        id="cs_test_cross_owner_analysis",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "victim-analysis",
            "user_id": "user-B",
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )
    monkeypatch.setattr(
        main,
        "_grant_packet_from_session",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("download must not grant")
        ),
    )
    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": "victim-analysis", "session_id": paid_session.id},
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "Year-close packet download requires payment."
    assert not response.content.startswith(b"%PDF")
    row = _FAKE_PACKET_SNAPSHOTS[("user-B", "victim-analysis")]
    assert row["analysis_id"] == "victim-analysis"
    assert row["tax_year"] == 2025
    assert row["paid_at"] is None
    assert PACKET_STORE["victim-analysis"]["user_id"] == "user-A"
    assert PACKET_STORE["victim-analysis"]["paid"] is False


def test_reused_same_year_checkout_survives_packet_store_restart(monkeypatch):
    _test_stripe_env(monkeypatch)
    session_id = "cs_test_year_grant"
    target = {
        "id": "history-target",
        "user_id": "test-user-123",
        "result": {
            "analysis_id": "analysis-followup",
            "packet_unlocked": True,
            "packet_session_id": session_id,
            "tax_profile": {"tax_year": 2025},
        },
    }
    # The source analysis may have been deleted; the owner-scoped target row
    # records the inherited entitlement and is sufficient proof.
    rows = {"analysis-followup": target}
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", "analysis-followup")] = {
        "analysis_id": "analysis-followup",
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_payload": build_packet_payload(
            {
                **LOT_MATCH_ANALYSIS,
                "analysis_id": "analysis-followup",
                "tax_profile": {"tax_year": 2025, "filing_status": "single"},
            },
            analysis_id="analysis-followup",
        ),
        "packet_session_id": session_id,
        "paid_at": "now",
    }
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda analysis_id, _user_id: (rows.get(analysis_id), True),
    )
    monkeypatch.setattr(
        main,
        "get_analysis_by_id",
        lambda analysis_id, _user_id, client=None: rows.get(analysis_id),
    )
    monkeypatch.setattr(
        main,
        "get_analysis_by_result_analysis_id",
        lambda analysis_id, _user_id, client=None: rows.get(analysis_id),
    )
    reused_session = _stripe_object_session(
        id=session_id,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-source",
            "user_id": "test-user-123",
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: reused_session,
    )
    reset_packet_store()

    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": "analysis-followup",
            "session_id": session_id,
            "analysis": {**SAMPLE_ANALYSIS, "analysis_id": "analysis-followup"},
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/pdf")
    restored_pdf_text = _pdf_text(response.content)
    assert "Matched (1)" in restored_pdf_text
    assert "Gap (1)" in restored_pdf_text
    assert "Unmatched (2)" in restored_pdf_text
    assert "Matched AMD" in restored_pdf_text
    assert "Settlement gap NVDA" in restored_pdf_text
    assert "1099 only SPX" in restored_pdf_text
    assert "Export only META" in restored_pdf_text
    assert "matched_settlement_gap" not in restored_pdf_text
    assert "1099_only" not in restored_pdf_text
    assert "csv_only" not in restored_pdf_text
    assert "analysis-followup" not in PACKET_STORE


def test_durable_paid_snapshot_rejects_session_stamped_for_another_tax_year(monkeypatch):
    _test_stripe_env(monkeypatch)
    session_id = "cs_test_year_mismatch"
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", "analysis-followup")] = {
        "analysis_id": "analysis-followup",
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_payload": build_packet_payload(
            {**SAMPLE_ANALYSIS, "analysis_id": "analysis-followup"},
            analysis_id="analysis-followup",
        ),
        "packet_session_id": session_id,
        "paid_at": "now",
    }
    paid_session = _stripe_object_session(
        id=session_id,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-source",
            "user_id": "test-user-123",
            "tax_year": "2026",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )

    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": "analysis-followup", "session_id": session_id},
    )

    assert response.status_code == 403


def test_reused_packet_session_does_not_unlock_a_different_tax_year(monkeypatch):
    _test_stripe_env(monkeypatch)
    session_id = "cs_test_year_grant"
    source = {
        "id": "history-source",
        "user_id": "test-user-123",
        "result": {
            "analysis_id": "analysis-source",
            "packet_unlocked": True,
            "packet_session_id": session_id,
            "tax_profile": {"tax_year": 2025},
        },
    }
    target = {
        "id": "history-target",
        "user_id": "test-user-123",
        "result": {
            "analysis_id": "analysis-followup",
            "packet_unlocked": False,
            "packet_session_id": None,
            "tax_profile": {"tax_year": 2026},
        },
    }
    rows = {"analysis-source": source, "analysis-followup": target}
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda analysis_id, _user_id: (rows.get(analysis_id), True),
    )
    monkeypatch.setattr(
        main,
        "get_analysis_by_id",
        lambda analysis_id, _user_id, client=None: rows.get(analysis_id),
    )
    monkeypatch.setattr(
        main,
        "get_analysis_by_result_analysis_id",
        lambda analysis_id, _user_id, client=None: rows.get(analysis_id),
    )
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda analysis_id, _user_id: (rows.get(analysis_id), True),
    )
    reused_session = _stripe_object_session(
        id=session_id,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-source",
            "user_id": "test-user-123",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: reused_session,
    )
    reset_packet_store()

    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": "analysis-followup",
            "session_id": session_id,
            "analysis": {
                **SAMPLE_ANALYSIS,
                "analysis_id": "analysis-followup",
                "tax_profile": {"tax_year": 2026},
            },
        },
    )

    assert response.status_code == 403
    assert "analysis-followup" not in PACKET_STORE


def test_same_year_download_database_failure_is_retryable(monkeypatch):
    _test_stripe_env(monkeypatch)
    reused_session = _stripe_object_session(
        id="cs_test_same_year_outage",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-source",
            "user_id": "test-user-123",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: reused_session,
    )
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: (None, False),
    )

    response = client.get(
        "/api/year-close-packet/download",
        params={
            "analysis_id": "analysis-followup",
            "session_id": reused_session.id,
        },
    )

    assert response.status_code == 503


def test_three_dollar_tip_does_not_unlock_packet(monkeypatch):
    _test_stripe_env(monkeypatch)
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)

    tip_session = SimpleNamespace(
        id="cs_test_tip_coffee",
        payment_status="paid",
        amount_total=300,
        metadata={"product": "tip", "tier": "coffee"},
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda session_id, **_kwargs: tip_session,
    )

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={
            "analysis_id": "analysis-sample-1",
            "session_id": "cs_test_tip_coffee",
        },
    )
    assert confirm.status_code == 403

    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    webhook = _post_signed_webhook({
        "id": "evt_tip", "object": "event", "type": "checkout.session.completed",
        "data": {"object": {
            "object": "checkout.session", "id": "cs_test_tip_coffee",
            "status": "complete", "payment_status": "paid", "amount_total": 300,
            "currency": "usd", "mode": "payment", "livemode": False,
            "metadata": {"tier": "coffee"},
        }},
    })
    assert webhook.status_code == 200
    assert webhook.json()["granted"] is False

    unpaid = client.get("/api/year-close-packet/download?analysis_id=analysis-sample-1")
    assert unpaid.status_code == 403


def test_tips_checkout_does_not_set_packet_entitlement(monkeypatch):
    _test_stripe_env(monkeypatch)
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)

    monkeypatch.setattr(main, "STRIPE_SECRET_KEY", "sk_test_tips")
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: FakeCheckoutSession(**kwargs),
    )
    tip = client.post("/api/tips/checkout", json={"tier": "coffee"})
    assert tip.status_code == 200
    unpaid = client.get("/api/year-close-packet/download?analysis_id=analysis-sample-1")
    assert unpaid.status_code == 403


def test_session_grants_packet_accepts_uuid_case_variant():
    stored = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
    session = SimpleNamespace(
        id="cs_case",
        payment_status="paid",
        amount_total=4900,
        status="complete",
        currency="usd",
        mode="payment",
        livemode=False,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": stored,
            "user_id": "test-user-123",
        },
    )
    assert session_grants_packet(session, stored.lower()) is True
    assert session_grants_packet(session, stored) is True
    assert session_grants_packet(session, "not-a-uuid") is False
    assert session_grants_packet(session, "local-analysis") is False


def test_session_grants_packet_rejects_folded_uuid_forms(monkeypatch):
    """Braces, URN, and 32-hex stay distinct. The hyphenated paid row still serves."""
    stored = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
    session = SimpleNamespace(
        id="cs_hyphen",
        payment_status="paid",
        amount_total=4900,
        status="complete",
        currency="usd",
        mode="payment",
        livemode=False,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": stored,
            "user_id": "test-user-123",
            "tax_year": "2025",
        },
    )
    assert session_grants_packet(session, stored.upper()) is True
    assert session_grants_packet(session, "{" + stored + "}") is False
    assert session_grants_packet(session, "urn:uuid:" + stored) is False
    assert session_grants_packet(session, stored.replace("-", "")) is False

    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    hyphenated = stored.lower()
    hex_id = stored.replace("-", "").lower()
    real_payload = {"marker": "real-pdf", "analysis_tax_year": 2025}
    other_payload = {"marker": "other-pdf", "analysis_tax_year": 2025}
    _wire_real_snapshot_client(
        monkeypatch,
        [
            _snapshot_row(
                hyphenated, user, 2025, real_payload,
                session_id="cs_hyphen", paid_at="2026-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                hex_id, user, 2025, other_payload,
                session_id=None, paid_at="2026-01-02T00:00:00+00:00",
            ),
        ],
    )
    _marker_pdf(monkeypatch)
    paid = _stripe_object_session(
        id="cs_hyphen",
        metadata={
            "analysis_id": hyphenated,
            "user_id": user,
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(main.stripe.checkout.Session, "retrieve", lambda *_a, **_k: paid)

    served = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": hyphenated, "session_id": "cs_hyphen"},
    )
    assert served.status_code == 200, served.text
    assert served.headers["content-type"].startswith("application/pdf")
    assert b"real-pdf" in served.content
    assert b"other-pdf" not in served.content

    for folded in ("{" + hyphenated + "}", "urn:uuid:" + hyphenated, hex_id):
        rejected = client.get(
            "/api/year-close-packet/download",
            params={"analysis_id": folded, "session_id": "cs_hyphen"},
        )
        assert rejected.status_code == 403, rejected.text
        assert not rejected.headers["content-type"].startswith("application/pdf")
        assert not rejected.content.startswith(b"%PDF")
        assert b"real-pdf" not in rejected.content
        assert b"other-pdf" not in rejected.content


def test_session_grants_packet_rejects_wrong_product_and_amount():
    ok = SimpleNamespace(
        payment_status="paid",
        amount_total=4900,
        status="complete",
        currency="usd",
        mode="payment",
        livemode=False,
        metadata={"product": PACKET_METADATA_PRODUCT, "analysis_id": "a1"},
    )
    assert session_grants_packet(ok, "a1") is True
    tip = SimpleNamespace(
        payment_status="paid",
        amount_total=300,
        metadata={"product": "tip", "analysis_id": "a1"},
    )
    assert session_grants_packet(tip, "a1") is False
    cheap = SimpleNamespace(
        payment_status="paid",
        amount_total=300,
        metadata={"product": PACKET_METADATA_PRODUCT, "analysis_id": "a1"},
    )
    assert session_grants_packet(cheap, "a1") is False


def test_staging_uses_test_key_not_live(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://options-tax-hub-client-staging.onrender.com")
    monkeypatch.setenv("STRIPE_FORCE_TEST_MODE", "true")
    monkeypatch.setenv("STRIPE_SECRET_KEY_TEST", "sk_test_abc")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_abc")
    assert packet_requires_test_stripe() is True
    key, reason = resolve_packet_stripe_secret_key("sk_live_abc")
    assert key == "sk_test_abc"
    assert reason == "test"


def test_custom_domain_frontend_uses_live_stripe(monkeypatch):
    monkeypatch.delenv("STRIPE_FORCE_TEST_MODE", raising=False)
    monkeypatch.setenv("FRONTEND_URL", "https://www.optionstaxhub.com")
    monkeypatch.delenv("RENDER_SERVICE_NAME", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    assert packet_requires_test_stripe() is False


def test_post_download_does_not_rebuild_from_analysis_json(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: True)
    saved_analysis = {**SAMPLE_ANALYSIS, "analysis_id": "fresh-id"}
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: ({"result": saved_analysis}, True),
    )
    paid_session = SimpleNamespace(
        id="cs_test_paid_post",
        payment_status="paid",
        amount_total=4900,
        status="complete",
        currency="usd",
        mode="payment",
        livemode=False,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "fresh-id",
            "user_id": "test-user-123",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda session_id, **_kwargs: paid_session,
    )
    monkeypatch.setattr(
        main,
        "_grant_packet_from_session",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("download must not grant")
        ),
    )
    monkeypatch.setattr(
        main,
        "_persist_packet_grant",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("download must not grant")
        ),
    )
    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": "fresh-id",
            "session_id": "cs_test_paid_post",
            "analysis": {
                **saved_analysis,
                "summary": {"realized_summary": {"total_net": 999999}},
            },
        },
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "Year-close packet download requires payment."
    assert not response.content.startswith(b"%PDF")


def test_history_flags_alone_do_not_authorize_reused_year_grant(monkeypatch):
    session = _stripe_object_session(
        id="cs_test_history_flag_only",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "source-analysis",
            "user_id": "test-user-123",
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(main, "get_packet_snapshot", lambda *_args, **_kwargs: (None, True))
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: (
            {
                "result": {
                    "analysis_id": "target-analysis",
                    "tax_profile": {"tax_year": 2025},
                    "packet_unlocked": True,
                    "packet_session_id": session.id,
                }
            },
            True,
        ),
    )

    assert (
        main._is_persisted_same_year_packet_grant(
            "target-analysis", session.id, "test-user-123", session
        )
        is False
    )


def test_local_analysis_alias_cannot_select_another_paid_analysis(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: True)
    saved_analysis = {**SAMPLE_ANALYSIS, "analysis_id": "analysis-sample-1"}
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", "analysis-sample-1")] = {
        "analysis_id": "analysis-sample-1",
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_payload": build_packet_payload(saved_analysis, analysis_id="analysis-sample-1"),
        "packet_session_id": "cs_test_paid_alias",
        "paid_at": "now",
    }
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: ({"result": saved_analysis}, True),
    )
    paid_session = _stripe_object_session(
        id="cs_test_paid_alias",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
            "user_id": "test-user-123",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )

    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": "local-analysis",
            "session_id": paid_session.id,
            "analysis": {"summary": {"realized_summary": {"total_net": 999999}}},
        },
    )

    assert response.status_code == 400
    assert "Re-run" in response.json()["detail"]


def test_confirm_rejects_body_for_a_different_analysis_before_grant(monkeypatch):
    _test_stripe_env(monkeypatch)
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    paid_session = _stripe_object_session(
        id="cs_test_paid_mismatched_body",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
            "user_id": "test-user-123",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )
    monkeypatch.setattr(
        main,
        "patch_analysis_result",
        lambda *_args: pytest.fail("mismatched body must be rejected before grant"),
    )

    response = client.post(
        "/api/year-close-packet/confirm",
        json={
            "analysis_id": "analysis-sample-1",
            "session_id": paid_session.id,
            "analysis": {"analysis_id": "analysis-attacker"},
        },
    )

    assert response.status_code == 400
    assert PACKET_STORE["analysis-sample-1"]["paid"] is False


def test_checkout_missing_analysis_id_is_400(monkeypatch):
    _test_stripe_env(monkeypatch)
    response = client.post("/api/year-close-packet/checkout", json={"analysis_id": ""})
    assert response.status_code == 400


def test_webhook_ignores_other_events(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    response = _post_signed_webhook({
        "id": "evt_other", "object": "event", "type": "payment_intent.succeeded",
        "data": {"object": {}},
    })
    assert response.status_code == 200
    assert response.json()["granted"] is False


def test_checkout_stripe_error_is_502(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    remember_analysis("analysis-sample-1", "", SAMPLE_ANALYSIS)

    def boom(**_kwargs):
        raise main.stripe.StripeError("nope")

    monkeypatch.setattr(main.stripe.checkout.Session, "create", boom)
    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": "analysis-sample-1", "analysis": SAMPLE_ANALYSIS},
    )
    assert response.status_code == 502
    assert PACKET_STORE["analysis-sample-1"]["user_id"] == ""


def test_session_grants_packet_accepts_valid_stripe_object(monkeypatch):
    _test_stripe_env(monkeypatch)
    session = _stripe_object_session(
        payment_status="paid",
        status="complete",
        amount_total=4900,
        currency="usd",
        mode="payment",
        livemode=False,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
        },
    )
    assert session_grants_packet(session, "analysis-sample-1") is True
    assert session_grants_packet(session, "local-analysis") is False
    assert session_grants_packet(session, "") is False
    assert session_grants_packet(session, "some-other-analysis") is False


def test_session_grants_packet_never_accepts_local_analysis_as_canonical_id():
    session = _stripe_object_session(
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "local-analysis",
            "user_id": "test-user-123",
        },
    )
    assert session_grants_packet(session, "local-analysis") is False


def test_session_grants_packet_rejects_complete_but_unpaid_checkout():
    session = _stripe_object_session(
        payment_status="unpaid",
        status="complete",
        amount_total=4900,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
        },
    )
    assert session_grants_packet(session, "analysis-sample-1") is False
    missing_payment = _stripe_object_session(
        payment_status=None,
        status="complete",
        amount_total=4900,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
        },
    )
    assert session_grants_packet(missing_payment, "analysis-sample-1") is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"currency": "eur"},
        {"mode": "subscription"},
        {"livemode": True},
        {"status": "open"},
        {"payment_status": "no_payment_required"},
    ],
)
def test_session_grants_packet_requires_settled_expected_stripe_checkout(monkeypatch, overrides):
    _test_stripe_env(monkeypatch)
    fields = {
        "payment_status": "paid", "status": "complete", "amount_total": 4900,
        "currency": "usd", "mode": "payment", "livemode": False,
        "metadata": {"product": PACKET_METADATA_PRODUCT, "analysis_id": "analysis-sample-1"},
    }
    fields.update(overrides)
    assert session_grants_packet(_stripe_object_session(**fields), "analysis-sample-1") is False


def test_session_grants_packet_accepts_live_session_only_in_production(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://www.optionstaxhub.com")
    monkeypatch.setattr(main, "FRONTEND_URL", "https://www.optionstaxhub.com")
    monkeypatch.setenv("RENDER_SERVICE_NAME", "options-tax-hub-server-prod")
    monkeypatch.delenv("STRIPE_FORCE_TEST_MODE", raising=False)
    common = {
        "payment_status": "paid", "status": "complete", "amount_total": 4900,
        "currency": "usd", "mode": "payment",
        "metadata": {"product": PACKET_METADATA_PRODUCT, "analysis_id": "analysis-sample-1"},
    }
    assert session_grants_packet(
        _stripe_object_session(**common, livemode=True), "analysis-sample-1"
    ) is True
    assert session_grants_packet(
        _stripe_object_session(**common, livemode=False), "analysis-sample-1"
    ) is False


def test_download_rejects_paid_session_for_another_analysis(monkeypatch):
    _test_stripe_env(monkeypatch)
    main.remember_analysis("another-analysis", "test-user-123", SAMPLE_ANALYSIS)
    paid_session = _stripe_object_session(
        id="cs_test_paid_for_sample",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: (None, True),
    )
    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": "another-analysis", "session_id": paid_session.id},
    )
    assert response.status_code == 403
    assert not response.content.startswith(b"%PDF")
    assert PACKET_STORE["another-analysis"]["paid"] is False
    assert PACKET_STORE["another-analysis"]["session_ids"] == set()


def test_download_does_not_reuse_another_users_in_memory_grant(monkeypatch):
    _test_stripe_env(monkeypatch)
    main.remember_analysis("private-analysis", "test-user-123", SAMPLE_ANALYSIS)
    mark_paid("private-analysis", "cs_test_private", user_id="test-user-123")
    monkeypatch.setitem(
        main.app.dependency_overrides,
        get_current_user,
        lambda: "another-user",
    )
    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": "private-analysis"},
    )
    assert response.status_code == 403
    assert not response.content.startswith(b"%PDF")


def test_authorized_download_unresolvable_year_is_503(monkeypatch):
    """A paid session for this user and analysis still 503s when no year exists."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-unresolvable-year"
    remember_analysis(analysis_id, "test-user-123", {"analysis_id": analysis_id})
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlements_for_analysis",
        lambda *_args, **_kwargs: ([], True),
    )
    paid_session = _stripe_object_session(
        id="cs_test_authorized_no_year",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": "test-user-123",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )

    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id, "session_id": paid_session.id},
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Could not determine the packet tax year. Please retry."
    assert not response.content.startswith(b"%PDF")
    assert PACKET_STORE[analysis_id]["paid"] is False
    assert PACKET_STORE[analysis_id]["session_ids"] == set()


def test_mark_paid_refuses_to_change_another_users_packet_record():
    remember_analysis("shared-analysis", "user-A", SAMPLE_ANALYSIS)

    assert mark_paid("shared-analysis", "cs_test_user_b", user_id="user-B") is False
    assert PACKET_STORE["shared-analysis"]["user_id"] == "user-A"
    assert PACKET_STORE["shared-analysis"]["paid"] is False


def test_same_year_grant_does_not_report_unlocked_after_owner_conflict(monkeypatch):
    analysis = {
        "analysis_id": "same-year-conflict",
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
    }
    result = main.PortfolioAnalysis.model_validate(analysis)
    remember_analysis(result.analysis_id, "user-A", analysis)
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args: ("cs_test_paid_by_other_owner", True),
    )

    granted = main._apply_packet_year_grant(result, "user-B")

    assert granted.packet_unlocked is False
    assert granted.packet_session_id is None
    assert PACKET_STORE[result.analysis_id]["user_id"] == "user-A"
    assert PACKET_STORE[result.analysis_id]["paid"] is False


def test_signed_in_user_can_claim_guest_snapshot_without_losing_private_payload():
    remember_analysis("guest-analysis", "", SAMPLE_ANALYSIS)
    original_payload = deepcopy(PACKET_STORE["guest-analysis"]["payload"])

    assert main.packet_store_belongs_to_user("guest-analysis", "test-user-123") is False
    assert PACKET_STORE["guest-analysis"]["user_id"] == ""
    # An id-only touch must not transfer the blank guest row or replace its payload.
    upsert_payload("guest-analysis", "test-user-123", {"analysis_id": "guest-analysis"})
    assert mark_paid("guest-analysis", "cs_test_guest", user_id="test-user-123") is False
    assert claimable_guest_packet_payload(
        "guest-analysis",
        "test-user-123",
        {"analysis_id": "guest-analysis"},
    ) is None
    assert PACKET_STORE["guest-analysis"]["user_id"] == ""
    assert PACKET_STORE["guest-analysis"]["payload"] == original_payload
    assert PACKET_STORE["guest-analysis"]["paid"] is False

    claimed_payload = claimable_guest_packet_payload(
        "guest-analysis",
        "test-user-123",
        SAMPLE_ANALYSIS,
    )
    assert claimed_payload == original_payload
    assert adopt_guest_packet("guest-analysis", "test-user-123", claimed_payload) is True
    assert mark_paid("guest-analysis", "cs_test_guest", user_id="test-user-123") is True

    claimed = PACKET_STORE["guest-analysis"]
    assert claimed["user_id"] == "test-user-123"
    assert claimed["payload"] == original_payload
    assert claimed["paid"] is True


def test_in_memory_packet_grant_requires_authenticated_owner():
    remember_analysis("private-analysis", "test-user-123", SAMPLE_ANALYSIS)
    mark_paid("private-analysis", "cs_test_private", user_id="test-user-123")

    assert main.is_packet_paid("private-analysis") is False
    assert main.is_packet_paid("private-analysis", user_id="test-user-123") is True


@pytest.mark.parametrize("headers,secret,expected_status", [
    ({}, "whsec_packet_test_secret", 400),
    ({"Stripe-Signature": "invalid-current-signature"}, "whsec_packet_test_secret", 400),
    ({"Stripe-Signature": "invalid-current-signature"}, "", 503),
])
def test_webhook_requires_configured_secret_and_valid_signature(monkeypatch, headers, secret, expected_status):
    _test_stripe_env(monkeypatch)
    if secret:
        monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", secret)
    else:
        monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    request_headers = {"Content-Type": "application/json", **headers}
    if request_headers.get("Stripe-Signature") == "invalid-current-signature":
        request_headers["Stripe-Signature"] = f"t={int(time.time())},v1=bad"
    response = client.post(
        "/api/year-close-packet/webhook",
        content=json.dumps(_packet_checkout_event()).encode(),
        headers=request_headers,
    )
    assert response.status_code == expected_status


def test_async_payment_succeeded_event_unlocks_packet(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    persisted = []
    monkeypatch.setattr(
        main,
        "patch_analysis_result",
        lambda analysis_id, user_id, patch: persisted.append(
            (analysis_id, user_id, patch)
        ) or True,
    )
    event = _packet_checkout_event(
        event_type="checkout.session.async_payment_succeeded", event_id="evt_async_paid"
    )
    response = _post_signed_webhook(event)
    assert response.status_code == 200
    assert response.json()["granted"] is True
    duplicate = _post_signed_webhook(event)
    assert duplicate.status_code == 200
    assert duplicate.json()["granted"] is True
    assert persisted == [
        (
            "analysis-sample-1",
            "test-user-123",
            {"packet_unlocked": True, "packet_session_id": "cs_test_paid_1"},
        ),
        (
            "analysis-sample-1",
            "test-user-123",
            {"packet_unlocked": True, "packet_session_id": "cs_test_paid_1"},
        ),
    ]
    assert PACKET_STORE["analysis-sample-1"]["user_id"] == "test-user-123"
    assert PACKET_STORE["analysis-sample-1"]["session_ids"] == {"cs_test_paid_1"}


_LEGACY_PAYMENT_ANALYSIS = "11111111-1111-4111-8111-111111111111"


class _AliasStepClient:
    """Primary-key miss, embedded eq miss, then the alias table fails."""

    def __init__(self, alias_error):
        self.alias_error = alias_error
        self.calls = 0

    def table(self, _name):
        return self

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, *_args, **_kwargs):
        return self

    def contains(self, *_args, **_kwargs):
        return self

    def filter(self, *_args, **_kwargs):
        return self

    def order(self, *_args, **_kwargs):
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def execute(self):
        self.calls += 1
        # UUID lookup is primary key, then embedded eq, then the alias table.
        if self.calls < 3:
            return SimpleNamespace(data=[])
        raise self.alias_error


def _missing_alias_table_error():
    error = Exception('relation "portfolio_analysis_id_aliases" does not exist')
    error.code = "42P01"
    return error


def _alias_column_schema_error():
    error = Exception(
        "Could not find the 'canonical_analysis_id' column of "
        "'portfolio_analysis_id_aliases' in the schema cache"
    )
    error.code = "PGRST204"
    return error


def _alias_schema_cache_error():
    error = Exception(
        "Could not find the table 'public.portfolio_analysis_id_aliases' in the schema cache"
    )
    error.code = "PGRST205"
    return error


@pytest.mark.parametrize(
    "alias_error, confirm_status, webhook_status",
    [
        (_missing_alias_table_error(), 409, 200),
        (_alias_schema_cache_error(), 503, 500),
        (_alias_column_schema_error(), 503, 500),
        (Exception("timeout"), 503, 500),
    ],
)
def test_alias_lookup_errors_on_confirm_and_webhook(
    monkeypatch, alias_error, confirm_status, webhook_status
):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        db.lookup_analysis_for_entitlement,
    )
    monkeypatch.setattr(
        db,
        "get_supabase",
        lambda: _AliasStepClient(alias_error),
    )
    paid_session = _stripe_object_session(
        id="cs_alias_lookup",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": _LEGACY_PAYMENT_ANALYSIS,
            "user_id": "test-user-123",
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": paid_session.id, "analysis_id": _LEGACY_PAYMENT_ANALYSIS},
    )
    assert confirm.status_code == confirm_status
    if confirm_status == 409:
        assert "source document" in confirm.json()["detail"]

    webhook = _post_signed_webhook(
        _packet_checkout_event(
            analysis_id=_LEGACY_PAYMENT_ANALYSIS,
            tax_year="2025",
            event_id="evt_alias_lookup",
        )
    )
    assert webhook.status_code == webhook_status
    if webhook_status == 200:
        assert webhook.json()["granted"] is False


def test_webhook_retries_when_durable_packet_grant_fails(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: None)
    monkeypatch.setattr(main, "mark_packet_snapshot_paid", lambda *_args: None)
    response = _post_signed_webhook(
        _packet_checkout_event(event_type="checkout.session.async_payment_succeeded")
    )
    assert response.status_code == 500
    assert PACKET_STORE["analysis-sample-1"]["paid"] is False


def test_webhook_grants_when_history_row_disappeared_after_checkout(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: False)

    response = _post_signed_webhook(
        _packet_checkout_event(event_type="checkout.session.async_payment_succeeded")
    )

    assert response.status_code == 200
    assert response.json()["granted"] is True
    assert PACKET_STORE["analysis-sample-1"]["paid"] is True


def test_webhook_acknowledges_missing_history_when_no_snapshot_can_restore(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: False)

    response = _post_signed_webhook(_packet_checkout_event())

    assert response.status_code == 500, response.text
    assert "PACKET_GRANT_YEAR_UNKNOWN" in response.text
    assert response.json().get("granted") is not True


def test_webhook_does_not_claim_blank_guest_snapshot_by_id(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    remember_analysis("analysis-sample-1", "", SAMPLE_ANALYSIS)
    original_payload = deepcopy(PACKET_STORE["analysis-sample-1"]["payload"])
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: True)

    response = _post_signed_webhook(_packet_checkout_event())

    assert response.status_code == 500, response.text
    assert "PACKET_GRANT_YEAR_UNKNOWN" in response.text
    assert response.json().get("granted") is not True
    assert PACKET_STORE["analysis-sample-1"]["user_id"] == ""
    assert PACKET_STORE["analysis-sample-1"]["paid"] is False
    assert PACKET_STORE["analysis-sample-1"]["payload"] == original_payload


def test_grant_reads_tax_year_from_attribute_style_stripe_metadata(monkeypatch):
    _test_stripe_env(monkeypatch)
    remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: ({"result": {}}, True),
    )
    session = SimpleNamespace(
        id="cs_test_attribute_metadata",
        payment_status="paid",
        amount_total=4900,
        status="complete",
        currency="usd",
        mode="payment",
        livemode=False,
        metadata=SimpleNamespace(
            product=PACKET_METADATA_PRODUCT,
            analysis_id="analysis-sample-1",
            user_id="test-user-123",
            tax_year="2025",
        ),
    )

    granted = main._persist_packet_grant(
        session,
        "analysis-sample-1",
        "test-user-123",
    )

    assert granted is True
    assert _FAKE_PACKET_SNAPSHOTS[("test-user-123", "analysis-sample-1")]["tax_year"] == 2025


def test_grant_records_separate_entitlement_without_claiming_missing_document_is_downloadable(monkeypatch):
    _test_stripe_env(monkeypatch)
    reset_packet_store()
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", "analysis-sample-1")] = {
        "analysis_id": "analysis-sample-1",
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_payload": None,
        "paid_at": None,
    }
    session = _stripe_object_session(
        id="cs_test_missing_packet_document",
        metadata={"tax_year": "2025"},
    )

    granted = main._persist_packet_grant(
        session,
        "analysis-sample-1",
        "test-user-123",
    )

    assert granted == main.PACKET_GRANT_MISSING_SOURCE
    assert "analysis-sample-1" not in PACKET_STORE
    saved = _FAKE_PACKET_SNAPSHOTS[("test-user-123", "analysis-sample-1")]
    assert saved["paid_at"] is None
    assert saved["packet_payload"] is None
    assert _FAKE_PACKET_ENTITLEMENTS[
        ("test-user-123", 2025, "cs_test_missing_packet_document")
    ]["analysis_id"] == "analysis-sample-1"
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={
            "analysis_id": "analysis-sample-1",
            "session_id": "cs_test_missing_packet_document",
        },
    )
    assert confirm.status_code == 409
    assert confirm.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    # The grant saved a same-year entitlement and left the row unpaid. Download
    # is 409, not a paywall, and still not a PDF.
    unavailable = client.get(
        "/api/year-close-packet/download",
        params={
            "analysis_id": "analysis-sample-1",
            "session_id": "cs_test_missing_packet_document",
        },
    )
    assert unavailable.status_code == 409
    assert unavailable.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert not unavailable.content.startswith(b"%PDF")

    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **_kwargs: pytest.fail("a saved paid entitlement must not be charged again"),
    )
    retry_checkout = client.post(
        "/api/year-close-packet/checkout",
        json={
            "analysis_id": "analysis-sample-1",
            "analysis": {**SAMPLE_ANALYSIS, "analysis_id": "analysis-sample-1"},
        },
    )
    assert retry_checkout.status_code == 409
    assert retry_checkout.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL


def test_checkout_rejects_deleted_paid_document_for_same_analysis_id(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-deleted-paid-document"
    remember_analysis(analysis_id, "test-user-123", SAMPLE_ANALYSIS)
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_payload": None,
        "packet_session_id": "cs_test_deleted_document",
        "paid_at": "2026-09-30T00:00:00+00:00",
    }
    _FAKE_PACKET_ENTITLEMENTS[("test-user-123", 2025, "cs_test_deleted_document")] = {
        "analysis_id": analysis_id,
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_session_id": "cs_test_deleted_document",
    }
    prior_session = _stripe_object_session(
        id="cs_test_deleted_document",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": "test-user-123",
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: prior_session,
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **_kwargs: pytest.fail("must not create another charge"),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={
            "analysis_id": analysis_id,
            "analysis": {**SAMPLE_ANALYSIS, "analysis_id": analysis_id},
        },
    )

    assert response.status_code == 409
    assert response.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL


def test_download_uses_durable_paid_snapshot_during_stripe_outage(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-durable-paid"
    payload = build_packet_payload(SAMPLE_ANALYSIS, analysis_id=analysis_id)
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_payload": payload,
        "packet_session_id": "cs_test_durable_paid",
        "paid_at": "2026-09-30T00:00:00+00:00",
    }
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(main.stripe.StripeError("offline")),
    )

    response = client.get(
        "/api/year-close-packet/download",
        params={
            "analysis_id": analysis_id,
            "session_id": "cs_test_durable_paid",
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"

    stale_session = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id, "session_id": "cs_test_stale"},
    )
    assert stale_session.status_code == 503
    assert stale_session.json()["detail"] == (
        "Could not verify the Checkout session. Please retry."
    )

    missing_session = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )
    assert missing_session.status_code == 200
    assert missing_session.headers["content-type"] == "application/pdf"


def test_grant_refuses_snapshot_stamped_for_another_session_tax_year(monkeypatch):
    """History year 2025 disagrees with session year 2026, so the grant conflicts.

    The unpaid draft may be re-yeared by the snapshot save. History is not
    relabeled, the row is not marked paid, and the charged session is a
    conflict receipt.
    """
    _test_stripe_env(monkeypatch)
    remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", "analysis-sample-1")] = {
        "analysis_id": "analysis-sample-1",
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_payload": PACKET_STORE["analysis-sample-1"]["payload"],
        "paid_at": None,
    }
    session = _stripe_object_session(
        id="cs_test_wrong_snapshot_year",
        metadata={"tax_year": "2026"},
    )

    granted = main._persist_packet_grant(
        session,
        "analysis-sample-1",
        "test-user-123",
    )

    row = _FAKE_PACKET_SNAPSHOTS[("test-user-123", "analysis-sample-1")]
    assert granted == main.PACKET_GRANT_YEAR_CONFLICT
    assert row["paid_at"] is None
    assert PACKET_STORE["analysis-sample-1"]["paid"] is not True
    assert PACKET_STORE["analysis-sample-1"]["payload"]["analysis_tax_year"] == 2025
    receipt = _FAKE_PACKET_ENTITLEMENTS[
        ("test-user-123", 2026, "cs_test_wrong_snapshot_year")
    ]
    assert receipt["analysis_id"] == "conflict:analysis-sample-1"


def _no_history_lookup(*_args, **_kwargs):
    return None, True


def test_first_year_grant_leaves_paid_case_variant_untouched(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    canonical = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    user = "test-user-123"
    year_x = {
        "analysis_id": canonical,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025},
        "marker": "paid-x",
    }
    _FAKE_PACKET_SNAPSHOTS[(user, canonical)] = {
        "analysis_id": canonical,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": year_x,
        "packet_session_id": "cs_paid_x",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }
    year_y = {
        "analysis_id": canonical,
        "analysis_tax_year": 2026,
        "tax_profile": {"tax_year": 2026},
        "marker": "new-y",
    }
    remember_analysis(canonical, user, year_y)

    response = _post_signed_webhook(
        _packet_checkout_event(
            analysis_id=canonical.upper(),
            tax_year=2026,
            event_id="evt_variant_y",
        )
    )

    assert response.status_code == 200, response.text
    assert response.json()["granted"] is False
    assert list(_FAKE_PACKET_SNAPSHOTS) == [(user, canonical)]
    untouched = _FAKE_PACKET_SNAPSHOTS[(user, canonical)]
    assert untouched["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert untouched["packet_session_id"] == "cs_paid_x"
    assert untouched["packet_payload"] == year_x
    assert untouched["analysis_id"] == canonical
    assert untouched["tax_year"] == 2025


def test_checkout_reyears_unpaid_same_spelling_and_blocks_paid_other_year(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "analysis-sample-1"
    created = []

    def fake_create(**kwargs):
        created.append(kwargs)
        return FakeCheckoutSession(**kwargs)

    monkeypatch.setattr(main.stripe.checkout.Session, "create", fake_create)
    year_y = {
        **SAMPLE_ANALYSIS,
        "analysis_id": aid,
        "analysis_tax_year": 2026,
        "tax_profile": {"tax_year": 2026, "filing_status": "single"},
    }
    remember_analysis(aid, user, year_y)
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": {"analysis_tax_year": 2025, "marker": "draft-x"},
        "packet_session_id": None,
        "paid_at": None,
    }

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": aid, "analysis": year_y},
    )

    assert response.status_code == 200, response.text
    assert created[0]["metadata"]["tax_year"] == "2026"
    row = _FAKE_PACKET_SNAPSHOTS[(user, aid)]
    assert row["analysis_id"] == aid
    assert int(row["tax_year"]) == 2026
    assert row["packet_payload"].get("marker") != "draft-x"
    assert main._packet_result_tax_year(row["packet_payload"]) == 2026

    created.clear()
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": {"analysis_tax_year": 2025, "marker": "paid-x"},
        "packet_session_id": "cs_paid_x",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }
    blocked = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": aid, "analysis": year_y},
    )
    assert blocked.status_code == 409, blocked.text
    assert created == []
    paid = _FAKE_PACKET_SNAPSHOTS[(user, aid)]
    assert paid["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert paid["packet_session_id"] == "cs_paid_x"
    assert paid["packet_payload"]["marker"] == "paid-x"
    assert paid["tax_year"] == 2025
    assert paid["analysis_id"] == aid


def test_legacy_session_without_metadata_year_grants_history_year(monkeypatch):
    """History 2026 plus a paid 2025 row is a conflict, not a second packet."""
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    user = "test-user-123"
    canonical = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    history_payload = {
        "analysis_id": canonical,
        "tax_profile": {"tax_year": 2026, "filing_status": "single"},
        "marker": "history-2026",
    }
    remember_analysis(canonical, user, history_payload)
    paid_2025 = {
        "analysis_id": canonical,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": {"analysis_id": canonical, "marker": "paid-2025"},
        "packet_session_id": "cs_paid_2025",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }
    _FAKE_PACKET_SNAPSHOTS[(user, canonical)] = dict(paid_2025)
    session = _stripe_object_session(
        id="cs_legacy_history_year",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": canonical.upper(),
            "user_id": user,
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )

    response = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session.id, "analysis_id": canonical.upper()},
    )

    assert response.status_code == 409, response.text
    assert "PACKET_GRANT_YEAR_CONFLICT" in response.text
    assert list(_FAKE_PACKET_SNAPSHOTS) == [(user, canonical)]
    untouched = _FAKE_PACKET_SNAPSHOTS[(user, canonical)]
    assert untouched["tax_year"] == 2025
    assert untouched["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert untouched["packet_session_id"] == "cs_paid_2025"
    assert untouched["packet_payload"]["marker"] == "paid-2025"

    webhook = _post_signed_webhook(
        _packet_checkout_event(
            analysis_id=canonical.upper(),
            user_id=user,
            event_id="evt_legacy_history_conflict",
        )
    )
    assert webhook.status_code == 200, webhook.text
    assert webhook.json()["granted"] is False
    assert _FAKE_PACKET_SNAPSHOTS[(user, canonical)]["tax_year"] == 2025
    assert _FAKE_PACKET_SNAPSHOTS[(user, canonical)]["packet_session_id"] == "cs_paid_2025"
    confirm_receipt = _FAKE_PACKET_ENTITLEMENTS[(user, 2026, "cs_legacy_history_year")]
    assert confirm_receipt["analysis_id"] == f"conflict:{canonical}"
    webhook_receipt = _FAKE_PACKET_ENTITLEMENTS[(user, 2026, "cs_test_paid_1")]
    assert webhook_receipt["analysis_id"] == f"conflict:{canonical}"


def test_legacy_session_without_metadata_year_grants_history_year_when_unpaid(monkeypatch):
    """An unpaid snapshot is re-yeared to the history year and granted once."""
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    canonical = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    history_payload = {
        "analysis_id": canonical,
        "analysis_tax_year": 2026,
        "tax_profile": {"tax_year": 2026, "filing_status": "single"},
        "marker": "history-2026",
    }
    remember_analysis(canonical, user, history_payload)
    _FAKE_PACKET_SNAPSHOTS[(user, canonical)] = {
        "analysis_id": canonical,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": {"analysis_id": canonical, "marker": "draft-2025"},
        "packet_session_id": None,
        "paid_at": None,
    }
    session = _stripe_object_session(
        id="cs_legacy_unpaid_reyear",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": canonical.upper(),
            "user_id": user,
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )

    response = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session.id, "analysis_id": canonical},
    )

    assert response.status_code == 200, response.text
    assert list(_FAKE_PACKET_SNAPSHOTS) == [(user, canonical)]
    row = _FAKE_PACKET_SNAPSHOTS[(user, canonical)]
    assert row["analysis_id"] == canonical
    assert int(row["tax_year"]) == 2026
    assert row["paid_at"]
    assert row["packet_session_id"] == session.id


def test_legacy_grant_accepts_case_variant_without_restamp(monkeypatch):
    """One paid snapshot names the year. An already-paid row is not restamped.

    The year resolves, but this cs_ does not own that paid row, so confirm is
    the duplicate 409 and the only entitlement is the refund receipt.
    """
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    canonical = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    paid_variant = {
        "analysis_id": canonical,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": {"analysis_id": canonical, "marker": "other-year"},
        "packet_session_id": "cs_other_year",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }
    _FAKE_PACKET_SNAPSHOTS[(user, canonical)] = dict(paid_variant)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", _no_history_lookup)
    session = _stripe_object_session(
        id="cs_legacy_other_year_variant",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": canonical.upper(),
            "user_id": user,
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )

    response = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session.id, "analysis_id": canonical.upper()},
    )

    assert response.status_code == 409, response.text
    assert response.json().get("paid") is not True
    assert response.json()["detail"] == main.PACKET_SAME_YEAR_DUPLICATE_DETAIL
    assert "PACKET_GRANT_YEAR_UNKNOWN" not in response.text
    assert list(_FAKE_PACKET_SNAPSHOTS) == [(user, canonical)]
    row = _FAKE_PACKET_SNAPSHOTS[(user, canonical)]
    assert row["packet_session_id"] == "cs_other_year"
    assert row["tax_year"] == 2024
    assert row["paid_at"] == "2026-01-01T00:00:00+00:00"
    receipt = _FAKE_PACKET_ENTITLEMENTS[(user, 2024, session.id)]
    assert receipt["analysis_id"] == f"conflict:{canonical}"
    assert all(
        str(item.get("analysis_id") or "").startswith("conflict:")
        for item in _FAKE_PACKET_ENTITLEMENTS.values()
    )


def test_legacy_grant_ambiguous_year_logs_and_confirm_409(monkeypatch, caplog):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    user = "test-user-123"
    analysis_id = "analysis-legacy-ambiguous"
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", _no_history_lookup)
    session = _stripe_object_session(
        id="cs_legacy_ambiguous",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": user,
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )

    with caplog.at_level(logging.ERROR, logger="main"):
        webhook = _post_signed_webhook(
            _packet_checkout_event(
                analysis_id=analysis_id,
                user_id=user,
                event_id="evt_year_unknown",
            )
        )
    assert webhook.status_code == 500, webhook.text
    assert "PACKET_GRANT_YEAR_UNKNOWN" in webhook.text
    assert webhook.json().get("granted") is not True
    unknown_logs = [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR and "PACKET_GRANT_YEAR_UNKNOWN" in record.message
    ]
    assert unknown_logs
    assert "cs_test_paid_1" in unknown_logs[0].message
    assert user in unknown_logs[0].message
    assert analysis_id in unknown_logs[0].message

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session.id, "analysis_id": analysis_id},
    )
    assert confirm.status_code == 409, confirm.text
    assert "PACKET_GRANT_YEAR_UNKNOWN" in confirm.json()["detail"]

    canonical = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    for year, session_id in ((2024, "cs_2024"), (2025, "cs_2025")):
        _FAKE_PACKET_ENTITLEMENTS[(user, year, session_id)] = {
            "analysis_id": canonical,
            "user_id": user,
            "tax_year": year,
            "packet_session_id": session_id,
        }
    several = _stripe_object_session(
        id="cs_legacy_several_rows",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": canonical.upper(),
            "user_id": user,
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: several,
    )
    caplog.clear()
    with caplog.at_level(logging.ERROR, logger="main"):
        several_hook = _post_signed_webhook(
            _packet_checkout_event(
                analysis_id=canonical.upper(),
                user_id=user,
                event_id="evt_year_unknown_several",
            )
        )
    assert several_hook.status_code == 500, several_hook.text
    assert "PACKET_GRANT_YEAR_UNKNOWN" in several_hook.text
    assert "PACKET_GRANT_YEAR_UNKNOWN" in caplog.text
    assert _FAKE_PACKET_SNAPSHOTS == {}
    assert _FAKE_PACKET_ENTITLEMENTS[(user, 2024, "cs_2024")]["packet_session_id"] == "cs_2024"
    assert _FAKE_PACKET_ENTITLEMENTS[(user, 2025, "cs_2025")]["analysis_id"] == canonical
    several_confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": several.id, "analysis_id": canonical},
    )
    assert several_confirm.status_code == 409, several_confirm.text
    assert "PACKET_GRANT_YEAR_UNKNOWN" in several_confirm.json()["detail"]


def test_legacy_grant_year_resolution_outage_is_503(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    analysis_id = "analysis-legacy-outage"
    session = _stripe_object_session(
        id="cs_legacy_outage",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": user,
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: (None, False),
    )

    history_outage = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session.id, "analysis_id": analysis_id},
    )
    assert history_outage.status_code == 503, history_outage.text

    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", _no_history_lookup)
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlements_for_analysis",
        lambda *_args, **_kwargs: ([], False),
    )

    def list_must_not_run(*_args, **_kwargs):
        raise AssertionError("snapshot list ran after an entitlement outage")

    monkeypatch.setattr(main, "list_packet_snapshots_for_identity", list_must_not_run)
    entitlement_outage = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session.id, "analysis_id": analysis_id},
    )
    assert entitlement_outage.status_code == 503, entitlement_outage.text


def test_paid_year_conflict_confirm_409_and_webhook_logs(monkeypatch, caplog):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    user = "test-user-123"
    aid = "analysis-sample-1"
    payload = {"analysis_tax_year": 2025, "marker": "paid-x"}
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": payload,
        "packet_session_id": "cs_paid_x",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }
    remember_analysis(aid, user, {**SAMPLE_ANALYSIS, "analysis_id": aid})
    session = _stripe_object_session(
        id="cs_year_conflict",
        metadata={"tax_year": "2026"},
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": "cs_year_conflict", "analysis_id": aid},
    )
    assert confirm.status_code == 409, confirm.text
    assert "PACKET_GRANT_YEAR_CONFLICT" in confirm.text
    unchanged = _FAKE_PACKET_SNAPSHOTS[(user, aid)]
    assert unchanged["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert unchanged["packet_session_id"] == "cs_paid_x"
    assert unchanged["packet_payload"] == payload
    assert unchanged["tax_year"] == 2025

    with caplog.at_level(logging.ERROR, logger="main"):
        webhook = _post_signed_webhook(
            _packet_checkout_event(tax_year=2026, event_id="evt_year_conflict")
        )
    assert webhook.status_code == 200, webhook.text
    assert webhook.json() == {"received": True, "granted": False}
    assert "PACKET_GRANT_YEAR_CONFLICT" in caplog.text
    assert "2025" in caplog.text
    assert "2026" in caplog.text
    assert "cs_test_paid_1" in caplog.text
    assert user in caplog.text
    assert aid in caplog.text
    receipt = _FAKE_PACKET_ENTITLEMENTS[(user, 2026, "cs_test_paid_1")]
    assert receipt["analysis_id"] == "conflict:analysis-sample-1"
    assert receipt["tax_year"] == 2026
    assert receipt["packet_session_id"] == "cs_test_paid_1"
    assert _FAKE_PACKET_SNAPSHOTS[(user, aid)]["tax_year"] == 2025
    assert _FAKE_PACKET_SNAPSHOTS[(user, aid)]["packet_session_id"] == "cs_paid_x"
    assert main.lookup_packet_entitlement_for_tax_year(user, 2026) == (None, True)


def test_checkout_unknown_year_uses_one_snapshot_or_409(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "analysis-no-caller-year"
    created = []

    def fake_create(**kwargs):
        created.append(kwargs)
        return FakeCheckoutSession(**kwargs)

    monkeypatch.setattr(main.stripe.checkout.Session, "create", fake_create)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", _no_history_lookup)
    payload = {"analysis_id": aid, "analysis_tax_year": 2024, "summary": {}}
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": payload,
        "paid_at": None,
        "expires_at": "2099-01-01T00:00:00+00:00",
    }

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": aid, "analysis": {"analysis_id": aid, "summary": {}}},
    )
    assert response.status_code == 200, response.text
    assert created[0]["metadata"]["tax_year"] == "2024"
    assert "expired" not in response.text.lower()

    created.clear()
    _FAKE_PACKET_SNAPSHOTS.clear()
    expired = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": aid, "analysis": {"analysis_id": aid, "summary": {}}},
    )
    assert expired.status_code == 409, expired.text
    assert expired.json()["detail"] == main.PACKET_SNAPSHOT_EXPIRED_DETAIL
    assert created == []

    canonical = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    for year, session_id in ((2024, "cs_2024"), (2025, "cs_2025")):
        _FAKE_PACKET_ENTITLEMENTS[(user, year, session_id)] = {
            "analysis_id": canonical,
            "user_id": user,
            "tax_year": year,
            "packet_session_id": session_id,
        }
    ambiguous = client.post(
        "/api/year-close-packet/checkout",
        json={
            "analysis_id": canonical,
            "analysis": {"analysis_id": canonical, "summary": {}},
        },
    )
    assert ambiguous.status_code == 409, ambiguous.text
    assert ambiguous.json()["detail"] == main.PACKET_YEAR_AMBIGUOUS_DETAIL
    assert created == []


def test_download_stripe_miss_picks_named_year_or_single_paid_row(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    monkeypatch.setattr(
        main,
        "render_packet_pdf",
        lambda payload: f"YEAR:{payload.get('analysis_tax_year')}".encode(),
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(main.stripe.StripeError("offline")),
    )

    aid = "analysis-history-year"
    other = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
    remember_analysis(
        aid,
        user,
        {"analysis_id": aid, "analysis_tax_year": 2026, "tax_profile": {"tax_year": 2026}},
    )
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2026,
        "packet_payload": {"analysis_tax_year": 2026, "marker": "from-history"},
        "packet_session_id": "cs_hist",
        "paid_at": "2026-02-01T00:00:00+00:00",
    }
    _FAKE_PACKET_SNAPSHOTS[(user, other)] = {
        "analysis_id": other,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": {"analysis_tax_year": 2025, "marker": "other"},
        "packet_session_id": "cs_other",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }
    history_pdf = client.get("/api/year-close-packet/download", params={"analysis_id": aid})
    assert history_pdf.status_code == 200, history_pdf.text
    assert history_pdf.content == b"YEAR:2026"

    ent_id = "analysis-entitlement-year"
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", _no_history_lookup)
    _FAKE_PACKET_ENTITLEMENTS[(user, 2024, "cs_ent_year")] = {
        "analysis_id": ent_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_session_id": "cs_ent_year",
    }
    _FAKE_PACKET_SNAPSHOTS[(user, ent_id)] = {
        "analysis_id": ent_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": {"analysis_tax_year": 2024, "marker": "from-entitlement"},
        "packet_session_id": "cs_ent_year",
        "paid_at": "2026-03-01T00:00:00+00:00",
    }
    entitlement_pdf = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": ent_id},
    )
    assert entitlement_pdf.status_code == 200, entitlement_pdf.text
    assert entitlement_pdf.content == b"YEAR:2024"

    single_id = "analysis-single-paid"
    _FAKE_PACKET_ENTITLEMENTS.clear()
    _FAKE_PACKET_SNAPSHOTS.clear()
    _FAKE_PACKET_SNAPSHOTS[(user, single_id)] = {
        "analysis_id": single_id,
        "user_id": user,
        "tax_year": 2023,
        "packet_payload": {"analysis_tax_year": 2023, "marker": "only-paid"},
        "packet_session_id": "cs_only",
        "paid_at": "2026-04-01T00:00:00+00:00",
    }
    single_pdf = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": single_id, "session_id": "cs_only"},
    )
    assert single_pdf.status_code == 200, single_pdf.text
    assert single_pdf.content == b"YEAR:2023"

    no_session_pdf = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": single_id},
    )
    assert no_session_pdf.status_code == 200, no_session_pdf.text
    assert no_session_pdf.content == b"YEAR:2023"

    mismatched = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": single_id, "session_id": "cs_other_session"},
    )
    assert mismatched.status_code == 503, mismatched.text
    assert mismatched.json()["detail"] == (
        "Could not verify the Checkout session. Please retry."
    )


def test_download_snapshot_lookup_outage_is_503(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", _no_history_lookup)
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlements_for_analysis",
        lambda *_args, **_kwargs: ([], False),
    )

    def list_must_not_run(*_args, **_kwargs):
        raise AssertionError("snapshot list ran after an entitlement outage")

    monkeypatch.setattr(main, "list_packet_snapshots_for_identity", list_must_not_run)
    # Identity must pass before year resolution. Entitlement outage is then 503
    # and must not fall through to the snapshot list.
    paid_session = _stripe_object_session(
        id="cs_entitlement_outage",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-entitlement-outage",
            "user_id": "test-user-123",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )
    entitlement_outage = client.get(
        "/api/year-close-packet/download",
        params={
            "analysis_id": "analysis-entitlement-outage",
            "session_id": paid_session.id,
        },
    )
    assert entitlement_outage.status_code == 503
    assert not entitlement_outage.content.startswith(b"%PDF")

    monkeypatch.setattr(
        main,
        "lookup_packet_entitlements_for_analysis",
        lambda *_args, **_kwargs: ([], True),
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(main.stripe.StripeError("offline")),
    )
    monkeypatch.setattr(
        main,
        "list_packet_snapshots_for_identity",
        lambda *_args, **_kwargs: ([], False),
    )
    list_outage = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": "analysis-list-outage", "session_id": "cs_list_outage"},
    )
    assert list_outage.status_code == 503
    assert not list_outage.content.startswith(b"%PDF")


def _forbid_download_writes(monkeypatch):
    def _boom(*_args, **_kwargs):
        raise AssertionError("download must not grant")

    monkeypatch.setattr(main, "_grant_packet_from_session", _boom)
    monkeypatch.setattr(main, "save_packet_snapshot", _boom)
    monkeypatch.setattr(main, "mark_packet_snapshot_paid", _boom)


def _use_ilike_snapshot_client(monkeypatch, rows):
    snapshot_client = _YearScopedSnapshotClient(rows)
    monkeypatch.setattr(db, "get_supabase", lambda: snapshot_client)
    monkeypatch.setattr(main, "get_packet_snapshot", db.get_packet_snapshot)
    return snapshot_client


def _wire_real_snapshot_client(monkeypatch, rows):
    """Point packet snapshot reads and writes at the real db helpers."""
    snapshot_client = _YearScopedSnapshotClient(rows)
    monkeypatch.setattr(db, "get_supabase", lambda: snapshot_client)
    monkeypatch.setattr(main, "get_packet_snapshot", db.get_packet_snapshot)
    monkeypatch.setattr(main, "save_packet_snapshot", db.save_packet_snapshot)
    monkeypatch.setattr(main, "mark_packet_snapshot_paid", db.mark_packet_snapshot_paid)
    monkeypatch.setattr(
        main,
        "list_packet_snapshots_for_identity",
        db.list_packet_snapshots_for_identity,
    )
    return snapshot_client


_PAID_OTHER_YEAR_DETAIL = (
    "This analysis already has a paid packet for another tax year. "
    "Start a new analysis for the year you want to buy."
)


def _paid_2025_session_fixture(monkeypatch):
    _test_stripe_env(monkeypatch)
    aid = "analysis-2025-paid"
    user = "test-user-123"
    paid_source = {
        **SAMPLE_ANALYSIS,
        "analysis_id": aid,
        "wash_sale_flags": [{
            **SAMPLE_ANALYSIS["wash_sale_flags"][0],
            "symbol": "PAID2025",
        }],
    }
    paid_payload = build_packet_payload(paid_source, analysis_id=aid)
    snapshot_client = _use_ilike_snapshot_client(
        monkeypatch,
        [{
            "analysis_id": aid,
            "user_id": user,
            "tax_year": 2025,
            "packet_payload": paid_payload,
            "packet_session_id": "cs_paid_2025",
            "paid_at": "2026-01-01T00:00:00+00:00",
            "expires_at": None,
        }],
    )
    year_2026 = {
        **SAMPLE_ANALYSIS,
        "analysis_id": aid,
        "tax_profile": {"tax_year": 2026, "filing_status": "single"},
        "tax_lots": [{"symbol": "UNPAID2026", "quantity": 1}],
        "wash_sale_flags": [{
            **SAMPLE_ANALYSIS["wash_sale_flags"][0],
            "symbol": "UNPAID2026",
        }],
    }
    mark_paid(aid, "cs_paid_2025", user_id=user)
    remember_analysis(aid, user, year_2026)
    paid_session = _stripe_object_session(
        id="cs_paid_2025",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": aid,
            "user_id": user,
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )
    _forbid_download_writes(monkeypatch)
    return aid, snapshot_client, year_2026


def test_download_get_uses_session_year_when_history_year_differs(monkeypatch):
    """GET with the paid 2025 session serves that PDF, not the 2026 re-run."""
    aid, snapshot_client, _year_2026 = _paid_2025_session_fixture(monkeypatch)
    original = deepcopy(snapshot_client.rows[0])

    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": aid, "session_id": "cs_paid_2025"},
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    text = _pdf_text(response.content)
    assert "PAID2025" in text
    assert b"UNPAID2026" not in response.content
    assert snapshot_client.rows[0] == original


def test_download_post_403_when_body_year_disagrees_with_session_year(monkeypatch):
    """A 2026 body cannot override a 2025 Checkout session."""
    aid, snapshot_client, year_2026 = _paid_2025_session_fixture(monkeypatch)
    original = deepcopy(snapshot_client.rows[0])

    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": aid,
            "session_id": "cs_paid_2025",
            "analysis": {**year_2026, "analysis_tax_year": 2026},
        },
    )

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "Year-close packet download requires payment."
    assert not response.content.startswith(b"%PDF")
    assert b"UNPAID2026" not in response.content
    assert b"PAID2025" not in response.content
    assert snapshot_client.rows[0] == original


def test_download_post_profile_year_uses_session_pdf(monkeypatch):
    """compactAnalysis has no analysis_tax_year. Profile year must not 403."""
    aid, snapshot_client, _year_2026 = _paid_2025_session_fixture(monkeypatch)
    original = deepcopy(snapshot_client.rows[0])
    compact = {
        "analysis_id": aid,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "supplemental_1099": None,
        "wash_sale_flags": [],
        "summary": {"realized_summary": None},
        "tax_lots": [{
            "symbol": "PROFILE2024",
            "quantity": 1,
            "purchase_date": "2024-01-02",
            "wash_sale_disallowed": 0,
        }],
        "lot_match_report": None,
        "suggestions": [],
    }
    assert "analysis_tax_year" not in compact

    response = client.post(
        "/api/year-close-packet/download",
        json={"analysis_id": aid, "session_id": "cs_paid_2025", "analysis": compact},
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/pdf")
    text = _pdf_text(response.content)
    assert "PAID2025" in text
    assert "PROFILE2024" not in text
    assert snapshot_client.rows[0] == original


def test_download_post_second_spelling_serves_paid_session_pdf(monkeypatch):
    """A 2026 profile on a case variant still serves the paid 2025 snapshot."""
    _test_stripe_env(monkeypatch)
    stored = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
    other = stored.lower()
    user = "test-user-123"
    paid_payload = {
        "analysis_id": stored,
        "marker": "paid-A-2025",
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
    }
    snapshot_client = _use_ilike_snapshot_client(
        monkeypatch,
        [{
            "analysis_id": other,
            "user_id": user,
            "tax_year": 2025,
            "packet_payload": {**paid_payload, "analysis_id": other},
            "packet_session_id": "cs_A",
            "paid_at": "2026-01-01T00:00:00+00:00",
            "expires_at": None,
        }],
    )
    paid_session = _stripe_object_session(
        id="cs_A",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": stored,
            "user_id": user,
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )
    _forbid_download_writes(monkeypatch)
    _marker_pdf(monkeypatch)
    original = deepcopy(snapshot_client.rows[0])

    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": other,
            "session_id": "cs_A",
            "analysis": {
                "analysis_id": other,
                "tax_profile": {"tax_year": 2026, "filing_status": "single"},
                "tax_lots": [{"symbol": "B-UNPAID-2026", "quantity": 1}],
            },
        },
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/pdf")
    assert b"B-UNPAID-2026" not in response.content
    assert b"paid-A-2025" in response.content
    assert len(snapshot_client.rows) == 1
    assert snapshot_client.rows[0] == original
    assert snapshot_client.rows[0]["analysis_id"] == other


class _MissingAnalysisYear:
    """Sentinel so a test can omit analysis_tax_year."""


def _compact_download_analysis(aid, *, profile_year=2024, analysis_tax_year=_MissingAnalysisYear):
    body = {
        "analysis_id": aid,
        "tax_profile": {"tax_year": profile_year, "filing_status": "single"},
        "supplemental_1099": None,
        "wash_sale_flags": [],
        "summary": {"realized_summary": None},
        "tax_lots": [{
            "symbol": "PROFILE2024",
            "quantity": 1,
            "purchase_date": "2024-01-02",
            "wash_sale_disallowed": 0,
        }],
        "lot_match_report": None,
        "suggestions": [],
    }
    if analysis_tax_year is not _MissingAnalysisYear:
        body["analysis_tax_year"] = analysis_tax_year
    return body


def _paid_and_unpaid_download_rows(aid, user):
    paid = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": {"analysis_id": aid, "marker": "PAID2025", "tax_profile": {"tax_year": 2025}},
        "packet_session_id": "cs_paid_2025",
        "paid_at": "2026-01-01T00:00:00+00:00",
        "expires_at": None,
    }
    unpaid = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": {"analysis_id": aid, "marker": "UNPAID2024", "tax_profile": {"tax_year": 2024}},
        "packet_session_id": None,
        "paid_at": None,
        "expires_at": "2099-01-01T00:00:00+00:00",
    }
    return paid, unpaid


def _bind_no_session_download(monkeypatch, rows):
    _test_stripe_env(monkeypatch)
    snapshot_client = _use_ilike_snapshot_client(monkeypatch, rows)
    monkeypatch.setattr(
        main,
        "list_packet_snapshots_for_identity",
        db.list_packet_snapshots_for_identity,
    )
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", _no_history_lookup)
    _forbid_download_writes(monkeypatch)
    _marker_pdf(monkeypatch)
    return snapshot_client


def test_download_post_no_session_profile_year_serves_paid_snapshot(monkeypatch):
    """Profile year on a reload POST is not the download year."""
    aid = "analysis-2025-paid"
    user = "test-user-123"
    paid, unpaid = _paid_and_unpaid_download_rows(aid, user)
    snapshot_client = _bind_no_session_download(monkeypatch, [paid, unpaid])
    _FAKE_PACKET_ENTITLEMENTS[(user, 2025, "cs_paid_2025")] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_session_id": "cs_paid_2025",
    }
    compact = _compact_download_analysis(aid)
    assert "analysis_tax_year" not in compact
    original_rows = deepcopy(snapshot_client.rows)

    response = client.post(
        "/api/year-close-packet/download",
        json={"analysis_id": aid, "session_id": None, "analysis": compact},
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/pdf")
    assert b"PAID2025" in response.content
    assert b"UNPAID2024" not in response.content
    assert b"PROFILE2024" not in response.content
    assert snapshot_client.rows == original_rows


def test_download_post_no_session_unpaid_year_never_served(monkeypatch):
    """An unpaid snapshot is not a download, including when the profile matches it."""
    aid = "analysis-unpaid-only"
    user = "test-user-123"
    _test_stripe_env(monkeypatch)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", _no_history_lookup)
    _forbid_download_writes(monkeypatch)
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": {"analysis_id": aid, "marker": "UNPAID2024"},
        "packet_session_id": None,
        "paid_at": None,
        "expires_at": "2099-01-01T00:00:00+00:00",
    }

    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": aid,
            "session_id": None,
            "analysis": _compact_download_analysis(aid),
        },
    )

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "Year-close packet download requires payment."
    assert not response.content.startswith(b"%PDF")
    assert b"UNPAID2024" not in response.content


def test_download_post_no_session_explicit_year_mismatch_is_403(monkeypatch):
    """An explicit integer year that is not the identity year is a 403."""
    aid = "analysis-2025-paid"
    user = "test-user-123"
    paid, unpaid = _paid_and_unpaid_download_rows(aid, user)
    _bind_no_session_download(monkeypatch, [paid, unpaid])
    _FAKE_PACKET_ENTITLEMENTS[(user, 2025, "cs_paid_2025")] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_session_id": "cs_paid_2025",
    }

    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": aid,
            "session_id": None,
            "analysis": _compact_download_analysis(aid, analysis_tax_year=2024),
        },
    )

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "Year-close packet download requires payment."
    assert b"PAID2025" not in response.content
    assert b"UNPAID2024" not in response.content


def test_download_post_bool_analysis_tax_year_is_403(monkeypatch):
    aid, _snapshot_client, _year_2026 = _paid_2025_session_fixture(monkeypatch)
    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": aid,
            "session_id": "cs_paid_2025",
            "analysis": _compact_download_analysis(aid, analysis_tax_year=True),
        },
    )
    assert response.status_code == 403, response.text
    assert b"PAID2025" not in response.content


def test_download_post_float_analysis_tax_year_is_403(monkeypatch):
    aid, _snapshot_client, _year_2026 = _paid_2025_session_fixture(monkeypatch)
    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": aid,
            "session_id": "cs_paid_2025",
            "analysis": _compact_download_analysis(aid, analysis_tax_year=2025.9),
        },
    )
    assert response.status_code == 403, response.text
    assert b"PAID2025" not in response.content


def test_download_post_no_session_bool_and_float_year_are_403(monkeypatch):
    aid = "analysis-2025-paid"
    user = "test-user-123"
    paid, unpaid = _paid_and_unpaid_download_rows(aid, user)
    _bind_no_session_download(monkeypatch, [paid, unpaid])
    _FAKE_PACKET_ENTITLEMENTS[(user, 2025, "cs_paid_2025")] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_session_id": "cs_paid_2025",
    }
    for raw_year in (True, 2025.9):
        response = client.post(
            "/api/year-close-packet/download",
            json={
                "analysis_id": aid,
                "session_id": None,
                "analysis": _compact_download_analysis(aid, analysis_tax_year=raw_year),
            },
        )
        assert response.status_code == 403, response.text
        assert b"PAID2025" not in response.content


def test_packet_result_tax_year_rejects_bool_and_float():
    assert main._packet_result_tax_year({"analysis_tax_year": True}) is None
    assert main._packet_result_tax_year({"analysis_tax_year": 2025.9}) is None
    assert main._packet_result_tax_year({"analysis_tax_year": 2025}) == 2025
    assert main._packet_result_tax_year({"analysis_tax_year": "2025"}) == 2025


def _already_paid_existing_refund_logs(caplog, session_id):
    return [
        record for record in caplog.records
        if record.levelno >= logging.ERROR
        and main.PACKET_GRANT_ALREADY_PAID_EXISTING in record.getMessage()
        and session_id in record.getMessage()
    ]


def _wire_already_paid_existing_loser(monkeypatch):
    """Paid full snapshot on cs_owner, normal entitlement already on cs_other."""
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    aid = "analysis-owner-session"
    user = "test-user-123"
    payload = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        "marker": "OWNER2025",
    }
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [{
            "analysis_id": aid,
            "user_id": user,
            "tax_year": 2025,
            "packet_payload": payload,
            "packet_session_id": "cs_owner",
            "paid_at": "2026-01-01T00:00:00+00:00",
            "expires_at": None,
        }],
    )
    snapshot_client.entitlements.append({
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_session_id": "cs_other",
    })
    remember_analysis(aid, user, payload)
    monkeypatch.setattr(
        main,
        "lookup_packet_session_entitlement",
        db.lookup_packet_session_entitlement,
    )
    sessions = {
        session_id: _stripe_object_session(
            id=session_id,
            metadata={
                "product": PACKET_METADATA_PRODUCT,
                "analysis_id": aid,
                "user_id": user,
                "tax_year": "2025",
            },
        )
        for session_id in ("cs_owner", "cs_other")
    }
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda session_id, *_args, **_kwargs: sessions[session_id],
    )
    return snapshot_client, aid, user, payload, sessions


def test_already_granted_confirm_then_download_stays_on_owner_session(monkeypatch, caplog):
    """This cs_ already owns a normal entitlement. The paid full row belongs to another session.

    That losing charge is recorded once as conflict:{analysis} with one refund
    ERROR. The real session lookup sees that receipt, so a repeat confirm and
    the webhook do not insert or log again. Both confirms stay 409 with the
    same download-existing sentence. Download for this cs_ is 403. A
    session-less GET returns the PDF. The owner session still downloads.
    """
    snapshot_client, aid, user, payload, sessions = _wire_already_paid_existing_loser(
        monkeypatch
    )
    patches = []

    def spy_patch(analysis_id, user_id, patch):
        patches.append(dict(patch))
        return True

    monkeypatch.setattr(main, "patch_analysis_result", spy_patch)
    assert main.PACKET_ALREADY_PAID_EXISTING_DETAIL == (
        "This tax year is already paid. This extra charge was recorded for a refund. "
        "Download your existing packet."
    )

    with caplog.at_level(logging.ERROR):
        confirm = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": "cs_other", "analysis_id": aid},
        )
        assert confirm.status_code == 409, confirm.text
        assert confirm.json()["detail"] == main.PACKET_ALREADY_PAID_EXISTING_DETAIL
        assert confirm.json().get("paid") is not True
        receipts = [
            row for row in snapshot_client.entitlements
            if str(row.get("analysis_id") or "").startswith("conflict:")
        ]
        assert len(receipts) == 1
        assert receipts[0]["analysis_id"] == f"conflict:{aid}"
        assert receipts[0]["packet_session_id"] == "cs_other"
        assert receipts[0]["user_id"] == user
        assert receipts[0]["tax_year"] == 2025
        assert len(snapshot_client.entitlements) == 1
        assert len(_already_paid_existing_refund_logs(caplog, "cs_other")) == 1
        assert "PACKET_GRANT_SAME_YEAR_DUPLICATE" not in caplog.text

        # Reading the stored conflict: receipt is already recorded.
        assert main._store_losing_session_refund_receipt(aid, user, 2025, "cs_other") is True
        assert len(snapshot_client.entitlements) == 1
        assert len(_already_paid_existing_refund_logs(caplog, "cs_other")) == 1

        repeat = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": "cs_other", "analysis_id": aid},
        )
        assert repeat.status_code == 409, repeat.text
        assert repeat.json().get("paid") is not True
        assert repeat.json()["detail"] == confirm.json()["detail"]
        assert repeat.json()["detail"] == (
            "This tax year is already paid. This extra charge was recorded for a refund. "
            "Download your existing packet."
        )
        assert len(snapshot_client.entitlements) == 1
        assert snapshot_client.entitlements[0]["analysis_id"] == f"conflict:{aid}"
        assert len(_already_paid_existing_refund_logs(caplog, "cs_other")) == 1
        write = snapshot_client.entitlement_writes[0]
        assert write["op"] == "update"
        assert ("user_id", user) in write["eqs"]
        assert ("tax_year", 2025) in write["eqs"]
        assert ("packet_session_id", "cs_other") in write["eqs"]
        assert ("analysis_id", aid) in write["eqs"]
        assert write["row"]["analysis_id"] == f"conflict:{aid}"
        assert "created_at" in write["row"]

        webhook = _post_signed_webhook(
            _packet_checkout_event(
                tax_year=2025,
                analysis_id=aid,
                session_id="cs_other",
                event_id="evt_already_granted",
            )
        )
    assert webhook.status_code == 200, webhook.text
    assert webhook.json() == {"received": True, "granted": False}
    _assert_no_refund_copy(webhook.text)
    assert len(_already_paid_existing_refund_logs(caplog, "cs_other")) == 1
    assert len(snapshot_client.entitlements) == 1
    assert patches == []
    assert "packet_session_id" not in PACKET_STORE[aid]["payload"]
    assert snapshot_client.rows[0]["packet_session_id"] == "cs_owner"
    assert snapshot_client.rows[0]["paid_at"] == "2026-01-01T00:00:00+00:00"
    granted = main._persist_packet_grant(sessions["cs_other"], aid, user)
    assert granted == main.PACKET_GRANT_CONFLICT_RECEIPT
    assert len(snapshot_client.entitlements) == 1
    assert len(_already_paid_existing_refund_logs(caplog, "cs_other")) == 1

    _forbid_download_writes(monkeypatch)
    sessionless = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": aid},
    )
    assert sessionless.status_code == 200, sessionless.text
    assert sessionless.content.startswith(b"%PDF")
    assert "session_id" not in str(sessionless.request.url)
    _assert_no_refund_copy(sessionless.content.decode("latin-1", errors="ignore"))
    _marker_pdf(monkeypatch)
    other_download = client.post(
        "/api/year-close-packet/download",
        json={"analysis_id": aid, "session_id": "cs_other", "analysis": payload},
    )
    assert other_download.status_code == 403, other_download.text
    assert not other_download.content.startswith(b"%PDF")
    assert b"OWNER2025" not in other_download.content
    _assert_no_refund_copy(other_download.text)
    owner_download = client.post(
        "/api/year-close-packet/download",
        json={"analysis_id": aid, "session_id": "cs_owner", "analysis": payload},
    )
    assert owner_download.status_code == 200, owner_download.text
    assert b"OWNER2025" in owner_download.content


def test_already_paid_existing_receipt_save_failure_is_retryable(monkeypatch, caplog):
    """A failed receipt upsert does not return the already-paid sentinel.

    The normal entitlement stays on this cs_. Confirm is 503 and the webhook
    is 500 so the caller retries. No refund ERROR is logged and no conflict:
    row replaces the grant.
    """
    snapshot_client, aid, _user, _payload, sessions = _wire_already_paid_existing_loser(
        monkeypatch
    )
    snapshot_client.fail_entitlement_insert = True
    with caplog.at_level(logging.ERROR):
        granted = main._persist_packet_grant(sessions["cs_other"], aid, _user)
        confirm = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": "cs_other", "analysis_id": aid},
        )
        webhook = _post_signed_webhook(
            _packet_checkout_event(
                tax_year=2025,
                analysis_id=aid,
                session_id="cs_other",
                event_id="evt_already_paid_receipt_fail",
            )
        )
    assert granted is None
    assert confirm.status_code == 503, confirm.text
    assert confirm.json().get("paid") is not True
    assert webhook.status_code == 500, webhook.text
    assert webhook.json().get("granted") is not True
    assert _conflict_analysis_ids(snapshot_client) == []
    assert len(snapshot_client.entitlements) == 1
    assert snapshot_client.entitlements[0]["analysis_id"] == aid
    assert snapshot_client.entitlements[0]["packet_session_id"] == "cs_other"
    assert snapshot_client.entitlement_writes == []
    assert _already_paid_existing_refund_logs(caplog, "cs_other") == []
    assert main.PACKET_GRANT_ALREADY_PAID_EXISTING not in caplog.text


def test_failed_receipt_upsert_keeps_the_grant_and_retry_converges(monkeypatch, caplog):
    """The upsert is one write on (user, year, cs_). A failure leaves that row.

    There is no following delete. Retry converts the same row into the
    conflict receipt, logs one refund ERROR, and a repeat confirm returns the
    same download-existing 409.
    """
    snapshot_client, aid, user, _payload, _sessions = _wire_already_paid_existing_loser(
        monkeypatch
    )
    snapshot_client.fail_entitlement_insert = True
    with caplog.at_level(logging.ERROR):
        failed = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": "cs_other", "analysis_id": aid},
        )
        assert failed.status_code == 503, failed.text
        assert failed.json().get("paid") is not True
        assert snapshot_client.entitlements == [{
            "analysis_id": aid,
            "user_id": user,
            "tax_year": 2025,
            "packet_session_id": "cs_other",
        }]
        assert _already_paid_existing_refund_logs(caplog, "cs_other") == []

        snapshot_client.fail_entitlement_insert = False
        recovered = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": "cs_other", "analysis_id": aid},
        )
        assert recovered.status_code == 409, recovered.text
        assert recovered.json().get("paid") is not True
        assert recovered.json()["detail"] == main.PACKET_ALREADY_PAID_EXISTING_DETAIL
        assert len(snapshot_client.entitlements) == 1
        assert snapshot_client.entitlements[0]["analysis_id"] == f"conflict:{aid}"
        assert snapshot_client.entitlements[0]["packet_session_id"] == "cs_other"
        assert len(_already_paid_existing_refund_logs(caplog, "cs_other")) == 1
        assert len(snapshot_client.entitlement_writes) == 1

        repeat = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": "cs_other", "analysis_id": aid},
        )
    assert repeat.status_code == 409, repeat.text
    assert repeat.json()["detail"] == recovered.json()["detail"]
    assert repeat.json().get("paid") is not True
    assert len(snapshot_client.entitlements) == 1
    assert snapshot_client.entitlements[0]["analysis_id"] == f"conflict:{aid}"
    assert len(_already_paid_existing_refund_logs(caplog, "cs_other")) == 1
    assert len(snapshot_client.entitlement_writes) == 1


def test_mark_false_loser_gets_conflict_receipt_not_a_grant(monkeypatch, caplog):
    """Two sessions read one unpaid full row. The loser's paid update matches nothing.

    ``mark_packet_snapshot_paid`` returns False. The loser is not granted: one
    conflict receipt, no normal entitlement, and confirm is the duplicate 409.
    """
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "analysis-mark-false-race"
    sellable = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        "marker": "RACE2025",
    }
    assert packet_payload_rows_match_counts(sellable) is True
    _seed_raw_history(aid, user, sellable)
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            aid, user, 2025, sellable,
            session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
        )],
    )
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    monkeypatch.setattr(
        main,
        "lookup_packet_session_entitlement",
        db.lookup_packet_session_entitlement,
    )
    loser_session = _stripe_object_session(
        id="cs_race_loser",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": aid,
            "user_id": user,
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: loser_session,
    )
    armed = {"open": True}
    original_execute = _YearScopedSnapshotQuery.execute

    def racing_execute(self):
        if (
            armed["open"]
            and self.op == "update"
            and self.rows is snapshot_client.rows
            and isinstance(self.payload, dict)
            and self.payload.get("packet_session_id") == "cs_race_loser"
        ):
            armed["open"] = False
            for row in snapshot_client.rows:
                row["paid_at"] = "2026-01-02T00:00:00+00:00"
                row["packet_session_id"] = "cs_race_winner"
                row["expires_at"] = None
        return original_execute(self)

    monkeypatch.setattr(_YearScopedSnapshotQuery, "execute", racing_execute)
    with caplog.at_level(logging.ERROR):
        confirm = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": "cs_race_loser", "analysis_id": aid},
        )
        repeat = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": "cs_race_loser", "analysis_id": aid},
        )
    assert armed["open"] is False
    assert confirm.status_code == 409, confirm.text
    assert confirm.json().get("paid") is not True
    assert confirm.json()["detail"] == main.PACKET_SAME_YEAR_DUPLICATE_DETAIL
    assert repeat.status_code == 409, repeat.text
    assert repeat.json().get("paid") is not True
    assert repeat.json()["detail"] == (
        "This tax year is already paid. This extra charge was recorded for a refund. "
        "Download your existing packet."
    )
    assert snapshot_client.rows[0]["packet_session_id"] == "cs_race_winner"
    assert snapshot_client.rows[0]["paid_at"] == "2026-01-02T00:00:00+00:00"
    assert packet_payload_rows_match_counts(snapshot_client.rows[0]["packet_payload"]) is True
    normal = [
        row for row in snapshot_client.entitlements
        if not str(row.get("analysis_id") or "").startswith("conflict:")
    ]
    receipts = [
        row for row in snapshot_client.entitlements
        if str(row.get("analysis_id") or "").startswith("conflict:")
    ]
    assert normal == []
    assert len(receipts) == 1
    assert receipts[0]["analysis_id"] == f"conflict:{aid}"
    assert receipts[0]["packet_session_id"] == "cs_race_loser"
    assert receipts[0]["user_id"] == user
    assert receipts[0]["tax_year"] == 2025
    error_lines = [
        record.message
        for record in caplog.records
        if record.levelno >= logging.ERROR and "cs_race_loser" in record.message
    ]
    assert len(error_lines) == 1
    assert "PACKET_GRANT_SAME_YEAR_DUPLICATE" in error_lines[0]


def test_truthy_mark_still_refuses_a_row_owned_by_another_session(monkeypatch, caplog):
    """A truthy mark is not a grant when the paid full row belongs to another cs_.

    The final re-read classifies the owner. The loser ends with a conflict
    receipt, not a normal entitlement, and confirm does not report success.
    """
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "analysis-truthy-mark-other-owner"
    sellable = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        "marker": "OTHEROWNER",
    }
    assert packet_payload_rows_match_counts(sellable) is True
    _seed_raw_history(aid, user, sellable)
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            aid, user, 2025, sellable,
            session_id="cs_owner", paid_at="2026-01-01T00:00:00+00:00",
        )],
    )
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    monkeypatch.setattr(
        main,
        "lookup_packet_session_entitlement",
        db.lookup_packet_session_entitlement,
    )
    monkeypatch.setattr(main, "mark_packet_snapshot_paid", lambda *_args, **_kwargs: True)
    loser_session = _stripe_object_session(
        id="cs_truthy_loser",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": aid,
            "user_id": user,
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: loser_session,
    )
    with caplog.at_level(logging.ERROR):
        granted = main._persist_packet_grant(loser_session, aid, user)
        confirm = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": "cs_truthy_loser", "analysis_id": aid},
        )
    assert granted == main.PACKET_GRANT_ALREADY_PAID_EXISTING
    assert confirm.status_code == 409, confirm.text
    assert confirm.json().get("paid") is not True
    assert confirm.json()["detail"] == main.PACKET_ALREADY_PAID_EXISTING_DETAIL
    assert snapshot_client.rows[0]["packet_session_id"] == "cs_owner"
    assert len(snapshot_client.entitlements) == 1
    assert snapshot_client.entitlements[0]["analysis_id"] == f"conflict:{aid}"
    assert snapshot_client.entitlements[0]["packet_session_id"] == "cs_truthy_loser"
    assert len(_already_paid_existing_refund_logs(caplog, "cs_truthy_loser")) == 1
    assert "PACKET_GRANT_SAME_YEAR_DUPLICATE" not in caplog.text


def test_other_session_owns_paid_snapshot():
    """A paid row owned by a different cs_ is the only positive owner match."""
    assert main._other_session_owns_paid_snapshot(None, "cs_a") is False
    assert main._other_session_owns_paid_snapshot(
        {"paid_at": None, "packet_session_id": "cs_b"},
        "cs_a",
    ) is False
    assert main._other_session_owns_paid_snapshot(
        {"paid_at": "t", "packet_session_id": "cs_a"},
        "cs_a",
    ) is False
    assert main._other_session_owns_paid_snapshot(
        {"paid_at": "t", "packet_session_id": "pi_b"},
        "cs_a",
    ) is False
    assert main._other_session_owns_paid_snapshot(
        {"paid_at": "t", "packet_session_id": "cs_b"},
        "cs_a",
    ) is True


def _paid_full_snapshot(aid, user, tax_year):
    return {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": tax_year,
        "packet_payload": {"analysis_id": aid, "marker": "full"},
        "packet_session_id": "cs_owner",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }


def test_sticky_paid_full_snapshot_uses_verified_wording():
    """A paid full snapshot for the metadata year uses the download sentence."""
    user = "test-user-123"
    aid = "analysis-sticky-paid-full"
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = _paid_full_snapshot(aid, user, 2025)
    assert main._sticky_conflict_receipt_detail(aid, user, 2025) == (
        main.PACKET_ALREADY_PAID_EXISTING_DETAIL
    )
    assert main._sticky_conflict_receipt_detail(aid, user, "2025") == (
        main.PACKET_ALREADY_PAID_EXISTING_DETAIL
    )
    assert main.PACKET_ALREADY_PAID_EXISTING_DETAIL == (
        "This tax year is already paid. This extra charge was recorded for a refund. "
        "Download your existing packet."
    )


def test_sticky_teaser_other_year_or_missing_uses_generic_detail():
    """A teaser, another year, and a real miss keep the does-not-grant sentence."""
    user = "test-user-123"
    aid = "analysis-sticky-generic"
    assert main._sticky_conflict_receipt_detail(aid, user, None) == (
        main.PACKET_CONFLICT_RECEIPT_DETAIL
    )
    assert main._sticky_conflict_receipt_detail(aid, user, "nope") == (
        main.PACKET_CONFLICT_RECEIPT_DETAIL
    )
    assert main._sticky_conflict_receipt_detail(aid, user, True) == (
        main.PACKET_CONFLICT_RECEIPT_DETAIL
    )
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = _paid_full_snapshot(aid, user, 2025)
    _FAKE_PACKET_SNAPSHOTS[(user, aid)]["paid_at"] = None
    assert main._sticky_conflict_receipt_detail(aid, user, "2025") == (
        main.PACKET_CONFLICT_RECEIPT_DETAIL
    )
    _FAKE_PACKET_SNAPSHOTS[(user, aid)]["paid_at"] = "2026-01-01T00:00:00+00:00"
    _FAKE_PACKET_SNAPSHOTS[(user, aid)]["packet_payload"] = {
        "lot_match_report": {"matched_count": 1, "matched": []},
    }
    assert main._sticky_conflict_receipt_detail(aid, user, 2025) == (
        main.PACKET_CONFLICT_RECEIPT_DETAIL
    )
    assert main._sticky_conflict_receipt_detail(aid, user, 2024) == (
        main.PACKET_CONFLICT_RECEIPT_DETAIL
    )
    del _FAKE_PACKET_SNAPSHOTS[(user, aid)]
    assert main._sticky_conflict_receipt_detail(aid, user, 2025) == (
        main.PACKET_CONFLICT_RECEIPT_DETAIL
    )


def test_sticky_snapshot_read_outage_is_retryable_503(monkeypatch):
    """A failed snapshot read is 503 from the grant, not the final 409."""
    assert repr(main.STICKY_RECEIPT_READ_OUTAGE) == "STICKY_RECEIPT_READ_OUTAGE"
    with pytest.raises(TypeError, match="identity, not truthiness"):
        bool(main.STICKY_RECEIPT_READ_OUTAGE)
    user = "test-user-123"
    aid = "analysis-sticky-outage"
    monkeypatch.setattr(
        main,
        "get_packet_snapshot",
        lambda *_args, **_kwargs: (None, False),
    )
    assert main._sticky_conflict_receipt_detail(aid, user, 2025) is (
        main.STICKY_RECEIPT_READ_OUTAGE
    )
    assert main._sticky_conflict_receipt_detail(aid, user, None) is (
        main.STICKY_RECEIPT_READ_OUTAGE
    )
    monkeypatch.setattr(
        main,
        "_persist_packet_grant",
        lambda *_args, **_kwargs: main.PACKET_GRANT_CONFLICT_RECEIPT,
    )
    session = _stripe_object_session(
        id="cs_sticky_outage",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": aid,
            "user_id": user,
            "tax_year": "2025",
        },
    )
    with pytest.raises(main.HTTPException) as raised:
        main._grant_packet_from_session(session, aid, user)
    assert raised.value.status_code == 503
    assert raised.value.detail == (
        "Could not verify the saved packet for this charge. Please retry."
    )
    assert raised.value.detail != main.PACKET_CONFLICT_RECEIPT_DETAIL
    assert raised.value.detail != main.PACKET_ALREADY_PAID_EXISTING_DETAIL
    assert raised.value.detail != main.PACKET_SAME_YEAR_DUPLICATE_DETAIL


def test_sticky_receipt_year_falls_back_when_metadata_omits_tax_year(monkeypatch):
    """No metadata year uses the snapshot year, then the entitlement year."""
    user = "test-user-123"
    aid = "analysis-sticky-year-fallback"
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = _paid_full_snapshot(aid, user, 2025)
    monkeypatch.setattr(
        main,
        "_persist_packet_grant",
        lambda *_args, **_kwargs: main.PACKET_GRANT_CONFLICT_RECEIPT,
    )
    session = _stripe_object_session(
        id="cs_sticky_no_year",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": aid,
            "user_id": user,
        },
    )
    with pytest.raises(main.HTTPException) as raised:
        main._grant_packet_from_session(session, aid, user)
    assert raised.value.status_code == 409
    assert raised.value.detail == main.PACKET_ALREADY_PAID_EXISTING_DETAIL

    _FAKE_PACKET_SNAPSHOTS[(user, aid)]["paid_at"] = None
    assert main._sticky_conflict_receipt_detail(aid, user, None) == (
        main.PACKET_CONFLICT_RECEIPT_DETAIL
    )
    _FAKE_PACKET_SNAPSHOTS[(user, aid)]["paid_at"] = "2026-01-01T00:00:00+00:00"
    _FAKE_PACKET_SNAPSHOTS[(user, aid)]["packet_payload"] = {
        "lot_match_report": {"matched_count": 1, "matched": []},
    }
    assert main._sticky_conflict_receipt_detail(aid, user, None) == (
        main.PACKET_CONFLICT_RECEIPT_DETAIL
    )

    calls = []

    def get_snapshot(analysis_id, user_id, client=None, *, tax_year=None):
        calls.append(tax_year)
        if tax_year is None:
            return None, True
        if tax_year == 2024:
            return _paid_full_snapshot(analysis_id, user_id, 2024), True
        return None, True

    monkeypatch.setattr(main, "get_packet_snapshot", get_snapshot)
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlements_for_analysis",
        lambda *_args, **_kwargs: (
            [
                {"tax_year": "nope"},
                "not-a-row",
                {"tax_year": 2024, "analysis_id": aid, "packet_session_id": "cs_owner"},
            ],
            True,
        ),
    )
    assert main._sticky_conflict_receipt_detail(aid, user, None) == (
        main.PACKET_ALREADY_PAID_EXISTING_DETAIL
    )
    assert calls == [None, 2024]

    monkeypatch.setattr(
        main,
        "lookup_packet_entitlements_for_analysis",
        lambda *_args, **_kwargs: (
            [{"tax_year": 2024}, {"tax_year": 2023}],
            True,
        ),
    )
    assert main._sticky_conflict_receipt_detail(aid, user, True) == (
        main.PACKET_CONFLICT_RECEIPT_DETAIL
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlements_for_analysis",
        lambda *_args, **_kwargs: ([{"tax_year": "nope"}, None], True),
    )
    assert main._sticky_conflict_receipt_detail(aid, user, "nope") == (
        main.PACKET_CONFLICT_RECEIPT_DETAIL
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlements_for_analysis",
        lambda *_args, **_kwargs: ([], False),
    )
    assert main._sticky_conflict_receipt_detail(aid, user, None) is (
        main.STICKY_RECEIPT_READ_OUTAGE
    )

    def scoped_outage(analysis_id, user_id, client=None, *, tax_year=None):
        if tax_year is None:
            return None, True
        return None, False

    monkeypatch.setattr(main, "get_packet_snapshot", scoped_outage)
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlements_for_analysis",
        lambda *_args, **_kwargs: ([{"tax_year": 2024}], True),
    )
    assert main._sticky_conflict_receipt_detail(aid, user, None) is (
        main.STICKY_RECEIPT_READ_OUTAGE
    )


class _RefundReceiptClient:
    """One entitlement row whose update and re-read can be scripted."""

    def __init__(self, row):
        self.row = None if row is None else dict(row)
        self.ops = []
        self.payload = None
        self.eqs = []
        self.update_eqs = []
        self._op = "select"
        self._eqs = []
        self.fail_update = False
        self.fail_reread = False
        self.lose_update_body = False
        self.lose_reread_body = False
        self.rewrite_created_at = None
        self.on_update = None

    def table(self, name):
        assert name == "year_close_packet_entitlements"
        self._op = "select"
        self._eqs = []
        return self

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, column, value):
        self._eqs.append((column, value))
        return self

    def limit(self, *_args):
        return self

    def update(self, row):
        self._op = "update"
        self.payload = dict(row)
        return self

    def execute(self):
        self.ops.append(self._op)
        self.eqs = list(self._eqs)
        if self._op == "update":
            self.update_eqs = list(self._eqs)
            if self.fail_update:
                raise RuntimeError("update down")
            matched = self.row is not None and all(
                self.row.get(column) == value for column, value in self._eqs
            )
            if self.on_update is not None:
                self.on_update(self)
            elif matched:
                self.row.update(self.payload)
            if self.rewrite_created_at is not None and isinstance(self.row, dict):
                self.row["created_at"] = self.rewrite_created_at(
                    self.row.get("created_at")
                )
            if self.lose_update_body:
                self.lose_update_body = False
                return SimpleNamespace(data=None)
            if not matched or not isinstance(self.row, dict):
                return SimpleNamespace(data=[])
            return SimpleNamespace(data=[dict(self.row)])
        if self.fail_reread and self.ops.count("select") > 1:
            raise RuntimeError("reread down")
        if self.lose_reread_body and self.ops.count("select") > 1:
            return SimpleNamespace(data=None)
        if self.row is None:
            return SimpleNamespace(data=[])
        return SimpleNamespace(data=[dict(self.row)])


def _normal_refund_row(analysis_id="aid", session_id="cs_lost"):
    return {
        "analysis_id": analysis_id,
        "user_id": "user",
        "tax_year": 2025,
        "packet_session_id": session_id,
        "created_at": "2020-01-01T00:00:00+00:00",
    }


def test_losing_session_refund_receipt_refuses_a_missing_client(monkeypatch, caplog):
    """No database client, a failed read, and a missed row are retryable."""
    assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_lost") is False
    assert main._store_losing_session_refund_receipt("", "user", 2025, "cs_lost") is False
    assert main._store_losing_session_refund_receipt("aid", "user", "nope", "cs_lost") is False

    class _BoomRead:
        def table(self, _name):
            return self

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, *_args):
            return self

        def limit(self, *_args):
            return self

        def execute(self):
            raise RuntimeError("read down")

    monkeypatch.setattr(db, "get_supabase", lambda: _BoomRead())
    with caplog.at_level(logging.ERROR):
        assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_lost") is False
    assert main.PACKET_GRANT_ALREADY_PAID_EXISTING not in caplog.text

    missing = _RefundReceiptClient(None)
    monkeypatch.setattr(db, "get_supabase", lambda: missing)
    assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_lost") is False
    assert missing.ops == ["select"]
    assert main.PACKET_GRANT_ALREADY_PAID_EXISTING not in caplog.text

    blank = _RefundReceiptClient({
        "analysis_id": "  ",
        "user_id": "user",
        "tax_year": 2025,
        "packet_session_id": "cs_lost",
    })
    monkeypatch.setattr(db, "get_supabase", lambda: blank)
    assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_lost") is False
    assert blank.ops == ["select"]
    assert main.PACKET_GRANT_ALREADY_PAID_EXISTING not in caplog.text

    missing_id = _RefundReceiptClient({
        "analysis_id": None,
        "user_id": "user",
        "tax_year": 2025,
        "packet_session_id": "cs_lost",
    })
    monkeypatch.setattr(db, "get_supabase", lambda: missing_id)
    assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_lost") is False
    assert missing_id.ops == ["select"]


def test_losing_session_refund_update_and_reread_failures_do_not_log(monkeypatch, caplog):
    """A failed conditional update or a lost re-read stores nothing and does not log."""
    failed = _RefundReceiptClient(_normal_refund_row())
    failed.fail_update = True
    monkeypatch.setattr(db, "get_supabase", lambda: failed)
    with caplog.at_level(logging.ERROR):
        assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_lost") is False
    assert failed.row["analysis_id"] == "aid"
    assert _already_paid_existing_refund_logs(caplog, "cs_lost") == []

    caplog.clear()
    unread = _RefundReceiptClient(_normal_refund_row())
    unread.lose_update_body = True
    unread.on_update = lambda client: None
    unread.fail_reread = True
    monkeypatch.setattr(db, "get_supabase", lambda: unread)
    with caplog.at_level(logging.ERROR):
        assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_lost") is False
    assert _already_paid_existing_refund_logs(caplog, "cs_lost") == []

    caplog.clear()
    lost_read = _RefundReceiptClient(_normal_refund_row())

    def drop_body(client):
        client.row = None

    lost_read.lose_update_body = True
    lost_read.on_update = drop_body
    monkeypatch.setattr(db, "get_supabase", lambda: lost_read)
    with caplog.at_level(logging.ERROR):
        assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_lost") is False
    assert _already_paid_existing_refund_logs(caplog, "cs_lost") == []

    caplog.clear()
    empty_reread = _RefundReceiptClient(_normal_refund_row())
    empty_reread.lose_update_body = True
    empty_reread.lose_reread_body = True
    monkeypatch.setattr(db, "get_supabase", lambda: empty_reread)
    with caplog.at_level(logging.ERROR):
        assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_lost") is False
    assert empty_reread.row["analysis_id"] == "conflict:aid"
    assert _already_paid_existing_refund_logs(caplog, "cs_lost") == []

    caplog.clear()
    returned = _RefundReceiptClient(_normal_refund_row(session_id="cs_returned"))
    returned.fail_reread = True
    monkeypatch.setattr(db, "get_supabase", lambda: returned)
    with caplog.at_level(logging.ERROR):
        assert main._store_losing_session_refund_receipt(
            "aid", "user", 2025, "cs_returned"
        ) is True
    assert returned.row["analysis_id"] == "conflict:aid"
    assert len(_already_paid_existing_refund_logs(caplog, "cs_returned")) == 1


def test_losing_session_refund_logs_once_when_upsert_body_is_lost(monkeypatch, caplog):
    """A lost update body still logs once when the re-read shows this claim.

    The retry sees the conflict row first and does not log again. A ``Z``
    suffix on the stored timestamp is the same claim.
    """
    client_db = _RefundReceiptClient(_normal_refund_row())
    client_db.lose_update_body = True
    monkeypatch.setattr(db, "get_supabase", lambda: client_db)
    with caplog.at_level(logging.ERROR):
        assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_lost") is True
        assert client_db.row["analysis_id"] == "conflict:aid"
        assert client_db.ops == ["select", "update", "select"]
        assert ("analysis_id", "aid") in client_db.update_eqs
        assert ("packet_session_id", "cs_lost") in client_db.update_eqs
        assert ("user_id", "user") in client_db.update_eqs
        assert ("tax_year", 2025) in client_db.update_eqs
        assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_lost") is True
    assert len(_already_paid_existing_refund_logs(caplog, "cs_lost")) == 1
    assert client_db.ops == ["select", "update", "select", "select"]

    caplog.clear()
    zulu = _RefundReceiptClient(_normal_refund_row(session_id="cs_zulu"))
    zulu.lose_update_body = True
    zulu.rewrite_created_at = lambda value: str(value).replace("+00:00", "Z")
    monkeypatch.setattr(db, "get_supabase", lambda: zulu)
    with caplog.at_level(logging.ERROR):
        assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_zulu") is True
        assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_zulu") is True
    assert len(_already_paid_existing_refund_logs(caplog, "cs_zulu")) == 1


def test_losing_session_refund_loser_reread_does_not_log(monkeypatch, caplog):
    """An empty update whose re-read is someone else's conflict does not log."""
    other = _RefundReceiptClient(_normal_refund_row())

    def other_claim(client):
        client.row["analysis_id"] = "conflict:aid"
        client.row["created_at"] = "2020-01-01T00:00:00+00:00"

    other.lose_update_body = True
    other.on_update = other_claim
    monkeypatch.setattr(db, "get_supabase", lambda: other)
    with caplog.at_level(logging.ERROR):
        assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_lost") is True
    assert other.row["created_at"] == "2020-01-01T00:00:00+00:00"
    assert _already_paid_existing_refund_logs(caplog, "cs_lost") == []

    caplog.clear()
    unparsed = _RefundReceiptClient(_normal_refund_row())

    def bad_claim(client):
        client.row["analysis_id"] = "conflict:aid"
        client.row["created_at"] = "not-a-timestamp"

    unparsed.lose_update_body = True
    unparsed.on_update = bad_claim
    monkeypatch.setattr(db, "get_supabase", lambda: unparsed)
    with caplog.at_level(logging.ERROR):
        assert main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_lost") is True
    assert _already_paid_existing_refund_logs(caplog, "cs_lost") == []


def test_concurrent_losing_session_refund_logs_once(monkeypatch, caplog):
    """Two overlapping callers transition one normal row and log one refund."""
    row = _normal_refund_row(session_id="cs_race")
    lock = threading.Lock()
    barrier = threading.Barrier(2)
    state = {"reads": 0}

    class _Racing:
        def table(self, _name):
            return _RacingQuery()

    class _RacingQuery:
        def __init__(self):
            self.op = "select"
            self.payload = None
            self.eqs = []

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, column, value):
            self.eqs.append((column, value))
            return self

        def limit(self, *_args):
            return self

        def update(self, payload):
            self.op = "update"
            self.payload = dict(payload)
            return self

        def execute(self):
            if self.op == "update":
                with lock:
                    if all(row.get(column) == value for column, value in self.eqs):
                        row.update(self.payload)
                        return SimpleNamespace(data=[dict(row)])
                    return SimpleNamespace(data=[])
            with lock:
                state["reads"] += 1
                count = state["reads"]
                snapshot = dict(row)
            if count <= 2:
                barrier.wait(timeout=5)
            return SimpleNamespace(data=[snapshot])

    monkeypatch.setattr(db, "get_supabase", lambda: _Racing())
    results = []
    errors = []

    def run():
        try:
            results.append(
                main._store_losing_session_refund_receipt("aid", "user", 2025, "cs_race")
            )
        except Exception as exc:
            errors.append(exc)

    with caplog.at_level(logging.ERROR):
        first = threading.Thread(target=run)
        second = threading.Thread(target=run)
        first.start()
        second.start()
        first.join(5)
        second.join(5)
    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert results == [True, True]
    assert row["analysis_id"] == "conflict:aid"
    assert len(_already_paid_existing_refund_logs(caplog, "cs_race")) == 1


def test_already_owned_own_paid_full_snapshot_confirms_paid_and_downloads_pdf(
    monkeypatch, caplog
):
    """This cs_ already owns the entitlement and its own paid full snapshot.

    The duplicate helper must return paid, not a refund. No conflict receipt
    is inserted. Confirm is paid. Download for this cs_ is a PDF.
    """
    user = "test-user-123"
    aid = "analysis-owned-own-paid"
    session_id = "cs_owned_full"
    source = {
        **SAMPLE_ANALYSIS,
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
    }
    sellable = build_packet_payload(source, analysis_id=aid)
    assert packet_payload_rows_match_counts(sellable) is True
    snapshot_client, session = _wire_owned_receipt(
        monkeypatch,
        aid=aid,
        user=user,
        session_id=session_id,
        tax_year=2025,
        rows=[_snapshot_row(
            aid, user, 2025, sellable,
            session_id=session_id, paid_at="2026-01-01T00:00:00+00:00",
        )],
        history_payload=source,
    )

    with caplog.at_level(logging.ERROR):
        classified = main._same_year_duplicate_grant(aid, user, 2025, session_id)
        granted = main._persist_packet_grant(session, aid, user)

    assert classified is True
    assert granted is True
    assert _conflict_analysis_ids(snapshot_client) == []
    assert len(snapshot_client.entitlements) == 1
    assert snapshot_client.entitlements[0]["analysis_id"] == aid
    assert snapshot_client.rows[0]["packet_session_id"] == session_id
    _assert_no_refund_copy(caplog.text)

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_id, "analysis_id": aid},
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["paid"] is True
    _assert_no_refund_copy(confirm.text)
    assert _conflict_analysis_ids(snapshot_client) == []

    downloaded = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": aid, "session_id": session_id},
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.headers["content-type"].startswith("application/pdf")
    assert downloaded.content.startswith(b"%PDF")


def test_already_owned_unpaid_and_counts_only_are_missing_source(monkeypatch, caplog):
    """An already-owned cs_ with an unusable own snapshot is missing source.

    Unpaid and counts-only rows do not insert a conflict receipt and do not
    use refund wording. Confirm is 409. Download for this cs_ is not a PDF.
    """
    user = "test-user-123"
    counts_only = {
        "analysis_id": "placeholder",
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        "lot_match_report": {
            "matched_count": 2,
            "gap_count": 0,
            "unmatched_count": 0,
            "matched": [],
            "gap": [],
            "unmatched": [],
        },
    }
    assert packet_payload_rows_match_counts(counts_only) is False

    unpaid_id = "analysis-owned-unpaid"
    unpaid_session = "cs_owned_unpaid"
    unpaid_payload = {**counts_only, "analysis_id": unpaid_id}
    unpaid_client, unpaid_stripe = _wire_owned_receipt(
        monkeypatch,
        aid=unpaid_id,
        user=user,
        session_id=unpaid_session,
        tax_year=2025,
        rows=[_snapshot_row(
            unpaid_id, user, 2025, unpaid_payload,
            session_id=unpaid_session, paid_at=None,
            expires_at="2099-01-01T00:00:00+00:00",
        )],
        history_payload=unpaid_payload,
    )
    with caplog.at_level(logging.ERROR):
        unpaid_classified = main._same_year_duplicate_grant(
            unpaid_id, user, 2025, unpaid_session
        )
        unpaid_granted = main._persist_packet_grant(unpaid_stripe, unpaid_id, user)
    assert unpaid_classified == main.PACKET_GRANT_MISSING_SOURCE
    assert unpaid_granted == main.PACKET_GRANT_MISSING_SOURCE
    assert _conflict_analysis_ids(unpaid_client) == []
    assert unpaid_client.rows[0]["paid_at"] is None
    _assert_no_refund_copy(caplog.text)
    unpaid_confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": unpaid_session, "analysis_id": unpaid_id},
    )
    assert unpaid_confirm.status_code == 409, unpaid_confirm.text
    assert unpaid_confirm.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert unpaid_confirm.json().get("paid") is not True
    _assert_no_refund_copy(unpaid_confirm.text)
    unpaid_download = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": unpaid_id, "session_id": unpaid_session},
    )
    assert unpaid_download.status_code == 409, unpaid_download.text
    assert unpaid_download.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert not unpaid_download.content.startswith(b"%PDF")
    assert _conflict_analysis_ids(unpaid_client) == []

    caplog.clear()
    counts_id = "analysis-owned-counts-other"
    counts_session = "cs_owned_counts_other"
    counts_payload = {**counts_only, "analysis_id": counts_id}
    counts_client, counts_stripe = _wire_owned_receipt(
        monkeypatch,
        aid=counts_id,
        user=user,
        session_id=counts_session,
        tax_year=2025,
        rows=[_snapshot_row(
            counts_id, user, 2025, counts_payload,
            session_id="cs_owner", paid_at="2026-01-01T00:00:00+00:00",
        )],
        history_payload=counts_payload,
    )
    with caplog.at_level(logging.ERROR):
        counts_classified = main._same_year_duplicate_grant(
            counts_id, user, 2025, counts_session
        )
        counts_granted = main._persist_packet_grant(counts_stripe, counts_id, user)
    assert counts_classified == main.PACKET_GRANT_MISSING_SOURCE
    assert counts_granted == main.PACKET_GRANT_MISSING_SOURCE
    assert _conflict_analysis_ids(counts_client) == []
    assert counts_client.rows[0]["packet_session_id"] == "cs_owner"
    assert counts_client.rows[0]["packet_payload"] == counts_payload
    _assert_no_refund_copy(caplog.text)
    counts_confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": counts_session, "analysis_id": counts_id},
    )
    assert counts_confirm.status_code == 409, counts_confirm.text
    assert counts_confirm.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    _assert_no_refund_copy(counts_confirm.text)
    counts_download = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": counts_id, "session_id": counts_session},
    )
    assert counts_download.status_code == 403, counts_download.text
    assert not counts_download.content.startswith(b"%PDF")
    assert _conflict_analysis_ids(counts_client) == []
    assert counts_client.entitlements[0]["analysis_id"] == counts_id


def test_genuine_different_session_duplicate_inserts_receipt_and_refund_copy(
    monkeypatch, caplog
):
    """A new cs_ against another session's paid year inserts one conflict receipt.

    The grant is the same-year duplicate sentinel, the refund ERROR is logged,
    and confirm uses the refund sentence. Download for this cs_ is not a PDF.
    """
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "analysis-genuine-duplicate"
    session_id = "cs_new_charge"
    payload = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        "marker": "OWNER-PAID",
    }
    assert packet_payload_rows_match_counts(payload) is True
    _seed_raw_history(aid, user, payload)
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            aid, user, 2025, payload,
            session_id="cs_owner", paid_at="2026-01-01T00:00:00+00:00",
        )],
    )
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    session = _stripe_object_session(
        id=session_id,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": aid,
            "user_id": user,
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )

    with caplog.at_level(logging.ERROR):
        granted = main._persist_packet_grant(session, aid, user)
        confirm = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": session_id, "analysis_id": aid},
        )

    assert granted == main.PACKET_GRANT_SAME_YEAR_DUPLICATE
    receipts = [
        row for row in snapshot_client.entitlements
        if str(row.get("analysis_id") or "").startswith("conflict:")
    ]
    assert len(receipts) == 1
    assert receipts[0]["analysis_id"] == f"conflict:{aid}"
    assert receipts[0]["packet_session_id"] == session_id
    assert "PACKET_GRANT_SAME_YEAR_DUPLICATE" in caplog.text
    assert session_id in caplog.text
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == main.PACKET_SAME_YEAR_DUPLICATE_DETAIL
    assert "recorded for a refund" in confirm.text
    assert confirm.json().get("paid") is not True
    assert snapshot_client.rows[0]["packet_session_id"] == "cs_owner"
    assert len(receipts) == 1

    downloaded = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": aid, "session_id": session_id},
    )
    assert downloaded.status_code == 403, downloaded.text
    assert not downloaded.content.startswith(b"%PDF")
    assert snapshot_client.rows[0]["packet_session_id"] == "cs_owner"


def test_same_year_second_payment_on_a_different_run_is_duplicate(monkeypatch, caplog):
    """S1 paid on run A, then S2 settles on run B in that same tax year.

    A paid grant on another analysis is not visible to ``mark_packet_snapshot_paid``.
    S2 must be the duplicate result: one ``conflict:`` receipt, no normal
    receipt for B, and the refund log. Confirm uses the duplicate sentence.
    Run B stays unpaid.
    """
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    year = 2025
    run_a = "analysis-run-a"
    run_b = "analysis-run-b"
    session_a = "cs_run_a"
    session_b = "cs_run_b"
    payload_a = {
        "analysis_id": run_a,
        "analysis_tax_year": year,
        "tax_profile": {"tax_year": year, "filing_status": "single"},
        "marker": "RUN-A",
    }
    payload_b = {
        "analysis_id": run_b,
        "analysis_tax_year": year,
        "tax_profile": {"tax_year": year, "filing_status": "single"},
        "marker": "RUN-B",
    }
    assert packet_payload_rows_match_counts(payload_a) is True
    assert packet_payload_rows_match_counts(payload_b) is True
    _seed_raw_history(run_a, user, payload_a)
    _seed_raw_history(run_b, user, payload_b)
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [
            _snapshot_row(
                run_a, user, year, payload_a,
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                run_b, user, year, payload_b,
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
        ],
    )
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        db.lookup_packet_grant_for_tax_year,
    )
    session_s1 = _stripe_object_session(
        id=session_a,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": run_a,
            "user_id": user,
            "tax_year": str(year),
        },
    )
    session_s2 = _stripe_object_session(
        id=session_b,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": run_b,
            "user_id": user,
            "tax_year": str(year),
        },
    )

    with caplog.at_level(logging.ERROR):
        granted_a = main._persist_packet_grant(session_s1, run_a, user)
        granted_b = main._persist_packet_grant(session_s2, run_b, user)
        refund_lines = [
            record.message
            for record in caplog.records
            if record.levelno >= logging.ERROR
            and "PACKET_GRANT_SAME_YEAR_DUPLICATE" in record.message
        ]

    assert granted_a is True
    assert granted_b == main.PACKET_GRANT_SAME_YEAR_DUPLICATE
    row_a = next(row for row in snapshot_client.rows if row["analysis_id"] == run_a)
    row_b = next(row for row in snapshot_client.rows if row["analysis_id"] == run_b)
    assert row_a["paid_at"]
    assert row_a["packet_session_id"] == session_a
    assert row_b["paid_at"] is None
    assert row_b["packet_session_id"] is None
    normal_receipts = [
        row for row in snapshot_client.entitlements
        if not str(row.get("analysis_id") or "").startswith("conflict:")
    ]
    conflict_receipts = [
        row for row in snapshot_client.entitlements
        if str(row.get("analysis_id") or "").startswith("conflict:")
    ]
    assert normal_receipts == [{
        "analysis_id": run_a,
        "user_id": user,
        "tax_year": year,
        "packet_session_id": session_a,
        "created_at": normal_receipts[0]["created_at"],
    }]
    assert len(conflict_receipts) == 1
    assert conflict_receipts[0]["analysis_id"] == f"conflict:{run_b}"
    assert conflict_receipts[0]["packet_session_id"] == session_b
    assert conflict_receipts[0]["tax_year"] == year
    assert not any(row.get("analysis_id") == run_b for row in snapshot_client.entitlements)
    assert len(refund_lines) == 1
    assert session_b in refund_lines[0]
    assert run_b in refund_lines[0]

    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session_s2,
    )
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_b, "analysis_id": run_b},
    )
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == main.PACKET_SAME_YEAR_DUPLICATE_DETAIL
    assert "recorded for a refund" in confirm.text
    assert confirm.json().get("paid") is not True
    assert row_b["paid_at"] is None
    assert row_b["packet_session_id"] is None
    assert len([
        row for row in snapshot_client.entitlements
        if str(row.get("analysis_id") or "").startswith("conflict:")
    ]) == 1
    assert not any(row.get("analysis_id") == run_b for row in snapshot_client.entitlements)

    downloaded = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": run_b, "session_id": session_b},
    )
    assert downloaded.status_code == 403, downloaded.text
    assert not downloaded.content.startswith(b"%PDF")


def test_same_year_unique_violation_on_insert_is_duplicate(monkeypatch, caplog):
    """The year claim loses on insert after the read-before-write check missed.

    S1 already holds the year. S2's lookups miss, so mark stamps run B, then
    the entitlement insert raises the partial unique index. S2 must end as
    the duplicate: the stamp is cleared, one conflict receipt, one refund
    log, confirm 409, and B stays unpaid. A's receipt is untouched.
    """
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    year = 2025
    run_a = "analysis-run-a"
    run_b = "analysis-run-b"
    session_a = "cs_run_a"
    session_b = "cs_run_b"
    payload_a = {
        "analysis_id": run_a,
        "analysis_tax_year": year,
        "tax_profile": {"tax_year": year, "filing_status": "single"},
        "marker": "RUN-A",
    }
    payload_b = {
        "analysis_id": run_b,
        "analysis_tax_year": year,
        "tax_profile": {"tax_year": year, "filing_status": "single"},
        "marker": "RUN-B",
    }
    assert packet_payload_rows_match_counts(payload_b) is True
    _seed_raw_history(run_a, user, payload_a)
    _seed_raw_history(run_b, user, payload_b)
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [
            _snapshot_row(
                run_a, user, year, payload_a,
                session_id=session_a, paid_at="2026-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                run_b, user, year, payload_b,
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
        ],
    )
    snapshot_client.entitlements.append({
        "analysis_id": run_a,
        "user_id": user,
        "tax_year": year,
        "packet_session_id": session_a,
        "created_at": "2026-01-01T00:00:00+00:00",
    })
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    monkeypatch.setattr(
        main, "release_packet_snapshot_paid_stamp", db.release_packet_snapshot_paid_stamp
    )
    # The race window: both lookups miss, then the insert hits the index.
    miss = {"on": True}

    def _grant_lookup(*args, **kwargs):
        if miss["on"]:
            return None, True
        return db.lookup_packet_grant_for_tax_year(*args, **kwargs)

    def _entitlement_lookup(*args, **kwargs):
        if miss["on"]:
            return None, True
        return db.lookup_packet_entitlement_for_tax_year(*args, **kwargs)

    monkeypatch.setattr(main, "lookup_packet_grant_for_tax_year", _grant_lookup)
    monkeypatch.setattr(
        main, "lookup_packet_entitlement_for_tax_year", _entitlement_lookup
    )
    original_execute = _YearScopedSnapshotQuery.execute

    def _claim_execute(self):
        if (
            self.op == "insert"
            and self.rows is snapshot_client.entitlements
            and isinstance(self.payload, dict)
            and not str(self.payload.get("analysis_id") or "").startswith("conflict:")
        ):
            for row in snapshot_client.entitlements:
                if (
                    row.get("user_id") == self.payload.get("user_id")
                    and row.get("tax_year") == self.payload.get("tax_year")
                    and not str(row.get("analysis_id") or "").startswith("conflict:")
                    and row.get("packet_session_id") != self.payload.get("packet_session_id")
                ):
                    error = Exception(
                        "duplicate key value violates unique constraint "
                        '"idx_packet_entitlements_one_nonconflict_per_year"'
                    )
                    error.code = "23505"
                    raise error
        return original_execute(self)

    monkeypatch.setattr(_YearScopedSnapshotQuery, "execute", _claim_execute)
    session_s2 = _stripe_object_session(
        id=session_b,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": run_b,
            "user_id": user,
            "tax_year": str(year),
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session_s2,
    )
    with caplog.at_level(logging.ERROR):
        granted_b = main._persist_packet_grant(session_s2, run_b, user)
        row_b = next(row for row in snapshot_client.rows if row["analysis_id"] == run_b)
        assert row_b["paid_at"] is None
        assert row_b["packet_session_id"] is None
        miss["on"] = False
        confirm = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": session_b, "analysis_id": run_b},
        )
        refund_lines = [
            record.message
            for record in caplog.records
            if record.levelno >= logging.ERROR
            and "PACKET_GRANT_SAME_YEAR_DUPLICATE" in record.message
        ]

    assert granted_b == main.PACKET_GRANT_SAME_YEAR_DUPLICATE
    assert row_b["paid_at"] is None
    assert row_b["packet_session_id"] is None
    normal_receipts = [
        row for row in snapshot_client.entitlements
        if not str(row.get("analysis_id") or "").startswith("conflict:")
    ]
    conflict_receipts = [
        row for row in snapshot_client.entitlements
        if str(row.get("analysis_id") or "").startswith("conflict:")
    ]
    assert [row["analysis_id"] for row in normal_receipts] == [run_a]
    assert [row["packet_session_id"] for row in normal_receipts] == [session_a]
    assert len(conflict_receipts) == 1
    assert conflict_receipts[0]["analysis_id"] == f"conflict:{run_b}"
    assert conflict_receipts[0]["packet_session_id"] == session_b
    assert len(refund_lines) == 1
    assert session_b in refund_lines[0]
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == main.PACKET_SAME_YEAR_DUPLICATE_DETAIL
    assert confirm.json().get("paid") is not True
    row_a = next(row for row in snapshot_client.rows if row["analysis_id"] == run_a)
    assert row_a["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert row_a["packet_session_id"] == session_a
    assert row_b["paid_at"] is None
    assert row_b["packet_session_id"] is None


def _bind_real_year_holders(monkeypatch):
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        db.lookup_packet_grant_for_tax_year,
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlement_for_tax_year",
        db.lookup_packet_entitlement_for_tax_year,
    )


def _refund_log_lines(caplog):
    return [
        record.message
        for record in caplog.records
        if record.levelno >= logging.ERROR
        and "PACKET_GRANT_SAME_YEAR_DUPLICATE" in record.message
    ]


def test_same_year_missing_source_on_a_different_run_is_duplicate(monkeypatch, caplog):
    """S2 has no snapshot and no memory after S1 paid run A.

    The missing-source branch must not insert a normal receipt for B.
    """
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    year = 2025
    run_a = "analysis-run-a"
    run_b = "analysis-run-b"
    session_a = "cs_run_a"
    session_b = "cs_run_b"
    payload_a = {
        "analysis_id": run_a,
        "analysis_tax_year": year,
        "tax_profile": {"tax_year": year, "filing_status": "single"},
        "marker": "RUN-A",
    }
    payload_b = {
        "analysis_id": run_b,
        "analysis_tax_year": year,
        "tax_profile": {"tax_year": year, "filing_status": "single"},
        "marker": "RUN-B",
    }
    _seed_raw_history(run_a, user, payload_a)
    _seed_raw_history(run_b, user, payload_b)
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [
            _snapshot_row(
                run_a, user, year, payload_a,
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                run_b, user, year, payload_b,
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
        ],
    )
    _bind_real_year_holders(monkeypatch)
    original_get_payload = main.get_payload

    def _payload(analysis_id):
        if analysis_id == run_b:
            return None
        return original_get_payload(analysis_id)

    monkeypatch.setattr(main, "get_payload", _payload)
    session_s1 = _stripe_object_session(
        id=session_a,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": run_a,
            "user_id": user,
            "tax_year": str(year),
        },
    )
    session_s2 = _stripe_object_session(
        id=session_b,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": run_b,
            "user_id": user,
            "tax_year": str(year),
        },
    )
    assert main._persist_packet_grant(session_s1, run_a, user) is True
    snapshot_client.rows[:] = [
        row for row in snapshot_client.rows if row["analysis_id"] != run_b
    ]
    assert main.get_payload(run_b) is None

    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session_s2,
    )
    with caplog.at_level(logging.ERROR):
        granted_b = main._persist_packet_grant(session_s2, run_b, user)
        confirm = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": session_b, "analysis_id": run_b},
        )
        refund_lines = _refund_log_lines(caplog)

    assert granted_b == main.PACKET_GRANT_SAME_YEAR_DUPLICATE
    assert not any(row["analysis_id"] == run_b for row in snapshot_client.rows)
    normal_for_b = [
        row for row in snapshot_client.entitlements
        if row.get("analysis_id") == run_b
    ]
    conflict_receipts = [
        row for row in snapshot_client.entitlements
        if str(row.get("analysis_id") or "").startswith("conflict:")
    ]
    assert normal_for_b == []
    assert len(conflict_receipts) == 1
    assert conflict_receipts[0]["analysis_id"] == f"conflict:{run_b}"
    assert conflict_receipts[0]["packet_session_id"] == session_b
    assert len(refund_lines) == 1
    assert session_b in refund_lines[0]
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == main.PACKET_SAME_YEAR_DUPLICATE_DETAIL
    assert confirm.json().get("paid") is not True
    assert not any(row["analysis_id"] == run_b for row in snapshot_client.rows)
    row_a = next(row for row in snapshot_client.rows if row["analysis_id"] == run_a)
    assert row_a["paid_at"]
    assert row_a["packet_session_id"] == session_a


def test_same_year_receipt_only_grant_blocks_a_different_run(monkeypatch, caplog):
    """S1 is a receipt with no snapshot and no memory. S2 must not grant run B."""
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    year = 2025
    run_a = "analysis-run-a"
    run_b = "analysis-run-b"
    session_a = "cs_run_a"
    session_b = "cs_run_b"
    payload_b = {
        "analysis_id": run_b,
        "analysis_tax_year": year,
        "tax_profile": {"tax_year": year, "filing_status": "single"},
        "marker": "RUN-B",
    }
    assert packet_payload_rows_match_counts(payload_b) is True
    _seed_raw_history(run_b, user, payload_b)
    assert run_a not in PACKET_STORE
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [
            _snapshot_row(
                run_b, user, year, payload_b,
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
        ],
    )
    snapshot_client.entitlements.append({
        "analysis_id": run_a,
        "user_id": user,
        "tax_year": year,
        "packet_session_id": session_a,
        "created_at": "2026-01-01T00:00:00+00:00",
    })
    _bind_real_year_holders(monkeypatch)
    assert db.lookup_packet_grant_for_tax_year(user, year) == (None, True)
    receipt, receipt_ok = db.lookup_packet_entitlement_for_tax_year(user, year)
    assert receipt_ok is True
    assert receipt["analysis_id"] == run_a
    assert receipt["packet_session_id"] == session_a
    session_s2 = _stripe_object_session(
        id=session_b,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": run_b,
            "user_id": user,
            "tax_year": str(year),
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session_s2,
    )
    with caplog.at_level(logging.ERROR):
        granted_b = main._persist_packet_grant(session_s2, run_b, user)
        confirm = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": session_b, "analysis_id": run_b},
        )
        refund_lines = _refund_log_lines(caplog)

    assert granted_b == main.PACKET_GRANT_SAME_YEAR_DUPLICATE
    row_b = next(row for row in snapshot_client.rows if row["analysis_id"] == run_b)
    assert row_b["paid_at"] is None
    assert row_b["packet_session_id"] is None
    normal_receipts = [
        row for row in snapshot_client.entitlements
        if not str(row.get("analysis_id") or "").startswith("conflict:")
    ]
    conflict_receipts = [
        row for row in snapshot_client.entitlements
        if str(row.get("analysis_id") or "").startswith("conflict:")
    ]
    assert [row["analysis_id"] for row in normal_receipts] == [run_a]
    assert [row["packet_session_id"] for row in normal_receipts] == [session_a]
    assert len(conflict_receipts) == 1
    assert conflict_receipts[0]["analysis_id"] == f"conflict:{run_b}"
    assert conflict_receipts[0]["packet_session_id"] == session_b
    assert not any(row.get("analysis_id") == run_b for row in normal_receipts)
    assert len(refund_lines) == 1
    assert session_b in refund_lines[0]
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == main.PACKET_SAME_YEAR_DUPLICATE_DETAIL
    assert confirm.json().get("paid") is not True
    assert row_b["paid_at"] is None
    assert row_b["packet_session_id"] is None


def test_download_rejects_unpaid_snapshot_despite_memory_paid_flag(monkeypatch):
    """An unpaid year-scoped row plus a sticky paid flag is 403 and does not grant."""
    _test_stripe_env(monkeypatch)
    aid = "analysis-unpaid-2025"
    user = "test-user-123"
    unpaid_payload = {
        "analysis_id": aid,
        "marker": "UNPAID-LOTS",
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
    }
    snapshot_client = _use_ilike_snapshot_client(
        monkeypatch,
        [{
            "analysis_id": aid,
            "user_id": user,
            "tax_year": 2025,
            "packet_payload": unpaid_payload,
            "packet_session_id": None,
            "paid_at": None,
            "expires_at": "2099-01-01T00:00:00+00:00",
        }],
    )
    analysis = {
        **SAMPLE_ANALYSIS,
        "analysis_id": aid,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
    }
    remember_analysis(aid, user, analysis)
    mark_paid(aid, "cs_unpaid_year", user_id=user)
    assert PACKET_STORE[aid]["paid"] is True
    paid_session = _stripe_object_session(
        id="cs_unpaid_year",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": aid,
            "user_id": user,
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )
    _forbid_download_writes(monkeypatch)
    original = deepcopy(snapshot_client.rows[0])

    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": aid,
            "session_id": "cs_unpaid_year",
            "analysis": analysis,
        },
    )

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "Year-close packet download requires payment."
    assert not response.content.startswith(b"%PDF")
    assert b"UNPAID-LOTS" not in response.content
    assert snapshot_client.rows[0] == original
    assert _FAKE_PACKET_ENTITLEMENTS == {}
    assert PACKET_STORE[aid]["paid"] is True


def test_save_packet_snapshot_rejects_paid_other_spelling_other_year(monkeypatch):
    """Pay 2025 first. A later 2026 save or checkout cannot open a second row."""
    upper = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
    lower = upper.lower()
    user = "test-user-123"
    snapshot_client = _YearScopedSnapshotClient([])

    saved = db.save_packet_snapshot(
        upper,
        user,
        2025,
        {"marker": "draft-A"},
        client=snapshot_client,
    )
    assert saved["analysis_id"] == lower
    assert len(snapshot_client.rows) == 1
    assert snapshot_client.rows[0]["analysis_id"] == lower
    assert snapshot_client.rows[0]["tax_year"] == 2025
    assert snapshot_client.rows[0]["paid_at"] is None

    assert db.mark_packet_snapshot_paid(
        upper, user, 2025, "cs_paid_A", client=snapshot_client
    ) is True
    assert len(snapshot_client.rows) == 1
    assert snapshot_client.rows[0]["analysis_id"] == lower
    assert snapshot_client.rows[0]["tax_year"] == 2025
    assert snapshot_client.rows[0]["paid_at"]
    assert snapshot_client.rows[0]["packet_session_id"] == "cs_paid_A"
    assert snapshot_client.rows[0]["packet_payload"] == {"marker": "draft-A"}

    with pytest.raises(db.PacketSnapshotYearConflict) as raised:
        db.save_packet_snapshot(
            lower,
            user,
            2026,
            {"marker": "new-B"},
            client=snapshot_client,
        )
    assert raised.value.stored_tax_year == 2025
    assert raised.value.requested_tax_year == 2026
    assert len(snapshot_client.rows) == 1
    assert snapshot_client.rows[0]["tax_year"] == 2025
    assert snapshot_client.rows[0]["paid_at"]
    assert snapshot_client.rows[0]["packet_payload"] == {"marker": "draft-A"}

    _test_stripe_env(monkeypatch)
    http_client = _wire_real_snapshot_client(monkeypatch, [])
    db.save_packet_snapshot(
        upper, user, 2025, {"marker": "draft-A"}, client=http_client
    )
    assert db.mark_packet_snapshot_paid(
        upper, user, 2025, "cs_paid_A", client=http_client
    ) is True
    year_2026 = {
        **SAMPLE_ANALYSIS,
        "analysis_id": lower,
        "analysis_tax_year": 2026,
        "tax_profile": {"tax_year": 2026, "filing_status": "single"},
    }
    remember_analysis(lower, user, year_2026)
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs) or FakeCheckoutSession(**kwargs),
    )
    blocked = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": upper, "analysis": year_2026},
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"] == _PAID_OTHER_YEAR_DETAIL
    assert created == []
    assert len(http_client.rows) == 1
    assert http_client.rows[0]["analysis_id"] == lower
    assert http_client.rows[0]["tax_year"] == 2025
    assert http_client.rows[0]["paid_at"]
    assert http_client.rows[0]["packet_session_id"] == "cs_paid_A"


def test_unpaid_upper_reyear_then_pay_leaves_one_paid_year(monkeypatch):
    """Jordan's order: unpaid upper 2025, save lower 2026, pay 2025, block 2026.

    The unpaid re-year runs before payment, so the safety property is one
    primary-key row and at most one paid year, not a frozen 2025 draft.
    """
    _test_stripe_env(monkeypatch)
    upper = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
    lower = upper.lower()
    user = "test-user-123"
    snapshot_client = _wire_real_snapshot_client(monkeypatch, [])
    year_2025 = {
        **SAMPLE_ANALYSIS,
        "analysis_id": lower,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
    }
    remember_analysis(lower, user, year_2025)

    first = db.save_packet_snapshot(
        upper, user, 2025, {"marker": "draft-A"}, client=snapshot_client
    )
    assert first["analysis_id"] == lower
    assert len(snapshot_client.rows) == 1
    assert snapshot_client.rows[0]["tax_year"] == 2025
    assert snapshot_client.rows[0]["paid_at"] is None

    second = db.save_packet_snapshot(
        lower, user, 2026, {"marker": "draft-B"}, client=snapshot_client
    )
    assert second["analysis_id"] == lower
    assert len(snapshot_client.rows) == 1
    assert snapshot_client.rows[0]["tax_year"] == 2026
    assert snapshot_client.rows[0]["paid_at"] is None

    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs) or FakeCheckoutSession(**kwargs),
    )
    pay = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": upper, "analysis": year_2025},
    )
    assert pay.status_code == 200, pay.text
    assert len(created) == 1
    assert len(snapshot_client.rows) == 1
    assert snapshot_client.rows[0]["tax_year"] == 2025
    assert db.mark_packet_snapshot_paid(
        upper, user, 2025, "cs_paid_A", client=snapshot_client
    ) is True
    assert snapshot_client.rows[0]["paid_at"]
    assert snapshot_client.rows[0]["tax_year"] == 2025

    with pytest.raises(db.PacketSnapshotYearConflict):
        db.save_packet_snapshot(
            lower, user, 2026, {"marker": "new-B"}, client=snapshot_client
        )
    year_2026 = {
        **year_2025,
        "analysis_tax_year": 2026,
        "tax_profile": {"tax_year": 2026, "filing_status": "single"},
    }
    blocked = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": lower, "analysis": year_2026},
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"] == _PAID_OTHER_YEAR_DETAIL
    assert len(created) == 1
    paid_years = {
        int(row["tax_year"]) for row in snapshot_client.rows if row.get("paid_at")
    }
    assert len(snapshot_client.rows) == 1
    assert len(paid_years) == 1
    assert snapshot_client.rows[0]["analysis_id"] == lower


def test_download_serves_pdf_when_stripe_outage_has_matching_paid_session(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-durable-proof"
    user = "test-user-123"
    payload = build_packet_payload(SAMPLE_ANALYSIS, analysis_id=analysis_id)
    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": payload,
        "packet_session_id": "cs_durable_match",
        "paid_at": "2026-09-30T00:00:00+00:00",
    }
    calls = {"n": 0}

    def retrieve(*_args, **_kwargs):
        calls["n"] += 1
        raise main.stripe.StripeError("offline")

    monkeypatch.setattr(main.stripe.checkout.Session, "retrieve", retrieve)
    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id, "session_id": "cs_durable_match"},
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    assert response.content.startswith(b"%PDF")
    assert calls["n"] == 1


def test_download_stripe_outage_without_matching_paid_session_is_503(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-no-durable-proof"
    user = "test-user-123"
    payload = build_packet_payload(SAMPLE_ANALYSIS, analysis_id=analysis_id)
    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": payload,
        "packet_session_id": "cs_real_paid",
        "paid_at": "2026-09-30T00:00:00+00:00",
    }
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(main.stripe.StripeError("offline")),
    )
    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id, "session_id": "cs_not_this_buyer"},
    )
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == (
        "Could not verify the Checkout session. Please retry."
    )
    assert not response.content.startswith(b"%PDF")


def test_checkout_updates_existing_history_tax_year(monkeypatch):
    canonical = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    user = "test-user-123"
    record = {
        "id": "history-row",
        "user_id": user,
        "result": {
            "analysis_id": canonical,
            "analysis_tax_year": 2025,
            "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        },
    }
    patches = []

    def lookup(_analysis_id, _user_id):
        return record, True

    def patch(_analysis_id, _user_id, body):
        patches.append(dict(body))
        result = record["result"]
        result.update(body)
        return True

    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lookup)
    monkeypatch.setattr(main, "patch_analysis_result", patch)
    monkeypatch.setattr(main, "canonical_history_embedded_on_other_row", lambda *_args: False)

    with pytest.raises(db.PacketSnapshotYearConflict):
        main._ensure_packet_history_row(canonical, user, 2026)
    assert patches == []
    assert record["id"] == "history-row"
    assert record["result"]["analysis_tax_year"] == 2025
    assert record["result"]["tax_profile"]["tax_year"] == 2025
    assert record["result"]["tax_profile"]["filing_status"] == "single"

    assert main._ensure_packet_history_row(canonical, user, 2025) is True
    assert patches == []

    record["result"].pop("analysis_tax_year")
    record["result"]["tax_profile"].pop("tax_year")
    assert main._ensure_packet_history_row(canonical, user, 2026) is True
    assert patches == [{
        "analysis_tax_year": 2026,
        "tax_profile": {"tax_year": 2026, "filing_status": "single"},
    }]
    assert record["id"] == "history-row"

    record["result"]["analysis_id"] = canonical.upper()
    record["result"]["analysis_tax_year"] = 2026
    record["result"]["tax_profile"] = {"tax_year": 2026, "filing_status": "single"}
    patches.clear()
    assert main._ensure_packet_history_row(canonical, user, 2026) is True
    assert patches == [{"analysis_id": canonical}]
    assert record["result"]["tax_profile"]["filing_status"] == "single"

    record["result"]["analysis_id"] = canonical.upper()
    record["result"]["analysis_tax_year"] = 2025
    patches.clear()
    with pytest.raises(db.PacketSnapshotYearConflict):
        main._ensure_packet_history_row(canonical, user, 2026)
    assert patches == []
    assert record["result"]["analysis_id"] == canonical.upper()


def test_download_retrieves_checkout_session_once(monkeypatch):
    _test_stripe_env(monkeypatch)
    aid = "analysis-retrieve-once"
    user = "test-user-123"
    payload = build_packet_payload(
        {**SAMPLE_ANALYSIS, "analysis_id": aid},
        analysis_id=aid,
    )
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": payload,
        "packet_session_id": "cs_once",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }
    calls = {"n": 0}
    session = _stripe_object_session(
        id="cs_once",
        metadata={
            "analysis_id": aid,
            "user_id": user,
            "tax_year": "2025",
        },
    )

    def retrieve(*_args, **_kwargs):
        calls["n"] += 1
        return session

    monkeypatch.setattr(main.stripe.checkout.Session, "retrieve", retrieve)
    got = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": aid, "session_id": "cs_once"},
    )
    assert got.status_code == 200, got.text
    assert calls["n"] == 1

    calls["n"] = 0
    posted = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": aid,
            "session_id": "cs_once",
            "analysis": {**SAMPLE_ANALYSIS, "analysis_id": aid},
        },
    )
    assert posted.status_code == 200, posted.text
    assert calls["n"] == 1

    calls["n"] = 0
    bare = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": aid},
    )
    assert bare.status_code == 200, bare.text
    assert calls["n"] == 0


def test_readable_session_wrong_product_is_403_before_pdf(monkeypatch):
    """A paid row and a matching session id still 403 when Checkout is not the packet.

    Identity can pass on the paid snapshot, and the metadata year loads that
    row. The readable session fails the product check before a PDF is rendered.
    """
    _test_stripe_env(monkeypatch)
    aid = "analysis-session-product-mismatch"
    user = "test-user-123"
    payload = build_packet_payload(
        {**SAMPLE_ANALYSIS, "analysis_id": aid},
        analysis_id=aid,
    )
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": payload,
        "packet_session_id": "cs_wrong_product",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }
    session = _stripe_object_session(
        id="cs_wrong_product",
        metadata={
            "product": "tip",
            "analysis_id": aid,
            "user_id": user,
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )

    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": aid, "session_id": "cs_wrong_product"},
    )

    assert response.status_code == 403
    assert response.json()["detail"] == "Year-close packet download requires payment."
    assert not response.content.startswith(b"%PDF")
    row = _FAKE_PACKET_SNAPSHOTS[(user, aid)]
    assert row["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert row["packet_payload"] == payload


def test_legacy_webhook_uses_single_snapshot_year(monkeypatch, caplog):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    user = "test-user-123"
    canonical = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", _no_history_lookup)
    stored = canonical
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [{
            "analysis_id": stored,
            "user_id": user,
            "tax_year": 2024,
            "packet_payload": {"analysis_id": stored, "marker": "snap-2024"},
            "packet_session_id": None,
            "paid_at": None,
            "expires_at": "2099-01-01T00:00:00+00:00",
        }],
    )
    with caplog.at_level(logging.ERROR, logger="main"):
        webhook = _post_signed_webhook(
            _packet_checkout_event(
                analysis_id=canonical.upper(),
                user_id=user,
                event_id="evt_single_snapshot_year",
            )
        )
    assert webhook.status_code == 200, webhook.text
    assert webhook.json()["granted"] is True
    assert "PACKET_GRANT_YEAR_UNKNOWN" not in caplog.text
    assert len(snapshot_client.rows) == 1
    row = snapshot_client.rows[0]
    assert row["analysis_id"] == stored
    assert int(row["tax_year"]) == 2024
    assert row["paid_at"]
    assert row["packet_session_id"] == "cs_test_paid_1"
    entitlement = _FAKE_PACKET_ENTITLEMENTS[(user, 2024, "cs_test_paid_1")]
    assert entitlement["analysis_id"] == canonical


def test_legacy_webhook_unknown_year_is_retryable(monkeypatch, caplog):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    user = "test-user-123"
    analysis_id = "analysis-year-unknown"
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", _no_history_lookup)
    session = _stripe_object_session(
        id="cs_year_unknown_retry",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": user,
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )
    with caplog.at_level(logging.ERROR, logger="main"):
        webhook = _post_signed_webhook(
            _packet_checkout_event(
                analysis_id=analysis_id,
                user_id=user,
                event_id="evt_year_unknown_retry",
            )
        )
    assert webhook.status_code == 500, webhook.text
    assert webhook.json().get("granted") is not True
    unknown_logs = [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR and "PACKET_GRANT_YEAR_UNKNOWN" in record.message
    ]
    assert len(unknown_logs) == 1
    assert "cs_test_paid_1" in unknown_logs[0].message
    assert user in unknown_logs[0].message
    assert analysis_id in unknown_logs[0].message
    assert _FAKE_PACKET_ENTITLEMENTS == {}
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session.id, "analysis_id": analysis_id},
    )
    assert confirm.status_code == 409, confirm.text
    assert "PACKET_GRANT_YEAR_UNKNOWN" in confirm.json()["detail"]


def test_paid_grant_survives_history_miss_from_owned_private_snapshot(monkeypatch):
    _test_stripe_env(monkeypatch)
    remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: False)

    granted = main._persist_packet_grant(
        _packet_checkout_event()["data"]["object"],
        "analysis-sample-1",
        "test-user-123",
    )

    assert granted is True
    assert PACKET_STORE["analysis-sample-1"]["paid"] is True


def test_webhook_grants_live_mode_event_in_production(monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    monkeypatch.setenv("FRONTEND_URL", "https://www.optionstaxhub.com")
    monkeypatch.setattr(main, "FRONTEND_URL", "https://www.optionstaxhub.com")
    monkeypatch.setenv("RENDER_SERVICE_NAME", "options-tax-hub-server-prod")
    monkeypatch.delenv("STRIPE_FORCE_TEST_MODE", raising=False)
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: True)
    response = _post_signed_webhook(_packet_checkout_event(livemode=True))
    assert response.status_code == 200
    assert response.json()["granted"] is True
    assert PACKET_STORE["analysis-sample-1"]["user_id"] == "test-user-123"


def test_webhook_acknowledges_paid_session_without_owner_without_granting(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)

    response = _post_signed_webhook(_packet_checkout_event(user_id=""))

    assert response.status_code == 200
    assert response.json()["granted"] is False
    assert PACKET_STORE["analysis-sample-1"]["paid"] is False


def test_unpaid_completed_webhook_does_not_unlock_packet(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)
    response = _post_signed_webhook(_packet_checkout_event(payment_status="unpaid"))
    assert response.status_code == 200
    assert response.json()["granted"] is False
    assert client.get("/api/year-close-packet/download?analysis_id=analysis-sample-1").status_code == 403


def test_confirm_packet_analysis_when_client_analysis_id_missing(monkeypatch):
    """Success URL has packet_analysis; client analysis_id is optional / local-analysis."""
    _test_stripe_env(monkeypatch)
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: True)
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)

    paid_session = _stripe_object_session(
        id="cs_test_paid_packet_analysis",
        payment_status="paid",
        status="complete",
        amount_total=4900,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda session_id, **_kwargs: paid_session,
    )

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={
            "session_id": "cs_test_paid_packet_analysis",
            "packet_analysis": "analysis-sample-1",
            "analysis": SAMPLE_ANALYSIS,
        },
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["paid"] is True
    assert confirm.json()["analysis_id"] == "analysis-sample-1"

    paid = client.get(
        "/api/year-close-packet/download",
        params={
            "analysis_id": "analysis-sample-1",
            "session_id": "cs_test_paid_packet_analysis",
        },
    )
    assert paid.status_code == 200
    assert "year-close-packet.pdf" in paid.headers.get("content-disposition", "")


def test_confirm_uses_session_analysis_id_when_client_sends_local_analysis(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: True)
    main.remember_analysis("analysis-sample-1", "test-user-123", SAMPLE_ANALYSIS)

    paid_session = _stripe_object_session(
        id="cs_test_paid_local",
        payment_status="paid",
        status="complete",
        amount_total=4900,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda session_id, **_kwargs: paid_session,
    )

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={
            "analysis_id": "local-analysis",
            "session_id": "cs_test_paid_local",
            "analysis": SAMPLE_ANALYSIS,
        },
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["analysis_id"] == "analysis-sample-1"


def test_local_alias_download_uses_paid_owner_snapshot_not_client_body(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-sample-1"
    saved_payload = build_packet_payload(SAMPLE_ANALYSIS, analysis_id=analysis_id)
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_payload": saved_payload,
        "packet_session_id": "cs_test_paid_local_alias",
        "paid_at": "now",
    }
    paid_session = _stripe_object_session(
        id="cs_test_paid_local_alias",
        metadata={"analysis_id": analysis_id, "tax_year": "2025"},
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: paid_session,
    )
    reset_packet_store()
    foreign_body = {
        "tax_profile": {"tax_year": 2026},
        "supplemental_1099": {"short_term_proceeds": 999999.0},
        "summary": {"realized_summary": {"net_st": 999999.0}},
    }

    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": "local-analysis",
            "session_id": paid_session.id,
            "analysis": foreign_body,
        },
    )

    assert response.status_code == 400, response.text
    assert "re-run" in response.json()["detail"].lower()


def test_three_dollar_stripe_object_tip_does_not_unlock():
    tip = _stripe_object_session(
        payment_status="paid",
        status="complete",
        amount_total=300,
        metadata={"product": "tip", "tier": "coffee"},
    )
    assert session_grants_packet(tip, "analysis-sample-1") is False
    wrong_amount = _stripe_object_session(
        payment_status="paid",
        status="complete",
        amount_total=300,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": "analysis-sample-1",
        },
    )
    assert session_grants_packet(wrong_amount, "analysis-sample-1") is False


def test_anonymous_packet_store_expires(monkeypatch):
    """Anonymous PACKET_STORE entries expire so guest analyses cannot accumulate forever."""
    import year_close_packet as packet_mod

    monkeypatch.setattr(packet_mod, "ANON_PACKET_TTL_SECONDS", 10)
    remember_analysis("anon-1", "", SAMPLE_ANALYSIS)
    assert "anon-1" in PACKET_STORE
    PACKET_STORE["anon-1"]["created_at"] = 0
    purge_packet_store(now=100)
    assert "anon-1" not in PACKET_STORE


def test_anonymous_packet_store_evicts_oldest_when_over_cap(monkeypatch):
    """Anonymous PACKET_STORE is capped; oldest unpaid guest snapshots are evicted first."""
    import year_close_packet as packet_mod

    monkeypatch.setattr(packet_mod, "ANON_PACKET_STORE_MAX", 2)
    remember_analysis("anon-a", "", SAMPLE_ANALYSIS)
    remember_analysis("anon-b", "", SAMPLE_ANALYSIS)
    remember_analysis("anon-c", "", SAMPLE_ANALYSIS)
    assert "anon-a" not in PACKET_STORE
    assert "anon-b" in PACKET_STORE
    assert "anon-c" in PACKET_STORE


def test_authenticated_packet_store_survives_anon_cap(monkeypatch):
    """Signed-in snapshots are not evicted by the anonymous cap."""
    import year_close_packet as packet_mod

    monkeypatch.setattr(packet_mod, "ANON_PACKET_STORE_MAX", 1)
    remember_analysis("auth-1", "test-user-123", SAMPLE_ANALYSIS)
    remember_analysis("anon-a", "", SAMPLE_ANALYSIS)
    remember_analysis("anon-b", "", SAMPLE_ANALYSIS)
    assert "auth-1" in PACKET_STORE
    assert "anon-a" not in PACKET_STORE
    assert "anon-b" in PACKET_STORE


def test_paid_session_reused_for_same_user_and_year():
    reset_packet_store()
    remember_analysis("first", "test-user-123", SAMPLE_ANALYSIS)
    mark_paid("first", "cs_test_repeat", user_id="test-user-123")
    assert paid_session_for_user_year("test-user-123", 2025) == "cs_test_repeat"
    assert paid_session_for_user_year("someone-else", 2026) is None


SAME_YEAR_ANALYSIS = {
    **SAMPLE_ANALYSIS,
    "analysis_id": "analysis-same-year-2024",
    "tax_profile": {"tax_year": 2024, "filing_status": "single"},
    "summary": {
        "realized_summary": {
            "tax_year": 2024,
            "st_gains": 0.0,
            "st_losses": -300.0,
            "lt_gains": 0.0,
            "lt_losses": 0.0,
            "net_st": -300.0,
            "net_lt": 0.0,
            "total_net": -300.0,
            "transactions_count": 1,
        }
    },
    "wash_sale_flags": [
        {
            "symbol": "AMD",
            "sale_date": "2024-07-15",
            "sale_quantity": 10,
            "sale_loss": 300.0,
            "repurchase_date": "2024-07-24",
            "repurchase_quantity": 10,
            "disallowed_loss": 300.0,
            "adjusted_cost_basis": 1550.0,
            "explanation": "Wash sale on AMD",
        }
    ],
}

MISMATCH_2026_ANALYSIS = {
    **SAMPLE_ANALYSIS,
    "analysis_id": "analysis-2026-sample",
    "tax_profile": {"tax_year": 2026, "filing_status": "single"},
    "summary": {
        "realized_summary": {
            "tax_year": 2026,
            "st_gains": 0.0,
            "st_losses": -300.0,
            "lt_gains": 0.0,
            "lt_losses": 0.0,
            "net_st": -300.0,
            "net_lt": 0.0,
            "total_net": -300.0,
            "transactions_count": 1,
        }
    },
}


def test_same_year_is_decided_by_1099_year_equals_dashboard_year():
    assert is_same_year_1099_compare(2024, 2024) is True
    assert is_same_year_1099_compare(2024, 2026) is False
    assert is_same_year_1099_compare(2024, 2025) is False
    assert is_same_year_1099_compare(None, 2024) is False
    assert is_same_year_1099_compare(2024, None) is False


def test_export_net_matching_1099_folds_classified_wash():
    assert export_net_matching_1099(-300.0, 300.0) == 0.0
    assert export_net_matching_1099(-300.0, 0.0) == -300.0
    st_wash, lt_wash = classified_csv_wash(SAME_YEAR_ANALYSIS)
    assert st_wash == 300.0
    assert lt_wash == 0.0


LT_WASH_FLAG = {
    "symbol": "AMD",
    "purchase_date": "2023-01-01",
    "sale_date": "2024-07-15",
    "sale_quantity": 10,
    "sale_loss": 300.0,
    "repurchase_date": "2024-07-24",
    "repurchase_quantity": 10,
    "disallowed_loss": 300.0,
    "adjusted_cost_basis": 1550.0,
    "explanation": "Long-term wash sale on AMD",
}

LT_WASH_ANALYSIS = {
    **SAME_YEAR_ANALYSIS,
    "analysis_id": "analysis-lt-wash-2024",
    "summary": {
        "realized_summary": {
            "tax_year": 2024,
            "st_gains": 0.0,
            "st_losses": -1000.0,
            "lt_gains": 0.0,
            "lt_losses": -300.0,
            "net_st": -1000.0,
            "net_lt": -300.0,
            "total_net": -1300.0,
            "transactions_count": 2,
        }
    },
    "wash_sale_flags": [LT_WASH_FLAG],
    "supplemental_1099": {
        "source_filename": "lt-wash.pdf",
        "broker_name": "Robinhood",
        "tax_year": 2024,
        "short_term_proceeds": 5000.0,
        "short_term_cost_basis": 6000.0,
        "short_term_wash_sale_disallowed": 0.0,
        "short_term_net_gain": -1000.0,
        "long_term_proceeds": 1200.0,
        "long_term_cost_basis": 1500.0,
        "long_term_wash_sale_disallowed": 300.0,
        "long_term_net_gain": 0.0,
    },
}

MISSING_REALIZED_ANALYSIS = {
    **SAME_YEAR_ANALYSIS,
    "analysis_id": "analysis-missing-realized-2024",
    "summary": {"realized_summary": None},
    "supplemental_1099": {
        "source_filename": "wash-aligned.pdf",
        "broker_name": "Robinhood",
        "tax_year": 2024,
        "short_term_proceeds": 1200.0,
        "short_term_cost_basis": 1500.0,
        "short_term_wash_sale_disallowed": 300.0,
        "short_term_net_gain": 0.0,
        "long_term_proceeds": 0.0,
        "long_term_cost_basis": 0.0,
        "long_term_wash_sale_disallowed": 0.0,
        "long_term_net_gain": 0.0,
    },
}


def test_classified_csv_wash_uses_flag_holding_term_not_st_loss_buckets():
    assert wash_flag_is_long_term(LT_WASH_FLAG) is True
    st_wash, lt_wash = classified_csv_wash(LT_WASH_ANALYSIS)
    assert st_wash == 0.0
    assert lt_wash == 300.0
    totals = export_realized_totals(LT_WASH_ANALYSIS)
    assert totals["short_term_net"] == -1000.0
    assert totals["long_term_net"] == 0.0

    payload = build_packet_payload(LT_WASH_ANALYSIS, analysis_id="analysis-lt-wash-2024")
    assert payload["same_year_compare"] is True
    assert payload["export_short_term_net"] == -1000.0
    assert payload["export_long_term_net"] == 0.0
    assert payload["export_wash_sale_disallowed"] == 300.0
    compare = same_year_compare_plain_text(payload)
    assert _two_col_row("Short-term", "$-1,000.00", "$-1,000.00") in compare
    assert _two_col_row("Long-term", "$0.00", "$0.00") in compare
    assert "$-700.00" not in compare
    pdf_text = _pdf_text(render_packet_pdf(payload))
    assert COMPARE_TITLE in pdf_text
    assert "$-1,000.00" in pdf_text
    assert "$-700.00" not in pdf_text


def test_missing_realized_summary_does_not_synthesize_short_term_net():
    totals = export_realized_totals(MISSING_REALIZED_ANALYSIS)
    assert totals["short_term_net"] == 0.0
    assert totals["long_term_net"] == 0.0
    assert totals["wash_sale_disallowed"] == 300.0
    no_summary = {**MISSING_REALIZED_ANALYSIS, "summary": None}
    assert export_realized_totals(no_summary)["short_term_net"] == 0.0

    payload = build_packet_payload(
        MISSING_REALIZED_ANALYSIS, analysis_id="analysis-missing-realized-2024"
    )
    assert payload["same_year_compare"] is True
    assert payload["export_short_term_net"] == 0.0
    assert payload["export_long_term_net"] == 0.0
    assert payload["export_wash_sale_disallowed"] == 300.0
    compare = same_year_compare_plain_text(payload)
    assert _two_col_row("Short-term", "$0.00", "$0.00") in compare
    assert _two_col_row("Wash-sale disallowed", "$300.00", "$300.00") in compare
    pdf_text = _pdf_text(render_packet_pdf(payload))
    assert COMPARE_TITLE in pdf_text
    assert _two_col_row("Short-term", "$0.00", "$0.00") in pdf_text or "$0.00" in pdf_text


def test_mismatch_2026_sample_plus_2024_fixture_is_previous_year_supplement():
    analysis = {
        **MISMATCH_2026_ANALYSIS,
        "suggestions": [
            {
                "symbol": "AMD",
                "display_label": "AMD",
                "quantity": 10,
                "estimated_loss": 250.0,
                "tax_savings_estimate": 37.5,
                "is_long_term": True,
            }
        ],
    }
    payload = build_packet_payload(analysis, analysis_id="analysis-2026-sample")
    assert payload["same_year_compare"] is False
    assert payload["form_1099_tax_year"] == 2024
    assert payload["analysis_tax_year"] == 2026
    assert payload.get("harvest_opportunities")
    text = packet_plain_text(payload)
    assert "previous-year supplement" in text
    assert "included below" not in text
    pdf_bytes = render_packet_pdf(payload)
    pdf_text = _pdf_text(pdf_bytes)
    assert HARVEST_TITLE in pdf_text
    assert COMPARE_TITLE not in pdf_text
    assert "settlement date" in pdf_text.lower()
    reader = PdfReader(BytesIO(pdf_bytes))
    assert len(reader.pages) == _expected_packet_pdf_pages(payload)


def test_harvest_opportunities_add_a_packet_pdf_page():
    """render_packet_pdf includes Harvest when harvest_opportunities are present."""
    bare = build_packet_payload(
        MISMATCH_2026_ANALYSIS, analysis_id="analysis-mismatch-no-harvest"
    )
    harvested = build_packet_payload(
        {
            **MISMATCH_2026_ANALYSIS,
            "suggestions": [
                {
                    "symbol": "AMD",
                    "display_label": "AMD",
                    "quantity": 10,
                    "estimated_loss": 250.0,
                    "tax_savings_estimate": 37.5,
                    "is_long_term": True,
                }
            ],
        },
        analysis_id="analysis-mismatch-harvest",
    )
    assert not bare.get("harvest_opportunities")
    assert harvested.get("harvest_opportunities")
    bare_pdf = render_packet_pdf(bare)
    harvested_pdf = render_packet_pdf(harvested)
    assert HARVEST_TITLE not in _pdf_text(bare_pdf)
    assert HARVEST_TITLE in _pdf_text(harvested_pdf)
    assert COMPARE_TITLE not in _pdf_text(harvested_pdf)
    harvested_pages = PdfReader(BytesIO(harvested_pdf)).pages
    harvest_page = next(
        page.extract_text() or ""
        for page in harvested_pages
        if HARVEST_TITLE in (page.extract_text() or "")
    )
    assert len(harvest_page) > 200


def test_same_year_packet_pdf_has_two_column_compare_page():
    payload = build_packet_payload(SAME_YEAR_ANALYSIS, analysis_id="analysis-same-year-2024")
    assert payload["same_year_compare"] is True
    assert payload["form_1099_tax_year"] == 2024
    assert payload["analysis_tax_year"] == 2024
    assert payload["short_term_net_gain"] == 34793.58
    assert payload["export_short_term_net"] == 0.0
    assert payload["export_wash_sale_disallowed"] == 300.0
    assert payload["compare_gap_copy"] == COMPARE_GAP_COPY

    compare = same_year_compare_plain_text(payload)
    assert COMPARE_TITLE in compare
    assert "Broker 1099 (settlement date)" in compare
    assert "This export (trade date)" in compare
    assert "$34,793.58" in compare
    assert "$0.00" in compare
    assert "$-300.00" not in compare
    assert "$17,442.80" in compare
    assert "$300.00" in compare
    assert COMPARE_GAP_COPY in compare
    assert "settlement date" in compare
    assert "not a software bug" in compare
    assert "2,699" not in compare
    assert "r/options" not in compare

    pdf_bytes = render_packet_pdf(payload)
    reader = PdfReader(BytesIO(pdf_bytes))
    assert len(reader.pages) == _expected_packet_pdf_pages(payload)
    pdf_text = _pdf_text_normalized(pdf_bytes)
    assert COMPARE_TITLE in pdf_text
    assert "Broker 1099 (settlement date)" in pdf_text
    assert "This export (trade date)" in pdf_text
    assert "34,793.58" in pdf_text
    assert "300.00" in pdf_text
    assert "settlement date" in pdf_text.lower()
    assert "not a software bug" in pdf_text.lower()
    assert "2,699" not in pdf_text
    assert "r/options" not in pdf_text.lower()


WASH_ALIGNED_1099 = {
    "source_filename": "wash-aligned.pdf",
    "broker_name": "Robinhood",
    "tax_year": 2024,
    "short_term_proceeds": 1200.0,
    "short_term_cost_basis": 1500.0,
    "short_term_wash_sale_disallowed": 300.0,
    "short_term_net_gain": 0.0,
    "long_term_proceeds": 0.0,
    "long_term_cost_basis": 0.0,
    "long_term_wash_sale_disallowed": 0.0,
    "long_term_net_gain": 0.0,
}

WASH_ALIGNED_ANALYSIS = {
    **SAME_YEAR_ANALYSIS,
    "analysis_id": "analysis-wash-aligned-2024",
    "supplemental_1099": WASH_ALIGNED_1099,
}

UNKNOWN_YEAR_ANALYSIS = {
    **SAMPLE_ANALYSIS,
    "analysis_id": "analysis-unknown-year",
    "tax_profile": {"tax_year": 2024, "filing_status": "single"},
    "supplemental_1099": {
        **SAMPLE_ANALYSIS["supplemental_1099"],
        "tax_year": None,
    },
}


def test_three_hundred_loss_plus_wash_does_not_look_like_settlement_gap():
    payload = build_packet_payload(
        WASH_ALIGNED_ANALYSIS, analysis_id="analysis-wash-aligned-2024"
    )
    assert payload["same_year_compare"] is True
    assert payload["short_term_net_gain"] == 0.0
    assert payload["export_short_term_net"] == 0.0
    assert payload["wash_sale_disallowed_1099"] == 300.0
    assert payload["export_wash_sale_disallowed"] == 300.0

    compare = same_year_compare_plain_text(payload)
    assert "Short-term" in compare
    assert compare.count("$0.00") >= 2
    assert "$-300.00" not in compare
    assert "$300.00" in compare
    assert _two_col_row("Short-term", "$0.00", "$0.00") in compare
    assert _two_col_row("Wash-sale disallowed", "$300.00", "$300.00") in compare

    pdf_text = _pdf_text(render_packet_pdf(payload))
    assert COMPARE_TITLE in pdf_text
    assert "$-300.00" not in pdf_text
    assert "$0.00" in pdf_text
    assert "$300.00" in pdf_text
    reader = PdfReader(BytesIO(render_packet_pdf(payload)))
    assert len(reader.pages) == _expected_packet_pdf_pages(payload)


def test_unknown_1099_year_is_not_previous_year_mismatch_or_same_year_compare():
    analysis = {
        **UNKNOWN_YEAR_ANALYSIS,
        "suggestions": [
            {
                "symbol": "AMD",
                "display_label": "AMD",
                "quantity": 10,
                "estimated_loss": 250.0,
                "tax_savings_estimate": 37.5,
                "is_long_term": True,
            }
        ],
    }
    payload = build_packet_payload(analysis, analysis_id="analysis-unknown-year")
    assert payload["same_year_compare"] is False
    assert payload["unknown_1099_year"] is True
    assert payload["form_1099_tax_year"] is None
    assert payload["form_1099_applied"] is True
    assert payload.get("harvest_opportunities")
    text = packet_plain_text(payload)
    assert UNKNOWN_1099_YEAR_COPY in text
    assert "1099 tax year: unknown" in text
    assert "previous-year supplement" not in text
    assert "does not match this export" not in text
    assert "included below" not in text
    pdf_bytes = render_packet_pdf(payload)
    pdf_text = _pdf_text(pdf_bytes)
    assert HARVEST_TITLE in pdf_text
    assert COMPARE_TITLE not in pdf_text
    assert "could not be determined" in pdf_text
    assert "not a previous-year mismatch" in pdf_text
    reader = PdfReader(BytesIO(pdf_bytes))
    assert len(reader.pages) == _expected_packet_pdf_pages(payload)


def test_same_year_compare_is_visible_without_payment_but_download_stays_gated(monkeypatch):
    _test_stripe_env(monkeypatch)
    main.remember_analysis("analysis-same-year-2024", "test-user-123", SAME_YEAR_ANALYSIS)
    payload = build_packet_payload(SAME_YEAR_ANALYSIS)
    assert payload["same_year_compare"] is True
    unpaid = client.get("/api/year-close-packet/download?analysis_id=analysis-same-year-2024")
    assert unpaid.status_code == 403
    assert "payment" in unpaid.json()["detail"].lower()


def test_tipjar_still_does_not_unlock_same_year_packet(monkeypatch):
    _test_stripe_env(monkeypatch)
    main.remember_analysis("analysis-same-year-2024", "test-user-123", SAME_YEAR_ANALYSIS)
    tip_session = SimpleNamespace(
        id="cs_test_tip_coffee",
        payment_status="paid",
        amount_total=300,
        metadata={"product": "tip", "tier": "coffee"},
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda session_id, **_kwargs: tip_session,
    )
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={
            "analysis_id": "analysis-same-year-2024",
            "session_id": "cs_test_tip_coffee",
        },
    )
    assert confirm.status_code == 403
    unpaid = client.get("/api/year-close-packet/download?analysis_id=analysis-same-year-2024")
    assert unpaid.status_code == 403


LOT_MATCH_ANALYSIS = {
    **SAME_YEAR_ANALYSIS,
    "analysis_id": "analysis-lot-match-2024",
    "lot_match_report": {
        "matched": [
            {
                "status": "matched",
                "symbol": "AMD",
                "quantity": 10,
                "date_sold_1099": "2026-07-15",
                "export_trade_date": "2026-07-15",
                "proceeds_1099": 1200.0,
                "proceeds_export": 1200.0,
            }
        ],
        "gap": [
            {
                "status": "matched_settlement_gap",
                "symbol": "NVDA",
                "quantity": 12,
                "date_sold_1099": "2026-02-20",
                "export_trade_date": "2026-02-18",
                "proceeds_1099": 2976.0,
                "proceeds_export": 2976.0,
            }
        ],
        "unmatched": [
            {
                "status": "1099_only",
                "symbol": "SPX",
                "quantity": 1,
                "date_sold_1099": "2027-01-02",
                "export_trade_date": None,
                "proceeds_1099": 2699.0,
                "proceeds_export": 0.0,
            },
            {
                "status": "csv_only",
                "symbol": "META",
                "quantity": 4,
                "date_sold_1099": None,
                "export_trade_date": "2026-03-20",
                "proceeds_1099": 0.0,
                "proceeds_export": 2880.0,
            },
        ],
        "matched_count": 1,
        "gap_count": 1,
        "unmatched_count": 2,
        "totals_ok": True,
    },
}


def test_paid_pdf_has_matched_gap_unmatched_lot_sections():
    payload = build_packet_payload(
        LOT_MATCH_ANALYSIS, analysis_id="analysis-lot-match-2024"
    )
    text = packet_plain_text(payload)
    assert LOT_MATCH_TITLE in text
    assert "1 matched" in text
    assert "1 gap" in text
    pdf_text = _pdf_text(render_packet_pdf(payload))
    assert LOT_MATCH_TITLE in pdf_text
    assert "Matched (1)" in pdf_text
    assert "Gap (1)" in pdf_text
    assert "Unmatched (2)" in pdf_text
    assert "Matched AMD" in pdf_text
    assert "Settlement gap NVDA" in pdf_text
    assert "1099 only SPX" in pdf_text
    assert "Export only META" in pdf_text
    assert "matched_settlement_gap" not in pdf_text
    assert "1099_only" not in pdf_text
    assert "csv_only" not in pdf_text
    assert "not a filed Form 8949" in pdf_text
    assert "we do not parse settlement" not in pdf_text.lower()


def test_paid_pdf_has_harvest_rows_and_single_wash_event():
    analysis = {
        **LOT_MATCH_ANALYSIS,
        "suggestions": [
            {
                "symbol": "TSLA",
                "display_label": "TSLA",
                "action": "SELL",
                "quantity": 1,
                "cost_basis_per_share": 250,
                "estimated_loss": 50,
                "tax_savings_estimate": 12.0,
                "holding_period_days": 120,
                "is_long_term": False,
            },
            {
                "symbol": "AMD",
                "display_label": "AMD",
                "action": "SELL",
                "quantity": 10,
                "cost_basis_per_share": 125,
                "estimated_loss": 300,
                "tax_savings_estimate": 74.0,
                "holding_period_days": 400,
                "is_long_term": True,
                "wash_sale_risk": True,
                "wash_sale_explanation": "Recent AMD buy inside 30 days.",
            },
        ],
    }
    payload = build_packet_payload(analysis, analysis_id="analysis-harvest")
    harvest = payload["harvest_opportunities"]
    assert len(harvest) == 2
    assert harvest[0]["symbol"] == "TSLA"
    assert harvest[0]["term"] == "ST"
    assert harvest[0]["estimated_federal_savings"] == 12.0
    assert harvest[0]["wash_sale_risk"] is False
    assert harvest[1]["term"] == "LT"
    assert harvest[1]["wash_sale_risk"] is True
    pdf_text = _pdf_text(render_packet_pdf(payload))
    pdf_norm = _pdf_text_normalized(render_packet_pdf(payload))
    assert HARVEST_TITLE in pdf_text
    assert "TSLA  ST  qty 1  estimated federal savings $12.00" in pdf_text
    assert "AMD  LT  qty 10  wash-sale risk - not clean federal savings $74.00" in pdf_text
    assert "Recent AMD buy inside 30 days." in pdf_text
    assert "Recent AMD buy inside 30 days." in pdf_norm
    assert "AMD  LT  estimated federal savings $74.00" not in pdf_text
    assert pdf_text.count("AMD $300.00 disallowed") == 1
    assert "sale 2024-07-15" in pdf_text
    assert "repurchase 2024-07-24" in pdf_text
    assert LOT_MATCH_TITLE in pdf_text
    assert COMPARE_TITLE in pdf_text
    assert "not a filed Form 8949" in pdf_text


def test_harvest_pdf_rows_keep_per_lot_identity():
    analysis = {
        **LOT_MATCH_ANALYSIS,
        "suggestions": [
            {
                "symbol": "AMD",
                "display_label": "AMD",
                "suggestion_id": "AMD::stock::stock-lot::2024-01-02::100::10",
                "lot_details": "Tax lot opened Jan 02, 2024 at $100.00/share",
                "quantity": 10,
                "cost_basis_per_share": 100.0,
                "estimated_loss": 40,
                "tax_savings_estimate": 10.0,
                "is_long_term": False,
            },
            {
                "symbol": "AMD",
                "display_label": "AMD",
                "suggestion_id": "AMD::stock::stock-lot::2025-06-01::125::10",
                "lot_details": "Tax lot opened Jun 01, 2025 at $125.00/share",
                "quantity": 10,
                "cost_basis_per_share": 125.0,
                "estimated_loss": 40,
                "tax_savings_estimate": 10.0,
                "is_long_term": False,
            },
        ],
    }
    payload = build_packet_payload(analysis, analysis_id="analysis-two-amd-lots")
    harvest = payload["harvest_opportunities"]
    assert len(harvest) == 2
    assert harvest[0]["term"] == harvest[1]["term"] == "ST"
    first_lines = [_harvest_lines(row)[0] for row in harvest]
    assert first_lines[0] != first_lines[1]
    pdf_text = _pdf_text(render_packet_pdf(payload))
    _assert_three_identity(
        harvest[0],
        pdf_text,
        qty=10.0,
        opened="2024-01-02",
        suggestion_id="AMD::stock::stock-lot::2024-01-02::100::10",
        lot_details="Tax lot opened Jan 02, 2024 at $100.00/share",
    )
    _assert_three_identity(
        harvest[1],
        pdf_text,
        qty=10.0,
        opened="2025-06-01",
        suggestion_id="AMD::stock::stock-lot::2025-06-01::125::10",
        lot_details="Tax lot opened Jun 01, 2025 at $125.00/share",
    )
    assert pdf_text.count("AMD  ST  qty 10") == 2


def test_lot_match_pdf_paginates_instead_of_dropping_rows():
    rows = [
        {
            "status": "matched",
            "symbol": f"S{i:03d}",
            "quantity": 1,
            "date_sold_1099": "2026-01-02",
            "export_trade_date": "2026-01-01",
            "proceeds_1099": 10.0 + i,
            "proceeds_export": 10.0 + i,
        }
        for i in range(55)
    ]
    analysis = {
        **LOT_MATCH_ANALYSIS,
        "lot_match_report": {
            "matched": rows,
            "gap": [],
            "unmatched": [],
            "matched_count": 55,
            "gap_count": 0,
            "unmatched_count": 0,
            "totals_ok": True,
        },
    }
    pdf_bytes = render_packet_pdf(build_packet_payload(analysis, analysis_id="many-lots"))
    reader = PdfReader(BytesIO(pdf_bytes))
    assert len(reader.pages) > 2
    pdf_text = _pdf_text(pdf_bytes)
    assert "S000" in pdf_text
    assert "S054" in pdf_text


def test_counts_only_client_payload_does_not_wipe_server_lot_rows():
    """Paid PDF keeps full rows even if checkout/confirm sends redacted analyze JSON."""
    analysis_id = "analysis-preserve-rows"
    full = {
        **LOT_MATCH_ANALYSIS,
        "analysis_id": analysis_id,
    }
    remember_analysis(analysis_id, "test-user-123", full)
    counts_only = {
        **full,
        "lot_match_report": {
            "matched": [],
            "gap": [],
            "unmatched": [],
            "matched_count": 1,
            "gap_count": 1,
            "unmatched_count": 1,
            "totals_ok": True,
        },
    }
    remember_analysis(analysis_id, "test-user-123", counts_only)
    upsert_payload(analysis_id, "test-user-123", counts_only)
    payload = get_payload(analysis_id)
    assert payload is not None
    report = payload["lot_match_report"]
    assert any(row["symbol"] == "NVDA" for row in report["gap"])
    assert any(row["symbol"] == "SPX" for row in report["unmatched"])
    pdf_text = _pdf_text(render_packet_pdf(payload))
    assert "NVDA" in pdf_text
    assert "1099 only SPX" in pdf_text
    assert "1099_only" not in pdf_text


def test_compact_client_payload_does_not_wipe_harvest_rows():
    analysis_id = "analysis-preserve-harvest"
    full = {
        **LOT_MATCH_ANALYSIS,
        "analysis_id": analysis_id,
        "suggestions": [
            {
                "symbol": "TSLA",
                "display_label": "TSLA",
                "estimated_loss": 50,
                "tax_savings_estimate": 12.0,
                "is_long_term": False,
                "wash_sale_risk": False,
            }
        ],
    }
    remember_analysis(analysis_id, "test-user-123", full)
    compact = {k: v for k, v in full.items() if k != "suggestions"}
    remember_analysis(analysis_id, "test-user-123", compact)
    payload = get_payload(analysis_id)
    assert payload is not None
    harvest = payload["harvest_opportunities"]
    assert harvest
    assert harvest[0]["symbol"] == "TSLA"
    assert harvest[0]["estimated_federal_savings"] == 12.0
    pdf_text = _pdf_text(render_packet_pdf(payload))
    assert HARVEST_TITLE in pdf_text
    assert "TSLA  ST  qty" in pdf_text
    assert "estimated federal savings $12.00" in pdf_text


def test_reconstruct_harvest_from_compact_suggestions():
    compact = {
        **LOT_MATCH_ANALYSIS,
        "suggestions": [
            {
                "symbol": "TSLA",
                "display_label": "TSLA",
                "suggestion_id": "TSLA::stock::stock-lot::2025-01-01::250::1",
                "lot_details": "Tax lot opened Jan 01, 2025 at $250.00/share",
                "quantity": 1,
                "estimated_loss": 50,
                "tax_savings_estimate": 12.0,
                "is_long_term": False,
                "wash_sale_risk": True,
                "wash_sale_explanation": "Recent TSLA buy inside 30 days.",
            }
        ],
    }
    payload = build_packet_payload(compact, analysis_id="analysis-compact-harvest")
    harvest = payload["harvest_opportunities"]
    assert len(harvest) == 1
    assert harvest[0]["wash_sale_risk"] is True
    pdf_text = _pdf_text(render_packet_pdf(payload))
    pdf_norm = _pdf_text_normalized(render_packet_pdf(payload))
    _assert_three_identity(
        harvest[0],
        pdf_text,
        qty=1.0,
        opened="2025-01-01",
        suggestion_id="TSLA::stock::stock-lot::2025-01-01::250::1",
        lot_details="Tax lot opened Jan 01, 2025 at $250.00/share",
    )
    assert "wash-sale risk - not clean federal savings $12.00" in pdf_text
    assert "Recent TSLA buy inside 30 days." in pdf_text
    assert "Recent TSLA buy inside 30 days." in pdf_norm


def test_reconstruct_two_amd_lots_from_compact_suggestions():
    """Compact checkout JSON still yields two distinct AMD harvest rows."""
    compact = {
        **LOT_MATCH_ANALYSIS,
        "suggestions": [
            {
                "symbol": "AMD",
                "display_label": "AMD",
                "suggestion_id": "AMD::stock::stock-lot::2024-01-02::100::10",
                "lot_details": "Tax lot opened Jan 02, 2024 at $100.00/share",
                "quantity": 10,
                "purchase_date": "2024-01-02",
                "cost_basis_per_share": 100.0,
                "estimated_loss": 40,
                "tax_savings_estimate": 10.0,
                "is_long_term": False,
                "wash_sale_risk": False,
            },
            {
                "symbol": "AMD",
                "display_label": "AMD",
                "suggestion_id": "AMD::stock::stock-lot::2025-06-01::125::10",
                "lot_details": "Tax lot opened Jun 01, 2025 at $125.00/share",
                "quantity": 10,
                "purchase_date": "2025-06-01",
                "cost_basis_per_share": 125.0,
                "estimated_loss": 40,
                "tax_savings_estimate": 10.0,
                "is_long_term": False,
                "wash_sale_risk": False,
            },
        ],
    }
    payload = build_packet_payload(compact, analysis_id="analysis-compact-two-amd")
    harvest = payload["harvest_opportunities"]
    assert [row["term"] for row in harvest] == ["ST", "ST"]
    first_lines = [_harvest_lines(row)[0] for row in harvest]
    assert first_lines[0] != first_lines[1]
    pdf_text = _pdf_text(render_packet_pdf(payload))
    _assert_three_identity(
        harvest[0],
        pdf_text,
        qty=10.0,
        opened="2024-01-02",
        suggestion_id="AMD::stock::stock-lot::2024-01-02::100::10",
        lot_details="Tax lot opened Jan 02, 2024 at $100.00/share",
    )
    _assert_three_identity(
        harvest[1],
        pdf_text,
        qty=10.0,
        opened="2025-06-01",
        suggestion_id="AMD::stock::stock-lot::2025-06-01::125::10",
        lot_details="Tax lot opened Jun 01, 2025 at $125.00/share",
    )
    assert pdf_text.count("AMD  ST  qty 10") == 2


def test_same_symbol_same_term_lots_distinct_without_lot_details():
    """Compact JSON that omitted lot_details still cannot collapse two AMD ST lots."""
    compact = {
        **LOT_MATCH_ANALYSIS,
        "suggestions": [
            {
                "symbol": "AMD",
                "display_label": "AMD",
                "suggestion_id": "AMD::stock::stock-lot::2024-01-02::100.000000::10.000000",
                "quantity": 10,
                "cost_basis_per_share": 100.0,
                "estimated_loss": 40,
                "tax_savings_estimate": 10.0,
                "is_long_term": False,
            },
            {
                "symbol": "AMD",
                "display_label": "AMD",
                "suggestion_id": "AMD::stock::stock-lot::2025-06-01::125.000000::10.000000",
                "quantity": 10,
                "cost_basis_per_share": 125.0,
                "estimated_loss": 40,
                "tax_savings_estimate": 10.0,
                "is_long_term": False,
            },
        ],
    }
    payload = build_packet_payload(compact, analysis_id="analysis-amd-st-no-details")
    harvest = payload["harvest_opportunities"]
    first_lines = [_harvest_lines(row)[0] for row in harvest]
    assert first_lines[0] != first_lines[1]
    pdf_text = _pdf_text(render_packet_pdf(payload))
    _assert_three_identity(
        harvest[0],
        pdf_text,
        qty=10.0,
        opened="2024-01-02",
        suggestion_id="AMD::stock::stock-lot::2024-01-02::100.000000::10.000000",
    )
    _assert_three_identity(
        harvest[1],
        pdf_text,
        qty=10.0,
        opened="2025-06-01",
        suggestion_id="AMD::stock::stock-lot::2025-06-01::125.000000::10.000000",
    )
    assert pdf_text.count("AMD  ST  qty 10") == 2


def test_harvest_plain_text_same_qty_rows_keep_qty_date_and_lot_details():
    payload = build_packet_payload(
        {
            **LOT_MATCH_ANALYSIS,
            "suggestions": [
                {
                    "symbol": "AMD",
                    "display_label": "AMD",
                    "suggestion_id": "AMD::stock::stock-lot::2024-01-02::100::10",
                    "lot_details": "Tax lot opened Jan 02, 2024 at $100.00/share",
                    "quantity": 10,
                    "purchase_date": "2024-01-02",
                    "estimated_loss": 40,
                    "tax_savings_estimate": 10.0,
                    "is_long_term": False,
                },
                {
                    "symbol": "AMD",
                    "display_label": "AMD",
                    "suggestion_id": "AMD::stock::stock-lot::2025-06-01::125::10",
                    "lot_details": "Tax lot opened Jun 01, 2025 at $125.00/share",
                    "quantity": 10,
                    "purchase_date": "2025-06-01",
                    "estimated_loss": 40,
                    "tax_savings_estimate": 10.0,
                    "is_long_term": False,
                },
            ],
        },
        analysis_id="analysis-harvest-plain-identity",
    )
    harvest = payload["harvest_opportunities"]
    text = harvest_plain_text(payload)
    identity = [
        line for line in text.splitlines() if line.startswith("AMD  ST  qty 10")
    ]
    assert len(identity) == 2
    assert identity[0] != identity[1]
    _assert_three_identity(
        harvest[0],
        text,
        qty=10.0,
        opened="2024-01-02",
        suggestion_id="AMD::stock::stock-lot::2024-01-02::100::10",
        lot_details="Tax lot opened Jan 02, 2024 at $100.00/share",
    )
    _assert_three_identity(
        harvest[1],
        text,
        qty=10.0,
        opened="2025-06-01",
        suggestion_id="AMD::stock::stock-lot::2025-06-01::125::10",
        lot_details="Tax lot opened Jun 01, 2025 at $125.00/share",
    )


def test_long_lot_details_do_not_drop_purchase_date_from_first_line():
    """Wrap cannot collapse two AMD ST qty-10 lots to the same first line."""
    long_a = "Tax lot opened Jan 02, 2024 at $100.00/share " + ("note-a " * 16)
    long_b = "Tax lot opened Jun 01, 2025 at $125.00/share " + ("note-b " * 16)
    payload = build_packet_payload(
        {
            **LOT_MATCH_ANALYSIS,
            "suggestions": [
                {
                    "symbol": "AMD",
                    "display_label": "AMD",
                    "suggestion_id": "AMD::stock::stock-lot::2024-01-02::100::10",
                    "lot_details": long_a,
                    "quantity": 10,
                    "estimated_loss": 40,
                    "tax_savings_estimate": 10.0,
                    "is_long_term": False,
                },
                {
                    "symbol": "AMD",
                    "display_label": "AMD",
                    "suggestion_id": "AMD::stock::stock-lot::2025-06-01::125::10",
                    "lot_details": long_b,
                    "quantity": 10,
                    "estimated_loss": 40,
                    "tax_savings_estimate": 10.0,
                    "is_long_term": False,
                },
            ],
        },
        analysis_id="analysis-harvest-wrap-identity",
    )
    harvest = payload["harvest_opportunities"]
    first_a = _harvest_lines(harvest[0], colliding=True)[0]
    first_b = _harvest_lines(harvest[1], colliding=True)[0]
    assert first_a != first_b
    pdf_text = _pdf_text(render_packet_pdf(payload))
    _assert_three_identity(
        harvest[0],
        pdf_text,
        qty=10.0,
        opened="2024-01-02",
        suggestion_id="AMD::stock::stock-lot::2024-01-02::100::10",
        lot_details=long_a,
    )
    _assert_three_identity(
        harvest[1],
        pdf_text,
        qty=10.0,
        opened="2025-06-01",
        suggestion_id="AMD::stock::stock-lot::2025-06-01::125::10",
        lot_details=long_b,
    )
    assert "note-a" in pdf_text
    assert "note-b" in pdf_text


def test_compact_explicit_purchase_date_distinguishes_lots():
    """Compact JSON can send purchase_date even when suggestion_id is not parseable."""
    compact = {
        **LOT_MATCH_ANALYSIS,
        "suggestions": [
            {
                "symbol": "AMD",
                "display_label": "AMD",
                "suggestion_id": "amd-lot-jan",
                "quantity": 10,
                "purchase_date": "2024-01-02",
                "estimated_loss": 40,
                "tax_savings_estimate": 10.0,
                "is_long_term": False,
            },
            {
                "symbol": "AMD",
                "display_label": "AMD",
                "suggestion_id": "amd-lot-jun",
                "quantity": 10,
                "purchase_date": "2025-06-01",
                "estimated_loss": 40,
                "tax_savings_estimate": 10.0,
                "is_long_term": False,
            },
        ],
    }
    payload = build_packet_payload(compact, analysis_id="analysis-explicit-dates")
    harvest = payload["harvest_opportunities"]
    pdf_text = _pdf_text(render_packet_pdf(payload))
    _assert_three_identity(
        harvest[0],
        pdf_text,
        qty=10.0,
        opened="2024-01-02",
        suggestion_id="amd-lot-jan",
    )
    _assert_three_identity(
        harvest[1],
        pdf_text,
        qty=10.0,
        opened="2025-06-01",
        suggestion_id="amd-lot-jun",
    )


def test_paid_download_reloads_suggestions_from_history_on_store_miss(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: True)
    analysis_id = "analysis-history-harvest"
    packet_source = {
        **LOT_MATCH_ANALYSIS,
        "analysis_id": analysis_id,
        "suggestions": [
            {
                "symbol": "TSLA",
                "display_label": "TSLA",
                "estimated_loss": 50,
                "tax_savings_estimate": 12.0,
                "is_long_term": False,
                "wash_sale_risk": False,
            }
        ],
    }
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": "test-user-123",
        "tax_year": 2024,
        "packet_payload": build_packet_payload(packet_source, analysis_id=analysis_id),
        "packet_session_id": "cs_test_hist_harvest",
        "paid_at": "now",
    }
    reset_packet_store()
    mark_paid(analysis_id, "cs_test_hist_harvest", user_id="test-user-123")
    compact = {
        **LOT_MATCH_ANALYSIS,
        "analysis_id": analysis_id,
        "suggestions": [],
    }
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda aid, _uid: (
            {
                "id": aid,
                "result": {
                    "analysis_id": aid,
                    "tax_lots": LOT_MATCH_ANALYSIS["tax_lots"],
                    "lot_match_report": LOT_MATCH_ANALYSIS["lot_match_report"],
                "suggestions": [
                    {
                        "symbol": "TSLA",
                        "display_label": "TSLA",
                        "estimated_loss": 50,
                        "tax_savings_estimate": 12.0,
                        "is_long_term": False,
                        "wash_sale_risk": False,
                    }
                    ],
                },
            },
            True,
        ),
    )
    paid_session = _stripe_object_session(
        id="cs_test_hist_harvest",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": "test-user-123",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda session_id, **_kwargs: paid_session,
    )
    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": analysis_id,
            "session_id": "cs_test_hist_harvest",
            "analysis": compact,
        },
    )
    assert response.status_code == 200
    pdf_text = _pdf_text(response.content)
    assert HARVEST_TITLE in pdf_text
    assert "TSLA  ST  qty" in pdf_text
    assert "estimated federal savings $12.00" in pdf_text


def test_paid_download_uses_server_lot_rows_not_redacted_client_json(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-paid-server-rows"
    user = "test-user-123"
    remember_analysis(analysis_id, user, LOT_MATCH_ANALYSIS)
    mark_paid(analysis_id, "cs_test_paid_rows", user_id=user)
    payload = build_packet_payload(LOT_MATCH_ANALYSIS, analysis_id=analysis_id)
    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": payload,
        "packet_session_id": "cs_test_paid_rows",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }
    paid_session = _stripe_object_session(
        id="cs_test_paid_rows",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": user,
            "tax_year": "2024",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda session_id, **_kwargs: paid_session,
    )
    redacted = {
        **LOT_MATCH_ANALYSIS,
        "analysis_id": analysis_id,
        "lot_match_report": {
            "matched": [],
            "gap": [],
            "unmatched": [],
            "matched_count": 1,
            "gap_count": 1,
            "unmatched_count": 1,
        },
    }
    response = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": analysis_id,
            "session_id": "cs_test_paid_rows",
            "analysis": redacted,
        },
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    pdf_text = _pdf_text(response.content)
    assert "Settlement gap NVDA" in pdf_text
    assert "1099 only SPX" in pdf_text
    assert "matched_settlement_gap" not in pdf_text
    assert "1099_only" not in pdf_text
    assert PACKET_STORE[analysis_id]["paid"] is True


def test_checkout_encodes_packet_analysis_and_hashes_long_idempotency_keys(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis&id"
    analysis = {**SAMPLE_ANALYSIS, "analysis_id": analysis_id}
    remember_analysis(analysis_id, "test-user-123", analysis)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    captured = {}
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: captured.update(kwargs) or FakeCheckoutSession(**kwargs),
    )

    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": analysis},
    )

    assert response.status_code == 200, response.text
    assert "packet_analysis=analysis%26id" in captured["success_url"]
    assert "packet_analysis=analysis&id" not in captured["success_url"]
    assert captured["idempotency_key"] == (
        "year-close-packet:test-user-123:analysis&id:2025:diy1"
    )
    assert captured["api_key"] == "sk_test_packet_key"
    long_key = main._packet_checkout_idempotency_key("u" * 240, "a" * 80, 2025)
    assert len(long_key) <= 255
    assert long_key.startswith("year-close-packet:")
    assert long_key != f"year-close-packet:{'u' * 240}:{'a' * 80}:2025:diy1"


def test_packet_helpers_do_not_assign_global_stripe_api_key():
    source = Path(main.__file__).read_text(encoding="utf-8")
    assert "stripe.api_key =" not in source
    assert "stripe.api_key=" not in source


def test_claim_matches_redacted_public_analysis_and_rejects_a_different_run():
    from year_close_packet import claimable_guest_packet_payload

    analysis_id = "guest-public-claim"
    private = {
        **SAMPLE_ANALYSIS,
        "analysis_id": analysis_id,
        "supplemental_1099": {
            **SAMPLE_ANALYSIS["supplemental_1099"],
            "lots": [{"symbol": "AMD", "proceeds": 10}],
        },
        "activity_book": {"transactions": [{"symbol": "AMD", "quantity": 1}]},
        "lot_match_report": {
            "matched": [{"symbol": "AMD", "quantity": 1}],
            "gap": [{"symbol": "NVDA", "quantity": 2}],
            "unmatched": [],
            "matched_count": 1,
            "gap_count": 1,
            "unmatched_count": 0,
        },
    }
    remember_analysis(analysis_id, "", private)
    public = {
        **private,
        "supplemental_1099": {**private["supplemental_1099"], "lots": []},
        "activity_book": {"transactions": []},
        "lot_match_report": {
            **private["lot_match_report"],
            "matched": [],
            "gap": [],
            "unmatched": [],
        },
    }

    claimed = claimable_guest_packet_payload(analysis_id, "test-user-123", public)
    assert claimed is not None
    assert claimed["lot_match_report"]["matched"] == [{"symbol": "AMD", "quantity": 1}]
    claimed_private = claimable_guest_packet_payload(
        analysis_id, "test-user-123", private
    )
    assert claimed_private is not None
    assert claimed_private["lot_match_report"]["gap"] == [{"symbol": "NVDA", "quantity": 2}]

    mismatch = {
        **public,
        "lot_match_report": {**public["lot_match_report"], "matched_count": 9},
    }
    assert claimable_guest_packet_payload(analysis_id, "test-user-123", mismatch) is None
    assert (
        claimable_guest_packet_payload(
            analysis_id,
            "test-user-123",
            {"analysis_id": analysis_id},
        )
        is None
    )
    assert PACKET_STORE[analysis_id]["user_id"] == ""


def test_concurrent_guest_history_returns_the_existing_row(monkeypatch):
    analysis_id = "guest-race"
    analysis = {**SAMPLE_ANALYSIS, "analysis_id": analysis_id}
    remember_analysis(analysis_id, "", analysis)
    existing = {
        "id": "hist-existing",
        "user_id": "test-user-123",
        "result": analysis,
    }
    lookups = iter([(None, True), (existing, True)])
    inserts = []
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: next(lookups),
    )

    def save_history(**kwargs):
        inserts.append(kwargs)
        raise main.HistoryInsertConflict("duplicate key")

    monkeypatch.setattr(main, "save_analysis_history", save_history)

    response = client.post(
        "/api/portfolio/history",
        json={"filename": "guest.csv", "analysis": analysis},
    )

    assert response.status_code == 200, response.text
    assert response.json()["id"] == "hist-existing"
    assert len(inserts) == 1
    assert PACKET_STORE[analysis_id]["user_id"] == "test-user-123"


def test_new_history_row_rolls_back_when_guest_snapshot_fails(monkeypatch):
    analysis_id = "guest-rollback"
    analysis = {**SAMPLE_ANALYSIS, "analysis_id": analysis_id}
    remember_analysis(analysis_id, "", analysis)
    deleted = []
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: (None, True),
    )
    monkeypatch.setattr(
        main,
        "save_analysis_history",
        lambda **kwargs: {"id": "hist-new", **kwargs},
    )
    monkeypatch.setattr(main, "save_packet_snapshot", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        main,
        "delete_analysis_by_id",
        lambda row_id, user_id: deleted.append((row_id, user_id)) or True,
    )

    response = client.post(
        "/api/portfolio/history",
        json={"filename": "guest.csv", "analysis": analysis},
    )

    assert response.status_code == 503
    assert deleted == [("hist-new", "test-user-123")]
    assert PACKET_STORE[analysis_id]["user_id"] == ""


def test_existing_history_is_not_deleted_when_guest_snapshot_fails(monkeypatch):
    analysis_id = "guest-existing"
    analysis = {**SAMPLE_ANALYSIS, "analysis_id": analysis_id}
    remember_analysis(analysis_id, "", analysis)
    existing = {"id": "hist-old", "user_id": "test-user-123", "result": analysis}
    deleted = []
    inserts = []
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args: (existing, True),
    )
    monkeypatch.setattr(
        main,
        "save_analysis_history",
        lambda **kwargs: inserts.append(kwargs),
    )
    monkeypatch.setattr(main, "save_packet_snapshot", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        main,
        "delete_analysis_by_id",
        lambda row_id, user_id: deleted.append((row_id, user_id)) or True,
    )

    response = client.post(
        "/api/portfolio/history",
        json={"filename": "guest.csv", "analysis": analysis},
    )

    assert response.status_code == 503
    assert inserts == []
    assert deleted == []
    assert PACKET_STORE[analysis_id]["user_id"] == ""


def test_webhook_after_history_delete_does_not_resurrect_private_payload(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    analysis_id = "analysis-sample-1"
    private = {
        **SAMPLE_ANALYSIS,
        "analysis_id": analysis_id,
        "lot_match_report": {
            "matched": [{"symbol": "AAPL", "quantity": 10}],
            "gap": [],
            "unmatched": [],
            "matched_count": 1,
            "gap_count": 0,
            "unmatched_count": 0,
        },
    }
    remember_analysis(analysis_id, "test-user-123", private)
    assert PACKET_STORE[analysis_id]["payload"]["lot_match_report"]["matched"]
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: False)
    event = _packet_checkout_event()
    event["data"]["object"]["metadata"]["tax_year"] = "2025"

    response = _post_signed_webhook(event)

    assert response.status_code == 200
    assert response.json()["granted"] is False
    snapshot = _FAKE_PACKET_SNAPSHOTS.get(("test-user-123", analysis_id))
    assert snapshot is None or not (
        isinstance(snapshot.get("packet_payload"), dict)
        and (snapshot["packet_payload"].get("lot_match_report") or {}).get("matched")
    )
    assert PACKET_STORE[analysis_id]["payload"]["lot_match_report"]["matched"] == [
        {"symbol": "AAPL", "quantity": 10}
    ]


def test_webhook_replay_keeps_grant_when_paid_snapshot_history_was_deleted(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    analysis_id = "analysis-sample-1"
    payload = {**SAMPLE_ANALYSIS, "analysis_id": analysis_id}
    paid_at = "2026-01-01T00:00:00+00:00"
    snapshot_client = _YearScopedSnapshotClient([{
        "analysis_id": analysis_id,
        "user_id": "test-user-123",
        "tax_year": 2025,
        "packet_payload": payload,
        "packet_session_id": "cs_test_paid_1",
        "paid_at": paid_at,
        "expires_at": None,
    }])
    monkeypatch.setattr(db, "get_supabase", lambda: snapshot_client)
    monkeypatch.setattr(main, "get_packet_snapshot", db.get_packet_snapshot)
    monkeypatch.setattr(main, "mark_packet_snapshot_paid", db.mark_packet_snapshot_paid)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    monkeypatch.setattr(main, "patch_analysis_result", lambda *_args: False)

    response = _post_signed_webhook(_packet_checkout_event(tax_year="2025"))

    assert response.status_code == 200, response.text
    assert response.json() == {"received": True, "granted": True}
    assert snapshot_client.rows[0]["paid_at"] == paid_at
    assert snapshot_client.rows[0]["packet_session_id"] == "cs_test_paid_1"
    assert snapshot_client.rows[0]["packet_payload"] == payload


def _stub_signed_in_analyze(monkeypatch, *, history_row, snapshot_result):
    saved_history = []
    snapshots = []

    monkeypatch.setattr(
        "main.fetch_current_prices",
        lambda symbols, fb=None, allow_network=True: (
            {symbol.upper(): 100.0 for symbol in symbols},
            [],
        ),
    )
    monkeypatch.setattr(
        "main.fetch_option_prices",
        lambda labels, fb=None, allow_network=True: ({}, []),
    )
    monkeypatch.setattr("main.prepare_positions_for_ai", lambda lots: [])
    monkeypatch.setattr(
        "main.load_activity_book_for_merge",
        lambda *args, **kwargs: db.ActivityBookLookup(),
    )
    monkeypatch.setattr(
        "main.upsert_activity_book",
        lambda *args, **kwargs: {"ok": True},
    )
    monkeypatch.setattr(
        "main.lookup_packet_grant_for_tax_year",
        lambda *args, **kwargs: ("cs_test_yeargrant", True),
    )
    monkeypatch.setattr("main.patch_analysis_result", lambda *args, **kwargs: True)

    def save_history(user_id, filename, summary, result_data=None):
        saved_history.append(result_data)
        return history_row

    def save_snapshot(*args, **kwargs):
        snapshots.append((args, kwargs))
        return snapshot_result

    monkeypatch.setattr(main, "save_analysis_history", save_history)
    monkeypatch.setattr(main, "save_packet_snapshot", save_snapshot)
    return saved_history, snapshots


def test_same_year_grant_snapshot_failure_keeps_private_lots_out_of_history(monkeypatch):
    from auth import get_optional_user

    saved_history, snapshots = _stub_signed_in_analyze(
        monkeypatch,
        history_row={"id": "hist-grant"},
        snapshot_result=None,
    )
    csv_path = Path(__file__).resolve().parent / "fixtures" / "year_close_2024.csv"
    pdf_path = Path(__file__).resolve().parents[2] / "docs" / "c15f7458-e9d5-4dfb-a985-351df5a36cde.pdf"
    monkeypatch.setitem(
        main.app.dependency_overrides,
        get_optional_user,
        lambda: "test-user-123",
    )
    response = client.post(
        "/api/portfolio/analyze?tax_year=2024",
        files={
            "file": ("year_close_2024.csv", csv_path.read_bytes(), "text/csv"),
            "supplemental_1099": (
                pdf_path.name,
                pdf_path.read_bytes(),
                "application/pdf",
            ),
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["packet_unlocked"] is False
    assert body["packet_session_id"] is None
    public_report = body["lot_match_report"]
    assert public_report["matched"] == []
    assert public_report["gap"] == []
    assert public_report["unmatched"] == []
    assert (
        public_report["matched_count"]
        + public_report["gap_count"]
        + public_report["unmatched_count"]
        >= 1
    )
    stored_report = PACKET_STORE[body["analysis_id"]]["payload"]["lot_match_report"]
    assert stored_report["matched"] or stored_report["gap"] or stored_report["unmatched"]
    assert saved_history
    saved_report = saved_history[0]["lot_match_report"]
    assert saved_report["matched"] == []
    assert saved_report["gap"] == []
    assert saved_report["unmatched"] == []
    assert not (saved_history[0].get("supplemental_1099") or {}).get("lots")
    assert not (saved_history[0].get("activity_book") or {}).get("transactions")
    assert snapshots

    monkeypatch.setattr(
        main,
        "get_analysis_by_id",
        lambda analysis_id, user_id, client=None: {
            "id": analysis_id,
            "user_id": user_id,
            "result": saved_history[0],
        },
    )
    monkeypatch.setattr(main, "get_supabase", lambda: object())
    loaded = client.get("/api/portfolio/analysis/hist-grant")
    assert loaded.status_code == 200, loaded.text
    loaded_report = loaded.json()["result"]["lot_match_report"]
    assert loaded_report["matched"] == []
    assert loaded_report["gap"] == []
    assert loaded_report["unmatched"] == []
    assert not (loaded.json()["result"].get("supplemental_1099") or {}).get("lots")


def test_paid_snapshot_is_not_saved_when_history_insert_fails(monkeypatch):
    from auth import get_optional_user

    _saved_history, snapshots = _stub_signed_in_analyze(
        monkeypatch,
        history_row=None,
        snapshot_result={"analysis_id": "should-not-save"},
    )
    csv_path = Path(__file__).resolve().parent / "fixtures" / "year_close_2024.csv"
    monkeypatch.setitem(
        main.app.dependency_overrides,
        get_optional_user,
        lambda: "test-user-123",
    )
    response = client.post(
        "/api/portfolio/analyze?tax_year=2024",
        files={
            "file": ("year_close_2024.csv", csv_path.read_bytes(), "text/csv"),
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["packet_unlocked"] is False
    assert body["packet_session_id"] is None
    assert body["analysis_id"] not in PACKET_STORE
    assert snapshots == []
    book = body.get("activity_book") or {}
    assert not book.get("transactions")


def test_paid_year_survives_restart_deleted_history_and_newer_rows(monkeypatch):
    """Pay once, then a later 2026 upload on a fresh process stays unlocked.

    The webhook is the only fulfillment path. Restart clears PACKET_STORE.
    History for the paid run is deleted, and any history read sees 21 newer
    rows that do not contain the paid Checkout session.
    """
    import uuid
    from auth import get_optional_user

    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    monkeypatch.setattr(
        "main.fetch_current_prices",
        lambda symbols, fb=None, allow_network=True: (
            {symbol.upper(): 100.0 for symbol in symbols},
            [],
        ),
    )
    monkeypatch.setattr(
        "main.fetch_option_prices",
        lambda labels, fb=None, allow_network=True: ({}, []),
    )
    monkeypatch.setattr("main.prepare_positions_for_ai", lambda lots: [])
    monkeypatch.setattr(
        "main.load_activity_book_for_merge",
        lambda *args, **kwargs: db.ActivityBookLookup(),
    )
    monkeypatch.setattr(
        "main.upsert_activity_book",
        lambda *args, **kwargs: {"ok": True},
    )

    inserted_rows = []

    class _HistoryInsert:
        def __init__(self):
            self.row = None
            self.op = None

        def table(self, name):
            assert name == "portfolio_analyses"
            self.op = None
            self.row = None
            return self

        def insert(self, row):
            self.op = "insert"
            self.row = row
            return self

        def select(self, *_args):
            if self.op != "insert":
                self.op = "select"
            return self

        def eq(self, *_args, **_kwargs):
            return self

        def filter(self, *_args, **_kwargs):
            return self

        def limit(self, *_args, **_kwargs):
            return self

        def execute(self):
            if self.op != "insert":
                return SimpleNamespace(data=[])
            inserted_rows.append(self.row)
            return SimpleNamespace(data=[{"id": self.row.get("id")}])

    def save_history(user_id, filename, summary, result_data=None):
        previous = db.get_supabase
        monkeypatch.setattr(db, "get_supabase", lambda: _HistoryInsert())
        try:
            return db.save_analysis_history(
                user_id,
                filename,
                summary,
                result_data=result_data,
            )
        finally:
            monkeypatch.setattr(db, "get_supabase", previous)

    def save_entitlement(analysis_id, user_id, tax_year, session_id, client=None, **_kwargs):
        key = (user_id, int(tax_year), session_id)
        existing = _FAKE_PACKET_ENTITLEMENTS.get(key)
        if existing:
            return dict(existing)
        row = {
            "analysis_id": analysis_id,
            "user_id": user_id,
            "tax_year": int(tax_year),
            "packet_session_id": session_id,
        }
        _FAKE_PACKET_ENTITLEMENTS[key] = row
        return dict(row)

    def lookup_grant(user_id, tax_year, client=None):
        for (owner, _analysis_id), row in _FAKE_PACKET_SNAPSHOTS.items():
            if owner != user_id or int(row.get("tax_year") or -1) != int(tax_year):
                continue
            session_id = row.get("packet_session_id")
            if (
                row.get("paid_at")
                and isinstance(session_id, str)
                and session_id.startswith("cs_")
            ):
                return session_id, True
        return None, True

    monkeypatch.setattr(main, "save_analysis_history", save_history)
    monkeypatch.setattr(main, "save_packet_entitlement", save_entitlement)
    monkeypatch.setattr(main, "lookup_packet_grant_for_tax_year", lookup_grant)

    header = (
        "Activity Date,Process Date,Settle Date,Instrument,Description,"
        "Trans Code,Quantity,Price,Amount\n"
    )
    first_csv = (
        header
        + "01/01/2026,01/01/2026,01/03/2026,AAPL,Apple,Buy,2,180.00,-360.00\n"
    ).encode()
    second_csv = (
        header
        + "02/02/2026,02/02/2026,02/04/2026,MSFT,Microsoft,Buy,1,400.00,-400.00\n"
    ).encode()
    monkeypatch.setitem(
        main.app.dependency_overrides,
        get_optional_user,
        lambda: "test-user-123",
    )
    first_response = client.post(
        "/api/portfolio/analyze?tax_year=2026",
        files={"file": ("ytd-2026.csv", first_csv, "text/csv")},
    )

    assert first_response.status_code == 200, first_response.text
    first = first_response.json()
    first_id = first["analysis_id"]
    uuid.UUID(first_id)
    assert inserted_rows[0]["id"] == first_id
    assert inserted_rows[0]["result"]["analysis_id"] == first_id

    event = _packet_checkout_event()
    event["data"]["object"]["id"] = "cs_paid_restart"
    event["data"]["object"]["metadata"]["analysis_id"] = first_id
    event["data"]["object"]["metadata"]["user_id"] = "test-user-123"
    event["data"]["object"]["metadata"]["tax_year"] = "2026"
    webhook = _post_signed_webhook(event)
    assert webhook.status_code == 200, webhook.text
    assert webhook.json()["granted"] is True
    entitlement_key = ("test-user-123", 2026, "cs_paid_restart")
    assert list(_FAKE_PACKET_ENTITLEMENTS) == [entitlement_key]
    assert _FAKE_PACKET_ENTITLEMENTS[entitlement_key]["analysis_id"] == first_id

    reset_packet_store()
    deleted = []
    packet_lookup = main.lookup_analysis_for_entitlement
    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda analysis_id, user_id: (
            (
                {
                    "id": analysis_id,
                    "user_id": user_id,
                    "result": {"analysis_id": analysis_id},
                },
                True,
            )
            if analysis_id == first_id
            else (None, True)
        ),
    )
    monkeypatch.setattr(
        main,
        "delete_analysis_by_id",
        lambda row_id, user_id: deleted.append((row_id, user_id)) or True,
    )
    removed = client.delete(f"/api/portfolio/analysis/{first_id}")
    assert removed.status_code == 200, removed.text
    assert deleted == [(first_id, "test-user-123")]
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", packet_lookup)
    for row in _FAKE_PACKET_SNAPSHOTS.values():
        if row.get("paid_at") and row.get("analysis_id") == first_id:
            row["packet_payload"] = None
            assert row["packet_session_id"] == "cs_paid_restart"

    history_reads = []

    def get_history(user_id, limit=20, client=None):
        rows = [
            {
                "id": f"newer-{index}",
                "user_id": user_id,
                "summary": {},
                "result": {
                    "analysis_id": f"newer-{index}",
                    "packet_unlocked": True,
                    "packet_session_id": f"cs_decoy_{index}",
                    "tax_profile": {"tax_year": 2026},
                },
            }
            for index in range(21)
        ]
        history_reads.append({"user_id": user_id, "limit": limit, "rows": rows})
        return rows

    monkeypatch.setattr(main, "get_analysis_history", get_history)
    monkeypatch.setattr(db, "get_analysis_history", get_history)

    second_response = client.post(
        "/api/portfolio/analyze?tax_year=2026",
        files={"file": ("later-2026.csv", second_csv, "text/csv")},
    )

    assert second_response.status_code == 200, second_response.text
    second = second_response.json()
    second_id = second["analysis_id"]
    assert second_id != first_id
    assert second["packet_unlocked"] is True
    assert second["packet_session_id"] == "cs_paid_restart"
    assert inserted_rows[1]["id"] == second_id
    for read in history_reads:
        assert len(read["rows"]) == 21
        sessions = {
            (row.get("result") or {}).get("packet_session_id") for row in read["rows"]
        }
        assert "cs_paid_restart" not in sessions
        assert second["packet_session_id"] not in sessions

    created = []

    def create(*_args, **kwargs):
        created.append(kwargs)
        raise AssertionError("stripe.checkout.Session.create must not run")

    monkeypatch.setattr(main.stripe.checkout.Session, "create", create)
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: _stripe_object_session(
            id="cs_paid_restart",
            metadata={
                "product": PACKET_METADATA_PRODUCT,
                "analysis_id": first_id,
                "user_id": "test-user-123",
                "tax_year": "2026",
            },
        ),
    )
    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": second_id, "analysis": second},
    )
    assert checkout.status_code == 200, checkout.text
    assert checkout.json()["already_paid"] is True
    assert checkout.json()["session_id"] == "cs_paid_restart"
    assert created == []
    assert _FAKE_PACKET_ENTITLEMENTS[entitlement_key]["analysis_id"] == first_id


_FOLLOWUP_UUID = "abababab-abab-4aba-8aba-abababababab"


def _marker_pdf(monkeypatch):
    monkeypatch.setattr(
        main,
        "render_packet_pdf",
        lambda payload: f"YEAR:{payload.get('marker')}".encode(),
    )


def _snapshot_row(analysis_id, user, year, payload, *, session_id, paid_at, expires_at=None):
    return {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": year,
        "packet_payload": payload,
        "packet_session_id": session_id,
        "paid_at": paid_at,
        "expires_at": expires_at,
    }


def test_persist_non_string_analysis_id_is_400():
    response = client.post(
        "/api/portfolio/history",
        json={
            "filename": "guest.csv",
            "analysis": {"analysis_id": 12345, "positions": []},
        },
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "analysis_id is required"


def test_ensure_skips_recase_when_canonical_history_row_exists(monkeypatch):
    canonical = _FOLLOWUP_UUID
    user = "test-user-123"
    upper_row = {
        "id": "row-a",
        "user_id": user,
        "result": {
            "analysis_id": canonical.upper(),
            "analysis_tax_year": 2025,
            "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        },
    }
    patches = []

    def lookup(_analysis_id, _user_id):
        return upper_row, True

    def patch(_analysis_id, _user_id, body):
        patches.append(dict(body))
        upper_row["result"].update(body)
        return True

    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lookup)
    monkeypatch.setattr(main, "patch_analysis_result", patch)
    monkeypatch.setattr(main, "canonical_history_embedded_on_other_row", lambda *_args: True)

    assert main._ensure_packet_history_row(canonical, user, 2025) is True
    assert patches == []
    assert upper_row["result"]["analysis_id"] == canonical.upper()

    monkeypatch.setattr(main, "canonical_history_embedded_on_other_row", lambda *_args: False)
    assert main._ensure_packet_history_row(canonical, user, 2025) is True
    assert patches == [{"analysis_id": canonical}]
    assert upper_row["result"]["analysis_id"] == canonical


class _HistoryEmbedClient:
    def __init__(self, eq_data, ilike_data):
        self.eq_data = eq_data
        self.ilike_data = ilike_data
        self.steps = []

    def table(self, _name):
        return _HistoryEmbedQuery(self)


class _HistoryEmbedQuery:
    def __init__(self, owner):
        self.owner = owner
        self.operator = "eq"
        self._neq = None

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, *_args, **_kwargs):
        return self

    def filter(self, _column, operator, _value):
        self.operator = operator
        return self

    def neq(self, column, value):
        self._neq = (column, value)
        self.owner.steps.append(("neq", column, value))
        return self

    def limit(self, count):
        self.owner.steps.append(("limit", count))
        return self

    def execute(self):
        data = self.owner.ilike_data if self.operator == "ilike" else self.owner.eq_data
        # Production always limit(1). Drop the excluded id first, or the
        # current row hides the sibling that shares the embedded UUID.
        if isinstance(data, list):
            if self._neq is not None:
                column, value = self._neq
                data = [
                    row for row in data
                    if not (
                        isinstance(row, dict) and str(row.get(column)) == str(value)
                    )
                ]
            data = data[:1]
        return SimpleNamespace(data=data)


def test_canonical_history_eq_excludes_current_row_and_finds_sibling(monkeypatch):
    """Exact read drops the row being patched before limit(1).

    The current row is first and embeds the same canonical UUID as the
    sibling. Without neq, limit(1) returns only that row and re-case runs.
    """
    canonical = _FOLLOWUP_UUID
    user = "test-user-123"
    upper_row = {
        "id": "row-upper",
        "user_id": user,
        "result": {
            "analysis_id": canonical.upper(),
            "analysis_tax_year": 2025,
            "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        },
    }
    current = {
        "id": "row-upper",
        "user_id": user,
        "result": {"analysis_id": canonical},
    }
    sibling = {
        "id": "row-other",
        "user_id": user,
        "result": {"analysis_id": canonical},
    }
    patches = []
    client_embed = _HistoryEmbedClient([current, sibling], [])
    monkeypatch.setattr(db, "get_supabase", lambda: client_embed)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_a: (upper_row, True))
    monkeypatch.setattr(
        main,
        "patch_analysis_result",
        lambda *_a: patches.append(True) or True,
    )
    assert db.canonical_history_embedded_on_other_row(user, canonical, "row-upper") is True
    assert client_embed.steps == [
        ("neq", "id", "row-upper"),
        ("limit", 1),
    ]
    assert main._ensure_packet_history_row(canonical, user, 2025) is True
    assert patches == []
    assert upper_row["result"]["analysis_id"] == canonical.upper()


def test_canonical_history_non_list_payload_does_not_recase(monkeypatch):
    canonical = _FOLLOWUP_UUID
    user = "test-user-123"
    upper_row = {
        "id": "row-upper",
        "user_id": user,
        "result": {
            "analysis_id": canonical.upper(),
            "analysis_tax_year": 2025,
            "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        },
    }
    patches = []
    monkeypatch.setattr(db, "get_supabase", lambda: _HistoryEmbedClient(None, []))
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_a: (upper_row, True))
    monkeypatch.setattr(
        main,
        "patch_analysis_result",
        lambda *_a: patches.append(True) or True,
    )
    assert db.canonical_history_embedded_on_other_row(user, canonical, "row-upper") is None
    assert main._ensure_packet_history_row(canonical, user, 2025) is None
    assert patches == []
    assert upper_row["result"]["analysis_id"] == canonical.upper()


def test_checkout_year_conflict_does_not_relabel_history(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "analysis-history-stays-2025"
    payload = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        "marker": "pdf-2025",
    }
    remember_analysis(aid, user, payload)
    _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            aid, user, 2025, payload, session_id="cs_A", paid_at="2026-01-01T00:00:00+00:00",
        )],
    )
    _marker_pdf(monkeypatch)
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )
    history_patches = []

    def tracking_patch(analysis_id, user_id, body):
        history_patches.append(body)
        return True

    monkeypatch.setattr(main, "patch_analysis_result", tracking_patch)

    first = client.get("/api/year-close-packet/download", params={"analysis_id": aid})
    assert first.status_code == 200, first.text
    assert b"pdf-2025" in first.content

    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={
            "analysis_id": aid,
            "analysis": {
                **payload,
                "analysis_tax_year": 2026,
                "tax_profile": {"tax_year": 2026, "filing_status": "single"},
            },
        },
    )
    assert checkout.status_code == 409, checkout.text
    assert checkout.json()["detail"] == _PAID_OTHER_YEAR_DETAIL
    assert created == []
    assert history_patches == []
    stored = PACKET_STORE[aid]["payload"]
    assert stored["analysis_tax_year"] == 2025

    second = client.get("/api/year-close-packet/download", params={"analysis_id": aid})
    assert second.status_code == 200, second.text
    assert b"pdf-2025" in second.content


def test_checkout_scan_outage_is_503_and_does_not_open_stripe(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    analysis = {**SAMPLE_ANALYSIS, "analysis_id": aid}
    remember_analysis(aid, user, analysis)

    class _ScanOutageClient:
        def __init__(self):
            self.inserts = []
            self.selects = 0

        def rpc(self, *_args, **_kwargs):
            raise RuntimeError("cleanup unavailable")

        def table(self, _name):
            return _ScanOutageQuery(self)

    class _ScanOutageQuery:
        def __init__(self, owner):
            self.owner = owner
            self.filters = []
            self.op = "select"

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, *_args, **_kwargs):
            return self

        def order(self, *_args, **_kwargs):
            return self

        def limit(self, *_args, **_kwargs):
            return self

        def is_(self, *_args, **_kwargs):
            return self

        def filter(self, _column, operator, _value):
            self.filters.append(operator)
            return self

        def insert(self, row):
            self.op = "insert"
            self.owner.inserts.append(row)
            return self

        def execute(self):
            if self.op == "insert":
                return SimpleNamespace(data=[{"analysis_id": aid}])
            self.owner.selects += 1
            raise RuntimeError("packet snapshot read down")

    outage = _ScanOutageClient()
    monkeypatch.setattr(db, "get_supabase", lambda: outage)
    # The year is already known, so the preliminary snapshot read is the autouse
    # miss. The canonical save read is the one that fails.
    monkeypatch.setattr(main, "save_packet_snapshot", db.save_packet_snapshot)
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs) or (_ for _ in ()).throw(AssertionError("stripe")),
    )
    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": aid, "analysis": analysis},
    )
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == (
        "Could not securely save the packet before checkout. Please retry."
    )
    assert created == []
    assert outage.inserts == []
    assert response.json().get("already_paid") is not True
    assert outage.selects >= 1
    assert PACKET_STORE[aid]["paid"] is not True


def test_same_spelling_two_entitlement_years_stay_ambiguous(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    canonical = _FOLLOWUP_UUID
    snapshot_client = _wire_real_snapshot_client(monkeypatch, [])
    snapshot_client.entitlements.extend([
        {
            "analysis_id": canonical,
            "user_id": user,
            "tax_year": 2024,
            "packet_session_id": "cs_x",
        },
        {
            "analysis_id": canonical,
            "user_id": user,
            "tax_year": 2025,
            "packet_session_id": "cs_y",
        },
    ])
    monkeypatch.setattr(main, "lookup_packet_entitlements_for_analysis", db.lookup_packet_entitlements_for_analysis)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_a, **_k: (None, True))
    rows, ok = db.lookup_packet_entitlements_for_analysis(user, canonical, client=snapshot_client)
    assert ok is True
    assert {row["packet_session_id"] for row in rows} == {"cs_x", "cs_y"}
    assert {int(row["tax_year"]) for row in rows} == {2024, 2025}
    assert main._resolve_packet_tax_year_for_identity(canonical, user) == (None, True)
    created = []
    monkeypatch.setattr(main.stripe.checkout.Session, "create", lambda **kwargs: created.append(kwargs))
    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": canonical, "analysis": {"analysis_id": canonical, "summary": {}}},
    )
    assert checkout.status_code == 409, checkout.text
    assert checkout.json()["detail"] == main.PACKET_YEAR_AMBIGUOUS_DETAIL
    assert created == []


def test_checkout_history_mismatch_does_not_reyear_unpaid_snapshot(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "analysis-draft-stays-2025"
    payload = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        "marker": "draft-2025",
    }
    remember_analysis(aid, user, payload)
    # remember_analysis folds tax_profile.tax_year into analysis_tax_year and
    # drops the profile. Checkout history is the stored payload shape.
    PACKET_STORE[aid]["payload"] = payload
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            aid, user, 2025, payload,
            session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
        )],
    )
    created = []
    monkeypatch.setattr(main.stripe.checkout.Session, "create", lambda **kwargs: created.append(kwargs))
    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={
            "analysis_id": aid,
            "analysis": {
                **payload,
                "analysis_tax_year": 2026,
                "tax_profile": {"tax_year": 2026, "filing_status": "single"},
            },
        },
    )
    assert checkout.status_code == 409, checkout.text
    assert checkout.json()["detail"] == main.PACKET_HISTORY_YEAR_MISMATCH_DETAIL
    assert checkout.json()["detail"] != main.PACKET_PAID_OTHER_YEAR_DETAIL
    assert created == []
    assert snapshot_client.rows[0]["tax_year"] == 2025
    loaded, loaded_ok = db.get_packet_snapshot(aid, user, tax_year=2025, client=snapshot_client)
    assert loaded_ok is True
    assert loaded["packet_payload"]["marker"] == "draft-2025"
    stored = PACKET_STORE[aid]["payload"]
    assert stored["analysis_tax_year"] == 2025
    assert stored["tax_profile"]["tax_year"] == 2025


def test_paid_same_year_profile_mismatch_is_already_paid(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "analysis-paid-profile-mismatch"
    payload = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "marker": "paid-2025",
    }
    remember_analysis(aid, user, payload)
    # Same fold: keep analysis_tax_year 2025 and tax_profile.tax_year 2024
    # as separate stored fields so only the profile disagrees.
    PACKET_STORE[aid]["payload"] = payload
    _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            aid, user, 2025, payload,
            session_id="cs_paid", paid_at="2026-01-01T00:00:00+00:00",
        )],
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_grant_for_tax_year",
        lambda *_args, **_kwargs: ("cs_paid", True),
    )
    created = []
    monkeypatch.setattr(main.stripe.checkout.Session, "create", lambda **kwargs: created.append(kwargs))
    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": aid, "analysis": payload},
    )
    assert checkout.status_code == 200, checkout.text
    assert checkout.json()["already_paid"] is True
    assert checkout.json()["session_id"] == "cs_paid"
    assert checkout.json().get("detail") != main.PACKET_PAID_OTHER_YEAR_DETAIL
    assert created == []
    assert PACKET_STORE[aid]["payload"]["tax_profile"]["tax_year"] == 2024
    assert PACKET_STORE[aid]["payload"]["analysis_tax_year"] == 2025


def _seed_raw_history(aid, user, payload):
    """Store the payload as history reads it. remember_analysis folds years."""
    remember_analysis(aid, user, payload)
    PACKET_STORE[aid]["payload"] = payload


def _mutating_history_patch(monkeypatch):
    """Write ensure/unlock patches into PACKET_STORE so a profile write shows."""

    def apply_patch(analysis_id, _user, body):
        stored = PACKET_STORE[analysis_id]["payload"]
        stored.update(body)
        return True

    monkeypatch.setattr(main, "patch_analysis_result", apply_patch)


def _bind_grant_writers(monkeypatch, *, aid, user, payload, session_id, tax_year=2025):
    _test_stripe_env(monkeypatch)
    _seed_raw_history(aid, user, payload)
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            aid, user, tax_year, payload,
            session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
        )],
    )
    _mutating_history_patch(monkeypatch)
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    session = _stripe_object_session(
        id=session_id,
        metadata={
            "analysis_id": aid,
            "user_id": user,
            "tax_year": str(tax_year),
        },
    )
    monkeypatch.setattr(main.stripe.checkout.Session, "retrieve", lambda *_a, **_k: session)
    return snapshot_client


def _conflict_analysis_ids(snapshot_client):
    ids = [
        str(row.get("analysis_id") or "")
        for row in snapshot_client.entitlements
    ]
    ids.extend(
        str(row.get("analysis_id") or "")
        for row in _FAKE_PACKET_ENTITLEMENTS.values()
    )
    return [item for item in ids if item.startswith("conflict:")]


def test_paid_same_year_profile_mismatch_confirm_grants(monkeypatch):
    user = "test-user-123"
    aid = "analysis-profile-grant-confirm"
    session_id = "cs_profile_confirm"
    payload = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "marker": "profile-grant",
    }
    snapshot_client = _bind_grant_writers(
        monkeypatch, aid=aid, user=user, payload=payload, session_id=session_id,
    )
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_id, "analysis_id": aid},
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["paid"] is True
    assert _conflict_analysis_ids(snapshot_client) == []
    assert snapshot_client.rows[0]["paid_at"]
    assert snapshot_client.rows[0]["packet_session_id"] == session_id
    stored = PACKET_STORE[aid]["payload"]
    assert stored["tax_profile"]["tax_year"] == 2024
    assert stored["analysis_tax_year"] == 2025


def test_paid_same_year_profile_mismatch_webhook_grants(monkeypatch):
    user = "test-user-123"
    aid = "analysis-profile-grant-webhook"
    session_id = "cs_profile_webhook"
    payload = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "marker": "profile-grant",
    }
    snapshot_client = _bind_grant_writers(
        monkeypatch, aid=aid, user=user, payload=payload, session_id=session_id,
    )
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    webhook = _post_signed_webhook(
        _packet_checkout_event(
            analysis_id=aid,
            user_id=user,
            tax_year=2025,
            session_id=session_id,
            event_id="evt_profile_grant",
        )
    )
    assert webhook.status_code == 200, webhook.text
    assert webhook.json()["granted"] is True
    assert _conflict_analysis_ids(snapshot_client) == []
    assert snapshot_client.rows[0]["paid_at"]
    assert snapshot_client.rows[0]["packet_session_id"] == session_id
    stored = PACKET_STORE[aid]["payload"]
    assert stored["tax_profile"]["tax_year"] == 2024
    assert stored["analysis_tax_year"] == 2025


def test_analysis_tax_year_disagreement_confirm_is_one_conflict_receipt(monkeypatch):
    user = "test-user-123"
    aid = "analysis-year-disagreement"
    session_id = "cs_analysis_conflict"
    payload = {
        "analysis_id": aid,
        "analysis_tax_year": 2024,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        "marker": "stay-unpaid",
    }
    snapshot_client = _bind_grant_writers(
        monkeypatch, aid=aid, user=user, payload=payload, session_id=session_id,
    )
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_id, "analysis_id": aid},
    )
    assert confirm.status_code == 409, confirm.text
    assert "PACKET_GRANT_YEAR_CONFLICT" in confirm.text
    assert _conflict_analysis_ids(snapshot_client) == [f"conflict:{aid}"]
    assert snapshot_client.rows[0]["paid_at"] is None
    assert snapshot_client.rows[0]["packet_session_id"] is None
    stored = PACKET_STORE[aid]["payload"]
    assert stored["analysis_tax_year"] == 2024
    assert stored["tax_profile"]["tax_year"] == 2025


def test_missing_analysis_year_profile_only_confirm_fills_analysis_year_and_downloads(monkeypatch):
    user = "test-user-123"
    aid = "analysis-missing-analysis-year"
    session_id = "cs_fill_analysis_year"
    payload = {
        "analysis_id": aid,
        "marker": "filled-2025",
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
    }
    assert "analysis_tax_year" not in payload
    snapshot_client = _bind_grant_writers(
        monkeypatch, aid=aid, user=user, payload=payload, session_id=session_id,
    )
    _marker_pdf(monkeypatch)
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_id, "analysis_id": aid},
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["paid"] is True
    stored = PACKET_STORE[aid]["payload"]
    assert stored["analysis_tax_year"] == 2025
    assert stored["tax_profile"]["tax_year"] == 2024
    assert _conflict_analysis_ids(snapshot_client) == []
    assert snapshot_client.rows[0]["paid_at"]
    assert snapshot_client.rows[0]["packet_session_id"] == session_id
    downloaded = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": aid},
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.headers["content-type"].startswith("application/pdf")
    assert b"filled-2025" in downloaded.content


def test_conflict_prefix_analysis_id_is_400(monkeypatch):
    _test_stripe_env(monkeypatch)
    reserved = f"conflict:{_FOLLOWUP_UUID}"
    created = []
    monkeypatch.setattr(main.stripe.checkout.Session, "create", lambda **kwargs: created.append(kwargs))
    history = client.post(
        "/api/portfolio/history",
        json={"filename": "guest.csv", "analysis": {"analysis_id": reserved, "positions": []}},
    )
    assert history.status_code == 400, history.text
    assert history.json()["detail"] == "analysis_id is reserved"
    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": reserved, "analysis": {"analysis_id": reserved, "summary": {}}},
    )
    assert checkout.status_code == 400, checkout.text
    assert checkout.json()["detail"] == "analysis_id is reserved"
    assert created == []
    assert _FAKE_PACKET_SNAPSHOTS == {}
    fetched = client.get(f"/api/portfolio/analysis/{reserved}")
    deleted = client.delete(f"/api/portfolio/analysis/{reserved}")
    downloaded = client.get("/api/year-close-packet/download", params={"analysis_id": reserved})
    assert fetched.status_code == 400 and fetched.json()["detail"] == "analysis_id is reserved"
    assert deleted.status_code == 400 and deleted.json()["detail"] == "analysis_id is reserved"
    assert downloaded.status_code == 400 and downloaded.json()["detail"] == "analysis_id is reserved"


def test_existing_conflict_receipt_stays_conflict_after_year_clears(monkeypatch, caplog):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    canonical = _FOLLOWUP_UUID
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            canonical, user, 2025,
            {"marker": "unpaid", "analysis_tax_year": 2025},
            session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
        )],
    )
    snapshot_client.entitlements.append({
        "analysis_id": f"conflict:{canonical}",
        "user_id": user,
        "tax_year": 2025,
        "packet_session_id": "cs_charged",
    })
    monkeypatch.setattr(main, "lookup_packet_session_entitlement", db.lookup_packet_session_entitlement)
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    session = _stripe_object_session(
        id="cs_charged",
        metadata={
            "analysis_id": canonical,
            "user_id": user,
            "tax_year": "2025",
        },
    )
    with caplog.at_level(logging.ERROR):
        granted = main._persist_packet_grant(session, canonical, user)
    assert granted == main.PACKET_GRANT_CONFLICT_RECEIPT
    assert snapshot_client.rows[0]["paid_at"] is None
    assert len(snapshot_client.entitlements) == 1
    assert snapshot_client.entitlements[0]["analysis_id"] == f"conflict:{canonical}"
    looked, looked_ok = db.lookup_packet_entitlement_for_tax_year(user, 2025, client=snapshot_client)
    assert looked_ok is True and looked is None
    assert not any(record.levelno >= logging.ERROR for record in caplog.records)


def test_history_not_ready_grant_scans_paid_other_year(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    canonical = _FOLLOWUP_UUID
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [
            _snapshot_row(
                canonical, user, 2026,
                {"marker": "draft-2026", "analysis_tax_year": 2026},
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                canonical, user, 2025,
                {"marker": "paid-2025", "analysis_tax_year": 2025},
                session_id="cs_paid", paid_at="2026-01-01T00:00:00+00:00",
            ),
        ],
    )
    monkeypatch.setattr(main, "_ensure_packet_history_row", lambda *_a, **_k: False)
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    session = _stripe_object_session(
        id="cs_charged_2026",
        metadata={"analysis_id": canonical, "user_id": user, "tax_year": "2026"},
    )
    granted = main._persist_packet_grant(session, canonical, user)
    assert granted == main.PACKET_GRANT_YEAR_CONFLICT
    assert snapshot_client.rows[0]["paid_at"] is None
    assert snapshot_client.rows[1]["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert snapshot_client.rows[1]["packet_session_id"] == "cs_paid"
    receipts = [
        row for row in snapshot_client.entitlements
        if str(row.get("analysis_id") or "").startswith("conflict:")
    ]
    assert len(receipts) == 1
    assert receipts[0]["packet_session_id"] == "cs_charged_2026"
    assert int(receipts[0]["tax_year"]) == 2026


def test_download_two_paid_spellings_without_session_is_503(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    canonical = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", _no_history_lookup)
    _marker_pdf(monkeypatch)
    _wire_real_snapshot_client(
        monkeypatch,
        [
            _snapshot_row(
                canonical, user, 2024,
                {"marker": "YEAR:2024", "analysis_tax_year": 2024},
                session_id="cs_2024", paid_at="2026-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                canonical, user, 2025,
                {"marker": "YEAR:2025", "analysis_tax_year": 2025},
                session_id="cs_2025", paid_at="2026-02-01T00:00:00+00:00",
            ),
        ],
    )
    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": canonical},
    )
    assert response.status_code == 503, response.text
    assert not response.content.startswith(b"%PDF")
    assert b"YEAR:" not in response.content


def test_both_spellings_same_year_download_checkout_confirm_mark(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    user = "test-user-123"
    canonical = _FOLLOWUP_UUID
    paid_payload = {"analysis_id": canonical, "marker": "PAID", "analysis_tax_year": 2025}
    unpaid_payload = {"analysis_id": canonical, "marker": "UNPAID", "analysis_tax_year": 2025}
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [
            _snapshot_row(
                canonical, user, 2025, unpaid_payload,
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                canonical, user, 2025, paid_payload,
                session_id="cs_test_paid_1", paid_at="2026-01-01T00:00:00+00:00",
            ),
        ],
    )
    remember_analysis(canonical, user, {**SAMPLE_ANALYSIS, "analysis_id": canonical, "analysis_tax_year": 2025, "tax_profile": {"tax_year": 2025}})
    _marker_pdf(monkeypatch)

    def grant(user_id, tax_year, client=None):
        for row in snapshot_client.rows:
            if row.get("paid_at") and int(row["tax_year"]) == int(tax_year):
                return row.get("packet_session_id"), True
        return None, True

    monkeypatch.setattr(main, "lookup_packet_grant_for_tax_year", grant)
    created = []
    monkeypatch.setattr(main.stripe.checkout.Session, "create", lambda **kwargs: created.append(kwargs))
    session = _stripe_object_session(
        id="cs_test_paid_1",
        metadata={"analysis_id": canonical.upper(), "user_id": user, "tax_year": "2025"},
    )
    monkeypatch.setattr(main.stripe.checkout.Session, "retrieve", lambda *_a, **_k: session)

    downloaded = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": canonical, "session_id": "cs_test_paid_1"},
    )
    assert downloaded.status_code == 200, downloaded.text
    assert b"PAID" in downloaded.content
    assert b"UNPAID" not in downloaded.content

    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": canonical, "analysis": {**SAMPLE_ANALYSIS, "analysis_id": canonical, "analysis_tax_year": 2025, "tax_profile": {"tax_year": 2025}}},
    )
    assert checkout.status_code == 200, checkout.text
    assert checkout.json()["already_paid"] is True
    assert created == []
    assert snapshot_client.rows[0]["paid_at"] is None
    paid_at_before = snapshot_client.rows[1]["paid_at"]
    session_before = snapshot_client.rows[1]["packet_session_id"]

    webhook = _post_signed_webhook(
        _packet_checkout_event(
            analysis_id=canonical.upper(),
            tax_year="2025",
            event_id="evt_same_year_replay",
        )
    )
    assert webhook.status_code == 200, webhook.text
    assert webhook.json()["granted"] is True
    assert snapshot_client.rows[0]["analysis_id"] == canonical
    assert snapshot_client.rows[0]["paid_at"] is None
    assert snapshot_client.rows[1]["paid_at"] == paid_at_before
    assert snapshot_client.rows[1]["packet_session_id"] == session_before

    confirmed = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": "cs_test_paid_1", "analysis_id": canonical},
    )
    assert confirmed.status_code == 200, confirmed.text
    assert snapshot_client.rows[0]["paid_at"] is None
    assert snapshot_client.rows[1]["paid_at"] == paid_at_before
    assert snapshot_client.rows[1]["packet_session_id"] == session_before
    assert db.mark_packet_snapshot_paid(canonical, user, 2025, "cs_test_paid_1", client=snapshot_client) is True
    assert snapshot_client.rows[0]["paid_at"] is None
    assert snapshot_client.rows[1]["paid_at"] == paid_at_before
    assert snapshot_client.rows[1]["packet_session_id"] == session_before


def test_different_session_same_year_mark_keeps_unpaid_sibling_and_one_conflict_receipt(monkeypatch, caplog):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    user = "test-user-123"
    canonical = _FOLLOWUP_UUID
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [
            _snapshot_row(
                canonical, user, 2025,
                {"marker": "UNPAID", "analysis_tax_year": 2025},
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                canonical, user, 2025,
                {"marker": "PAID", "analysis_tax_year": 2025},
                session_id="cs_test_paid_1", paid_at="2026-01-01T00:00:00+00:00",
            ),
        ],
    )
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    monkeypatch.setattr(main, "lookup_packet_grant_for_tax_year", lambda *_a, **_k: (None, True))
    remember_analysis(
        canonical, user,
        {**SAMPLE_ANALYSIS, "analysis_id": canonical, "analysis_tax_year": 2025, "tax_profile": {"tax_year": 2025}},
    )
    session = _stripe_object_session(
        id="cs_other",
        metadata={"analysis_id": canonical, "user_id": user, "tax_year": "2025"},
    )
    monkeypatch.setattr(main.stripe.checkout.Session, "retrieve", lambda *_a, **_k: session)
    with caplog.at_level(logging.ERROR):
        webhook = _post_signed_webhook(
            _packet_checkout_event(
                analysis_id=canonical,
                tax_year="2025",
                event_id="evt_same_year_other_session",
                session_id="cs_other",
            )
        )
        confirm = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": "cs_other", "analysis_id": canonical},
        )
    assert webhook.status_code == 200, webhook.text
    assert webhook.json()["granted"] is False
    assert confirm.status_code == 409, confirm.text
    assert "different tax year" not in confirm.text
    receipts = [
        row for row in snapshot_client.entitlements
        if str(row.get("analysis_id") or "").startswith("conflict:")
    ]
    assert len(receipts) == 1
    assert receipts[0]["packet_session_id"] == "cs_other"
    assert snapshot_client.rows[0]["paid_at"] is None
    assert snapshot_client.rows[1]["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert snapshot_client.rows[1]["packet_session_id"] == "cs_test_paid_1"
    error_lines = [
        record.message for record in caplog.records if record.levelno >= logging.ERROR
    ]
    assert len(error_lines) == 1
    assert "PACKET_GRANT_SAME_YEAR_DUPLICATE" in error_lines[0]
    assert "cs_other" in error_lines[0]


def test_both_spellings_cross_year_download_checkout_webhook_mark(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    user = "test-user-123"
    canonical = _FOLLOWUP_UUID
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", _no_history_lookup)
    _marker_pdf(monkeypatch)
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [
            _snapshot_row(
                canonical, user, 2025,
                {"marker": "Y2025", "analysis_tax_year": 2025},
                session_id="cs_a", paid_at="2026-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                canonical, user, 2026,
                {"marker": "Y2026", "analysis_tax_year": 2026},
                session_id="cs_b", paid_at="2026-02-01T00:00:00+00:00",
            ),
        ],
    )
    created = []
    monkeypatch.setattr(main.stripe.checkout.Session, "create", lambda **kwargs: created.append(kwargs))

    def retrieve(session_id, **_kwargs):
        year = "2025" if session_id == "cs_a" else "2026"
        return _stripe_object_session(
            id=session_id,
            metadata={"analysis_id": canonical, "user_id": user, "tax_year": year},
        )

    monkeypatch.setattr(main.stripe.checkout.Session, "retrieve", retrieve)
    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": canonical, "analysis": {"analysis_id": canonical, "summary": {}}},
    )
    assert checkout.status_code == 409, checkout.text
    assert checkout.json()["detail"] == main.PACKET_YEAR_AMBIGUOUS_DETAIL
    assert created == []

    got_a = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": canonical, "session_id": "cs_a"},
    )
    got_b = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": canonical.upper(), "session_id": "cs_b"},
    )
    assert got_a.status_code == 200 and b"Y2025" in got_a.content
    assert got_b.status_code == 200 and b"Y2026" in got_b.content

    before = [dict(row) for row in snapshot_client.rows]
    webhook = _post_signed_webhook(
        _packet_checkout_event(
            analysis_id=canonical.upper(),
            tax_year="2027",
            event_id="evt_third_year",
        )
    )
    assert webhook.status_code == 200, webhook.text
    assert webhook.json()["granted"] is False
    assert snapshot_client.rows == before
    receipt = _FAKE_PACKET_ENTITLEMENTS[(user, 2027, "cs_test_paid_1")]
    assert receipt["analysis_id"] == f"conflict:{canonical}"
    with pytest.raises(db.PacketSnapshotYearConflict):
        db.mark_packet_snapshot_paid(canonical, user, 2027, "cs_new", client=snapshot_client)
    assert snapshot_client.rows == before


def test_checkout_upper_paid_blocks_canonical_other_year(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    canonical = _FOLLOWUP_UUID
    _wire_real_snapshot_client(
        monkeypatch,
        [
            _snapshot_row(
                canonical, user, 2026,
                {"marker": "unpaid-2026", "analysis_tax_year": 2026},
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                canonical, user, 2025,
                {"marker": "paid-2025", "analysis_tax_year": 2025},
                session_id="cs_A", paid_at="2026-01-01T00:00:00+00:00",
            ),
        ],
    )
    created = []
    monkeypatch.setattr(main.stripe.checkout.Session, "create", lambda **kwargs: created.append(kwargs))
    year_2026 = {
        **SAMPLE_ANALYSIS,
        "analysis_id": canonical,
        "analysis_tax_year": 2026,
        "tax_profile": {"tax_year": 2026, "filing_status": "single"},
    }
    remember_analysis(canonical, user, year_2026)
    response = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": canonical, "analysis": year_2026},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == _PAID_OTHER_YEAR_DETAIL
    assert created == []


def test_webhook_conflict_receipt_insert_failure_is_500(monkeypatch):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    user = "test-user-123"
    aid = "analysis-sample-1"
    payload = {"analysis_tax_year": 2025, "marker": "paid-x"}
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": payload,
        "packet_session_id": "cs_paid_x",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }
    remember_analysis(aid, user, {**SAMPLE_ANALYSIS, "analysis_id": aid})
    monkeypatch.setattr(main, "save_packet_entitlement", lambda *_args, **_kwargs: None)
    webhook = _post_signed_webhook(
        _packet_checkout_event(tax_year=2026, event_id="evt_receipt_fail")
    )
    assert webhook.status_code == 500, webhook.text
    assert webhook.json()["detail"] == (
        "Unable to persist packet payment; Stripe may retry this event."
    )
    assert webhook.json().get("granted") is not False or "granted" not in webhook.json()
    assert _FAKE_PACKET_SNAPSHOTS[(user, aid)]["packet_payload"] == payload
    assert _FAKE_PACKET_SNAPSHOTS[(user, aid)]["paid_at"] == "2026-01-01T00:00:00+00:00"


def test_conflict_receipt_never_unlocks_download_or_shows_paid(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    canonical = _FOLLOWUP_UUID
    store = _YearScopedSnapshotClient([])
    store.entitlements.append({
        "analysis_id": f"conflict:{canonical}",
        "user_id": user,
        "tax_year": 2025,
        "packet_session_id": "cs_charged",
        "created_at": "2026-01-01T00:00:00+00:00",
    })
    monkeypatch.setattr(db, "get_supabase", lambda: store)
    monkeypatch.setattr(main, "lookup_packet_entitlement_for_tax_year", db.lookup_packet_entitlement_for_tax_year)
    monkeypatch.setattr(main, "lookup_packet_entitlements_for_analysis", db.lookup_packet_entitlements_for_analysis)
    monkeypatch.setattr(main, "list_packet_snapshots_for_identity", db.list_packet_snapshots_for_identity)
    monkeypatch.setattr(main, "get_packet_snapshot", db.get_packet_snapshot)
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", _no_history_lookup)
    assert db.lookup_packet_entitlement_for_tax_year(user, 2025, client=store) == (None, True)
    assert db.lookup_packet_entitlements_for_analysis(user, canonical, client=store) == ([], True)
    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": canonical, "session_id": "cs_charged"},
    )
    assert response.status_code in (403, 503)
    assert not response.content.startswith(b"%PDF")
    created = []
    monkeypatch.setattr(main.stripe.checkout.Session, "create", lambda **kwargs: created.append(kwargs))
    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={
            "analysis_id": canonical,
            "analysis": {
                "analysis_id": canonical,
                "analysis_tax_year": 2025,
                "tax_profile": {"tax_year": 2025},
                "summary": {},
            },
        },
    )
    assert checkout.json().get("already_paid") is not True
    assert created == [] or checkout.status_code >= 400


def test_conflict_receipt_webhook_retry_and_confirm_are_one_row(monkeypatch, caplog):
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    user = "test-user-123"
    canonical = _FOLLOWUP_UUID
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            canonical, user, 2025,
            {"marker": "paid-2025", "analysis_tax_year": 2025},
            session_id="cs_paid", paid_at="2026-01-01T00:00:00+00:00",
        )],
    )
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    monkeypatch.setattr(main, "mark_packet_snapshot_paid", db.mark_packet_snapshot_paid)
    remember_analysis(
        canonical, user,
        {**SAMPLE_ANALYSIS, "analysis_id": canonical, "analysis_tax_year": 2025, "tax_profile": {"tax_year": 2025}},
    )
    session = _stripe_object_session(
        id="cs_test_paid_1",
        metadata={"analysis_id": canonical, "user_id": user, "tax_year": "2026"},
    )
    monkeypatch.setattr(main.stripe.checkout.Session, "retrieve", lambda *_a, **_k: session)

    def receipts():
        return [
            row for row in snapshot_client.entitlements
            if row.get("packet_session_id") == "cs_test_paid_1"
        ]

    with caplog.at_level(logging.ERROR):
        first = _post_signed_webhook(
            _packet_checkout_event(analysis_id=canonical, tax_year="2026", event_id="evt_once")
        )
        second = _post_signed_webhook(
            _packet_checkout_event(analysis_id=canonical, tax_year="2026", event_id="evt_retry")
        )
    assert first.status_code == 200 and first.json()["granted"] is False
    assert second.status_code == 200 and second.json()["granted"] is False
    assert len(receipts()) == 1
    assert receipts()[0]["analysis_id"] == f"conflict:{canonical}"
    assert receipts()[0]["tax_year"] == 2026
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": "cs_test_paid_1", "analysis_id": canonical},
    )
    assert confirm.status_code == 409, confirm.text
    assert "PACKET_GRANT_YEAR_CONFLICT" in confirm.text
    assert len(receipts()) == 1
    assert snapshot_client.rows[0]["packet_session_id"] == "cs_paid"
    assert snapshot_client.rows[0]["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert "cs_test_paid_1" in caplog.text
    assert user in caplog.text
    assert canonical in caplog.text
    assert "2025" in caplog.text and "2026" in caplog.text


def test_confirm_real_entitlement_is_not_year_conflict(monkeypatch, caplog):
    """A real entitlement on the receipt PK is success and writes nothing.

    A later conflict: row for that same session stays the sticky 409.
    """
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    user = "test-user-123"
    canonical = _FOLLOWUP_UUID
    session_id = "cs_charged"
    payload = {
        "analysis_id": canonical,
        "analysis_tax_year": 2024,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "marker": "already-granted",
    }
    _seed_raw_history(canonical, user, payload)
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            canonical, user, 2025, {"marker": "already-granted", "analysis_tax_year": 2025},
            session_id=session_id, paid_at="2026-01-01T00:00:00+00:00",
        )],
    )
    snapshot_client.entitlements.append({
        "analysis_id": canonical,
        "user_id": user,
        "tax_year": 2025,
        "packet_session_id": session_id,
    })
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    session = _stripe_object_session(
        id=session_id,
        metadata={
            "analysis_id": canonical,
            "user_id": user,
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(main.stripe.checkout.Session, "retrieve", lambda *_a, **_k: session)
    before = deepcopy(snapshot_client.rows)

    with caplog.at_level(logging.ERROR):
        confirm = client.post(
            "/api/year-close-packet/confirm",
            json={"session_id": session_id, "analysis_id": canonical},
        )
        webhook = _post_signed_webhook(
            _packet_checkout_event(
                analysis_id=canonical,
                user_id=user,
                tax_year=2025,
                session_id=session_id,
                event_id="evt_already_granted",
            )
        )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["paid"] is True
    assert webhook.status_code == 200, webhook.text
    assert webhook.json()["granted"] is True
    assert len(snapshot_client.entitlements) == 1
    assert snapshot_client.entitlements[0]["analysis_id"] == canonical
    assert snapshot_client.rows[0]["paid_at"] == before[0]["paid_at"]
    assert snapshot_client.rows[0]["packet_session_id"] == before[0]["packet_session_id"]
    assert snapshot_client.rows[0]["tax_year"] == before[0]["tax_year"]
    assert "PACKET_GRANT_YEAR_CONFLICT" not in caplog.text

    snapshot_client.entitlements[:] = [{
        "analysis_id": f"conflict:{canonical}",
        "user_id": user,
        "tax_year": 2025,
        "packet_session_id": session_id,
    }]
    monkeypatch.setattr(
        main,
        "lookup_packet_session_entitlement",
        db.lookup_packet_session_entitlement,
    )
    sticky = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_id, "analysis_id": canonical},
    )
    sticky_webhook = _post_signed_webhook(
        _packet_checkout_event(
            analysis_id=canonical,
            user_id=user,
            tax_year=2025,
            session_id=session_id,
            event_id="evt_sticky_conflict",
        )
    )
    assert sticky.status_code == 409, sticky.text
    assert sticky.json()["detail"] == main.PACKET_ALREADY_PAID_EXISTING_DETAIL
    assert sticky_webhook.status_code == 200, sticky_webhook.text
    assert sticky_webhook.json()["granted"] is False
    assert len(snapshot_client.entitlements) == 1
    assert snapshot_client.entitlements[0]["analysis_id"] == f"conflict:{canonical}"
    assert snapshot_client.rows[0]["paid_at"] == before[0]["paid_at"]
    assert snapshot_client.rows[0]["packet_session_id"] == before[0]["packet_session_id"]
    assert snapshot_client.rows[0]["tax_year"] == before[0]["tax_year"]


def _wire_owned_receipt(
    monkeypatch,
    *,
    aid,
    user,
    session_id,
    tax_year,
    rows,
    history_payload,
):
    """Real snapshot client plus a non-conflict receipt for this cs_ session."""
    _test_stripe_env(monkeypatch)
    _seed_raw_history(aid, user, history_payload)
    snapshot_client = _wire_real_snapshot_client(monkeypatch, rows)
    snapshot_client.entitlements.append({
        "analysis_id": aid,
        "user_id": user,
        "tax_year": int(tax_year),
        "packet_session_id": session_id,
    })
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    monkeypatch.setattr(
        main,
        "lookup_packet_session_entitlement",
        db.lookup_packet_session_entitlement,
    )
    session = _stripe_object_session(
        id=session_id,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": aid,
            "user_id": user,
            "tax_year": str(tax_year),
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )
    return snapshot_client, session


def _assert_no_refund_copy(text):
    assert "PACKET_GRANT_SAME_YEAR_DUPLICATE" not in text
    assert "recorded for a refund" not in text
    assert "another checkout session" not in text


def test_already_owned_snapshot_miss_is_missing_source(monkeypatch, caplog):
    """No row for this year, and this cs_ already owns a real receipt.

    The paid other year makes the memory save a year conflict. Already-owned
    writes no conflict receipt and no refund log. Confirm is 409 missing
    source. History stays on its original year.
    """
    user = "test-user-123"
    aid = "analysis-owned-miss"
    session_id = "cs_owned_miss"
    history = {
        "analysis_id": aid,
        "analysis_tax_year": 2024,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "marker": "history-stays",
    }
    snapshot_client, session = _wire_owned_receipt(
        monkeypatch,
        aid=aid,
        user=user,
        session_id=session_id,
        tax_year=2026,
        rows=[_snapshot_row(
            aid, user, 2025,
            {"marker": "paid-2025", "analysis_tax_year": 2025},
            session_id="cs_paid_2025", paid_at="2026-01-01T00:00:00+00:00",
        )],
        history_payload=history,
    )
    before_history = deepcopy(PACKET_STORE[aid]["payload"])

    with caplog.at_level(logging.ERROR):
        granted = main._persist_packet_grant(session, aid, user)

    assert granted == main.PACKET_GRANT_MISSING_SOURCE
    assert granted != main.PACKET_GRANT_YEAR_CONFLICT
    assert len(snapshot_client.rows) == 1
    assert snapshot_client.rows[0]["tax_year"] == 2025
    assert snapshot_client.rows[0]["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert snapshot_client.rows[0]["packet_session_id"] == "cs_paid_2025"
    assert _conflict_analysis_ids(snapshot_client) == []
    assert len(snapshot_client.entitlements) == 1
    assert snapshot_client.entitlements[0]["analysis_id"] == aid
    assert PACKET_STORE[aid]["payload"] == before_history
    _assert_no_refund_copy(caplog.text)

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_id, "analysis_id": aid},
    )
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert confirm.json().get("paid") is not True
    _assert_no_refund_copy(confirm.text)
    assert PACKET_STORE[aid]["payload"]["analysis_tax_year"] == 2024
    assert len(snapshot_client.rows) == 1
    assert snapshot_client.rows[0]["paid_at"] == "2026-01-01T00:00:00+00:00"


def test_grant_null_payload_is_missing_source_and_leaves_history(monkeypatch):
    """A null stored payload is not refilled from PACKET_STORE."""
    aid = "analysis-k21-null"
    user = "test-user-123"
    history = {
        "analysis_id": aid,
        "analysis_tax_year": 2024,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "marker": "history-stays",
    }
    _seed_raw_history(aid, user, history)
    before = deepcopy(PACKET_STORE[aid]["payload"])
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2026,
        "packet_payload": None,
        "packet_session_id": None,
        "paid_at": None,
    }
    saves = []

    def save_boom(*_args, **_kwargs):
        saves.append(1)
        raise AssertionError("null payload must not save a snapshot")

    monkeypatch.setattr(main, "save_packet_snapshot", save_boom)
    session = _stripe_object_session(
        id="cs_k21_null",
        metadata={"analysis_id": aid, "user_id": user, "tax_year": "2026"},
    )
    granted = main._persist_packet_grant(session, aid, user)
    assert granted == main.PACKET_GRANT_MISSING_SOURCE
    assert saves == []
    assert PACKET_STORE[aid]["payload"] == before
    assert _FAKE_PACKET_SNAPSHOTS[(user, aid)]["paid_at"] is None
    assert _FAKE_PACKET_ENTITLEMENTS[(user, 2026, "cs_k21_null")]["analysis_id"] == aid


def test_already_owned_null_payload_is_missing_source(monkeypatch, caplog):
    """A null row plus a real receipt is missing source, not a refund.

    A paid snapshot in another year makes ``_record_packet_year_conflict``
    return True. No conflict receipt is inserted and paid_at stays unset.
    """
    user = "test-user-123"
    aid = "analysis-owned-null"
    session_id = "cs_owned_null"
    history = {
        "analysis_id": aid,
        "analysis_tax_year": 2024,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "marker": "history-stays",
    }
    snapshot_client, session = _wire_owned_receipt(
        monkeypatch,
        aid=aid,
        user=user,
        session_id=session_id,
        tax_year=2026,
        rows=[
            _snapshot_row(
                aid, user, 2026, None,
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                aid, user, 2025,
                {"marker": "paid-2025", "analysis_tax_year": 2025},
                session_id="cs_paid_2025", paid_at="2026-01-01T00:00:00+00:00",
            ),
        ],
        history_payload=history,
    )
    before_history = deepcopy(PACKET_STORE[aid]["payload"])

    with caplog.at_level(logging.ERROR):
        granted = main._persist_packet_grant(session, aid, user)

    assert granted == main.PACKET_GRANT_MISSING_SOURCE
    null_row = next(row for row in snapshot_client.rows if int(row["tax_year"]) == 2026)
    paid_row = next(row for row in snapshot_client.rows if int(row["tax_year"]) == 2025)
    assert null_row["paid_at"] is None
    assert null_row["packet_payload"] is None
    assert paid_row["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert paid_row["packet_session_id"] == "cs_paid_2025"
    assert _conflict_analysis_ids(snapshot_client) == []
    assert PACKET_STORE[aid]["payload"] == before_history
    _assert_no_refund_copy(caplog.text)

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_id, "analysis_id": aid},
    )
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert confirm.json().get("paid") is not True
    _assert_no_refund_copy(confirm.text)
    assert next(
        row for row in snapshot_client.rows if int(row["tax_year"]) == 2026
    )["paid_at"] is None


def test_already_owned_counts_only_is_missing_source(monkeypatch, caplog):
    """A sellable memory copy cannot pay a teaser when this cs_ already owns it.

    Save raises a real year conflict against the other paid year. The receipt
    already exists, so no conflict: row is written. Confirm is 409 missing
    source and the teaser stays unpaid.
    """
    user = "test-user-123"
    aid = "analysis-owned-counts"
    session_id = "cs_owned_counts"
    full = {
        "analysis_id": aid,
        "analysis_tax_year": 2024,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "marker": "full-memory",
    }
    counts_only = {
        "analysis_id": aid,
        "analysis_tax_year": 2024,
        "lot_match_report": {
            "matched_count": 2,
            "gap_count": 1,
            "unmatched_count": 0,
            "matched": [],
            "gap": [],
            "unmatched": [],
        },
    }
    assert packet_payload_rows_match_counts(full) is True
    assert packet_payload_rows_match_counts(counts_only) is False
    snapshot_client, session = _wire_owned_receipt(
        monkeypatch,
        aid=aid,
        user=user,
        session_id=session_id,
        tax_year=2024,
        rows=[
            _snapshot_row(
                aid, user, 2024, counts_only,
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                aid, user, 2023,
                {"marker": "paid-2023", "analysis_tax_year": 2023},
                session_id="cs_paid_2023", paid_at="2026-01-01T00:00:00+00:00",
            ),
        ],
        history_payload=full,
    )

    with caplog.at_level(logging.ERROR):
        granted = main._persist_packet_grant(session, aid, user)

    assert granted == main.PACKET_GRANT_MISSING_SOURCE
    teaser = next(row for row in snapshot_client.rows if int(row["tax_year"]) == 2024)
    assert teaser["paid_at"] is None
    assert teaser["packet_session_id"] is None
    assert teaser["packet_payload"] == counts_only
    assert _conflict_analysis_ids(snapshot_client) == []
    _assert_no_refund_copy(caplog.text)

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_id, "analysis_id": aid},
    )
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert confirm.json().get("paid") is not True
    _assert_no_refund_copy(confirm.text)
    teaser = next(row for row in snapshot_client.rows if int(row["tax_year"]) == 2024)
    assert teaser["paid_at"] is None
    assert teaser["packet_payload"] == counts_only


def test_already_owned_sellable_snapshot_confirms_paid_and_downloads_pdf(monkeypatch, caplog):
    """Unpaid sellable row plus this session's receipt ends paid and downloadable.

    History names another year, so the grant reads already-owned instead of
    inserting a conflict receipt. Confirm is ``{paid: true}`` only after the
    re-read is paid and full. Download returns a PDF.
    """
    user = "test-user-123"
    aid = "analysis-owned-sellable"
    session_id = "cs_owned_sellable"
    source = {
        **SAMPLE_ANALYSIS,
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
    }
    sellable = build_packet_payload(source, analysis_id=aid)
    assert packet_payload_rows_match_counts(sellable) is True
    history = {
        "analysis_id": aid,
        "analysis_tax_year": 2024,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "marker": "history-stays-2024",
    }
    snapshot_client, session = _wire_owned_receipt(
        monkeypatch,
        aid=aid,
        user=user,
        session_id=session_id,
        tax_year=2025,
        rows=[_snapshot_row(
            aid, user, 2025, sellable,
            session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
        )],
        history_payload=history,
    )
    assert snapshot_client.rows[0]["paid_at"] is None

    with caplog.at_level(logging.ERROR):
        granted = main._persist_packet_grant(session, aid, user)

    assert granted is True
    stored, stored_ok = db.get_packet_snapshot(
        aid, user, tax_year=2025, client=snapshot_client,
    )
    assert stored_ok is True
    assert stored["paid_at"]
    assert stored["packet_session_id"] == session_id
    assert packet_payload_rows_match_counts(stored["packet_payload"]) is True
    assert _conflict_analysis_ids(snapshot_client) == []
    assert snapshot_client.entitlements[0]["analysis_id"] == aid
    assert PACKET_STORE[aid]["payload"]["analysis_tax_year"] == 2024
    _assert_no_refund_copy(caplog.text)
    assert "PACKET_GRANT_YEAR_CONFLICT" not in caplog.text

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_id, "analysis_id": aid},
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["paid"] is True
    _assert_no_refund_copy(confirm.text)
    replay, replay_ok = db.get_packet_snapshot(
        aid, user, tax_year=2025, client=snapshot_client,
    )
    assert replay_ok is True
    assert replay["paid_at"]
    assert replay["packet_session_id"] == session_id
    assert packet_payload_rows_match_counts(replay["packet_payload"]) is True

    downloaded = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": aid, "session_id": session_id},
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.headers["content-type"].startswith("application/pdf")
    assert downloaded.content.startswith(b"%PDF")
    assert b"history-stays-2024" not in downloaded.content


def test_already_owned_mark_year_conflict_is_year_conflict(monkeypatch, caplog):
    """A paid other year blocks the stamp of a sellable row.

    History matches, so the grant reaches ``mark_packet_snapshot_paid``. That
    raise finds the existing non-conflict receipt and does not insert
    ``conflict:``. The sellable row stays unpaid. Confirm is the year-conflict
    detail. The receipt already on file stays.
    """
    user = "test-user-123"
    aid = "analysis-owned-mark-conflict"
    session_id = "cs_owned_mark"
    sellable = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        "marker": "sellable-unpaid",
    }
    assert packet_payload_rows_match_counts(sellable) is True
    snapshot_client, session = _wire_owned_receipt(
        monkeypatch,
        aid=aid,
        user=user,
        session_id=session_id,
        tax_year=2025,
        rows=[
            _snapshot_row(
                aid, user, 2025, sellable,
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                aid, user, 2024,
                {"marker": "paid-2024", "analysis_tax_year": 2024},
                session_id="cs_paid_2024", paid_at="2026-01-01T00:00:00+00:00",
            ),
        ],
        history_payload=sellable,
    )

    with caplog.at_level(logging.ERROR):
        granted = main._persist_packet_grant(session, aid, user)

    assert granted == main.PACKET_GRANT_YEAR_CONFLICT
    current = next(row for row in snapshot_client.rows if int(row["tax_year"]) == 2025)
    other = next(row for row in snapshot_client.rows if int(row["tax_year"]) == 2024)
    assert current["paid_at"] is None
    assert current["packet_session_id"] is None
    assert current["packet_payload"] == sellable
    assert other["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert other["packet_session_id"] == "cs_paid_2024"
    assert _conflict_analysis_ids(snapshot_client) == []
    assert len(snapshot_client.entitlements) == 1
    assert snapshot_client.entitlements[0]["analysis_id"] == aid
    assert snapshot_client.entitlements[0]["packet_session_id"] == session_id
    _assert_no_refund_copy(caplog.text)

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_id, "analysis_id": aid},
    )
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == (
        "PACKET_GRANT_YEAR_CONFLICT: this analysis already has a paid "
        "packet for a different tax year."
    )
    assert confirm.json().get("paid") is not True
    _assert_no_refund_copy(confirm.text)
    assert next(
        row for row in snapshot_client.rows if int(row["tax_year"]) == 2025
    )["paid_at"] is None
    assert snapshot_client.entitlements[0]["analysis_id"] == aid


def test_ensure_non_int_years_are_missing_and_patch_none_is_checkout_503(monkeypatch):
    """Non-int year keys are missing. A patch that returns None is checkout 503."""
    user = "test-user-123"
    aid = "analysis-non-int-year"
    patches = []

    def lookup(_analysis_id, _user_id):
        return {
            "id": "hist-non-int",
            "user_id": user,
            "result": {
                "analysis_id": _FOLLOWUP_UUID.upper(),
                "analysis_tax_year": "not-a-year",
                "tax_profile": {"tax_year": "also-not", "filing_status": "single"},
            },
        }, True

    def patch(_analysis_id, _user_id, body):
        patches.append(dict(body))
        return True

    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lookup)
    monkeypatch.setattr(main, "patch_analysis_result", patch)
    monkeypatch.setattr(main, "canonical_history_embedded_on_other_row", lambda *_args: False)
    assert main._ensure_packet_history_row(_FOLLOWUP_UUID, user, 2026) is True
    assert patches[0]["analysis_tax_year"] == 2026
    assert patches[0]["tax_profile"]["tax_year"] == 2026
    assert patches[0]["tax_profile"]["filing_status"] == "single"
    assert patches[0]["analysis_id"] == _FOLLOWUP_UUID

    monkeypatch.setattr(main, "canonical_history_embedded_on_other_row", lambda *_args: None)
    assert main._ensure_packet_history_row(_FOLLOWUP_UUID, user, 2026) is None

    def lookup_matching(_analysis_id, _user_id):
        return {
            "id": "hist-match",
            "user_id": user,
            "result": {
                "analysis_id": _FOLLOWUP_UUID.upper(),
                "analysis_tax_year": 2025,
                "tax_profile": {"tax_year": 2025, "filing_status": "single"},
            },
        }, True

    def patch_none(*_args, **_kwargs):
        return None

    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lookup_matching)
    monkeypatch.setattr(main, "patch_analysis_result", patch_none)
    monkeypatch.setattr(main, "canonical_history_embedded_on_other_row", lambda *_args: False)
    assert main._ensure_packet_history_row(_FOLLOWUP_UUID, user, 2025) is None

    _test_stripe_env(monkeypatch)
    remember_analysis(aid, user, {**SAMPLE_ANALYSIS, "analysis_id": aid})

    def lookup_missing_year(_analysis_id, _user_id):
        return {
            "id": "hist-fill",
            "user_id": user,
            "result": {"analysis_id": aid, "tax_profile": {"filing_status": "single"}},
        }, True

    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lookup_missing_year)
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )
    response = client.post(
        "/api/year-close-packet/checkout",
        json={
            "analysis_id": aid,
            "analysis": {
                **SAMPLE_ANALYSIS,
                "analysis_id": aid,
                "tax_profile": {"tax_year": 2025, "filing_status": "single"},
            },
        },
    )
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == (
        "Could not save this analysis before checkout. Please retry."
    )
    assert created == []


def test_checkout_no_caller_year_skips_bad_entitlement_rows(monkeypatch):
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "analysis-no-caller-year"
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs),
    )
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args: (None, True))
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlements_for_analysis",
        lambda *_args, **_kwargs: ([], False),
    )
    body = {"analysis_id": aid, "summary": {}}
    outage = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": aid, "analysis": body},
    )
    assert outage.status_code == 503, outage.text
    assert outage.json()["detail"] == (
        "Could not verify existing packet access. Please retry."
    )
    assert created == []

    monkeypatch.setattr(
        main,
        "lookup_packet_entitlements_for_analysis",
        lambda *_args, **_kwargs: (
            [
                "not-a-row",
                {"tax_year": "not-int", "analysis_id": aid},
                {"tax_year": 2025, "analysis_id": aid, "packet_session_id": "cs_ok"},
            ],
            True,
        ),
    )
    monkeypatch.setattr(
        main,
        "list_packet_snapshots_for_identity",
        lambda *_args, **_kwargs: ([], False),
    )
    listed = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": aid, "analysis": body},
    )
    assert listed.status_code == 503, listed.text
    assert listed.json()["detail"] == (
        "Could not load the saved packet snapshot. Please retry."
    )
    assert created == []


def test_download_authorize_and_durable_year_edges(monkeypatch):
    user = "test-user-123"
    aid = "analysis-durable-edges"
    with pytest.raises(main.HTTPException) as missing_durable:
        main._authorize_packet_download_identity(
            aid, "cs_missing", user, None, durable_year=None,
        )
    assert missing_durable.value.status_code == 503
    assert missing_durable.value.detail == (
        "Could not verify the Checkout session. Please retry."
    )

    monkeypatch.setattr(
        main,
        "list_packet_snapshots_for_identity",
        lambda *_args, **_kwargs: (None, False),
    )
    with pytest.raises(main.HTTPException) as list_down:
        main._authorize_packet_download_identity(
            aid, "cs_down", user, None, durable_year=2025,
        )
    assert list_down.value.status_code == 503
    assert list_down.value.detail == (
        "Could not verify the saved packet entitlement. Please retry."
    )

    monkeypatch.setattr(
        main,
        "list_packet_snapshots_for_identity",
        lambda *_args, **_kwargs: ([], True),
    )
    with pytest.raises(main.HTTPException) as list_miss:
        main._authorize_packet_download_identity(
            aid, "cs_miss", user, None, durable_year=2025,
        )
    assert list_miss.value.status_code == 503
    assert list_miss.value.detail == (
        "Could not verify the Checkout session. Please retry."
    )

    retrieves = []

    def configure():
        raise main.HTTPException(status_code=503, detail="stripe down")

    monkeypatch.setattr(main, "_configure_packet_stripe", configure)
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: retrieves.append(1),
    )
    assert main._retrieve_packet_download_session("cs_configure") == (None, None, True)
    assert retrieves == []

    def list_rows(*_args, **_kwargs):
        return [
            {"paid_at": None, "packet_session_id": "cs_bad_year", "tax_year": 2024},
            {"paid_at": "2026-01-01T00:00:00+00:00", "packet_session_id": "cs_other", "tax_year": 2025},
            {"paid_at": "2026-01-01T00:00:00+00:00", "packet_session_id": "cs_bad_year", "tax_year": "nope"},
        ], True

    monkeypatch.setattr(main, "list_packet_snapshots_for_identity", list_rows)
    assert main._durable_paid_snapshot_year(aid, user, "cs_bad_year") == (None, False)


def _counts_only_from_full(payload: dict) -> dict:
    """Keep teaser counts and drop the lot lists that were sold."""
    thinned = deepcopy(payload)
    report = thinned.get("lot_match_report")
    if isinstance(report, dict):
        thinned["lot_match_report"] = {
            **report,
            "matched": [],
            "gap": [],
            "unmatched": [],
        }
    return thinned


def _assert_lot_pdf_matches_snapshot(pdf_bytes: bytes, payload: dict) -> None:
    assert pdf_bytes.startswith(b"%PDF")
    pdf_text = _pdf_text(pdf_bytes)
    report = payload["lot_match_report"]
    assert f"Matched ({len(report['matched'])})" in pdf_text
    assert f"Gap ({len(report['gap'])})" in pdf_text
    assert f"Unmatched ({len(report['unmatched'])})" in pdf_text
    assert "Matched (0)" not in pdf_text
    assert "Matched AMD" in pdf_text
    assert "Settlement gap NVDA" in pdf_text
    assert "1099 only SPX" in pdf_text
    assert "Export only META" in pdf_text
    assert "matched_settlement_gap" not in pdf_text
    assert "1099_only" not in pdf_text
    assert "csv_only" not in pdf_text
    assert "Short-term proceeds" in pdf_text
    assert "Long-term proceeds" in pdf_text
    assert "Wash-sale disallowed" in pdf_text
    assert "281,823.83" in pdf_text
    assert "108.56" in pdf_text
    assert "17,442.80" in pdf_text


def test_analyze_checkout_confirm_download_survives_restart_between_steps(monkeypatch):
    """Analyze save, then checkout, confirm, and download each on an empty store."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-lot-match-2024"
    user = "test-user-123"
    full = {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id}
    remember_analysis(analysis_id, user, full)
    original = get_payload(analysis_id)
    assert original is not None
    report = original["lot_match_report"]
    assert len(report["matched"]) == report["matched_count"] == 1
    assert len(report["gap"]) == report["gap_count"] == 1
    assert len(report["unmatched"]) == report["unmatched_count"] == 2
    tax_year = original["analysis_tax_year"]
    assert main.save_packet_snapshot(analysis_id, user, tax_year, original)

    reset_packet_store()
    assert analysis_id not in PACKET_STORE
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"]["lot_match_report"][
        "matched"
    ]

    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs) or FakeCheckoutSession(**kwargs),
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda session_id, **_kwargs: _stripe_object_session(
            id=session_id,
            metadata={
                "product": PACKET_METADATA_PRODUCT,
                "analysis_id": analysis_id,
                "user_id": user,
                "tax_year": str(tax_year),
            },
        ),
    )
    counts_only = _counts_only_from_full(full)
    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": counts_only},
    )
    assert checkout.status_code == 200, checkout.text
    assert created
    session_id = checkout.json()["session_id"]
    stored_report = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"][
        "lot_match_report"
    ]
    assert stored_report["matched"] == report["matched"]
    assert stored_report["gap"] == report["gap"]
    assert stored_report["unmatched"] == report["unmatched"]

    reset_packet_store()
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={
            "analysis_id": analysis_id,
            "session_id": session_id,
            "analysis": counts_only,
        },
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["paid"] is True
    paid_row = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert paid_row["paid_at"]
    assert paid_row.get("expires_at") is None
    assert paid_row["packet_payload"]["lot_match_report"]["matched"] == report["matched"]
    assert paid_row["packet_payload"]["lot_match_report"]["unmatched"] == report["unmatched"]

    reset_packet_store()
    downloaded = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": analysis_id,
            "session_id": session_id,
            "analysis": counts_only,
        },
    )
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.headers["content-type"].startswith("application/pdf")
    _assert_lot_pdf_matches_snapshot(downloaded.content, original)

    via_get = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id, "session_id": session_id},
    )
    assert via_get.status_code == 200, via_get.text
    _assert_lot_pdf_matches_snapshot(via_get.content, original)
    assert analysis_id not in PACKET_STORE or PACKET_STORE[analysis_id].get("payload") in (
        None,
        original,
    )


def test_compact_analysis_body_cannot_render_empty_paid_pdf(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-counts-only-paid"
    user = "test-user-123"
    full_payload = build_packet_payload(
        {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id},
        analysis_id=analysis_id,
    )
    counts_payload = _counts_only_from_full(full_payload)
    assert counts_payload["lot_match_report"]["matched_count"] == 1
    assert counts_payload["lot_match_report"]["matched"] == []
    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": counts_payload,
        "packet_session_id": "cs_test_counts_only",
        "paid_at": "2026-09-30T00:00:00+00:00",
    }
    reset_packet_store()
    downloaded = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": analysis_id,
            "analysis": {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id},
        },
    )
    assert downloaded.status_code == 409, downloaded.text
    assert downloaded.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert not downloaded.content.startswith(b"%PDF")

    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": counts_payload,
        "paid_at": None,
    }
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs) or pytest.fail("must not open Stripe"),
    )
    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={
            "analysis_id": analysis_id,
            "analysis": {
                "analysis_id": analysis_id,
                "tax_profile": {"tax_year": 2024, "filing_status": "single"},
                "lot_match_report": counts_payload["lot_match_report"],
            },
        },
    )
    assert checkout.status_code == 409, checkout.text
    assert checkout.json()["detail"] == main.PACKET_SNAPSHOT_EXPIRED_DETAIL
    assert created == []


def test_cleared_snapshot_is_not_refilled_from_packet_store(monkeypatch):
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-cleared-source"
    user = "test-user-123"
    remember_analysis(analysis_id, user, {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id})
    memory_payload = get_payload(analysis_id)
    assert memory_payload is not None
    assert memory_payload["lot_match_report"]["matched"]

    saved_calls = []
    original_save = main.save_packet_snapshot

    def recording_save(*args, **kwargs):
        saved_calls.append((args, kwargs))
        return original_save(*args, **kwargs)

    monkeypatch.setattr(main, "save_packet_snapshot", recording_save)
    session = _stripe_object_session(
        id="cs_test_cleared_source",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": user,
            "tax_year": "2024",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )

    for paid_at in (None, "2026-09-30T00:00:00+00:00"):
        saved_calls.clear()
        _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
            "analysis_id": analysis_id,
            "user_id": user,
            "tax_year": 2024,
            "packet_payload": None,
            "packet_session_id": None,
            "paid_at": paid_at,
        }
        granted = main._persist_packet_grant(session, analysis_id, user)
        assert granted == main.PACKET_GRANT_MISSING_SOURCE
        assert saved_calls == []
        assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"] is None

        confirm = client.post(
            "/api/year-close-packet/confirm",
            json={
                "analysis_id": analysis_id,
                "session_id": session.id,
                "analysis": {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id},
            },
        )
        assert confirm.status_code == 409, confirm.text
        assert confirm.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
        assert saved_calls == []
        assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"] is None

        downloaded = client.post(
            "/api/year-close-packet/download",
            json={
                "analysis_id": analysis_id,
                "session_id": session.id,
                "analysis": {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id},
            },
        )
        assert not downloaded.content.startswith(b"%PDF")
        assert downloaded.status_code == 409, downloaded.text
        assert downloaded.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
        assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"] is None


@pytest.mark.parametrize("row_lists", ["empty", "missing"])
def test_legacy_no_row_grant_rejects_counts_only_packet_store(monkeypatch, row_lists):
    """No private snapshot row: counts without lot rows are not a source document.

    The compatibility branch reads PACKET_STORE via get_payload. Positive
    matched/gap/unmatched counts with empty or missing row lists must return
    PACKET_GRANT_MISSING_SOURCE and must not insert a snapshot.
    """
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-legacy-counts-only"
    user = "test-user-123"
    analysis = deepcopy({**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id})
    report = analysis["lot_match_report"]
    assert report["matched_count"] > 0
    assert report["gap_count"] > 0
    assert report["unmatched_count"] > 0
    if row_lists == "missing":
        for key in ("matched", "gap", "unmatched"):
            report.pop(key, None)
    else:
        report["matched"] = []
        report["gap"] = []
        report["unmatched"] = []
    remember_analysis(analysis_id, user, analysis)
    stored = get_payload(analysis_id)
    assert stored is not None
    assert stored["lot_match_report"]["matched_count"] == report["matched_count"]
    assert stored["lot_match_report"]["gap_count"] == report["gap_count"]
    assert stored["lot_match_report"]["unmatched_count"] == report["unmatched_count"]
    assert packet_payload_rows_match_counts(stored) is False
    record, record_ok = main.lookup_analysis_for_entitlement(analysis_id, user)
    assert record_ok is True and record
    snapshot, snapshot_ok = main.get_packet_snapshot(analysis_id, user, tax_year=2024)
    assert snapshot_ok is True and snapshot is None

    save_calls = []
    original_save = main.save_packet_snapshot

    def recording_save(*args, **kwargs):
        save_calls.append((args, kwargs))
        return original_save(*args, **kwargs)

    monkeypatch.setattr(main, "save_packet_snapshot", recording_save)
    session = _stripe_object_session(
        id="cs_legacy_counts_only",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": user,
            "tax_year": "2024",
        },
    )

    granted = main._persist_packet_grant(session, analysis_id, user)

    assert granted == main.PACKET_GRANT_MISSING_SOURCE
    assert save_calls == []
    assert (user, analysis_id) not in _FAKE_PACKET_SNAPSHOTS
    assert PACKET_STORE[analysis_id]["paid"] is not True

    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session.id, "analysis_id": analysis_id},
    )
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert save_calls == []
    assert (user, analysis_id) not in _FAKE_PACKET_SNAPSHOTS


def test_existing_counts_only_unpaid_snapshot_is_missing_source(monkeypatch):
    """A stored unpaid teaser is not granted or marked paid.

    PACKET_STORE is empty. Confirm is 409 PACKET_MISSING_SOURCE_DETAIL and
    mark_packet_snapshot_paid is not called. The saved cs_ entitlement makes
    download 409 as well, with no PDF.
    """
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-existing-counts-only"
    user = "test-user-123"
    full = build_packet_payload(
        {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id},
        analysis_id=analysis_id,
    )
    counts_only = _counts_only_from_full(full)
    assert packet_payload_rows_match_counts(counts_only) is False
    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": counts_only,
        "packet_session_id": None,
        "paid_at": None,
    }
    reset_packet_store()
    assert analysis_id not in PACKET_STORE

    mark_calls = []

    def recording_mark(*args, **kwargs):
        mark_calls.append((args, kwargs))
        raise AssertionError("mark_packet_snapshot_paid must not run")

    monkeypatch.setattr(main, "mark_packet_snapshot_paid", recording_mark)
    session = _stripe_object_session(
        id="cs_existing_counts_only",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": user,
            "tax_year": "2024",
        },
    )

    granted = main._persist_packet_grant(session, analysis_id, user)

    assert granted == main.PACKET_GRANT_MISSING_SOURCE
    assert mark_calls == []
    row = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert row["paid_at"] is None
    assert row["packet_session_id"] is None
    assert row["packet_payload"] == counts_only

    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session.id, "analysis_id": analysis_id},
    )
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert mark_calls == []
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["paid_at"] is None
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"] == counts_only
    entitlement = _FAKE_PACKET_ENTITLEMENTS[(user, 2024, session.id)]
    assert entitlement["analysis_id"] == analysis_id
    assert not str(entitlement["analysis_id"]).startswith("conflict:")

    # The panel refreshes with no confirm state and sends this GET only.
    panel_get = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )
    assert panel_get.status_code == 409, panel_get.text
    assert panel_get.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert "session_id" not in str(panel_get.request.url)
    assert not panel_get.content.startswith(b"%PDF")
    assert mark_calls == []

    panel_post = client.post(
        "/api/year-close-packet/download",
        json={"analysis_id": analysis_id},
    )
    assert panel_post.status_code == 409, panel_post.text
    assert panel_post.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert b"session_id" not in panel_post.request.content
    assert not panel_post.content.startswith(b"%PDF")
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["paid_at"] is None
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"] == counts_only

    downloaded = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": analysis_id,
            "session_id": session.id,
            "analysis": counts_only,
        },
    )
    assert downloaded.status_code == 409, downloaded.text
    assert downloaded.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert not downloaded.content.startswith(b"%PDF")
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["paid_at"] is None
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"] == counts_only

    via_get = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id, "session_id": session.id},
    )
    assert via_get.status_code == 409, via_get.text
    assert via_get.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert not via_get.content.startswith(b"%PDF")

    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **_kwargs: pytest.fail("must not open Stripe"),
    )
    retry_checkout = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": counts_only},
    )
    assert retry_checkout.status_code == 409, retry_checkout.text
    assert retry_checkout.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["paid_at"] is None
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_session_id"] is None
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"] == counts_only


def test_unpaid_snapshot_without_entitlement_download_is_403(monkeypatch):
    """No same-year or cs_ receipt stays 403. A settled session object is not one.

    The unpaid teaser is not a PDF, and download does not write an entitlement.
    """
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-unpaid-no-entitlement"
    user = "test-user-123"
    full = build_packet_payload(
        {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id},
        analysis_id=analysis_id,
    )
    counts_only = _counts_only_from_full(full)
    assert packet_payload_rows_match_counts(counts_only) is False
    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": counts_only,
        "packet_session_id": None,
        "paid_at": None,
    }
    reset_packet_store()
    assert _FAKE_PACKET_ENTITLEMENTS == {}
    session = _stripe_object_session(
        id="cs_unpaid_no_entitlement",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": user,
            "tax_year": "2024",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )

    downloaded = client.post(
        "/api/year-close-packet/download",
        json={
            "analysis_id": analysis_id,
            "session_id": session.id,
            "analysis": counts_only,
        },
    )

    assert downloaded.status_code == 403, downloaded.text
    assert downloaded.json()["detail"] == "Year-close packet download requires payment."
    assert not downloaded.content.startswith(b"%PDF")
    assert _FAKE_PACKET_ENTITLEMENTS == {}
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["paid_at"] is None
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"] == counts_only

    via_get = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )
    assert via_get.status_code == 403, via_get.text
    assert via_get.json()["detail"] == "Year-close packet download requires payment."
    assert not via_get.content.startswith(b"%PDF")


def test_unpaid_teaser_grant_overwrites_from_owned_memory(monkeypatch):
    """A counts-only unpaid row is replaced by the owned full PACKET_STORE payload.

    A null row payload is not refilled, even when that memory copy passes.
    """
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-teaser-memory-grant"
    user = "test-user-123"
    remember_analysis(analysis_id, user, {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id})
    memory_payload = get_payload(analysis_id)
    assert memory_payload is not None
    assert packet_payload_rows_match_counts(memory_payload) is True
    assert memory_payload["lot_match_report"]["matched"]
    counts_only = _counts_only_from_full(memory_payload)
    assert packet_payload_rows_match_counts(counts_only) is False
    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": counts_only,
        "packet_session_id": None,
        "paid_at": None,
    }
    session = _stripe_object_session(
        id="cs_teaser_memory_grant",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": user,
            "tax_year": "2024",
        },
    )

    granted = main._persist_packet_grant(session, analysis_id, user)

    assert granted is True
    row = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert row["paid_at"]
    assert row["packet_session_id"] == session.id
    assert row["packet_payload"]["lot_match_report"]["matched"] == (
        memory_payload["lot_match_report"]["matched"]
    )
    assert row["packet_payload"]["lot_match_report"]["gap"] == (
        memory_payload["lot_match_report"]["gap"]
    )
    assert row["packet_payload"]["lot_match_report"]["unmatched"] == (
        memory_payload["lot_match_report"]["unmatched"]
    )
    assert packet_payload_rows_match_counts(row["packet_payload"]) is True

    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": None,
        "packet_session_id": None,
        "paid_at": None,
    }
    refused = main._persist_packet_grant(session, analysis_id, user)
    assert refused == main.PACKET_GRANT_MISSING_SOURCE
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"] is None
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["paid_at"] is None


def test_checkout_overwrites_unpaid_teaser_from_owned_memory(monkeypatch):
    """An unpaid counts-only row is replaced when owned memory passes the check."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-checkout-teaser-memory"
    user = "test-user-123"
    remember_analysis(analysis_id, user, {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id})
    memory_payload = get_payload(analysis_id)
    assert memory_payload is not None
    assert packet_payload_rows_match_counts(memory_payload) is True
    counts_only = _counts_only_from_full(memory_payload)
    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": counts_only,
        "paid_at": None,
    }
    created = []
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **kwargs: created.append(kwargs) or FakeCheckoutSession(**kwargs),
    )

    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": counts_only},
    )

    assert checkout.status_code == 200, checkout.text
    assert checkout.json()["checkout_url"]
    assert created
    stored = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert stored["paid_at"] is None
    assert stored["packet_payload"]["lot_match_report"]["matched"] == (
        memory_payload["lot_match_report"]["matched"]
    )
    assert stored["packet_payload"]["lot_match_report"]["unmatched"] == (
        memory_payload["lot_match_report"]["unmatched"]
    )
    assert packet_payload_rows_match_counts(stored["packet_payload"]) is True


def test_checkout_year_entitlement_uses_memory_before_expired_detail(monkeypatch):
    """A paid year with an unpaid teaser uses owned memory and returns already_paid."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-checkout-paid-memory"
    user = "test-user-123"
    remember_analysis(analysis_id, user, {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id})
    memory_payload = get_payload(analysis_id)
    counts_only = _counts_only_from_full(memory_payload)
    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": counts_only,
        "paid_at": None,
    }
    _FAKE_PACKET_ENTITLEMENTS[(user, 2024, "cs_paid_year_memory")] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_session_id": "cs_paid_year_memory",
    }
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: _stripe_object_session(
            id="cs_paid_year_memory",
            metadata={
                "product": PACKET_METADATA_PRODUCT,
                "analysis_id": analysis_id,
                "user_id": user,
                "tax_year": "2024",
            },
        ),
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **_kwargs: pytest.fail("must not open Stripe"),
    )

    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": counts_only},
    )

    assert checkout.status_code == 200, checkout.text
    assert checkout.json()["already_paid"] is True
    assert checkout.json()["session_id"] == "cs_paid_year_memory"
    stored = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert stored["paid_at"]
    assert stored["packet_payload"]["lot_match_report"]["matched"] == (
        memory_payload["lot_match_report"]["matched"]
    )
    assert packet_payload_rows_match_counts(stored["packet_payload"]) is True


def test_checkout_paid_teaser_is_missing_source_not_expired(monkeypatch):
    """A paid counts-only row is not rebuilt from memory and is not called expired."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-paid-teaser-checkout"
    user = "test-user-123"
    remember_analysis(analysis_id, user, {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id})
    memory_payload = get_payload(analysis_id)
    counts_only = _counts_only_from_full(memory_payload)
    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": deepcopy(counts_only),
        "packet_session_id": "cs_paid_teaser",
        "paid_at": "2026-09-30T00:00:00+00:00",
    }
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "create",
        lambda **_kwargs: pytest.fail("must not open Stripe"),
    )

    checkout = client.post(
        "/api/year-close-packet/checkout",
        json={"analysis_id": analysis_id, "analysis": counts_only},
    )

    assert checkout.status_code == 409, checkout.text
    assert checkout.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert checkout.json()["detail"] != main.PACKET_SNAPSHOT_EXPIRED_DETAIL
    stored = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert stored["packet_payload"] == counts_only
    assert stored["paid_at"] == "2026-09-30T00:00:00+00:00"
    assert get_payload(analysis_id) == memory_payload


def test_get_download_cache_control_is_private_no_store(monkeypatch):
    """GET keeps session_id in the query and is not cacheable."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-cache-control"
    user = "test-user-123"
    payload = build_packet_payload(
        {**SAMPLE_ANALYSIS, "analysis_id": analysis_id},
        analysis_id=analysis_id,
    )
    session_id = "cs_test_cache"
    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": payload,
        "packet_session_id": session_id,
        "paid_at": "2026-09-30T00:00:00+00:00",
    }
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: _stripe_object_session(
            id=session_id,
            metadata={
                "product": PACKET_METADATA_PRODUCT,
                "analysis_id": analysis_id,
                "user_id": user,
                "tax_year": "2025",
            },
        ),
    )

    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id, "session_id": session_id},
    )

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert f"session_id={session_id}" in str(response.request.url)


@pytest.mark.parametrize("payload", [[], None, "counts-only"])
def test_packet_payload_rows_match_counts_rejects_non_dict(payload):
    assert packet_payload_rows_match_counts(payload) is False


@pytest.mark.parametrize(
    "count_key,list_key",
    [
        ("matched_count", "matched"),
        ("gap_count", "gap"),
        ("unmatched_count", "unmatched"),
    ],
)
def test_packet_payload_rows_match_counts_rejects_bool_count(count_key, list_key):
    """True is an int, but a bool count is rejected before the row-length check."""
    payload = {
        "lot_match_report": {
            count_key: True,
            list_key: [{"symbol": "AMD"}],
        }
    }
    assert packet_payload_rows_match_counts(payload) is False


@pytest.mark.parametrize("rows", [{"symbol": "AMD"}, "AMD"])
@pytest.mark.parametrize(
    "count_key,list_key",
    [
        ("matched_count", "matched"),
        ("gap_count", "gap"),
        ("unmatched_count", "unmatched"),
    ],
)
def test_packet_payload_rows_match_counts_rejects_non_list_rows(
    count_key, list_key, rows
):
    payload = {
        "lot_match_report": {
            count_key: 1,
            list_key: rows,
        }
    }
    assert packet_payload_rows_match_counts(payload) is False


@pytest.mark.parametrize("count", ["3", 1.5])
def test_packet_payload_rows_match_counts_rejects_non_int_count(count):
    """A present string or float count is not a sellable packet."""
    payload = {
        "lot_match_report": {
            "matched_count": count,
            "matched": "not-a-list",
            "gap_count": count,
            "gap": {"symbol": "NVDA"},
            "unmatched_count": count,
            "unmatched": "SPX",
        }
    }
    assert packet_payload_rows_match_counts(payload) is False


def test_packet_payload_rows_match_counts_rejects_none_count():
    """None is present and is not a real int, even when the row list matches."""
    payload = {
        "lot_match_report": {
            "matched_count": None,
            "matched": [{"symbol": "AMD"}],
            "gap_count": 0,
            "gap": [],
            "unmatched_count": 0,
            "unmatched": [],
        }
    }
    assert packet_payload_rows_match_counts(payload) is False


def test_packet_payload_rows_match_counts_absent_count_keys_are_true():
    """Missing count keys stay valid. Cover text falls back to len(rows)."""
    payload = {
        "lot_match_report": {
            "matched": [],
            "gap": [],
            "unmatched": [],
        }
    }
    assert packet_payload_rows_match_counts(payload) is True


def _sessionless_history(analysis_id: str, year: int = 2024) -> None:
    remember_analysis(
        analysis_id,
        "test-user-123",
        {
            "analysis_id": analysis_id,
            "analysis_tax_year": year,
            "tax_profile": {"tax_year": year, "filing_status": "single"},
        },
    )


def _unpaid_snapshot(analysis_id: str, payload, *, year: int = 2024, session_id=None) -> None:
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": "test-user-123",
        "tax_year": year,
        "packet_payload": payload,
        "packet_session_id": session_id,
        "paid_at": None,
    }


def _owner_entitlement(analysis_id: str, session_id: str = "cs_owner_receipt", *, year: int = 2024, user: str = "test-user-123") -> None:
    _FAKE_PACKET_ENTITLEMENTS[(user, year, session_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": year,
        "packet_session_id": session_id,
    }


def test_sessionless_download_409s_for_unusable_snapshots_and_403s_without_receipt(monkeypatch):
    """No session_id. A real receipt with no document is 409. No receipt stays 403."""
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    analysis_id = "analysis-sessionless-shapes"
    full = build_packet_payload(
        {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id},
        analysis_id=analysis_id,
    )
    counts_only = _counts_only_from_full(full)
    assert packet_payload_rows_match_counts(full) is True
    assert packet_payload_rows_match_counts(counts_only) is False
    monkeypatch.setattr(main, "lookup_analysis_for_entitlement", lambda *_args, **_kwargs: (None, True))

    shapes = {
        "missing": None,
        "null": {"packet_payload": None},
        "counts_only": {"packet_payload": counts_only},
    }
    for name, shape in shapes.items():
        _FAKE_PACKET_SNAPSHOTS.clear()
        _FAKE_PACKET_ENTITLEMENTS.clear()
        reset_packet_store()
        if shape is not None:
            _unpaid_snapshot(analysis_id, shape["packet_payload"])
        _owner_entitlement(analysis_id, f"cs_{name}")
        for method, send in (
            ("get", lambda: client.get(
                "/api/year-close-packet/download",
                params={"analysis_id": analysis_id},
            )),
            ("post", lambda: client.post(
                "/api/year-close-packet/download",
                json={"analysis_id": analysis_id},
            )),
        ):
            response = send()
            assert response.status_code == 409, (name, method, response.text)
            assert response.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
            assert not response.content.startswith(b"%PDF")
            if method == "get":
                assert "session_id" not in str(response.request.url)
            else:
                assert b"session_id" not in response.request.content
        if shape is not None:
            stored = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
            assert stored["paid_at"] is None
            assert stored["packet_payload"] == shape["packet_payload"]

    _FAKE_PACKET_SNAPSHOTS.clear()
    _FAKE_PACKET_ENTITLEMENTS.clear()
    reset_packet_store()
    _unpaid_snapshot(analysis_id, full)
    _owner_entitlement(analysis_id, "cs_unpaid_full")
    for method, send in (
        ("get", lambda: client.get(
            "/api/year-close-packet/download",
            params={"analysis_id": analysis_id},
        )),
        ("post", lambda: client.post(
            "/api/year-close-packet/download",
            json={"analysis_id": analysis_id},
        )),
    ):
        response = send()
        assert response.status_code == 409, (method, response.text)
        assert response.json()["detail"] == main.PACKET_FINALIZING_DETAIL
        assert response.json()["detail"] != main.PACKET_MISSING_SOURCE_DETAIL
        assert not response.content.startswith(b"%PDF")
        if method == "get":
            assert "session_id" not in str(response.request.url)
        else:
            assert b"session_id" not in response.request.content
    stored_full = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert stored_full["paid_at"] is None
    assert stored_full["packet_payload"] == full

    _FAKE_PACKET_ENTITLEMENTS.clear()
    _unpaid_snapshot(analysis_id, counts_only)
    unpaid = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )
    assert unpaid.status_code == 403, unpaid.text
    assert unpaid.json()["detail"] == "Year-close packet download requires payment."
    assert not unpaid.content.startswith(b"%PDF")
    assert _FAKE_PACKET_ENTITLEMENTS == {}


def test_sessionless_download_ignores_other_owner_conflict_and_other_year(monkeypatch):
    """Only this user's non-conflict receipt for the resolved year counts."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-sessionless-owner"
    user = "test-user-123"
    _sessionless_history(analysis_id, 2024)
    full = build_packet_payload(
        {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id},
        analysis_id=analysis_id,
    )
    _unpaid_snapshot(analysis_id, full)
    _owner_entitlement(analysis_id, "cs_other_user", user="other-user")
    _owner_entitlement("other-analysis", "cs_other_analysis")
    _owner_entitlement(analysis_id, "cs_other_year", year=2023)
    _FAKE_PACKET_ENTITLEMENTS[(user, 2024, "cs_conflict_only")] = {
        "analysis_id": f"conflict:{analysis_id}",
        "user_id": user,
        "tax_year": 2024,
        "packet_session_id": "cs_conflict_only",
    }

    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "Year-close packet download requires payment."
    assert not response.content.startswith(b"%PDF")
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["paid_at"] is None
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"] == full


def test_sessionless_download_entitlement_and_year_outages_are_503(monkeypatch):
    """A failed receipt read is 503, not a payment wall and not a PDF."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-sessionless-outage"
    _sessionless_history(analysis_id, 2024)
    _unpaid_snapshot(analysis_id, None)
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlements_for_analysis",
        lambda *_args, **_kwargs: ([], False),
    )

    entitlement_outage = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )
    assert entitlement_outage.status_code == 503, entitlement_outage.text
    assert not entitlement_outage.content.startswith(b"%PDF")

    monkeypatch.setattr(
        main,
        "lookup_analysis_for_entitlement",
        lambda *_args, **_kwargs: (None, False),
    )
    year_outage = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )
    assert year_outage.status_code == 503, year_outage.text
    assert not year_outage.content.startswith(b"%PDF")


def test_download_entitlement_row_refusals_then_same_year_409(monkeypatch):
    """Bad receipt rows do not match. One same-year cs_ row is 409, not a PDF."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-row-refusals"
    user = "test-user-123"
    _sessionless_history(analysis_id, 2024)
    counts_only = _counts_only_from_full(
        build_packet_payload(
            {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id},
            analysis_id=analysis_id,
        )
    )
    _unpaid_snapshot(analysis_id, counts_only)
    bad_rows = [
        None,
        "not-a-row",
        {"analysis_id": f"conflict:{analysis_id}", "packet_session_id": "cs_conflict", "tax_year": 2024},
        {"analysis_id": "", "packet_session_id": "cs_blank", "tax_year": 2024},
        {"analysis_id": "other-analysis", "packet_session_id": "cs_other", "tax_year": 2024},
        {"analysis_id": analysis_id, "packet_session_id": None, "tax_year": 2024},
        {"analysis_id": analysis_id, "packet_session_id": "not-a-checkout", "tax_year": 2024},
        {"analysis_id": analysis_id, "packet_session_id": "cs_bad_year", "tax_year": "nope"},
        {"analysis_id": analysis_id, "packet_session_id": "cs_wrong_year", "tax_year": 1999},
    ]
    good = {
        "analysis_id": analysis_id,
        "user_id": user,
        "packet_session_id": "cs_same_year",
        "tax_year": 2024,
    }
    served = {"rows": bad_rows + [good]}

    def lookup(*_args, **_kwargs):
        return list(served["rows"]), True

    monkeypatch.setattr(main, "lookup_packet_entitlements_for_analysis", lookup)
    assert main._download_entitlement_row_matches(None, analysis_id, 2024, None) is False
    assert main._download_entitlement_row_matches(
        {"analysis_id": f"conflict:{analysis_id}"}, analysis_id, 2024, None
    ) is False
    assert main._download_entitlement_row_matches(
        {"analysis_id": "", "packet_session_id": "cs_blank", "tax_year": 2024},
        analysis_id,
        2024,
        None,
    ) is False
    assert main._download_entitlement_row_matches(
        {"analysis_id": "other-analysis", "packet_session_id": "cs_other", "tax_year": 2024},
        analysis_id,
        2024,
        None,
    ) is False
    assert main._download_entitlement_row_matches(
        {"analysis_id": analysis_id, "packet_session_id": None, "tax_year": 2024},
        analysis_id,
        2024,
        None,
    ) is False
    assert main._download_entitlement_row_matches(
        {"analysis_id": analysis_id, "packet_session_id": "cs_bad_year", "tax_year": "nope"},
        analysis_id,
        2024,
        None,
    ) is False
    assert main._download_entitlement_row_matches(
        {"analysis_id": analysis_id, "packet_session_id": "cs_wrong_year", "tax_year": 1999},
        analysis_id,
        2024,
        None,
    ) is False
    assert main._download_entitlement_row_matches(good, analysis_id, 2024, None) is True
    assert main._download_entitlement_row_matches(good, analysis_id, 2024, "cs_same_year") is True

    matched = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )
    assert matched.status_code == 409, matched.text
    assert matched.json()["detail"] == main.PACKET_MISSING_SOURCE_DETAIL
    assert not matched.content.startswith(b"%PDF")

    served["rows"] = bad_rows
    refused = client.post(
        "/api/year-close-packet/download",
        json={"analysis_id": analysis_id},
    )
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"] == "Year-close packet download requires payment."
    assert not refused.content.startswith(b"%PDF")
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["paid_at"] is None


def test_download_session_entitlement_match_outage_and_mismatches(monkeypatch):
    """The (user, year, cs_) receipt can 409. A failed read is 503. A mismatch is not a receipt."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-session-receipt"
    user = "test-user-123"
    session_id = "cs_session_receipt"
    _sessionless_history(analysis_id, 2024)
    _unpaid_snapshot(analysis_id, {"marker": "unpaid"}, session_id=session_id)
    session = _stripe_object_session(
        id=session_id,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": user,
            "tax_year": "2024",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )
    monkeypatch.setattr(
        main,
        "lookup_packet_entitlements_for_analysis",
        lambda *_args, **_kwargs: ([], True),
    )

    assert main._download_session_entitlement_matches(None, analysis_id, session_id) is False
    assert main._download_session_entitlement_matches("row", analysis_id, session_id) is False
    assert main._download_session_entitlement_matches(
        {"analysis_id": f"conflict:{analysis_id}", "packet_session_id": session_id},
        analysis_id,
        session_id,
    ) is False
    assert main._download_session_entitlement_matches(
        {"analysis_id": "  ", "packet_session_id": session_id},
        analysis_id,
        session_id,
    ) is False
    assert main._download_session_entitlement_matches(
        {"analysis_id": "other-analysis", "packet_session_id": session_id},
        analysis_id,
        session_id,
    ) is False
    assert main._download_session_entitlement_matches(
        {"analysis_id": analysis_id, "packet_session_id": "cs_other"},
        analysis_id,
        session_id,
    ) is False
    assert main._download_session_entitlement_matches(
        {"analysis_id": analysis_id, "packet_session_id": session_id},
        analysis_id,
        session_id,
    ) is True
    assert main._download_session_entitlement_matches(
        {"analysis_id": analysis_id},
        analysis_id,
        session_id,
    ) is True

    def matching_sticky(_user_id, tax_year, sticky_session_id, client=None):
        return {
            "analysis_id": analysis_id,
            "user_id": user,
            "tax_year": tax_year,
            "packet_session_id": sticky_session_id,
        }, True

    monkeypatch.setattr(main, "lookup_packet_session_entitlement", matching_sticky)
    matched = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id, "session_id": session_id},
    )
    assert matched.status_code == 409, matched.text
    assert matched.json()["detail"] == main.PACKET_FINALIZING_DETAIL
    assert not matched.content.startswith(b"%PDF")

    monkeypatch.setattr(
        main,
        "lookup_packet_session_entitlement",
        lambda *_args, **_kwargs: (None, False),
    )
    outage = client.post(
        "/api/year-close-packet/download",
        json={"analysis_id": analysis_id, "session_id": session_id},
    )
    assert outage.status_code == 503, outage.text
    assert not outage.content.startswith(b"%PDF")
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["paid_at"] is None


def _counts_only_repair_ready(analysis_id: str):
    user = "test-user-123"
    remember_analysis(analysis_id, user, {**LOT_MATCH_ANALYSIS, "analysis_id": analysis_id})
    memory_payload = get_payload(analysis_id)
    assert memory_payload is not None
    assert packet_payload_rows_match_counts(memory_payload) is True
    counts_only = _counts_only_from_full(memory_payload)
    assert packet_payload_rows_match_counts(counts_only) is False
    _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": counts_only,
        "packet_session_id": None,
        "paid_at": None,
    }
    session = _stripe_object_session(
        id="cs_repair_skip",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": analysis_id,
            "user_id": user,
            "tax_year": "2024",
        },
    )
    return user, counts_only, session


def test_counts_only_memory_repair_returns_year_conflict(monkeypatch):
    """A year conflict while replacing the teaser returns that conflict and does not pay the row."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-repair-conflict"
    user, counts_only, session = _counts_only_repair_ready(analysis_id)

    def save_raises(*_args, **_kwargs):
        raise db.PacketSnapshotYearConflict(analysis_id, 2023, 2024)

    monkeypatch.setattr(main, "save_packet_snapshot", save_raises)
    granted = main._persist_packet_grant(session, analysis_id, user)

    assert granted == main.PACKET_GRANT_YEAR_CONFLICT
    row = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert row["paid_at"] is None
    assert row["packet_session_id"] is None
    assert row["packet_payload"] == counts_only


def test_counts_only_memory_repair_returns_year_conflict_receipt(monkeypatch, caplog):
    """A first save conflict inserts one conflict: receipt and does not pay the teaser.

    The entitlement writer is the real one. A non-conflict dict stub is not
    used, so this is not an already-owned read.
    """
    _test_stripe_env(monkeypatch)
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_packet_test_secret")
    analysis_id = "analysis-repair-already"
    user, counts_only, session = _counts_only_repair_ready(analysis_id)
    monkeypatch.setattr(db, "get_supabase", lambda: None)

    def save_raises(*_args, **_kwargs):
        raise db.PacketSnapshotYearConflict(analysis_id, 2023, 2024)

    monkeypatch.setattr(main, "save_packet_snapshot", save_raises)
    with caplog.at_level(logging.ERROR):
        granted = main._persist_packet_grant(session, analysis_id, user)

    assert granted == main.PACKET_GRANT_YEAR_CONFLICT
    row = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert row["paid_at"] is None
    assert row["packet_session_id"] is None
    assert row["packet_payload"] == counts_only
    receipt = _FAKE_PACKET_ENTITLEMENTS[(user, 2024, session.id)]
    assert receipt["analysis_id"] == f"conflict:{analysis_id}"
    assert "PACKET_GRANT_YEAR_CONFLICT" in caplog.text
    assert "PACKET_GRANT_SAME_YEAR_DUPLICATE" not in caplog.text


def test_counts_only_memory_repair_ignores_truthy_save_that_leaves_teaser(monkeypatch):
    """A dict from save_packet_snapshot is not success when the row is still a teaser."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-repair-truthy-teaser"
    user, counts_only, session = _counts_only_repair_ready(analysis_id)
    monkeypatch.setattr(
        main,
        "save_packet_snapshot",
        lambda *_args, **_kwargs: {"analysis_id": analysis_id},
    )

    granted = main._persist_packet_grant(session, analysis_id, user)

    assert granted is None
    row = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert row["paid_at"] is None
    assert row["packet_session_id"] is None
    assert row["packet_payload"] == counts_only
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session.id, "analysis_id": analysis_id},
    )
    assert confirm.status_code == 503, confirm.text
    assert confirm.json().get("paid") is not True
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["paid_at"] is None
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"] == counts_only


def test_counts_only_memory_repair_paid_other_session_teaser_is_duplicate(monkeypatch, caplog):
    """A re-read paid teaser owned by another cs_ is a same-year duplicate.

    The refund receipt is written before confirm says the charge was recorded
    for a refund. The teaser stays on the first session.
    """
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-repair-owner-teaser"
    user, counts_only, session = _counts_only_repair_ready(analysis_id)

    def save_keeps_owner(*_args, **_kwargs):
        row = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
        row["paid_at"] = "2026-01-01T00:00:00+00:00"
        row["packet_session_id"] = "cs_owner"
        return {"analysis_id": analysis_id}

    monkeypatch.setattr(main, "save_packet_snapshot", save_keeps_owner)
    with caplog.at_level(logging.ERROR):
        granted = main._persist_packet_grant(session, analysis_id, user)

    assert granted == main.PACKET_GRANT_SAME_YEAR_DUPLICATE
    row = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert row["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert row["packet_session_id"] == "cs_owner"
    assert row["packet_payload"] == counts_only
    receipt = _FAKE_PACKET_ENTITLEMENTS[(user, 2024, session.id)]
    assert receipt["analysis_id"] == f"conflict:{analysis_id}"
    assert "PACKET_GRANT_SAME_YEAR_DUPLICATE" in caplog.text
    assert session.id in caplog.text
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session.id, "analysis_id": analysis_id},
    )
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == main.PACKET_SAME_YEAR_DUPLICATE_DETAIL
    assert "recorded for a refund" in confirm.text
    assert confirm.json().get("paid") is not True
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_session_id"] == "cs_owner"
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"] == counts_only
    assert _FAKE_PACKET_ENTITLEMENTS[(user, 2024, session.id)]["analysis_id"] == (
        f"conflict:{analysis_id}"
    )
    assert not confirm.content.startswith(b"%PDF")


def test_paid_other_session_teaser_without_receipt_is_not_missing_source(monkeypatch):
    """A failed refund insert is an outage, not missing source with no receipt."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-repair-receipt-fail"
    user, counts_only, session = _counts_only_repair_ready(analysis_id)

    def save_keeps_owner(*_args, **_kwargs):
        row = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
        row["paid_at"] = "2026-01-01T00:00:00+00:00"
        row["packet_session_id"] = "cs_owner"
        return {"analysis_id": analysis_id}

    monkeypatch.setattr(main, "save_packet_snapshot", save_keeps_owner)
    monkeypatch.setattr(main, "save_packet_conflict_receipt", lambda *_a, **_k: None)
    granted = main._persist_packet_grant(session, analysis_id, user)

    assert granted is None
    assert _FAKE_PACKET_ENTITLEMENTS == {}
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_payload"] == counts_only
    assert _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]["packet_session_id"] == "cs_owner"


def test_counts_only_reread_same_session_paid_teaser_is_missing_source(monkeypatch):
    """A re-read paid by this cs_ and still a teaser is missing source."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-repair-same-session-teaser"
    user, counts_only, session = _counts_only_repair_ready(analysis_id)

    def save_pays_same(*_args, **_kwargs):
        row = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
        row["paid_at"] = "2026-01-01T00:00:00+00:00"
        row["packet_session_id"] = session.id
        return {"analysis_id": analysis_id}

    monkeypatch.setattr(main, "save_packet_snapshot", save_pays_same)
    granted = main._persist_packet_grant(session, analysis_id, user)

    assert granted == main.PACKET_GRANT_MISSING_SOURCE
    row = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert row["paid_at"] == "2026-01-01T00:00:00+00:00"
    assert row["packet_session_id"] == session.id
    assert row["packet_payload"] == counts_only
    assert _FAKE_PACKET_ENTITLEMENTS[(user, 2024, session.id)]["analysis_id"] == analysis_id


def test_counts_only_reread_outage_retries(monkeypatch):
    """The post-save re-read failing is an outage, not a grant."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-repair-reread-down"
    user, _counts_only, session = _counts_only_repair_ready(analysis_id)
    original = main.get_packet_snapshot
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] >= 2:
            return None, False
        return original(*args, **kwargs)

    monkeypatch.setattr(main, "get_packet_snapshot", flaky)
    granted = main._persist_packet_grant(session, analysis_id, user)

    assert granted is None
    assert calls["n"] >= 2


def test_two_settled_sessions_race_the_same_counts_only_row(monkeypatch, caplog):
    """Two settled sessions hit one unpaid counts-only row.

    The grant that finishes first stores a paid full packet. The other charge
    gets one conflict receipt and the same-year duplicate result. Confirm is
    409 with the refund wording.
    """
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "analysis-counts-race"
    year = 2024
    remember_analysis(aid, user, {**LOT_MATCH_ANALYSIS, "analysis_id": aid})
    full = get_payload(aid)
    assert full is not None
    assert packet_payload_rows_match_counts(full) is True
    counts_only = _counts_only_from_full(full)
    assert packet_payload_rows_match_counts(counts_only) is False
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            aid, user, year, counts_only,
            session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
        )],
    )
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    winner = _stripe_object_session(
        id="cs_race_winner",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": aid,
            "user_id": user,
            "tax_year": str(year),
        },
    )
    loser_session = _stripe_object_session(
        id="cs_race_loser",
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": aid,
            "user_id": user,
            "tax_year": str(year),
        },
    )
    state = {"armed": True, "winner": None}
    real_save = db.save_packet_snapshot

    def save_racing(*args, **kwargs):
        if state["armed"] and kwargs.get("session_id") is None and not kwargs.get("paid"):
            state["armed"] = False
            state["winner"] = main._persist_packet_grant(winner, aid, user)
        return real_save(*args, **kwargs)

    monkeypatch.setattr(main, "save_packet_snapshot", save_racing)
    with caplog.at_level(logging.ERROR):
        loser = main._persist_packet_grant(loser_session, aid, user)
        error_lines = [
            record.message
            for record in caplog.records
            if record.levelno >= logging.ERROR
        ]

    assert state["winner"] is True
    assert loser == main.PACKET_GRANT_SAME_YEAR_DUPLICATE
    row = snapshot_client.rows[0]
    assert row["paid_at"]
    assert row["packet_session_id"] == "cs_race_winner"
    assert packet_payload_rows_match_counts(row["packet_payload"]) is True
    receipts = [
        item for item in snapshot_client.entitlements
        if str(item.get("analysis_id") or "").startswith("conflict:")
    ]
    assert len(receipts) == 1
    assert receipts[0]["analysis_id"] == f"conflict:{aid}"
    assert receipts[0]["packet_session_id"] == "cs_race_loser"
    assert len(error_lines) == 1
    assert "PACKET_GRANT_SAME_YEAR_DUPLICATE" in error_lines[0]
    assert "cs_race_loser" in error_lines[0]

    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: loser_session,
    )
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": "cs_race_loser", "analysis_id": aid},
    )
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == main.PACKET_SAME_YEAR_DUPLICATE_DETAIL
    assert confirm.json().get("paid") is not True
    assert snapshot_client.rows[0]["packet_session_id"] == "cs_race_winner"
    assert packet_payload_rows_match_counts(snapshot_client.rows[0]["packet_payload"]) is True
    assert len([
        item for item in snapshot_client.entitlements
        if str(item.get("analysis_id") or "").startswith("conflict:")
    ]) == 1


def test_sellable_paid_under_other_session_duplicate_writes_receipt(monkeypatch, caplog):
    """A sellable row already paid by another cs_ takes the duplicate path.

    ``mark_packet_snapshot_paid`` is not what writes the receipt here. The
    conflict helper does, and the stored owner stays the first session.
    """
    user = "test-user-123"
    aid = "analysis-sellable-other-paid"
    sellable = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        "marker": "sellable-paid",
    }
    assert packet_payload_rows_match_counts(sellable) is True
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": sellable,
        "packet_session_id": "cs_owner",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }

    def mark_true(*_args, **_kwargs):
        return True

    monkeypatch.setattr(main, "mark_packet_snapshot_paid", mark_true)
    with caplog.at_level(logging.ERROR):
        granted = main._conflict_grant_result(True, aid, user, 2025, "cs_new_charge")

    assert granted == main.PACKET_GRANT_SAME_YEAR_DUPLICATE
    receipt = _FAKE_PACKET_ENTITLEMENTS[(user, 2025, "cs_new_charge")]
    assert receipt["analysis_id"] == f"conflict:{aid}"
    assert "PACKET_GRANT_SAME_YEAR_DUPLICATE" in caplog.text
    assert "cs_new_charge" in caplog.text
    assert _FAKE_PACKET_SNAPSHOTS[(user, aid)]["packet_session_id"] == "cs_owner"
    assert _FAKE_PACKET_SNAPSHOTS[(user, aid)]["packet_payload"] == sellable


def test_conflict_result_mark_duplicate_still_writes_receipt(monkeypatch, caplog):
    """A mark sentinel without a row still goes through the receipt helper."""
    user = "test-user-123"
    aid = "analysis-mark-duplicate-sentinel"
    sellable = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "marker": "sellable-paid",
    }
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": sellable,
        "packet_session_id": "cs_owner",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }
    monkeypatch.setattr(
        main,
        "mark_packet_snapshot_paid",
        lambda *_args, **_kwargs: main.PACKET_GRANT_SAME_YEAR_DUPLICATE,
    )
    with caplog.at_level(logging.ERROR):
        granted = main._conflict_grant_result(True, aid, user, 2025, "cs_mark_dup")

    assert granted == main.PACKET_GRANT_SAME_YEAR_DUPLICATE
    assert _FAKE_PACKET_ENTITLEMENTS[(user, 2025, "cs_mark_dup")]["analysis_id"] == (
        f"conflict:{aid}"
    )
    assert "PACKET_GRANT_SAME_YEAR_DUPLICATE" in caplog.text
    assert _FAKE_PACKET_SNAPSHOTS[(user, aid)]["packet_session_id"] == "cs_owner"


def test_conflict_result_first_year_conflict_writes_receipt(monkeypatch, caplog):
    """A first other-year conflict inside the sellable re-read writes a receipt."""
    user = "test-user-123"
    aid = "analysis-conflict-result-year"
    session_id = "cs_conflict_result_year"
    sellable = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "marker": "sellable",
    }
    _test_stripe_env(monkeypatch)
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [
            _snapshot_row(
                aid, user, 2025, sellable,
                session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
            ),
            _snapshot_row(
                aid, user, 2024,
                {"marker": "paid-2024"},
                session_id="cs_paid_2024", paid_at="2026-01-01T00:00:00+00:00",
            ),
        ],
    )
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    with caplog.at_level(logging.ERROR):
        granted = main._conflict_grant_result(True, aid, user, 2025, session_id)

    assert granted == main.PACKET_GRANT_YEAR_CONFLICT
    current = next(row for row in snapshot_client.rows if int(row["tax_year"]) == 2025)
    assert current["paid_at"] is None
    assert current["packet_payload"] == sellable
    assert _conflict_analysis_ids(snapshot_client) == [f"conflict:{aid}"]
    assert "PACKET_GRANT_YEAR_CONFLICT" in caplog.text
    assert "PACKET_GRANT_SAME_YEAR_DUPLICATE" not in caplog.text


def _wash_chain_source(aid):
    return {
        **SAMPLE_ANALYSIS,
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
    }


def _amd_chain_payload():
    return [{
        "chain_id": "AMD:2026-07-15:10:e0",
        "symbol": "AMD",
        "reconcile_status": "matches",
        "difference": None,
        "plain_english": "You sold 10 AMD.",
        "hops": [],
    }]


def test_packet_pdf_unchanged_when_snapshot_has_wash_sale_chains():
    """Snapshot chains print in the paid PDF; cover text stays the same."""
    from year_close_packet import (
        WASH_SALE_CHAINS_REANALYZE_HINT,
        _public_packet_payload,
        snapshot_payload_with_wash_sale_chains,
    )

    aid = "pdf-wash-chains"
    source = _wash_chain_source(aid)
    payload = build_packet_payload(source, analysis_id=aid)
    chains = _amd_chain_payload()
    with_chains = snapshot_payload_with_wash_sale_chains(payload, chains)
    assert "wash_sale_chains" not in payload
    assert with_chains["wash_sale_chains"] == chains
    pdf_without = _pdf_text(render_packet_pdf(payload))
    pdf_with = _pdf_text(render_packet_pdf(with_chains))
    assert "Wash-sale chains" in pdf_without
    assert "Wash-sale chains" in pdf_with
    assert "You sold 10 AMD." in pdf_with
    assert "You sold 10 AMD." not in pdf_without
    assert WASH_SALE_CHAINS_REANALYZE_HINT in pdf_without
    assert packet_plain_text(payload) == packet_plain_text(with_chains)
    assert packet_payload_rows_match_counts(payload) is True
    assert packet_payload_rows_match_counts(with_chains) is True
    assert _public_packet_payload(payload) == _public_packet_payload(with_chains)
    assert WASH_SALE_CHAINS_REANALYZE_HINT == "Re-analyze to see wash-sale chains"


def test_wash_sale_chains_survive_confirm_on_another_worker(monkeypatch):
    """Worker A confirms. Worker B has an empty PACKET_STORE and still reads chains."""
    from year_close_packet import snapshot_payload_with_wash_sale_chains

    user = "test-user-123"
    aid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    session_id = "cs_wash_worker_a"
    source = _wash_chain_source(aid)
    payload = build_packet_payload(source, analysis_id=aid)
    assert packet_payload_rows_match_counts(payload) is True
    chains = _amd_chain_payload()
    durable = snapshot_payload_with_wash_sale_chains(payload, chains)
    remember_analysis(aid, user, source)
    assert "wash_sale_chains" not in (get_payload(aid) or {})
    snapshot_client, _session = _wire_owned_receipt(
        monkeypatch,
        aid=aid,
        user=user,
        session_id=session_id,
        tax_year=2025,
        rows=[],
        history_payload=source,
    )
    saved = db.save_packet_snapshot(aid, user, 2025, durable, client=snapshot_client)
    assert saved
    # A later unpaid write that omits the key must not drop the durable chains.
    rewritten = db.save_packet_snapshot(
        aid, user, 2025, payload, client=snapshot_client,
    )
    assert rewritten
    stored_chains = snapshot_client.rows[0]["packet_payload"]["wash_sale_chains"]
    assert stored_chains[0]["symbol"] == "AMD"
    assert snapshot_client.rows[0]["paid_at"] is None

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_id, "analysis_id": aid},
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["paid"] is True
    assert snapshot_client.rows[0]["paid_at"]
    assert snapshot_client.rows[0]["packet_payload"]["wash_sale_chains"][0]["symbol"] == "AMD"

    PACKET_STORE.clear()
    assert get_payload(aid) is None
    got = client.get(f"/api/portfolio/analysis/{aid}/wash-sale-chains")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["wash_sale_chains"][0]["symbol"] == "AMD"
    assert body["wash_sale_chains"][0]["chain_id"] == "AMD:2026-07-15:10:e0"
    assert "hint" not in body


def test_legacy_paid_snapshot_without_chains_returns_hint(monkeypatch):
    from year_close_packet import WASH_SALE_CHAINS_REANALYZE_HINT

    user = "test-user-123"
    aid = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    session_id = "cs_legacy_chains"
    source = _wash_chain_source(aid)
    payload = build_packet_payload(source, analysis_id=aid)
    assert "wash_sale_chains" not in payload
    assert packet_payload_rows_match_counts(payload) is True
    _wire_owned_receipt(
        monkeypatch,
        aid=aid,
        user=user,
        session_id=session_id,
        tax_year=2025,
        rows=[_snapshot_row(
            aid, user, 2025, payload,
            session_id=session_id, paid_at="2026-01-01T00:00:00+00:00",
        )],
        history_payload=source,
    )
    PACKET_STORE.clear()
    got = client.get(f"/api/portfolio/analysis/{aid}/wash-sale-chains")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["wash_sale_chains"] == []
    assert body["hint"] == WASH_SALE_CHAINS_REANALYZE_HINT


def test_unpaid_snapshot_wash_sale_chains_stay_forbidden(monkeypatch):
    from year_close_packet import mark_paid, snapshot_payload_with_wash_sale_chains

    user = "test-user-123"
    aid = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    source = _wash_chain_source(aid)
    payload = build_packet_payload(source, analysis_id=aid)
    durable = snapshot_payload_with_wash_sale_chains(payload, _amd_chain_payload())
    _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            aid, user, 2025, durable,
            session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
        )],
    )
    remember_analysis(aid, user, source)
    assert mark_paid(aid, "cs_memory_only", user_id=user) is True
    denied = client.get(f"/api/portfolio/analysis/{aid}/wash-sale-chains")
    assert denied.status_code == 403
    assert denied.json()["detail"] == (
        "Wash-sale chains are available after the year-close packet is paid."
    )
    assert "AMD" not in denied.text
    assert "hint" not in denied.json()


def test_season_unlock_chain_read_includes_unpaid_snapshot(monkeypatch):
    """A year receipt returns chains and lot rows without a paid snapshot."""
    monkeypatch.setenv("SEASON_UNLOCK", "1")
    monkeypatch.setattr(main, "has_season_unlock", lambda *_args, **_kwargs: (True, True))
    user = "test-user-123"
    aid = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeef"
    source = _wash_chain_source(aid)
    payload = build_packet_payload(source, analysis_id=aid)
    payload["lot_match_report"] = {
        "matched": [{"symbol": "AMD", "quantity": 10, "status": "matched"}],
        "gap": [],
        "unmatched": [],
        "matched_count": 1,
        "gap_count": 0,
        "unmatched_count": 0,
    }
    durable = snapshot_payload_with_wash_sale_chains(payload, _amd_chain_payload())
    _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            aid, user, 2026, durable,
            session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
        )],
    )
    got = client.get(f"/api/portfolio/analysis/{aid}/wash-sale-chains")
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["wash_sale_chains"][0]["symbol"] == "AMD"
    assert body["lot_match_report"]["matched"][0]["symbol"] == "AMD"


def test_season_unlock_chain_read_refuses_a_paid_snapshot_without_a_receipt(monkeypatch):
    monkeypatch.setenv("SEASON_UNLOCK", "1")
    monkeypatch.setattr(main, "has_season_unlock", lambda *_args, **_kwargs: (False, True))
    user = "test-user-123"
    aid = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee1"
    source = _wash_chain_source(aid)
    payload = build_packet_payload(source, analysis_id=aid)
    durable = snapshot_payload_with_wash_sale_chains(payload, _amd_chain_payload())
    _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            aid, user, 2026, durable,
            session_id="cs_test_paid", paid_at="2026-01-01T00:00:00+00:00",
        )],
    )
    denied = client.get(f"/api/portfolio/analysis/{aid}/wash-sale-chains")
    assert denied.status_code == 403
    assert "AMD" not in denied.text


def test_season_unlock_chain_read_outage_is_503(monkeypatch):
    monkeypatch.setenv("SEASON_UNLOCK", "1")
    monkeypatch.setattr(main, "has_season_unlock", lambda *_args, **_kwargs: (False, False))
    user = "test-user-123"
    aid = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeee2"
    source = _wash_chain_source(aid)
    payload = build_packet_payload(source, analysis_id=aid)
    durable = snapshot_payload_with_wash_sale_chains(payload, _amd_chain_payload())
    _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            aid, user, 2026, durable,
            session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
        )],
    )
    denied = client.get(f"/api/portfolio/analysis/{aid}/wash-sale-chains")
    assert denied.status_code == 503
    assert denied.json()["detail"] == "Could not verify existing packet access. Please retry."
    assert "AMD" not in denied.text


def test_guest_remember_keeps_wash_sale_chains_for_claim():
    """A guest payload keeps chains. A signed-in payload does not."""
    guest = {
        **SAMPLE_ANALYSIS,
        "analysis_id": "guest-chains",
        "wash_sale_chains": _amd_chain_payload(),
    }
    remember_analysis("guest-chains", "", guest)
    stored = get_payload("guest-chains")
    assert stored["wash_sale_chains"][0]["symbol"] == "AMD"
    guest["wash_sale_chains"][0]["symbol"] = "QQQ"
    assert stored["wash_sale_chains"][0]["symbol"] == "AMD"

    signed = {
        **SAMPLE_ANALYSIS,
        "analysis_id": "signed-chains",
        "wash_sale_chains": _amd_chain_payload(),
    }
    remember_analysis("signed-chains", "test-user-123", signed)
    assert "wash_sale_chains" not in (get_payload("signed-chains") or {})

    missing = {**SAMPLE_ANALYSIS, "analysis_id": "guest-missing"}
    remember_analysis("guest-missing", "", missing)
    assert "wash_sale_chains" not in (get_payload("guest-missing") or {})

    empty = {**SAMPLE_ANALYSIS, "analysis_id": "guest-empty", "wash_sale_chains": []}
    remember_analysis("guest-empty", "", empty)
    assert get_payload("guest-empty")["wash_sale_chains"] == []


def test_copy_packet_payload_keeps_chains_without_requiring_them():
    from year_close_packet import copy_packet_payload_to_id

    source = "local-analysis"
    target = "12121212-1212-4121-8121-121212121212"
    remember_analysis(source, "test-user-123", SAMPLE_ANALYSIS)
    PACKET_STORE[source]["payload"]["wash_sale_chains"] = _amd_chain_payload()
    analysis = {
        key: value for key, value in SAMPLE_ANALYSIS.items() if key != "analysis_id"
    }
    assert copy_packet_payload_to_id(source, target, "test-user-123", analysis) is True
    copied = PACKET_STORE[target]["payload"]
    assert copied["analysis_id"] == target
    assert copied["wash_sale_chains"][0]["symbol"] == "AMD"
    assert "wash_sale_chains" not in build_packet_payload(analysis, analysis_id=source)


def test_snapshot_chain_helpers_reject_bad_shapes():
    from year_close_packet import (
        WASH_SALE_CHAINS_REANALYZE_HINT,
        snapshot_payload_with_wash_sale_chains,
        wash_sale_chains_from_snapshot_payload,
    )

    assert snapshot_payload_with_wash_sale_chains("x", []) == "x"
    payload = {"a": 1}
    assert snapshot_payload_with_wash_sale_chains(payload, "nope") is payload
    chains, hint = wash_sale_chains_from_snapshot_payload({"wash_sale_chains": "nope"})
    assert chains == []
    assert hint == WASH_SALE_CHAINS_REANALYZE_HINT


def test_unpaid_snapshot_rewrite_keeps_stored_chains(monkeypatch):
    """An unpaid rewrite that omits the key leaves the stored chains in place."""
    from year_close_packet import snapshot_payload_with_wash_sale_chains

    user = "test-user-123"
    aid = "abababab-abab-4aba-8aba-abababababab"
    source = _wash_chain_source(aid)
    payload = build_packet_payload(source, analysis_id=aid)
    chains = _amd_chain_payload()
    durable = snapshot_payload_with_wash_sale_chains(payload, chains)
    snapshot_client = _wire_real_snapshot_client(monkeypatch, [])
    assert db.save_packet_snapshot(aid, user, 2025, durable, client=snapshot_client)
    rewritten = db.save_packet_snapshot(aid, user, 2025, payload, client=snapshot_client)
    assert rewritten
    assert snapshot_client.rows[0]["paid_at"] is None
    assert snapshot_client.rows[0]["packet_payload"]["wash_sale_chains"] == chains
    replaced = db.save_packet_snapshot(
        aid,
        user,
        2025,
        snapshot_payload_with_wash_sale_chains(payload, []),
        client=snapshot_client,
    )
    assert replaced
    assert snapshot_client.rows[0]["packet_payload"]["wash_sale_chains"] == []


def test_wash_sale_chain_read_covers_outage_and_bad_snapshot_shapes(monkeypatch):
    from year_close_packet import WASH_SALE_CHAINS_REANALYZE_HINT

    aid = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    user = "test-user-123"
    listed = main.list_packet_snapshots_for_identity
    monkeypatch.setattr(
        main,
        "list_packet_snapshots_for_identity",
        lambda *_args, **_kwargs: ([], False),
    )
    outage = client.get(f"/api/portfolio/analysis/{aid}/wash-sale-chains")
    assert outage.status_code == 503
    monkeypatch.setattr(main, "list_packet_snapshots_for_identity", listed)

    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": "nope",
        "packet_payload": {"wash_sale_chains": []},
        "packet_session_id": "cs_bad_year",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }
    bad_year = client.get(f"/api/portfolio/analysis/{aid}/wash-sale-chains")
    assert bad_year.status_code == 403
    assert bad_year.json()["detail"] == (
        "Wash-sale chains are available after the year-close packet is paid."
    )

    _FAKE_PACKET_SNAPSHOTS[(user, aid)]["tax_year"] = 2025
    _FAKE_PACKET_SNAPSHOTS[(user, aid)]["packet_payload"] = {"wash_sale_chains": "nope"}
    hinted = client.get(f"/api/portfolio/analysis/{aid}/wash-sale-chains")
    assert hinted.status_code == 200, hinted.text
    assert hinted.json()["wash_sale_chains"] == []
    assert hinted.json()["hint"] == WASH_SALE_CHAINS_REANALYZE_HINT


def test_guest_analyze_claim_and_pay_returns_wash_sale_chains(monkeypatch):
    """Guest analyze keeps chains in memory. Sign-in, then pay, then the GET."""
    from auth import get_optional_user

    _test_stripe_env(monkeypatch)
    # test_main installs a process-wide signed-in optional user. This request
    # must stay anonymous so the chains live on the in-memory payload.
    monkeypatch.setitem(main.app.dependency_overrides, get_optional_user, lambda: "")
    monkeypatch.setattr(main, "_enforce_guest_analyze_quota", lambda _request: None)
    monkeypatch.setattr(
        main,
        "fetch_current_prices",
        lambda symbols, fb=None, allow_network=True: (
            {symbol.upper(): 100.0 for symbol in symbols},
            [],
        ),
    )
    monkeypatch.setattr(
        main,
        "fetch_option_prices",
        lambda labels, fb=None, allow_network=True: ({}, []),
    )
    monkeypatch.setattr(main, "prepare_positions_for_ai", lambda _lots: [])
    monkeypatch.setattr(
        main,
        "_process_ai_suggestions",
        lambda _lots, warnings: (None, warnings),
    )
    monkeypatch.setattr(main, "_save_history_best_effort", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        main,
        "load_activity_book_for_merge",
        lambda user_id, client=None: db.ActivityBookLookup(),
    )
    monkeypatch.setattr(main, "upsert_activity_book", lambda *_args, **_kwargs: {"ok": True})

    csv_path = Path(__file__).resolve().parent / "fixtures" / "year_close_2024.csv"
    analyzed = client.post(
        "/api/portfolio/analyze?tax_year=2024",
        files={"file": ("year_close_2024.csv", csv_path.read_bytes(), "text/csv")},
    )
    assert analyzed.status_code == 200, analyzed.text
    body = analyzed.json()
    aid = body["analysis_id"]
    assert body.get("sample_run") is False
    assert body["wash_sale_chains"] == []
    stored = get_payload(aid)
    assert stored["wash_sale_chains"]
    assert stored["wash_sale_chains"][0]["symbol"] == "AMD"
    assert PACKET_STORE[aid]["user_id"] == ""

    claimed = client.post(
        "/api/portfolio/history",
        json={"filename": "year_close_2024.csv", "analysis": body},
    )
    assert claimed.status_code == 200, claimed.text
    assert PACKET_STORE[aid]["user_id"] == "test-user-123"
    snapshot = _FAKE_PACKET_SNAPSHOTS[("test-user-123", aid)]
    assert snapshot["packet_payload"]["wash_sale_chains"][0]["symbol"] == "AMD"
    assert snapshot["paid_at"] is None
    tax_year = int(snapshot["tax_year"])

    session_id = "cs_guest_claim_chains"
    session = _stripe_object_session(
        id=session_id,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": aid,
            "user_id": "test-user-123",
            "tax_year": str(tax_year),
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )
    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_id, "analysis_id": aid},
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["paid"] is True
    assert snapshot["paid_at"]
    assert snapshot["packet_payload"]["wash_sale_chains"][0]["symbol"] == "AMD"

    got = client.get(f"/api/portfolio/analysis/{aid}/wash-sale-chains")
    assert got.status_code == 200, got.text
    paid_body = got.json()
    assert paid_body["wash_sale_chains"][0]["symbol"] == "AMD"
    assert paid_body["wash_sale_chains"][0]["chain_id"] == stored["wash_sale_chains"][0]["chain_id"]
    assert "hint" not in paid_body


def test_same_year_duplicate_grant_refuses_bad_year_and_session():
    """A refund receipt is only written for an integer year and a cs_ session."""
    assert main._same_year_duplicate_grant("aid", "user", "nope", "cs_ok") is None
    assert main._same_year_duplicate_grant("aid", "user", None, "cs_ok") is None
    assert main._same_year_duplicate_grant("aid", "user", 2025, "not-a-session") is None
    assert main._same_year_duplicate_grant("aid", "user", 2025, None) is None


def test_conflict_grant_result_refusal_edges(monkeypatch):
    """Bad year, snapshot outage, unpaid re-read, and a failed mark."""
    user = "test-user-123"
    aid = "analysis-conflict-edges"
    sellable = {"analysis_id": aid, "marker": "sellable"}
    assert main._conflict_grant_result(True, aid, user, "nope", "cs_edge") == (
        main.PACKET_GRANT_MISSING_SOURCE
    )
    assert main._conflict_grant_result(True, aid, user, None, "cs_edge") == (
        main.PACKET_GRANT_MISSING_SOURCE
    )

    monkeypatch.setattr(main, "get_packet_snapshot", lambda *_a, **_k: (None, False))
    assert main._conflict_grant_result(True, aid, user, 2025, "cs_edge") is None

    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2025,
        "packet_payload": sellable,
        "packet_session_id": None,
        "paid_at": None,
    }
    monkeypatch.setattr(main, "get_packet_snapshot", lambda *_a, **_k: (
        _FAKE_PACKET_SNAPSHOTS[(user, aid)],
        True,
    ))
    monkeypatch.setattr(main, "mark_packet_snapshot_paid", lambda *_a, **_k: None)
    assert main._conflict_grant_result(True, aid, user, 2025, "cs_edge") is None

    monkeypatch.setattr(main, "mark_packet_snapshot_paid", lambda *_a, **_k: True)
    calls = {"n": 0}

    def reread_fails(*_args, **_kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return _FAKE_PACKET_SNAPSHOTS[(user, aid)], True
        return None, False

    monkeypatch.setattr(main, "get_packet_snapshot", reread_fails)
    assert main._conflict_grant_result(True, aid, user, 2025, "cs_edge") is None

    monkeypatch.setattr(main, "get_packet_snapshot", lambda *_a, **_k: (
        _FAKE_PACKET_SNAPSHOTS[(user, aid)],
        True,
    ))
    assert main._conflict_grant_result(True, aid, user, 2025, "cs_edge") is None


def test_grant_repair_already_owned_reaches_conflict_result(monkeypatch):
    """A truthy paid repair save is re-checked and is not reported as paid."""
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "analysis-repair-true"
    payload = {
        "analysis_id": aid,
        "analysis_tax_year": 2024,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "marker": "sellable",
    }
    _seed_raw_history(aid, user, payload)
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": payload,
        "packet_session_id": None,
        "paid_at": None,
    }
    saves = []
    monkeypatch.setattr(main, "mark_packet_snapshot_paid", lambda *_a, **_k: False)

    def save(*_args, **kwargs):
        saves.append(kwargs)
        return True

    monkeypatch.setattr(main, "save_packet_snapshot", save)
    session = _stripe_object_session(
        id="cs_repair_true",
        metadata={"analysis_id": aid, "user_id": user, "tax_year": "2024"},
    )
    granted = main._persist_packet_grant(session, aid, user)

    assert granted is None
    assert saves and saves[0].get("paid") is True


def test_grant_final_snapshot_outage_retries(monkeypatch):
    """The paid-full check's snapshot read failing does not report a grant."""
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "analysis-final-outage"
    payload = {
        "analysis_id": aid,
        "analysis_tax_year": 2024,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "marker": "sellable",
    }
    _seed_raw_history(aid, user, payload)
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": payload,
        "packet_session_id": None,
        "paid_at": None,
    }
    state = {"marked": False}
    original_get = main.get_packet_snapshot
    original_mark = main.mark_packet_snapshot_paid

    def get_snapshot(*args, **kwargs):
        if state["marked"]:
            return None, False
        return original_get(*args, **kwargs)

    def mark(*args, **kwargs):
        result = original_mark(*args, **kwargs)
        state["marked"] = True
        return result

    monkeypatch.setattr(main, "get_packet_snapshot", get_snapshot)
    monkeypatch.setattr(main, "mark_packet_snapshot_paid", mark)
    session = _stripe_object_session(
        id="cs_final_outage",
        metadata={"analysis_id": aid, "user_id": user, "tax_year": "2024"},
    )
    granted = main._persist_packet_grant(session, aid, user)

    assert granted is None
    assert state["marked"] is True
    assert _FAKE_PACKET_SNAPSHOTS[(user, aid)]["paid_at"]
    assert _FAKE_PACKET_ENTITLEMENTS[(user, 2024, "cs_final_outage")]["analysis_id"] == aid


def test_grant_final_unpaid_snapshot_is_missing_source(monkeypatch):
    """A mark that returns True without a paid full row is missing source."""
    _test_stripe_env(monkeypatch)
    user = "test-user-123"
    aid = "analysis-final-unpaid"
    payload = {
        "analysis_id": aid,
        "analysis_tax_year": 2024,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "marker": "sellable",
    }
    _seed_raw_history(aid, user, payload)
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": payload,
        "packet_session_id": None,
        "paid_at": None,
    }
    monkeypatch.setattr(main, "mark_packet_snapshot_paid", lambda *_a, **_k: True)
    session = _stripe_object_session(
        id="cs_final_unpaid",
        metadata={"analysis_id": aid, "user_id": user, "tax_year": "2024"},
    )
    granted = main._persist_packet_grant(session, aid, user)

    assert granted == main.PACKET_GRANT_MISSING_SOURCE
    assert _FAKE_PACKET_SNAPSHOTS[(user, aid)]["paid_at"] is None


def test_payload_for_download_refuses_paid_counts_only(monkeypatch):
    """A paid teaser is 409 missing source inside the download payload read."""
    user = "test-user-123"
    aid = "analysis-payload-teaser"
    _FAKE_PACKET_SNAPSHOTS[(user, aid)] = {
        "analysis_id": aid,
        "user_id": user,
        "tax_year": 2024,
        "packet_payload": {
            "lot_match_report": {"matched_count": 2, "matched": []},
        },
        "packet_session_id": "cs_paid_teaser",
        "paid_at": "2026-01-01T00:00:00+00:00",
    }
    with pytest.raises(main.HTTPException) as exc:
        main._payload_for_download(
            aid,
            user,
            None,
            tax_year=2024,
            session_id="cs_paid_teaser",
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == main.PACKET_MISSING_SOURCE_DETAIL


def test_real_year_conflict_on_sellable_row_writes_conflict_receipt(monkeypatch, caplog):
    """A first history-year conflict writes conflict: and leaves the row unpaid.

    No pre-existing receipt. This is not the already-owned True path.
    """
    user = "test-user-123"
    aid = "analysis-real-year-conflict"
    session_id = "cs_real_conflict"
    sellable = {
        "analysis_id": aid,
        "analysis_tax_year": 2025,
        "tax_profile": {"tax_year": 2025, "filing_status": "single"},
        "marker": "sellable-conflict",
    }
    history = {
        "analysis_id": aid,
        "analysis_tax_year": 2024,
        "tax_profile": {"tax_year": 2024, "filing_status": "single"},
        "marker": "history-2024",
    }
    _test_stripe_env(monkeypatch)
    _seed_raw_history(aid, user, history)
    snapshot_client = _wire_real_snapshot_client(
        monkeypatch,
        [_snapshot_row(
            aid, user, 2025, sellable,
            session_id=None, paid_at=None, expires_at="2099-01-01T00:00:00+00:00",
        )],
    )
    monkeypatch.setattr(main, "save_packet_entitlement", db.save_packet_entitlement)
    monkeypatch.setattr(
        main,
        "lookup_packet_session_entitlement",
        db.lookup_packet_session_entitlement,
    )
    session = _stripe_object_session(
        id=session_id,
        metadata={
            "product": PACKET_METADATA_PRODUCT,
            "analysis_id": aid,
            "user_id": user,
            "tax_year": "2025",
        },
    )
    monkeypatch.setattr(
        main.stripe.checkout.Session,
        "retrieve",
        lambda *_args, **_kwargs: session,
    )

    with caplog.at_level(logging.ERROR):
        granted = main._persist_packet_grant(session, aid, user)

    assert granted == main.PACKET_GRANT_YEAR_CONFLICT
    assert snapshot_client.rows[0]["paid_at"] is None
    assert snapshot_client.rows[0]["packet_session_id"] is None
    assert _conflict_analysis_ids(snapshot_client) == [f"conflict:{aid}"]
    assert "PACKET_GRANT_YEAR_CONFLICT" in caplog.text
    assert "PACKET_GRANT_SAME_YEAR_DUPLICATE" not in caplog.text

    confirm = client.post(
        "/api/year-close-packet/confirm",
        json={"session_id": session_id, "analysis_id": aid},
    )
    assert confirm.status_code == 409, confirm.text
    assert confirm.json()["detail"] == main.PACKET_CONFLICT_RECEIPT_DETAIL
    assert confirm.json().get("paid") is not True
    assert snapshot_client.rows[0]["paid_at"] is None
    assert _conflict_analysis_ids(snapshot_client) == [f"conflict:{aid}"]


def test_counts_only_memory_repair_skips_when_save_returns_nothing(monkeypatch):
    """A failed teaser replace returns None and does not mark the row paid."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-repair-none"
    user, counts_only, session = _counts_only_repair_ready(analysis_id)
    monkeypatch.setattr(main, "save_packet_snapshot", lambda *_args, **_kwargs: None)

    granted = main._persist_packet_grant(session, analysis_id, user)

    assert granted is None
    row = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert row["paid_at"] is None
    assert row["packet_session_id"] is None
    assert row["packet_payload"] == counts_only


def test_counts_only_memory_repair_skips_when_conflict_write_fails(monkeypatch):
    """A conflict receipt that does not save skips the repair and pays nothing."""
    _test_stripe_env(monkeypatch)
    analysis_id = "analysis-repair-conflict-none"
    user, counts_only, session = _counts_only_repair_ready(analysis_id)

    def save_raises(*_args, **_kwargs):
        raise db.PacketSnapshotYearConflict(analysis_id, 2023, 2024)

    monkeypatch.setattr(main, "save_packet_snapshot", save_raises)
    monkeypatch.setattr(main, "_record_packet_year_conflict", lambda *_args, **_kwargs: None)
    granted = main._persist_packet_grant(session, analysis_id, user)

    assert granted is None
    row = _FAKE_PACKET_SNAPSHOTS[(user, analysis_id)]
    assert row["paid_at"] is None
    assert row["packet_payload"] == counts_only


_RAW_PDF_ENUMS = (
    "matched_settlement_gap",
    "1099_only",
    "csv_only",
    "not_on_1099",
    "on_1099_only",
    "not_compared",
)


def _assert_no_raw_pdf_enums(pdf_text: str) -> None:
    for token in _RAW_PDF_ENUMS:
        assert token not in pdf_text


def _jor236_non_1099_analysis() -> dict:
    return {
        "analysis_id": "jor-236-paid-no-1099",
        "tax_profile": {"tax_year": 2026, "filing_status": "single"},
        "summary": {
            "realized_summary": {
                "tax_year": 2026,
                "st_gains": 0.0,
                "st_losses": -924.0,
                "lt_gains": 0.0,
                "lt_losses": 0.0,
                "net_st": -924.0,
                "net_lt": 0.0,
                "total_net": -924.0,
                "transactions_count": 3,
            }
        },
        "wash_sale_flags": [
            {
                "symbol": "NVDA",
                "sale_date": "2026-02-18",
                "sale_quantity": 12,
                "sale_loss": 384.0,
                "repurchase_date": "2026-03-04",
                "repurchase_quantity": 12,
                "disallowed_loss": 384.0,
                "explanation": "Wash sale on NVDA",
            }
        ],
        "tax_lots": [
            {
                "symbol": "NVDA",
                "quantity": 40,
                "purchase_date": "2026-05-01",
                "cost_basis_per_share": 465.0,
                "total_cost_basis": 18600.0,
                "unrealized_pnl": -1200.0,
            },
            {
                "symbol": "SPY",
                "quantity": 8,
                "purchase_date": "2026-01-12",
                "cost_basis_per_share": 510.0,
                "total_cost_basis": 4080.0,
                "unrealized_pnl": 80.0,
            },
        ],
        "suggestions": [
            {
                "symbol": "NVDA",
                "display_label": "NVIDIA Corp",
                "quantity": 40,
                "purchase_date": "2026-05-01",
                "estimated_loss": 1200.0,
                "tax_savings_estimate": 2843.72,
                "is_long_term": False,
                "lot_details": "Tax lot opened May 01, 2026 at $465.00/share",
            }
        ],
    }


def _jor236_sample_1099_analysis() -> dict:
    analysis = {
        **LOT_MATCH_ANALYSIS,
        "analysis_id": "jor-236-sample-1099",
        "tax_profile": {"tax_year": 2026, "filing_status": "single"},
        "supplemental_1099": {
            **(LOT_MATCH_ANALYSIS.get("supplemental_1099") or {}),
            "tax_year": 2026,
            "short_term_proceeds": 8315.0,
            "long_term_proceeds": 0.0,
            "short_term_wash_sale_disallowed": 924.0,
            "long_term_wash_sale_disallowed": 0.0,
            "short_term_net_gain": 2699.0,
            "long_term_net_gain": 0.0,
        },
        "summary": {
            "realized_summary": {
                "tax_year": 2026,
                "st_gains": 0.0,
                "st_losses": -1044.0,
                "lt_gains": 0.0,
                "lt_losses": 0.0,
                "net_st": -1044.0,
                "net_lt": 0.0,
                "total_net": -1044.0,
                "transactions_count": 4,
            }
        },
        "suggestions": [
            {
                "symbol": "NVDA",
                "display_label": "NVIDIA Corp",
                "quantity": 40,
                "purchase_date": "2026-05-01",
                "estimated_loss": 900.0,
                "tax_savings_estimate": 2085.60,
                "is_long_term": False,
            }
        ],
    }
    return analysis


def _jor236_chains() -> list[dict]:
    return [
        {
            "chain_id": "NVDA:2026-02-18:12:e0",
            "symbol": "NVDA",
            "reconcile_status": "not_on_1099",
            "difference": None,
            "plain_english": (
                "You sold 12 NVDA at a loss and bought 12 back inside 30 days."
            ),
            "hops": [
                {
                    "sale_date": "2026-02-18",
                    "sale_quantity": 12,
                    "disallowed_loss": 384.0,
                    "reconcile_status": "not_on_1099",
                    "replacement_buys": [
                        {
                            "activity_date": "2026-03-04",
                            "quantity": 12,
                            "allocated_quantity": 12,
                        }
                    ],
                }
            ],
        }
    ]


def test_jor236_paid_non_1099_pdf_has_summary_lots_and_wash_chains():
    payload = build_packet_payload(
        _jor236_non_1099_analysis(), analysis_id="jor-236-paid-no-1099"
    )
    payload = snapshot_payload_with_wash_sale_chains(payload, _jor236_chains())
    pdf_bytes = render_packet_pdf(payload)
    pdf_text = _pdf_text(pdf_bytes)
    reader = PdfReader(BytesIO(pdf_bytes))

    assert payload["form_1099_applied"] is False
    assert "Summary totals" in pdf_text
    assert "Short-term net (export):" in pdf_text
    assert "Long-term net (export):" in pdf_text
    assert "Wash-sale disallowed (export):" in pdf_text
    assert "$384.00" in pdf_text
    assert "$-540.00" in pdf_text
    assert "Lot table" in pdf_text
    assert "NVDA  qty 40" in pdf_text
    assert "SPY  qty 8" in pdf_text
    assert "Wash-sale chains" in pdf_text
    assert "You sold 12 NVDA at a loss" in pdf_text
    assert "repurchase 2026-03-04  qty 12" in pdf_text
    assert "Not on your 1099" in pdf_text
    assert "Harvest queue" in pdf_text
    _assert_no_raw_pdf_enums(pdf_text)
    assert len(pdf_text) > 1068
    harvest_pages = [
        page.extract_text() or ""
        for page in reader.pages
        if "Harvest queue" in (page.extract_text() or "")
    ]
    assert harvest_pages
    assert all(len(text) > 200 for text in harvest_pages)


def test_jor236_paid_sample_1099_pdf_has_summary_lots_chains_and_labels():
    payload = build_packet_payload(
        _jor236_sample_1099_analysis(), analysis_id="jor-236-sample-1099"
    )
    payload = snapshot_payload_with_wash_sale_chains(payload, _jor236_chains())
    pdf_bytes = render_packet_pdf(payload)
    pdf_text = _pdf_text(pdf_bytes)
    reader = PdfReader(BytesIO(pdf_bytes))

    assert payload["form_1099_applied"] is True
    assert "Summary totals" in pdf_text
    assert "Short-term proceeds" in pdf_text
    assert "$8,315.00" in pdf_text
    assert "Lot-matched 1099-B" in pdf_text
    assert "Settlement gap NVDA" in pdf_text
    assert "1099 only SPX" in pdf_text
    assert "Export only META" in pdf_text
    assert "Wash-sale chains" in pdf_text
    assert "You sold 12 NVDA at a loss" in pdf_text
    assert "repurchase 2026-03-04  qty 12" in pdf_text
    _assert_no_raw_pdf_enums(pdf_text)

    sparse_pages = []
    for page in reader.pages:
        text = page.extract_text() or ""
        if "Harvest queue" in text or "Form 8949 code W" in text:
            sparse_pages.append(text)
    assert sparse_pages
    assert all(len(text) > 200 for text in sparse_pages)


def test_jor236_legacy_snapshot_asks_to_reanalyze_missing_lots_and_chains():
    from year_close_packet import (
        OPEN_LOTS_REANALYZE_HINT,
        WASH_SALE_CHAINS_REANALYZE_HINT,
        open_lots_plain_text,
        wash_chain_plain_text,
    )

    payload = build_packet_payload(
        _jor236_non_1099_analysis(), analysis_id="jor-236-legacy"
    )
    payload.pop("open_lots", None)
    payload.pop("wash_sale_chains", None)
    pdf_text = _pdf_text(render_packet_pdf(payload))

    assert OPEN_LOTS_REANALYZE_HINT in open_lots_plain_text(payload)
    assert WASH_SALE_CHAINS_REANALYZE_HINT in wash_chain_plain_text(payload)
    assert "None this run." not in open_lots_plain_text(payload)
    assert "None this run." not in wash_chain_plain_text(payload)
    assert OPEN_LOTS_REANALYZE_HINT in pdf_text
    assert WASH_SALE_CHAINS_REANALYZE_HINT in pdf_text

    empty = dict(payload)
    empty["open_lots"] = []
    empty["wash_sale_chains"] = []
    assert "None this run." in open_lots_plain_text(empty)
    assert "None this run." in wash_chain_plain_text(empty)


def test_jor236_open_lot_table_keeps_option_identity_and_fill_pnl_unknown():
    analysis = _jor236_non_1099_analysis()
    analysis["tax_lots"] = [
        {
            "symbol": "NVDA",
            "description": "NVDA 6/18/2026 Call $140.00",
            "contract_label": "NVDA 6/18/2026 Call $140.00",
            "asset_type": "option",
            "is_short_position": False,
            "price_kind": "fill",
            "quantity": 1,
            "purchase_date": "2026-04-02",
            "cost_basis_per_share": 4.5,
            "total_cost_basis": 450.0,
            "unrealized_pnl": 0.0,
        },
        {
            "symbol": "NVDA",
            "description": "NVDA 6/18/2026 Put $120.00",
            "contract_label": "NVDA 6/18/2026 Put $120.00",
            "asset_type": "option",
            "is_short_position": True,
            "price_kind": "stated",
            "quantity": 2,
            "purchase_date": "2026-04-10",
            "cost_basis_per_share": 3.2,
            "total_cost_basis": 640.0,
            "unrealized_pnl": -40.0,
        },
    ]
    payload = build_packet_payload(analysis, analysis_id="jor-236-options")
    payload = snapshot_payload_with_wash_sale_chains(payload, [])
    pdf_text = _pdf_text(render_packet_pdf(payload))

    assert "NVDA 6/18/2026 Call $140.00  qty 1" in pdf_text
    assert "short NVDA 6/18/2026 Put $120.00  qty 2" in pdf_text
    assert "unrealized unknown" in pdf_text
    assert "unrealized $0.00" not in pdf_text
    assert "unrealized $-40.00" in pdf_text


def test_jor236_compact_guest_claim_keeps_option_lot_identity():
    analysis = _jor236_non_1099_analysis()
    analysis_id = "jor-236-option-claim"
    analysis["analysis_id"] = analysis_id
    analysis["suggestions"] = [
        {
            **(analysis.get("suggestions") or [{}])[0],
            "suggestion_id": "NVDA::tax_lot::2026-05-01::2026-05-01",
        }
    ]
    analysis["tax_lots"] = [
        {
            "symbol": "NVDA",
            "description": "NVDA 6/18/2026 Call $140.00",
            "contract_label": "NVDA 6/18/2026 Call $140.00",
            "asset_type": "option",
            "is_short_position": True,
            "price_kind": "fill",
            "quantity": 1,
            "purchase_date": "2026-04-02",
            "cost_basis_per_share": 4.5,
            "total_cost_basis": 450.0,
            "unrealized_pnl": 0.0,
            "wash_sale_disallowed": 0.0,
        }
    ]
    remember_analysis(analysis_id, "", analysis)
    claimed = claimable_guest_packet_payload(
        analysis_id, "test-user-123", _compact_client_analysis(analysis)
    )
    assert claimed is not None
    assert claimed["open_lots"][0]["contract_label"] == "NVDA 6/18/2026 Call $140.00"
    assert claimed["open_lots"][0]["is_short_position"] is True


def test_jor236_summary_totals_use_whole_export_when_1099_covers_one_account():
    analysis = {
        "analysis_id": "jor-236-partial-1099",
        "tax_profile": {"tax_year": 2026},
        "supplemental_1099": {
            "tax_year": 2026,
            "short_term_net_gain": -100.0,
            "long_term_net_gain": 0.0,
            "short_term_wash_sale_disallowed": 0.0,
            "long_term_wash_sale_disallowed": 0.0,
        },
        "summary": {
            "realized_summary": {
                "net_st": -300.0,
                "net_lt": 0.0,
                "transactions_count": 2,
            }
        },
        "account_reconciles": [
            {
                "kind": "taxable",
                "key": "individual",
                "account_name": "Individual",
                "broker_wash": 0.0,
                "broker_short_term": -100.0,
                "broker_long_term": 0.0,
                "broker_short_term_proceeds": 0.0,
                "broker_long_term_proceeds": 0.0,
                "broker_short_term_wash": 0.0,
                "broker_long_term_wash": 0.0,
                "export_short_term": -100.0,
                "export_long_term": 0.0,
                "export_wash": 0.0,
            },
            {
                "kind": "taxable",
                "key": "other",
                "account_name": "Other",
                "broker_wash": None,
                "export_short_term": -200.0,
                "export_long_term": 0.0,
                "export_wash": 0.0,
            },
            {
                "kind": "combined",
                "note": "One taxable account has no 1099.",
                "broker_wash": None,
                "export_short_term": -300.0,
                "export_long_term": 0.0,
                "export_wash": 0.0,
            },
        ],
        "wash_sale_flags": [],
        "tax_lots": [],
    }
    payload = build_packet_payload(analysis, analysis_id="jor-236-partial-1099")
    payload = snapshot_payload_with_wash_sale_chains(payload, [])
    pdf_text = _pdf_text(render_packet_pdf(payload))

    assert payload["coverage_note"]
    assert payload["export_short_term_net"] == pytest.approx(-100.0)
    assert payload["summary_export_short_term_net"] == pytest.approx(-300.0)
    summary = pdf_text.split("Summary totals", 1)[1].split("1099 vs your export", 1)[0]
    assert "Short-term net (export): $-300.00" in summary
    assert "Realized 2 trades" in summary
    assert "Short-term net (export): $-100.00" not in summary


def test_jor236_wash_chain_pdf_prints_allocated_replacement_quantity():
    payload = build_packet_payload(
        _jor236_non_1099_analysis(), analysis_id="jor-236-allocated-qty"
    )
    chains = [
        {
            "chain_id": "NVDA:2026-02-18:5:e0",
            "symbol": "NVDA",
            "reconcile_status": "not_on_1099",
            "plain_english": (
                "You sold 5 NVDA at a loss and bought 5 back inside 30 days."
            ),
            "hops": [
                {
                    "sale_date": "2026-02-18",
                    "sale_quantity": 5,
                    "disallowed_loss": 160.0,
                    "reconcile_status": "not_on_1099",
                    "replacement_buys": [
                        {
                            "activity_date": "2026-03-04",
                            "quantity": 100,
                            "allocated_quantity": 5,
                        },
                        {
                            "activity_date": "2026-03-06",
                            "quantity": 20,
                            "allocated_quantity": 0,
                        },
                    ],
                }
            ],
        }
    ]
    payload = snapshot_payload_with_wash_sale_chains(payload, chains)
    pdf_text = _pdf_text(render_packet_pdf(payload))

    assert "repurchase 2026-03-04  qty 5" in pdf_text
    assert "repurchase 2026-03-04  qty 100" not in pdf_text
    assert "repurchase 2026-03-06" not in pdf_text


def _normalized_packet_text(payload: dict) -> str:
    return " ".join(_pdf_text(render_packet_pdf(payload)).split())


def test_jor238_wash_adjusted_nets_sentence_appears_once_for_each_1099_coverage():
    no_1099 = snapshot_payload_with_wash_sale_chains(
        build_packet_payload(
            _jor236_non_1099_analysis(), analysis_id="jor-238-no-1099"
        ),
        [],
    )
    full_1099 = snapshot_payload_with_wash_sale_chains(
        build_packet_payload(
            _jor236_sample_1099_analysis(), analysis_id="jor-238-full-1099"
        ),
        [],
    )
    partial_analysis = {
        "analysis_id": "jor-238-partial-1099",
        "tax_profile": {"tax_year": 2026},
        "supplemental_1099": {
            "tax_year": 2026,
            "short_term_net_gain": -100.0,
            "long_term_net_gain": 0.0,
            "short_term_wash_sale_disallowed": 0.0,
            "long_term_wash_sale_disallowed": 0.0,
        },
        "summary": {
            "realized_summary": {
                "net_st": -300.0,
                "net_lt": 0.0,
                "transactions_count": 2,
            }
        },
        "account_reconciles": [
            {
                "kind": "taxable",
                "key": "individual",
                "account_name": "Individual",
                "broker_wash": 0.0,
                "broker_short_term": -100.0,
                "broker_long_term": 0.0,
                "broker_short_term_proceeds": 0.0,
                "broker_long_term_proceeds": 0.0,
                "broker_short_term_wash": 0.0,
                "broker_long_term_wash": 0.0,
                "export_short_term": -100.0,
                "export_long_term": 0.0,
                "export_wash": 0.0,
            },
            {
                "kind": "taxable",
                "key": "other",
                "account_name": "Other",
                "broker_wash": None,
                "export_short_term": -200.0,
                "export_long_term": 0.0,
                "export_wash": 0.0,
            },
            {
                "kind": "combined",
                "note": "One taxable account has no 1099.",
                "broker_wash": None,
                "export_short_term": -300.0,
                "export_long_term": 0.0,
                "export_wash": 0.0,
            },
        ],
        "wash_sale_flags": [],
        "tax_lots": [],
    }
    partial_1099 = snapshot_payload_with_wash_sale_chains(
        build_packet_payload(partial_analysis, analysis_id="jor-238-partial-1099"),
        [],
    )

    no_1099_text = _normalized_packet_text(no_1099)
    full_1099_text = _normalized_packet_text(full_1099)
    partial_1099_text = _normalized_packet_text(partial_1099)

    assert no_1099["form_1099_applied"] is False
    assert no_1099["same_year_compare"] is False
    assert "Short-term net (export):" in no_1099_text
    assert no_1099_text.count(WASH_ADJUSTED_NETS_COPY) == 1

    assert full_1099["form_1099_applied"] is True
    assert full_1099["same_year_compare"] is True
    assert "Short-term net (export):" in full_1099_text
    assert full_1099_text.count(WASH_ADJUSTED_NETS_COPY) == 1

    assert partial_1099["coverage_note"]
    assert "Short-term net (export):" in partial_1099_text
    assert partial_1099_text.count(WASH_ADJUSTED_NETS_COPY) == 1


def test_jor238_open_lot_table_prints_total_basis_for_stock_option_fractional_and_short():
    analysis = _jor236_non_1099_analysis()
    analysis["tax_lots"] = [
        {
            "symbol": "TSLA",
            "asset_type": "stock",
            "quantity": 4,
            "purchase_date": "2026-04-08",
            "cost_basis_per_share": 425.0,
            "total_cost_basis": 1700.0,
            "unrealized_pnl": -156.68,
            "wash_sale_disallowed": 240.0,
        },
        {
            "symbol": "SOFI",
            "description": "SOFI 12/18/2026 Call $15.00",
            "contract_label": "SOFI 12/18/2026 Call $15.00",
            "asset_type": "option",
            "is_short_position": False,
            "price_kind": "fill",
            "quantity": 1,
            "purchase_date": "2026-08-10",
            "cost_basis_per_share": 1.50,
            "total_cost_basis": 150.0,
            "unrealized_pnl": 0.0,
        },
        {
            "symbol": "SOFI",
            "asset_type": "stock",
            "quantity": 0.5,
            "purchase_date": "2026-08-05",
            "cost_basis_per_share": 12.0,
            "total_cost_basis": 6.0,
            "unrealized_pnl": 0.58,
        },
        {
            "symbol": "NVDA",
            "description": "NVDA 6/18/2026 Put $120.00",
            "contract_label": "NVDA 6/18/2026 Put $120.00",
            "asset_type": "option",
            "is_short_position": True,
            "price_kind": "stated",
            "quantity": 2,
            "purchase_date": "2026-04-10",
            "cost_basis_per_share": 3.2,
            "total_cost_basis": 640.0,
            "unrealized_pnl": -40.0,
        },
        {
            "symbol": "AAPL",
            "asset_type": "stock",
            "is_short_position": True,
            "quantity": 3,
            "purchase_date": "2026-02-01",
            "cost_basis_per_share": 180.0,
            "total_cost_basis": 540.0,
            "unrealized_pnl": 15.0,
        },
        {
            "symbol": "MSFT",
            "asset_type": "stock",
            "quantity": 8,
            "purchase_date": "2026-06-02",
            "unrealized_pnl": 10.0,
        },
    ]
    payload = build_packet_payload(analysis, analysis_id="jor-238-total-basis")
    payload = snapshot_payload_with_wash_sale_chains(payload, [])
    pdf_text = _pdf_text(render_packet_pdf(payload))
    lots_by_symbol = {
        (row["symbol"], row.get("purchase_date")): row for row in payload["open_lots"]
    }

    assert lots_by_symbol[("TSLA", "2026-04-08")]["cost_basis_per_share"] == 425.0
    assert lots_by_symbol[("SOFI", "2026-08-10")]["cost_basis_per_share"] == 1.50
    assert "TSLA  qty 4  2026-04-08  total basis $1,700.00" in pdf_text
    assert "wash $240.00" in pdf_text
    assert "total basis $1,940.00" not in pdf_text
    assert "SOFI 12/18/2026 Call $15.00  qty 1  2026-08-10  total basis $150.00" in pdf_text
    assert "SOFI  qty 0.5  2026-08-05  total basis $6.00" in pdf_text
    assert (
        "short NVDA 6/18/2026 Put $120.00  qty 2  2026-04-10  total basis $640.00"
        in pdf_text
    )
    assert "short AAPL  qty 3  2026-02-01  total basis $540.00" in pdf_text
    assert "MSFT  qty 8  2026-06-02  total basis unknown" in pdf_text
    assert "basis $425.00" not in pdf_text
    assert "basis $1.50" not in pdf_text


def test_jor238_positions_fallback_treats_avg_cost_as_per_share():
    analysis = _jor236_non_1099_analysis()
    analysis["tax_lots"] = []
    analysis["positions"] = [
        {
            "symbol": "TSLA",
            "asset_type": "stock",
            "quantity": 4,
            "earliest_purchase_date": "2026-04-08",
            "avg_cost_basis": 425.0,
            "total_cost_basis": 1700.0,
            "unrealized_pnl": -156.68,
        },
        {
            "symbol": "SOFI",
            "display_label": "SOFI 12/18/2026 Call $15.00",
            "contract_label": "SOFI 12/18/2026 Call $15.00",
            "asset_type": "option",
            "quantity": 1,
            "earliest_purchase_date": "2026-08-10",
            "avg_cost_basis": 1.50,
            "total_cost_basis": 150.0,
            "unrealized_pnl": 0.0,
            "price_kind": "fill",
        },
        {
            "symbol": "NVDA",
            "display_label": "NVDA 6/18/2026 Put $120.00",
            "contract_label": "NVDA 6/18/2026 Put $120.00",
            "asset_type": "option",
            "is_short_position": True,
            "quantity": 2,
            "earliest_purchase_date": "2026-04-10",
            "avg_cost_basis": 3.2,
            "total_cost_basis": 640.0,
            "unrealized_pnl": -40.0,
        },
    ]
    payload = build_packet_payload(analysis, analysis_id="jor-238-positions")
    payload = snapshot_payload_with_wash_sale_chains(payload, [])
    pdf_text = _pdf_text(render_packet_pdf(payload))

    assert payload["open_lots"][0]["cost_basis_per_share"] == 425.0
    assert payload["open_lots"][1]["cost_basis_per_share"] == 1.50
    assert "TSLA  qty 4  2026-04-08  total basis $1,700.00" in pdf_text
    assert "SOFI 12/18/2026 Call $15.00  qty 1  2026-08-10  total basis $150.00" in pdf_text
    assert (
        "short NVDA 6/18/2026 Put $120.00  qty 2  2026-04-10  total basis $640.00"
        in pdf_text
    )
    assert "total basis $15,000.00" not in pdf_text


def test_jor238_guest_claim_keeps_stored_per_share_basis():
    analysis = _jor236_non_1099_analysis()
    analysis_id = "jor-238-claim-basis"
    analysis["analysis_id"] = analysis_id
    analysis["suggestions"] = [
        {
            **(analysis.get("suggestions") or [{}])[0],
            "suggestion_id": "NVDA::tax_lot::2026-05-01::2026-05-01",
        }
    ]
    analysis["tax_lots"] = [
        {
            "symbol": "TSLA",
            "asset_type": "stock",
            "quantity": 4,
            "purchase_date": "2026-04-08",
            "cost_basis_per_share": 425.0,
            "total_cost_basis": 1700.0,
            "unrealized_pnl": -156.68,
            "wash_sale_disallowed": 240.0,
        }
    ]
    remember_analysis(analysis_id, "", analysis)
    stored = get_payload(analysis_id)
    claimed = claimable_guest_packet_payload(
        analysis_id, "test-user-123", _compact_client_analysis(analysis)
    )

    assert stored is not None
    assert stored["open_lots"][0]["cost_basis_per_share"] == 425.0
    assert claimed is not None
    assert claimed["open_lots"][0]["cost_basis_per_share"] == 425.0
    pdf_text = _pdf_text(render_packet_pdf(claimed))
    assert "total basis $1,700.00" in pdf_text


_SUMMARY_EXPORT_KEYS = (
    "summary_export_short_term_net",
    "summary_export_long_term_net",
    "summary_export_wash_sale_disallowed",
)


def _jor246_partial_1099_analysis(analysis_id: str) -> dict:
    return {
        "analysis_id": analysis_id,
        "tax_profile": {"tax_year": 2026, "filing_status": "single"},
        "supplemental_1099": {
            "tax_year": 2026,
            "short_term_net_gain": -100.0,
            "long_term_net_gain": 0.0,
            "short_term_wash_sale_disallowed": 10.0,
            "long_term_wash_sale_disallowed": 0.0,
        },
        "summary": {
            "realized_summary": {
                "tax_year": 2026,
                "net_st": -330.0,
                "net_lt": 0.0,
                "transactions_count": 3,
            }
        },
        "account_reconciles": [
            {
                "kind": "taxable",
                "key": "individual",
                "account_name": "Individual",
                "broker_wash": 10.0,
                "broker_short_term": -100.0,
                "broker_long_term": 0.0,
                "broker_short_term_proceeds": 0.0,
                "broker_long_term_proceeds": 0.0,
                "broker_short_term_wash": 10.0,
                "broker_long_term_wash": 0.0,
                "export_short_term": -100.0,
                "export_long_term": 0.0,
                "export_wash": 10.0,
            },
            {
                "kind": "taxable",
                "key": "other",
                "account_name": "Other",
                "broker_wash": None,
                "export_short_term": -200.0,
                "export_long_term": 0.0,
                "export_wash": 20.0,
            },
            {
                "kind": "combined",
                "note": "One taxable account has no 1099.",
                "broker_wash": None,
                "export_short_term": -300.0,
                "export_long_term": 0.0,
                "export_wash": 30.0,
            },
        ],
        "wash_sale_flags": [
            {
                "symbol": "NVDA",
                "sale_date": "2026-02-18",
                "purchase_date": "2026-01-10",
                "repurchase_date": "2026-03-04",
                "disallowed_loss": 30.0,
            }
        ],
        "tax_lots": [],
    }


def _legacy_packet_payload(analysis: dict, analysis_id: str) -> dict:
    payload = build_packet_payload(analysis, analysis_id=analysis_id)
    for key in _SUMMARY_EXPORT_KEYS:
        payload.pop(key, None)
    return payload


def _seed_paid_packet_snapshot(
    analysis_id: str,
    payload: dict,
    *,
    tax_year: int = 2026,
    user_id: str = "test-user-123",
) -> None:
    _FAKE_PACKET_SNAPSHOTS[(user_id, analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": user_id,
        "tax_year": tax_year,
        "packet_payload": payload,
        "packet_session_id": "cs_test_jor246",
        "paid_at": "now",
    }


def _saved_analysis_record(analysis: dict, user_id: str = "test-user-123") -> dict:
    return {
        "id": analysis["analysis_id"],
        "user_id": user_id,
        "result": analysis,
    }


def _summary_block(pdf_text: str) -> str:
    return pdf_text.split("Summary totals", 1)[1].split("1099 vs your export", 1)[0]


def test_jor246_legacy_partial_1099_paid_download_uses_realized_summary_totals(
    monkeypatch,
):
    analysis_id = "jor-246-realized-summary"
    analysis = _jor246_partial_1099_analysis(analysis_id)
    payload = _legacy_packet_payload(analysis, analysis_id)
    _seed_paid_packet_snapshot(analysis_id, payload)
    loads = []

    def fake_get_analysis(aid, uid, client=None):
        loads.append((aid, uid))
        return _saved_analysis_record(analysis, uid)

    monkeypatch.setattr(main, "get_analysis_by_id", fake_get_analysis)

    assert payload["export_short_term_net"] == pytest.approx(-100.0)
    assert payload["export_wash_sale_disallowed"] == pytest.approx(10.0)
    assert "summary_export_short_term_net" not in payload

    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )

    assert response.status_code == 200, response.text
    pdf_text = _pdf_text(response.content)
    summary = _summary_block(pdf_text)
    assert "Short-term net (export): $-300.00" in summary
    assert "Wash-sale disallowed (export): $30.00" in summary
    assert "Short-term net (export): $-100.00" not in summary
    assert PARTIAL_1099_ACCOUNTS_ONLY_LABEL not in pdf_text
    compare = pdf_text.split("1099 vs your export", 1)[1]
    assert "$-100.00" in compare
    stored = _FAKE_PACKET_SNAPSHOTS[("test-user-123", analysis_id)]["packet_payload"]
    assert "summary_export_short_term_net" not in stored
    assert stored["export_short_term_net"] == pytest.approx(-100.0)
    assert loads == [(analysis_id, "test-user-123")]


def test_jor246_legacy_partial_1099_paid_download_uses_combined_account_reconcile(
    monkeypatch,
):
    analysis_id = "jor-246-combined-reconcile"
    analysis = _jor246_partial_1099_analysis(analysis_id)
    analysis["summary"] = {"realized_summary": {"tax_year": 2026}}
    payload = _legacy_packet_payload(analysis, analysis_id)
    _seed_paid_packet_snapshot(analysis_id, payload)
    monkeypatch.setattr(
        main,
        "get_analysis_by_id",
        lambda aid, uid, client=None: _saved_analysis_record(analysis, uid),
    )

    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )

    assert response.status_code == 200, response.text
    pdf_text = _pdf_text(response.content)
    summary = _summary_block(pdf_text)
    assert "Short-term net (export): $-300.00" in summary
    assert "Wash-sale disallowed (export): $30.00" in summary
    assert "Short-term net (export): $-100.00" not in summary
    assert PARTIAL_1099_ACCOUNTS_ONLY_LABEL not in pdf_text
    stored = _FAKE_PACKET_SNAPSHOTS[("test-user-123", analysis_id)]["packet_payload"]
    assert "summary_export_short_term_net" not in stored


def test_jor246_legacy_partial_1099_fallback_labels_1099_accounts_only(monkeypatch):
    analysis_id = "jor-246-missing-analysis"
    analysis = _jor246_partial_1099_analysis(analysis_id)
    payload = _legacy_packet_payload(analysis, analysis_id)
    _seed_paid_packet_snapshot(analysis_id, payload)
    monkeypatch.setattr(main, "get_analysis_by_id", lambda *_args, **_kwargs: None)

    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )

    assert response.status_code == 200, response.text
    pdf_text = _pdf_text(response.content)
    summary = _summary_block(pdf_text)
    assert PARTIAL_1099_ACCOUNTS_ONLY_LABEL in pdf_text
    assert "Short-term net (export): $-100.00" in summary
    assert "Wash-sale disallowed (export): $10.00" in summary
    assert "Short-term net (export): $-300.00" not in summary


def test_jor246_legacy_no_1099_and_fully_covered_packets_are_not_labeled(monkeypatch):
    no_1099_id = "jor-246-legacy-no-1099"
    no_1099_analysis = _jor236_non_1099_analysis()
    no_1099_analysis["analysis_id"] = no_1099_id
    no_1099_payload = _legacy_packet_payload(no_1099_analysis, no_1099_id)
    _seed_paid_packet_snapshot(no_1099_id, no_1099_payload)

    full_id = "jor-246-legacy-full-1099"
    full_analysis = {
        **_jor246_partial_1099_analysis(full_id),
        "account_reconciles": [
            {
                "kind": "taxable",
                "key": "individual",
                "account_name": "Individual",
                "broker_wash": 10.0,
                "broker_short_term": -100.0,
                "broker_long_term": 0.0,
                "broker_short_term_proceeds": 0.0,
                "broker_long_term_proceeds": 0.0,
                "broker_short_term_wash": 10.0,
                "broker_long_term_wash": 0.0,
                "export_short_term": -100.0,
                "export_long_term": 0.0,
                "export_wash": 10.0,
            },
            {
                "kind": "taxable",
                "key": "other",
                "account_name": "Other",
                "broker_wash": 20.0,
                "broker_short_term": -200.0,
                "broker_long_term": 0.0,
                "broker_short_term_proceeds": 0.0,
                "broker_long_term_proceeds": 0.0,
                "broker_short_term_wash": 20.0,
                "broker_long_term_wash": 0.0,
                "export_short_term": -200.0,
                "export_long_term": 0.0,
                "export_wash": 20.0,
            },
            {
                "kind": "combined",
                "note": "",
                "broker_wash": 30.0,
                "export_short_term": -300.0,
                "export_long_term": 0.0,
                "export_wash": 30.0,
            },
        ],
    }
    full_payload = _legacy_packet_payload(full_analysis, full_id)
    _seed_paid_packet_snapshot(full_id, full_payload)
    loads = []
    monkeypatch.setattr(
        main,
        "get_analysis_by_id",
        lambda *args, **_kwargs: loads.append(args) or None,
    )

    assert no_1099_payload["form_1099_applied"] is False
    assert not no_1099_payload.get("coverage_note")
    assert full_payload["form_1099_applied"] is True
    assert full_payload["same_year_compare"] is True
    assert not full_payload.get("coverage_note")

    no_1099 = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": no_1099_id},
    )
    full = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": full_id},
    )

    assert no_1099.status_code == 200, no_1099.text
    assert full.status_code == 200, full.text
    no_1099_text = _pdf_text(no_1099.content)
    full_text = _pdf_text(full.content)
    assert PARTIAL_1099_ACCOUNTS_ONLY_LABEL not in no_1099_text
    assert PARTIAL_1099_ACCOUNTS_ONLY_LABEL not in full_text
    assert "Summary totals" in no_1099_text
    assert "Summary totals" in full_text
    assert loads == []


def test_jor246_new_shape_packet_totals_stay_unchanged(monkeypatch):
    analysis_id = "jor-246-new-shape"
    analysis = _jor246_partial_1099_analysis(analysis_id)
    payload = build_packet_payload(analysis, analysis_id=analysis_id)
    _seed_paid_packet_snapshot(analysis_id, payload)
    loads = []
    monkeypatch.setattr(
        main,
        "get_analysis_by_id",
        lambda *args, **_kwargs: loads.append(args) or None,
    )

    assert payload["summary_export_short_term_net"] == pytest.approx(-300.0)
    direct = _pdf_text(render_packet_pdf(payload))
    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )

    assert response.status_code == 200, response.text
    downloaded = _pdf_text(response.content)
    for text in (direct, downloaded):
        summary = _summary_block(text)
        assert "Short-term net (export): $-300.00" in summary
        assert "Wash-sale disallowed (export): $30.00" in summary
        assert PARTIAL_1099_ACCOUNTS_ONLY_LABEL not in text
    assert loads == []


def test_jor246_unpaid_and_other_user_downloads_are_403_without_loading_analysis(
    monkeypatch,
):
    analysis_id = "jor-246-gated-load"
    analysis = _jor246_partial_1099_analysis(analysis_id)
    payload = _legacy_packet_payload(analysis, analysis_id)
    _FAKE_PACKET_SNAPSHOTS[("test-user-123", analysis_id)] = {
        "analysis_id": analysis_id,
        "user_id": "test-user-123",
        "tax_year": 2026,
        "packet_payload": payload,
        "packet_session_id": None,
        "paid_at": None,
    }
    loads = []
    monkeypatch.setattr(
        main,
        "get_analysis_by_id",
        lambda *args, **_kwargs: loads.append(args) or _saved_analysis_record(analysis),
    )

    unpaid = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )
    assert unpaid.status_code == 403
    assert loads == []

    _seed_paid_packet_snapshot(analysis_id, payload)
    monkeypatch.setitem(
        main.app.dependency_overrides,
        get_current_user,
        lambda: "another-user",
    )
    other = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": analysis_id},
    )
    assert other.status_code == 403
    assert loads == []
    assert not other.content.startswith(b"%PDF")


def test_jor246_alias_resolved_analysis_still_prints_whole_export_totals(monkeypatch):
    legacy_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    canonical_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    analysis = _jor246_partial_1099_analysis(canonical_id)
    payload = _legacy_packet_payload(analysis, legacy_id)
    _seed_paid_packet_snapshot(legacy_id, payload)
    loads = []

    def fake_get_analysis(aid, uid, client=None):
        loads.append((aid, uid))
        return {
            "id": canonical_id,
            "user_id": uid,
            "result": analysis,
        }

    monkeypatch.setattr(main, "get_analysis_by_id", fake_get_analysis)

    response = client.get(
        "/api/year-close-packet/download",
        params={"analysis_id": legacy_id},
    )

    assert response.status_code == 200, response.text
    pdf_text = _pdf_text(response.content)
    summary = _summary_block(pdf_text)
    assert "Short-term net (export): $-300.00" in summary
    assert "Wash-sale disallowed (export): $30.00" in summary
    assert PARTIAL_1099_ACCOUNTS_ONLY_LABEL not in pdf_text
    assert loads == [(legacy_id, "test-user-123")]
