import hashlib
import hmac
import inspect
import os
import logging
import re
import time
import ipaddress
from datetime import date, datetime, timezone
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote
import uuid
from typing import Annotated, Optional
from contextlib import asynccontextmanager
from dotenv import load_dotenv

# Load environment variables BEFORE importing local modules that read os.environ
# at module-import time (e.g. auth.py, db.py).  Order matters: .env.local wins.
SERVER_DIR = Path(__file__).resolve().parent
load_dotenv(SERVER_DIR / ".env.local")
load_dotenv(SERVER_DIR / ".env")

from fastapi import FastAPI, File, Form, UploadFile, Query, HTTPException, Depends, Request
from fastapi.responses import JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
import pandas as pd
import io
from typing import List, Dict, Any
from pywebpush import webpush
from pydantic import BaseModel, ValidationError

from cors_origins import cors_allowed_origins
from auth import get_current_user, get_optional_user, enforce_ownership
from models import (
    AssetType,
    FilingStatus,
    ActivityBookSummary,
    LotMatchReport,
    PortfolioAnalysis,
    PriceBasis,
    QuoteProvenance,
    RealizedSummary,
    Supplemental1099Summary,
    TaxProfile,
    TransCode,
    CostBasisCheck,
)
from year_close_packet import (
    PACKET_AMOUNT_CENTS,
    PACKET_METADATA_PRODUCT,
    PACKET_PRODUCT_NAME,
    adopt_guest_packet,
    build_packet_payload,
    claimable_guest_packet_payload,
    copy_packet_payload_to_id,
    forget_packet_payload,
    get_payload,
    is_packet_paid,
    packet_payload_rows_match_counts,
    mark_paid,
    packet_analysis_id_from_session,
    packet_checkout_custom_text,
    packet_checkout_line_items,
    has_season_unlock,
    packet_requires_test_stripe,
    season_filing_detail_open,
    season_unlock_enabled,
    packet_user_id_from_session,
    packet_session_id,
    packet_store_owner,
    _session_metadata,
    packet_store_belongs_to_user,
    PACKET_STORE,
    paid_session_for_user_year,
    remember_analysis,
    harvest_checks_from_snapshot_payload,
    snapshot_payload_with_wash_sale_chains,
    wash_sale_chains_from_snapshot_payload,
    _analysis_ids_match,
    legacy_partial_1099_summary,
    payload_with_recomputed_summary_totals,
    render_packet_pdf,
    resolve_packet_stripe_secret_key,
    session_grants_packet,
    session_is_settled_packet,
    upsert_packet_payload,
)
from account_labels import account_display_name, is_ira_account, normalize_account_label
from account_reconcile import _assign_summaries, build_account_reconciles
from code_w import annotate_code_w
from csv_parser import parse_csv, parse_labeled_exports, RealizedEvent, transactions_to_tax_lots
from lot_matcher import match_1099b_lots
from cost_basis_check import (
    apply_correction_to_check,
    build_cost_basis_check,
    missing_cost_basis_check,
    redact_cost_basis_check,
)
from cost_basis_worksheet import (
    render_worksheet_csv,
    render_worksheet_pdf,
    worksheet_filename,
)
from ledger import (
    ACTIVITY_BOOK_LOAD_FAILED_WARNING,
    ACTIVITY_BOOK_SAVE_FAILED_WARNING,
    HISTORICAL_BOOK_UNRECOVERABLE_WARNING,
    SAMPLE_FIXTURE_PRICES,
    is_sample_csv_filename,
    is_trusted_in_app_sample,
    is_trusted_sample_csv_bytes,
    merge_transaction_books,
    merge_warning,
    strip_book_transactions_dict,
    transactions_from_stored,
)
from tax_engine import get_tax_brackets_summary
from harvesting import (
    compute_lot_metrics,
    aggregate_positions,
    generate_suggestions,
    build_portfolio_summary,
    suppress_fractional_residual_positions,
)
from harvest_check import (
    build_harvest_checks,
    harvest_as_of,
    redact_harvest_checks,
)
from wash_sale import detect_wash_sales, adjust_lots_for_wash_sales
from wash_sale_chain import build_wash_sale_chains
from cross_account_wash import build_cross_account_chains, stamp_chain_accounts
from price_service import (
    QUOTE_FETCH_BUDGET_SECONDS,
    Quote,
    fetch_current_prices,
    fetch_option_chain_window,
    fetch_option_prices,
    price_basis_from_quotes,
)
from leap_rank import rank_from_chain
from rh_chain import (
    RH_CONNECTION_REQUIRED_COPY,
    ChainCache,
    EnvOthRhCredentialStore,
    RhChainError,
    build_rh_chain_client,
    connection_required_payload,
    fetch_and_rank_chain,
)
from ai_advisor import get_ai_suggestions, prepare_positions_for_ai
from pdf_1099_parser import parse_robinhood_1099_pdf
from db import (
    _canonical_analysis_id,
    _canonical_analysis_uuid,
    save_analysis_history,
    get_analysis_history,
    get_analysis_by_id,
    patch_analysis_result,
    get_analysis_by_result_analysis_id,
    lookup_analysis_for_entitlement,
    list_legacy_alias_ids,
    delete_analyses_without_result,
    delete_analysis_by_id,
    AnalysisSchemaError,
    HistoryInsertConflict,
    save_tax_profile as db_save_tax_profile,
    get_tax_profile as db_get_tax_profile,
    get_supabase,
    ActivityBookLookup,
    clear_unconfirmed_history_counts,
    load_activity_book_for_merge,
    upsert_activity_book,
    lookup_packet_grant_for_tax_year,
    lookup_packet_entitlement_for_tax_year,
    lookup_packet_entitlements_for_analysis,
    list_packet_snapshots_for_identity,
    PacketSnapshotYearConflict,
    ALREADY_GRANTED_ENTITLEMENT,
    PACKET_GRANT_SAME_YEAR_DUPLICATE,
    PACKET_YEAR_CLAIM_HELD,
    STICKY_CONFLICT_RECEIPT,
    canonical_history_embedded_on_other_row,
    lookup_packet_session_entitlement,
    save_packet_conflict_receipt,
    save_packet_entitlement,
    release_packet_snapshot_paid_stamp,
    _is_conflict_analysis_id,
    save_packet_snapshot,
    get_packet_snapshot,
    mark_packet_snapshot_paid,
    patch_analysis_result,
)
from push_subscriptions import (
    CONFLICT as PUSH_CONFLICT,
    INVALID as PUSH_INVALID,
    LIMIT as PUSH_LIMIT,
    UNAVAILABLE as PUSH_UNAVAILABLE,
    delete_push_subscription as db_delete_push_subscription,
    deliver_push,
    get_push_subscription_for_user as db_get_push_subscription_for_user,
    list_push_subscriptions as db_list_push_subscriptions,
    save_push_subscription as db_save_push_subscription,
)

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Get environment variables
FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:3000")
DATABASE_URL = os.environ.get("DATABASE_URL")
API_KEY_SECRET = os.environ.get("API_KEY_SECRET")
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY")
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY")
VAPID_CLAIM_EMAIL = os.environ.get("VAPID_CLAIM_EMAIL", "admin@optionstaxhub.com")
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")
SUPABASE_JWT_SECRET = os.environ.get("SUPABASE_JWT_SECRET", "")
STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY")
_MAX_SUPPLEMENTAL_PDF_BYTES = 20 * 1024 * 1024  # 20 MB: max size for supplemental 1099 PDF uploads
_MAX_GUEST_CSV_BYTES = 5 * 1024 * 1024  # 5 MB: unauthenticated analyze must not file.read() unbounded
_MAX_ACCOUNT_EXPORTS = 6
_GUEST_ANALYZE_WINDOW_SECONDS = 60 * 60
_GUEST_ANALYZE_MAX_PER_WINDOW = 10
_GUEST_ANALYZE_MAX_BUCKETS = 4096
_guest_analyze_hits: dict[str, list[float]] = defaultdict(list)
_GUEST_LEAP_RANK_WINDOW_SECONDS = 60 * 60
_GUEST_LEAP_RANK_MAX_PER_WINDOW = 20
_AUTH_LEAP_RANK_MAX_PER_WINDOW = 60
_LEAP_RANK_MAX_BUCKETS = 4096
_guest_leap_rank_hits: dict[str, list[float]] = defaultdict(list)
_auth_leap_rank_hits: dict[str, list[float]] = defaultdict(list)
_PUSH_MUTATION_WINDOW_SECONDS = 60 * 60
_PUSH_MUTATION_MAX_PER_WINDOW = 10
_PUSH_MUTATION_MAX_BUCKETS = 4096
_push_mutation_hits: dict[str, list[float]] = defaultdict(list)
_PUSH_ADMIN_MIN_BYTES = 32
_LEAP_RANK_SYMBOL_RE = re.compile(r"^[A-Z]{1,10}$")
_LEAP_RANK_MAX_WINDOW_DAYS = 800
rh_credential_store = EnvOthRhCredentialStore()
rh_chain_client = build_rh_chain_client()
rh_chain_cache = ChainCache()
_rh_chain_hits: dict[str, list[float]] = defaultdict(list)

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifecycle manager for startup and shutdown events."""
    # Startup
    logger.info("Running startup validation...")

    # Warn if Stripe is not configured (it's optional for MVP)
    if not STRIPE_SECRET_KEY:
        logger.warning(
            "STRIPE_SECRET_KEY not set. Stripe tip/donation endpoints will return 503."
        )
    else:
        logger.info("Stripe API key configured successfully.")

    yield

    # Shutdown (if needed in future)
    logger.info("Shutting down...")

app = FastAPI(lifespan=lifespan)


@app.exception_handler(AnalysisSchemaError)
async def analysis_schema_missing(_request: Request, exc: AnalysisSchemaError):
    """Surface a missing result column instead of a generic server error."""
    logger.error("Analysis history schema prerequisite is missing: %s", exc)
    return JSONResponse(status_code=503, content={"detail": str(exc)})

# Pydantic models
class PushSubscription(BaseModel):
    endpoint: str
    keys: Dict[str, str]
    expirationTime: Any = None

class PushTestRequest(BaseModel):
    endpoint: Optional[str] = None

class PushNotification(BaseModel):
    title: str
    body: str
    icon: str = "/icons/icon-192x192.svg"
    badge: str = "/icons/icon-192x192.svg"
    tag: str = "default"
    data: Dict[str, Any] = {}


class PersistGuestAnalysisBody(BaseModel):
    filename: str = "guest-run.csv"
    analysis: Dict[str, Any]

# Enable CORS for frontend
# In development allow any localhost port so dev servers on 3000/3001/etc work.
# CORSMiddleware is the only middleware — it is therefore implicitly last.
if FRONTEND_URL.startswith("http://localhost"):
    app.add_middleware(  # NOSONAR python:S8414
        CORSMiddleware,
        allow_origin_regex=r"^http://localhost(:[0-9]+)?$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
else:
    # FRONTEND_URL plus www/apex twins, CORS_ORIGINS extras, and known public
    # hosts (www.optionstaxhub.com + Render client URLs). Do not derive the
    # allow-list from FRONTEND_URL alone — prod used the onrender hostname
    # while users load the custom domain, which omitted ACAO and broke analyze.
    _allowed_origins = cors_allowed_origins(
        FRONTEND_URL,
        extra_origins=os.environ.get("CORS_ORIGINS", ""),
    )
    logger.info("CORS allow_origins=%s", _allowed_origins)
    app.add_middleware(  # NOSONAR python:S8414
        CORSMiddleware,
        allow_origins=_allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

def reset_guest_analyze_quota() -> None:
    """Clear guest analyze rate-limit buckets (tests only)."""
    _guest_analyze_hits.clear()


def reset_push_rate_limit() -> None:
    """Clear push subscribe/test rate-limit buckets (tests only)."""
    _push_mutation_hits.clear()


def reset_guest_leap_rank_quota() -> None:
    """Clear LEAP-rank rate-limit buckets (tests only)."""
    _guest_leap_rank_hits.clear()
    _auth_leap_rank_hits.clear()
    _rh_chain_hits.clear()
    rh_chain_cache.clear()


def _is_trusted_proxy_peer(host: str) -> bool:
    """True when the TCP peer is a local/private hop that may set forwarding headers."""
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


def _client_ip(request: Request) -> str:
    """
    Identify the guest for analyze quota.

    The socket address is always the source of truth for untrusted peers.
    X-Forwarded-For is only read when the immediate TCP peer is a private,
    loopback, or link-local proxy (Render/nginx). The last hop is used
    because clients can prepend spoofed values; a trusted proxy appends.
    """
    socket_ip = request.client.host if request.client and request.client.host else ""
    if _is_trusted_proxy_peer(socket_ip):
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            hops = [hop.strip() for hop in forwarded.split(",") if hop.strip()]
            if hops:
                return hops[-1]
    return socket_ip or "unknown"


def _prune_ip_hits(
    store: dict[str, list[float]],
    now: float,
    window_seconds: float,
    max_buckets: int,
) -> None:
    """Drop stale quota buckets and cap the map so unique IPs cannot grow memory unbounded."""
    stale_keys = [
        key
        for key, stamps in list(store.items())
        if not stamps or now - max(stamps) >= window_seconds
    ]
    for key in stale_keys:
        store.pop(key, None)

    overflow = len(store) - max_buckets
    if overflow <= 0:
        return
    oldest = sorted(
        store.items(),
        key=lambda item: max(item[1]) if item[1] else 0.0,
    )[:overflow]
    for key, _stamps in oldest:
        store.pop(key, None)


def _prune_guest_analyze_hits(now: float) -> None:
    _prune_ip_hits(
        _guest_analyze_hits,
        now,
        _GUEST_ANALYZE_WINDOW_SECONDS,
        _GUEST_ANALYZE_MAX_BUCKETS,
    )


def _enforce_ip_quota(
    request: Request,
    store: dict[str, list[float]],
    *,
    max_per_window: int,
    window_seconds: float,
    max_buckets: int,
    detail: str,
) -> None:
    now = time.time()
    _prune_ip_hits(store, now, window_seconds, max_buckets)
    key = _client_ip(request)
    hits = store[key]
    hits[:] = [stamp for stamp in hits if now - stamp < window_seconds]
    if len(hits) >= max_per_window:
        raise HTTPException(status_code=429, detail=detail)
    hits.append(now)


def _enforce_push_mutation_quota(request: Request) -> None:
    """Per-IP quota for subscribe and test, using the same window as guest analyze."""
    _enforce_ip_quota(
        request,
        _push_mutation_hits,
        max_per_window=_PUSH_MUTATION_MAX_PER_WINDOW,
        window_seconds=_PUSH_MUTATION_WINDOW_SECONDS,
        max_buckets=_PUSH_MUTATION_MAX_BUCKETS,
        detail="Too many push requests from this network. Try again later.",
    )


def _enforce_guest_analyze_quota(request: Request) -> None:
    """Simple per-IP quota so anonymous analyze cannot be used as a free compute pump."""
    _enforce_ip_quota(
        request,
        _guest_analyze_hits,
        max_per_window=_GUEST_ANALYZE_MAX_PER_WINDOW,
        window_seconds=_GUEST_ANALYZE_WINDOW_SECONDS,
        max_buckets=_GUEST_ANALYZE_MAX_BUCKETS,
        detail="Too many guest analyses from this network. Sign in or try again later.",
    )


async def _request_is_in_app_sample(
    contents: bytes,
    supplemental_1099: UploadFile | None,
    labeled_parts: list[tuple[bytes, str | None]] | None,
    account_1099_parts: list[tuple[bytes, str, str]] | None,
) -> bool:
    """True when this POST is the checked-in Try the sample fixture.

    The 1099 counts only under the same PDF filename or content-type rule
    analysis uses. Other names are not the fixture, even with fixture bytes.
    """
    supplemental_bytes = b""
    if supplemental_1099 is not None and _is_pdf_upload(supplemental_1099):
        supplemental_bytes = await supplemental_1099.read(_MAX_SUPPLEMENTAL_PDF_BYTES + 1)
        await supplemental_1099.seek(0)
        if len(supplemental_bytes) > _MAX_SUPPLEMENTAL_PDF_BYTES:
            return False
    extra_csvs = [raw for raw, _label in (labeled_parts or [])[1:]]
    account_pdfs = [data for data, _name, _label in (account_1099_parts or [])]
    return is_trusted_in_app_sample(
        contents,
        supplemental_bytes,
        extra_csvs,
        account_pdfs,
    )


def _enforce_leap_rank_quota(request: Request, user_id: str) -> None:
    """Per-IP quota so anonymous LEAP chain lookups cannot pump yfinance."""
    if user_id:
        _enforce_ip_quota(
            request,
            _auth_leap_rank_hits,
            max_per_window=_AUTH_LEAP_RANK_MAX_PER_WINDOW,
            window_seconds=_GUEST_LEAP_RANK_WINDOW_SECONDS,
            max_buckets=_LEAP_RANK_MAX_BUCKETS,
            detail="Too many LEAP lookups from this network. Sign in or try again later.",
        )
        return
    _enforce_ip_quota(
        request,
        _guest_leap_rank_hits,
        max_per_window=_GUEST_LEAP_RANK_MAX_PER_WINDOW,
        window_seconds=_GUEST_LEAP_RANK_WINDOW_SECONDS,
        max_buckets=_LEAP_RANK_MAX_BUCKETS,
        detail="Too many LEAP lookups from this network. Sign in or try again later.",
    )


async def _read_csv_upload(file: UploadFile, *, guest: bool) -> bytes:
    """Read the CSV. Guest uploads are capped so file.read() is never unbounded."""
    if not guest:
        return await file.read()

    declared = getattr(file, "size", None)
    if isinstance(declared, int) and declared > _MAX_GUEST_CSV_BYTES:
        raise HTTPException(
            status_code=413,
            detail="CSV is too large for a guest analysis. Maximum size is 5 MB.",
        )

    contents = await file.read(_MAX_GUEST_CSV_BYTES + 1)
    if len(contents) > _MAX_GUEST_CSV_BYTES:
        raise HTTPException(
            status_code=413,
            detail="CSV is too large for a guest analysis. Maximum size is 5 MB.",
        )
    return contents


def validate_user_id(user_id: Optional[str]) -> None:
    """
    Validate user_id format to prevent injection attacks.

    Accepts UUID format (with or without hyphens) or alphanumeric strings up to 64 chars.
    Raises HTTPException if invalid.
    """
    if not user_id:
        return

    # Allow UUID format (8-4-4-4-12 hex digits with optional hyphens)
    uuid_pattern = r'^[a-f0-9]{8}-?[a-f0-9]{4}-?[a-f0-9]{4}-?[a-f0-9]{4}-?[a-f0-9]{12}$'
    # Allow alphanumeric with underscores/hyphens, max 64 chars
    safe_pattern = r'^[a-zA-Z0-9_-]{1,64}$'

    if not (re.match(uuid_pattern, user_id, re.IGNORECASE) or re.match(safe_pattern, user_id)):
        raise HTTPException(
            status_code=400,
            detail="Invalid user_id format. Must be UUID or alphanumeric string (max 64 chars)."
        )


def _decode_csv_upload(contents: bytes) -> str:
    """Decode uploaded CSV bytes (UTF-8 with BOM, UTF-8, or Windows-1252)."""
    for encoding in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            return contents.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise HTTPException(
        status_code=400,
        detail={
            "message": "Could not read the CSV file. Export a UTF-8 CSV from Robinhood and try again.",
            "errors": ["Unable to decode the uploaded file"],
        },
    )


_INVALID_QUERY_TOKENS = frozenset({"", "undefined", "null", "nan", "none"})


def _query_token(value: object) -> Optional[str]:
    """Normalize a query value, dropping JS/JSON empty tokens."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value:  # NaN
            return None
        return str(int(value)) if value.is_integer() else str(value)
    text = str(value).strip()
    if not text or text.lower() in _INVALID_QUERY_TOKENS:
        return None
    return text


def _coerce_int_query(value: object, default: int) -> int:
    token = _query_token(value)
    if token is None:
        return default
    try:
        return int(token)
    except ValueError:
        try:
            return int(float(token))
        except ValueError:
            return default


def _coerce_float_query(value: object, default: float) -> float:
    token = _query_token(value)
    if token is None:
        return default
    try:
        parsed = float(token)
    except ValueError:
        return default
    if parsed != parsed:  # NaN
        return default
    return parsed


def _tax_profile_from_query(
    filing_status: Optional[str],
    estimated_income: object,
    tax_year: object,
) -> TaxProfile:
    """Build a TaxProfile, falling back to defaults when query values are invalid.

    Invalid filing status, tax year, or income must not 422/500 the analyze
    endpoint (the in-app sample CSV uses the user's saved profile params).
    """
    status_token = _query_token(filing_status)
    try:
        fs = FilingStatus(status_token) if status_token else FilingStatus.SINGLE
    except ValueError:
        fs = FilingStatus.SINGLE

    year = _coerce_int_query(tax_year, 2026)
    if year < 2024 or year > 2026:
        year = 2026

    income = _coerce_float_query(estimated_income, 75000.0)
    if income < 0:
        income = 75000.0

    try:
        return TaxProfile(
            filing_status=fs,
            estimated_annual_income=income,
            tax_year=year,
        )
    except ValidationError:
        return TaxProfile()

@app.get("/health")
async def health():
    return {"status": "ok"}

@app.post("/upload-csv")
async def upload_csv(file: Annotated[UploadFile, File()]):
    # Legacy endpoint: Read uploaded CSV in-memory, parse with pandas, return first 5 rows
    # Use POST /api/portfolio/analyze for full tax-loss harvesting analysis
    contents = await file.read()
    df = pd.read_csv(io.StringIO(contents.decode("utf-8")))
    return df.head(5).to_dict(orient="records")


# --- Portfolio Analysis Endpoints ---


def _compute_realized_summary(realized: list[RealizedEvent], tax_year: int) -> RealizedSummary:
    """
    Aggregate realized gain/loss events for the specified tax year.

    Filters realized events by sale_date.year == tax_year, then sums short-term
    and long-term gains/losses separately.
    """
    year_events = [
        event
        for event in realized
        if event.sale_date.year == tax_year
        and not is_ira_account(getattr(event, "account_label", None))
    ]

    st_gains = sum(e.pnl for e in year_events if not e.is_long_term and e.pnl > 0)
    st_losses = sum(e.pnl for e in year_events if not e.is_long_term and e.pnl < 0)
    lt_gains = sum(e.pnl for e in year_events if e.is_long_term and e.pnl > 0)
    lt_losses = sum(e.pnl for e in year_events if e.is_long_term and e.pnl < 0)
    net_st = st_gains + st_losses
    net_lt = lt_gains + lt_losses

    return RealizedSummary(
        tax_year=tax_year,
        st_gains=round(st_gains, 2),
        st_losses=round(st_losses, 2),
        lt_gains=round(lt_gains, 2),
        lt_losses=round(lt_losses, 2),
        net_st=round(net_st, 2),
        net_lt=round(net_lt, 2),
        total_net=round(net_st + net_lt, 2),
        transactions_count=len(year_events),
    )


def _try_get_ai_suggestions(
    tax_lots: list,
    warnings: list[str],
) -> dict | None:
    """Attempt to get AI suggestions, appending a warning on failure."""
    ai_positions = prepare_positions_for_ai(tax_lots)
    if not ai_positions:
        return None
    try:
        return get_ai_suggestions(ai_positions)
    except Exception as e:
        logger.error(f"AI advisor failed: {e}")
        warnings.append(
            "AI-powered suggestions unavailable. Using default replacement mappings."
        )
        return None


def _stored_history_hides_trade_counts(
    *,
    wrote_private_book: bool,
    private_rows,
    lookup: ActivityBookLookup,
    sample: bool = False,
) -> bool:
    """True when this history row must not look like a stripped book.

    A confirmed private write may keep the counts: the trades live in the
    private table. A sample upload, including trusted sample bytes under
    another filename, is not written to that table. A failed upsert, a failed
    read, a missing table, or an unfinished scan did not store them either,
    so the redacted row must not block an older list that still has transactions.
    """
    if wrote_private_book:
        return False
    if sample:
        return True
    if private_rows is not None:
        return True
    return (not lookup.ok) or lookup.scan_incomplete


def _history_models_without_trade_counts(result: PortfolioAnalysis, summary):
    """Copies for the history insert. The analyze response keeps its counts."""
    book = result.activity_book
    if hasattr(book, "model_copy"):
        book = book.model_copy(update={"transaction_count": 0})
    nested = result.summary
    if hasattr(nested, "model_copy"):
        nested = nested.model_copy(update={"activity_transaction_count": 0})
    elif isinstance(nested, dict):
        nested = {**nested, "activity_transaction_count": 0}
    cleared = result.model_copy(update={"activity_book": book, "summary": nested})
    if hasattr(summary, "model_copy"):
        summary = summary.model_copy(update={"activity_transaction_count": 0})
    elif isinstance(summary, dict):
        summary = {**summary, "activity_transaction_count": 0}
    return cleared, summary


def _save_history_best_effort(
    user_id: str,
    filename: str,
    summary,
    result: PortfolioAnalysis,
) -> bool:
    """Save analysis to history (best-effort, non-blocking)."""
    if not user_id:
        return False
    try:
        # Use mode="json" to convert date/datetime objects to ISO strings
        # so the dict is JSON-serializable for the JSONB column.
        result_dict = result.model_dump(mode="json") if hasattr(result, "model_dump") else dict(result)
        result_dict = _redacted_stored_analysis(result_dict)
        summary_dict = summary.model_dump(mode="json") if hasattr(summary, "model_dump") else dict(summary)
        saved = save_analysis_history(
            user_id=user_id,
            filename=filename,
            summary=summary_dict,
            result_data=result_dict,
        )
        if saved:
            logger.info(f"History saved successfully: id={saved.get('id')}")
            return True
        else:
            logger.warning("save_analysis_history returned None — check Supabase connection")
    except HistoryInsertConflict:
        # This user already has the analysis. A cross-user primary-key collision
        # is retried inside save_analysis_history and is not this exception.
        return True
    except AnalysisSchemaError:
        # A missing result column is a deploy error, not a transient outage.
        logger.error("Analysis history schema prerequisite is missing", exc_info=True)
        raise
    except Exception as e:
        logger.warning(f"Failed to save analysis history: {e}", exc_info=True)
    return False





def _process_ai_suggestions(
    tax_lots: List[Any],
    all_warnings: List[str],
) -> tuple[Dict[str, Any] | None, List[str]]:
    """
    Get AI-powered suggestions for tax-loss harvesting.

    Returns (ai_suggestions, updated_warnings) tuple.
    """
    ai_suggestions: Dict[str, Any] | None = None
    warnings: List[str] = all_warnings[:]  # Copy to avoid mutation

    ai_suggestions = _try_get_ai_suggestions(tax_lots, warnings)

    return ai_suggestions, warnings


def _classify_warning(
    warning: str,
    row_errors: list[str],
    option_assignments: dict[str, list[str]],
    corporate_actions: dict[str, int],
    stock_splits: dict[str, int],
    fallback_prices: list[str],
    fallback_dates: list[str],
    passthrough: list[str],
) -> None:
    """Place a raw warning into the appropriate summary bucket."""
    if warning.startswith("Row "):
        row_errors.append(warning)
        return

    assignment_match = re.match(
        r"^Option assignment \(OASGN\) detected for (?P<symbol>\S+) on (?P<date>\d{2}/\d{2}/\d{4})",
        warning,
    )
    if assignment_match:
        option_assignments[assignment_match.group("symbol")].append(
            assignment_match.group("date")
        )
        return

    exercise_match = re.match(
        r"^Option exercise \(OEXCS\) detected for (?P<symbol>\S+) on (?P<date>\d{2}/\d{2}/\d{4})",
        warning,
    )
    if exercise_match:
        option_assignments[exercise_match.group("symbol")].append(
            exercise_match.group("date")
        )
        return

    corporate_match = re.match(
        r"^Corporate action \(OCA\) detected for (?P<symbol>\S+)",
        warning,
    )
    if corporate_match:
        corporate_actions[corporate_match.group("symbol")] += 1
        return

    split_match = re.match(r"^Stock split detected for (?P<symbol>\S+)", warning)
    if split_match:
        stock_splits[split_match.group("symbol")] += 1
        return

    price_match = re.match(
        r"^Using CSV-provided price for (?P<symbol>\S+)"
        r"(?: as-of (?P<as_of>\d{4}-\d{2}-\d{2}))?",
        warning,
    )
    if price_match:
        fallback_prices.append(price_match.group("symbol"))
        if price_match.group("as_of"):
            fallback_dates.append(price_match.group("as_of"))
        return

    passthrough.append(warning)


def _build_summarized_warning_messages(
    row_errors: list[str],
    option_assignments: dict[str, list[str]],
    corporate_actions: dict[str, int],
    stock_splits: dict[str, int],
    fallback_prices: list[str],
    fallback_dates: list[str],
) -> list[str]:
    """Convert warning buckets into short plain-English messages."""
    summarized: list[str] = []

    if row_errors:
        if len(row_errors) == 1:
            summarized.append(row_errors[0])
        else:
            summarized.append(
                f"{len(row_errors)} CSV row(s) could not be parsed. First issue: {row_errors[0]}"
            )

    for symbol in sorted(option_assignments.keys()):
        dates = sorted(option_assignments[symbol])
        if len(dates) == 1:
            summarized.append(
                f"Option assignment affected {symbol} on {dates[0]}. We recorded the option result, but the resulting share position may need manual verification."
            )
        else:
            summarized.append(
                f"Option assignments affected {symbol} {len(dates)} times ({dates[0]} to {dates[-1]}). We recorded the option results, but the resulting share position may need manual verification."
            )

    for symbol in sorted(corporate_actions.keys()):
        count = corporate_actions[symbol]
        summarized.append(
            f"Corporate action activity may have changed the reported share count for {symbol} ({count} event{'s' if count != 1 else ''}). Position totals for {symbol} may be inaccurate until the brokerage CSV fully reflects the change."
        )

    for symbol in sorted(stock_splits.keys()):
        count = stock_splits[symbol]
        summarized.append(
            f"A stock split may have changed the reported share count for {symbol} ({count} event{'s' if count != 1 else ''}). Position totals for {symbol} may be inaccurate until the brokerage CSV fully reflects the split."
        )

    if fallback_prices:
        symbols = ", ".join(sorted(set(fallback_prices)))
        if fallback_dates:
            as_of = sorted(set(fallback_dates))[-1]
            summarized.append(f"Prices as of your CSV ({as_of}) for {symbols}.")
        else:
            summarized.append(f"Prices as of your CSV for {symbols}.")

    return summarized


def _dedupe_preserving_order(warnings: list[str]) -> list[str]:
    """Return unique warning strings without changing their order."""
    ordered: list[str] = []
    seen: set[str] = set()
    for warning in warnings:
        if warning not in seen:
            seen.add(warning)
            ordered.append(warning)
    return ordered


def _summarize_warnings(warnings: List[str]) -> List[str]:
    """Collapse repetitive technical warnings into shorter plain-English notes."""
    if not warnings:
        return []

    row_errors: list[str] = []
    option_assignments: dict[str, list[str]] = defaultdict(list)
    corporate_actions: dict[str, int] = defaultdict(int)
    stock_splits: dict[str, int] = defaultdict(int)
    fallback_prices: list[str] = []
    fallback_dates: list[str] = []
    passthrough: list[str] = []

    for warning in warnings:
        _classify_warning(
            warning,
            row_errors,
            option_assignments,
            corporate_actions,
            stock_splits,
            fallback_prices,
            fallback_dates,
            passthrough,
        )

    summarized = _build_summarized_warning_messages(
        row_errors,
        option_assignments,
        corporate_actions,
        stock_splits,
        fallback_prices,
        fallback_dates,
    )

    return _dedupe_preserving_order([*summarized, *passthrough])


def _build_manual_review_notes_by_symbol(transactions: list) -> dict[str, str]:
    """Build per-symbol manual-review notes for unsupported position-changing events."""
    if not transactions:
        return {}

    events_by_symbol: dict[str, set[str]] = defaultdict(set)
    for txn in transactions:
        symbol = getattr(txn, "instrument", "")
        if not symbol:
            continue

        if txn.trans_code == TransCode.SPR:
            events_by_symbol[symbol].add("stock split activity")
        elif txn.trans_code == TransCode.OCA:
            events_by_symbol[symbol].add("corporate-action adjustments")
        elif txn.trans_code == TransCode.OASGN:
            events_by_symbol[symbol].add("option assignment activity")
        elif txn.trans_code == TransCode.OEXCS:
            events_by_symbol[symbol].add("option exercise activity")

    notes: dict[str, str] = {}
    for symbol, event_labels in events_by_symbol.items():
        labels = sorted(event_labels)
        if len(labels) == 1:
            events_text = labels[0]
        elif len(labels) == 2:
            events_text = f"{labels[0]} and {labels[1]}"
        else:
            events_text = f"{', '.join(labels[:-1])}, and {labels[-1]}"

        notes[symbol] = (
            f"Recent {events_text} affected {symbol}. Verify reported quantities, "
            f"adjusted contracts, and cost basis manually before acting."
        )

    return notes


def _apply_manual_review_flags(
    positions: list,
    suggestions: list,
    manual_review_notes: dict[str, str],
) -> None:
    """Attach structured manual-review metadata to affected positions and suggestions."""
    if not manual_review_notes:
        return

    for position in positions:
        reason = manual_review_notes.get(position.symbol)
        if not reason:
            continue
        position.manual_review_required = True
        position.manual_review_reason = reason

    for suggestion in suggestions:
        reason = manual_review_notes.get(suggestion.symbol)
        if not reason:
            continue
        suggestion.manual_review_required = True
        suggestion.manual_review_reason = reason


def _parse_supplemental_1099_summary(
    pdf_bytes: bytes,
    filename: str,
    current_symbols: set[str],
    expected_previous_year: int,
) -> Supplemental1099Summary:
    """Parse an optional Robinhood 1099 PDF into reconciliation context."""
    return parse_robinhood_1099_pdf(
        pdf_bytes,
        current_symbols=current_symbols,
        filename=filename,
        expected_previous_year=expected_previous_year,
    )



def _is_pdf_upload(supplemental_1099: UploadFile) -> bool:
    """True when the optional 1099 looks like a PDF by content type or filename."""
    content_type = (supplemental_1099.content_type or "").lower()
    filename = (supplemental_1099.filename or "").lower()
    return "pdf" in content_type or filename.endswith(".pdf")


def _is_empty_supplemental_summary(summary: Supplemental1099Summary) -> bool:
    """True when the parser returned no usable 1099 totals or tax year."""
    return (
        summary.tax_year is None
        and summary.short_term_proceeds == 0
        and summary.long_term_proceeds == 0
        and summary.short_term_cost_basis == 0
        and summary.long_term_cost_basis == 0
        and summary.short_term_wash_sale_disallowed == 0
        and summary.long_term_wash_sale_disallowed == 0
        and not summary.referenced_symbols
    )


async def _maybe_parse_supplemental_1099(
    supplemental_1099: UploadFile | None,
    current_symbols: set[str],
    dashboard_tax_year: int,
) -> tuple[Supplemental1099Summary | None, list[str], bytes]:
    """Parse the optional 1099 PDF and return any user-facing warnings.

    Same-year (1099 tax year == dashboard tax year) is a first-class compare.
    Immediately prior year is a previous-year supplement. Any other year is
    still shown as a previous-year supplement, with an honest mismatch warning.
    """
    if supplemental_1099 is None:
        return None, [], b""

    if not _is_pdf_upload(supplemental_1099):
        return None, ["Supplemental 1099 must be a PDF file (received unsupported content type)."], b""

    expected_previous_year = dashboard_tax_year - 1
    supplemental_bytes = b""
    try:
        supplemental_bytes = await supplemental_1099.read(_MAX_SUPPLEMENTAL_PDF_BYTES + 1)
        if len(supplemental_bytes) > _MAX_SUPPLEMENTAL_PDF_BYTES:
            return None, ["Supplemental 1099 PDF exceeds the 20 MB size limit and was ignored."], b""
        summary = _parse_supplemental_1099_summary(
            supplemental_bytes,
            supplemental_1099.filename or "1099.pdf",
            current_symbols,
            expected_previous_year,
        )
    except Exception as exc:
        logger.warning("Failed to parse supplemental 1099 PDF: %s", exc, exc_info=True)
        return None, ["Supplemental 1099 PDF could not be parsed and was ignored for this analysis."], supplemental_bytes

    if _is_empty_supplemental_summary(summary):
        return None, ["Supplemental 1099 PDF could not be parsed and was ignored for this analysis."], supplemental_bytes

    warnings: list[str] = []
    if summary.tax_year is not None and summary.tax_year not in (
        dashboard_tax_year,
        expected_previous_year,
    ):
        warnings.append(
            "The supplemental 1099 PDF was parsed successfully, but its tax year does not match the expected prior year for this analysis."
        )

    return summary, warnings, supplemental_bytes


def _drop_sample_fixture_price_warnings(warnings: list[str]) -> list[str]:
    """Fixed sample quotes are intentional, not a failed live lookup."""
    skipped_prefixes = (
        "Using CSV-provided price for ",
        "Using CSV-provided option premium for ",
        "Using CSV-provided prices",
        "yfinance returned no data",
        "Live price fetch timed out",
        "Quote fetch timed out",
        "Quote fetch failed",
        "Could not fetch live prices",
        "Could not fetch prices from ",
        "Could not fetch live option prices",
        "Could not fetch option prices",
        "yfinance is not installed",
        "No live option prices available",
        "No option prices available",
    )
    return [
        warning
        for warning in warnings
        if not warning.startswith(skipped_prefixes)
    ]


def _csv_price_as_of(transactions: list, _tax_lots: list) -> str | None:
    """Latest brokerage activity date in the file.

    A lot purchase date is when the shares were acquired, not when a
    current price was observed. Simple holdings files have no activity
    dates, and a missing purchase_date is filled with today, so those
    dates are not used as a quote timestamp.
    """
    dates: list[date] = []
    for txn in transactions or []:
        activity = getattr(txn, "activity_date", None)
        if isinstance(activity, date):
            dates.append(activity)
    if not dates:
        return None
    return max(dates).isoformat()


def _invoke_quote_fetch(
    fn,
    symbols_or_labels,
    fallback: dict[str, float] | None,
    *,
    allow_network: bool,
    csv_as_of: str | None,
    deadline: float,
):
    """Call a quote function without breaking older test doubles.

    Production functions accept csv_as_of and deadline. Many tests replace
    the function with a lambda that only accepts symbols and fallbacks.
    """
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        params = {}
    accepts_var = any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )
    kwargs: dict[str, Any] = {}
    if accepts_var or "allow_network" in params:
        kwargs["allow_network"] = allow_network
    if accepts_var or "csv_as_of" in params:
        kwargs["csv_as_of"] = csv_as_of
    if accepts_var or "deadline" in params:
        kwargs["deadline"] = deadline
    return fn(symbols_or_labels, fallback, **kwargs)


def _quotes_from_fetch(fetched, csv_as_of: str | None) -> list[Quote]:
    quotes = getattr(fetched, "quotes", None)
    if quotes is not None:
        return list(quotes)
    try:
        prices = fetched[0]
    except (TypeError, KeyError, IndexError):
        prices = {}
    # A bare tuple from a test double is not a live quote.
    return [
        Quote(str(symbol), float(price), "csv", None, csv_as_of or "")
        for symbol, price in (prices or {}).items()
    ]


def _replace_quote(quotes: list[Quote], symbol: str, quote: Quote) -> list[Quote]:
    return [item for item in quotes if item.symbol != symbol] + [quote]


def _apply_live_prices_to_tax_lots(
    tax_lots: list,
    all_warnings: list[str],
    *,
    allow_network: bool = True,
    fixture_prices: dict[str, float] | None = None,
    csv_as_of: str | None = None,
    price_quotes: list | None = None,
) -> list:
    """Populate stock and option lots with quotes when available.

    A provider failure or timeout fills from the CSV and does not raise.
    Sample fixture prices stay on the lots and are recorded as CSV quotes.
    """
    symbols = list({lot.symbol for lot in tax_lots if lot.asset_type == AssetType.STOCK})
    fallback_prices = {
        lot.symbol: lot.current_price
        for lot in tax_lots
        if lot.asset_type == AssetType.STOCK and lot.current_price is not None
    }
    if fixture_prices:
        # Fixtures win over lot fill prices.
        fallback_prices = {
            **fallback_prices,
            **{symbol.upper(): price for symbol, price in fixture_prices.items()},
        }
    deadline = time.monotonic() + QUOTE_FETCH_BUDGET_SECONDS
    fetched_prices = _invoke_quote_fetch(
        fetch_current_prices,
        symbols,
        fallback_prices,
        allow_network=allow_network,
        csv_as_of=csv_as_of,
        deadline=deadline,
    )
    live_prices, price_warnings = fetched_prices
    quotes = _quotes_from_fetch(fetched_prices, csv_as_of)
    if fixture_prices is not None:
        price_warnings = _drop_sample_fixture_price_warnings(price_warnings)
    all_warnings.extend(price_warnings)

    option_labels = list(
        {
            lot.contract_label
            for lot in tax_lots
            if lot.asset_type == AssetType.OPTION and lot.contract_label
        }
    )
    option_fallback_prices = {
        lot.contract_label: lot.current_price
        for lot in tax_lots
        if lot.asset_type == AssetType.OPTION
        and lot.contract_label
        and lot.current_price is not None
    }
    fetched_options = _invoke_quote_fetch(
        fetch_option_prices,
        option_labels,
        option_fallback_prices,
        allow_network=allow_network,
        csv_as_of=csv_as_of,
        deadline=deadline,
    )
    option_prices, option_price_warnings = fetched_options
    quotes.extend(_quotes_from_fetch(fetched_options, csv_as_of))
    if fixture_prices is not None:
        option_price_warnings = _drop_sample_fixture_price_warnings(
            option_price_warnings
        )
    all_warnings.extend(option_price_warnings)

    fixture_symbols: set[str] = set()
    if fixture_prices:
        lot_symbols = {
            lot.symbol.upper()
            for lot in tax_lots
            if lot.asset_type == AssetType.STOCK
        }
        for symbol, price in fixture_prices.items():
            upper = symbol.upper()
            if upper not in lot_symbols:
                continue
            fixture_symbols.add(upper)
            live_prices[upper] = price
            quotes = _replace_quote(
                quotes,
                upper,
                Quote(upper, float(price), "csv", None, csv_as_of or ""),
            )

    quote_by_symbol = {quote.symbol: quote for quote in quotes}
    # Purchase fills captured before any quote overwrites them. A symbol-level
    # fallback is one of these numbers, not a market price.
    fill_prices: dict[str, set[float]] = {}
    for lot in tax_lots:
        if getattr(lot, "price_kind", None) != "fill" or lot.current_price is None:
            continue
        key = (
            lot.symbol.upper()
            if lot.asset_type == AssetType.STOCK
            else (lot.contract_label or lot.symbol.upper())
        )
        fill_prices.setdefault(key, set()).add(round(float(lot.current_price), 2))

    def _is_purchase_fill_price(quote_key: str, price: float) -> bool:
        return any(
            abs(round(float(price), 2) - known) < 0.009
            for known in fill_prices.get(quote_key, ())
        )

    def _resolved_lot_price(lot, new_price: float, quote_key: str) -> float:
        """Pick the price to store and the price_kind that goes with it.

        ``stated`` is set only when the CSV itself has a current-price column.
        A symbol-level fill fallback is one lot's purchase price, so every
        lot of that symbol keeps its own fill. Any other CSV-sourced number
        replaces the seed and is no longer a fill.
        """
        if lot.symbol.upper() in fixture_symbols and lot.asset_type == AssetType.STOCK:
            lot.price_kind = "fixture"
            return new_price
        quote = quote_by_symbol.get(quote_key)
        if quote is not None and quote.source == "live":
            lot.price_kind = None
            return new_price
        if getattr(lot, "price_kind", None) == "fill":
            if _is_purchase_fill_price(quote_key, new_price):
                if lot.current_price is None:
                    return new_price
                return float(lot.current_price)
            lot.price_kind = None
            return new_price
        return new_price

    for lot in tax_lots:
        if lot.asset_type == AssetType.STOCK and lot.symbol in live_prices:
            lot.current_price = _resolved_lot_price(
                lot, live_prices[lot.symbol], lot.symbol.upper()
            )
            continue
        if lot.asset_type == AssetType.OPTION and lot.contract_label in option_prices:
            lot.current_price = _resolved_lot_price(
                lot, option_prices[lot.contract_label], lot.contract_label
            )

    # The in-app sample prices stocks from the fixture. An open option still
    # holds its CSV premium, which is not a missing stock quote. Leaving that
    # premium marked as a fill would relabel the whole sample book.
    if fixture_prices is not None:
        for lot in tax_lots:
            if (
                lot.asset_type == AssetType.OPTION
                and getattr(lot, "price_kind", None) == "fill"
            ):
                lot.price_kind = "fixture"

    if price_quotes is not None:
        price_quotes.extend(quotes)
    return tax_lots


def _stamp_price_provenance(
    tax_lots: list,
    positions: list,
    suggestions: list,
    quotes: list[Quote],
    csv_as_of: str | None,
) -> PriceBasis:
    """Copy each quote's source and time onto the rows that display it."""
    fill_fallback = any(getattr(lot, "price_kind", None) == "fill" for lot in tax_lots)
    payload = price_basis_from_quotes(
        quotes,
        csv_as_of,
        fill_fallback=fill_fallback,
    )
    basis = PriceBasis(
        quotes=[QuoteProvenance.model_validate(item) for item in payload["quotes"]],
        live=bool(payload["live"]),
        provider=payload["provider"],
        as_of=payload["as_of"],
        csv_as_of=payload["csv_as_of"],
        label=payload["label"],
    )
    index = {quote.symbol: quote for quote in quotes}

    def stamp(obj, key: str | None) -> None:
        if not key:
            return
        quote = index.get(key)
        if quote is None or quote.source not in ("live", "csv"):
            return
        obj.price_source = quote.source
        obj.price_provider = quote.provider
        obj.price_as_of = quote.as_of or None

    for lot in tax_lots:
        if lot.asset_type == AssetType.OPTION and lot.contract_label:
            stamp(lot, lot.contract_label)
        else:
            stamp(lot, lot.symbol.upper())
    for position in positions:
        if position.asset_type == AssetType.OPTION and position.display_label:
            stamp(position, position.display_label)
        else:
            stamp(position, position.symbol.upper())
    for suggestion in suggestions:
        label = suggestion.display_label or ""
        if label and label != suggestion.symbol:
            stamp(suggestion, label)
        else:
            stamp(suggestion, suggestion.symbol.upper())
    return basis


def _filter_suggestion_tax_lots(
    tax_lots: list,
    transactions: list,
) -> tuple[list, list[str]]:
    """Drop IRA lots and stock lots with split or corporate-action drift.

    IRA shares stay in the book for cross-account wash detection. A loss
    inside an IRA is not a deductible loss, so it is not a harvest candidate.
    """
    warnings: list[str] = []
    lots = list(tax_lots or [])
    if any(is_ira_account(getattr(lot, "account_label", None)) for lot in lots):
        lots = [
            lot
            for lot in lots
            if not is_ira_account(getattr(lot, "account_label", None))
        ]
        warnings.append(
            "IRA lots are left out of tax-loss estimates. "
            "A loss inside an IRA is not deducted on the return."
        )
    if not lots or not transactions:
        return lots, warnings

    affected_symbols = {
        txn.instrument
        for txn in transactions
        if txn.asset_type == AssetType.STOCK
        and txn.trans_code in (TransCode.SPR, TransCode.OCA)
    }
    if not affected_symbols:
        return lots, warnings

    filtered_lots = []
    skipped_symbols: set[str] = set()
    for lot in lots:
        if lot.asset_type == AssetType.STOCK and lot.symbol in affected_symbols:
            skipped_symbols.add(lot.symbol)
            continue
        filtered_lots.append(lot)

    warnings.extend(
        (
            f"Skipped automated harvesting suggestions for {symbol} stock lots because "
            f"a stock split or corporate action changed the share count. Verify {symbol} "
            f"manually before acting on any loss estimate."
        )
        for symbol in sorted(skipped_symbols)
    )
    return filtered_lots, warnings


def _form_str_list(value: object) -> list[str]:
    """Form fields may arrive as one string or a list of strings."""
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    else:
        try:
            items = list(value)
        except TypeError:
            return []
    return [str(item).strip() for item in items if str(item).strip()]


def _account_labels_for_uploads(upload_count: int, raw_labels: list[str]) -> list[str | None] | None:
    """None keeps a single unlabeled file on the historical parse path."""
    if upload_count < 1:
        raise HTTPException(
            status_code=400,
            detail={"message": "Upload a Robinhood CSV export.", "errors": []},
        )
    if upload_count > _MAX_ACCOUNT_EXPORTS:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Add at most 6 Robinhood CSV exports in one analysis.",
                "errors": [],
            },
        )
    if not raw_labels and upload_count == 1:
        return None
    if len(raw_labels) != upload_count:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Each Robinhood export needs an account label.",
                "errors": [
                    "Choose Individual, IRA (traditional), IRA (Roth), or Other/agentic for every file."
                ],
            },
        )
    labels: list[str | None] = []
    for raw in raw_labels:
        try:
            labels.append(normalize_account_label(raw))
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "Choose Individual, IRA (traditional), IRA (Roth), or Other/agentic.",
                    "errors": [raw],
                },
            ) from None
    if any(label is None for label in labels):
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Each Robinhood export needs an account label.",
                "errors": [],
            },
        )
    return labels


async def _read_account_1099s(
    files: list[UploadFile] | None,
    raw_labels: list[str] | None,
) -> list[tuple[bytes, str, str]]:
    """Optional 1099 PDF per taxable account. IRA labels are rejected."""
    named = [item for item in (files or []) if item and (item.filename or "").strip()]
    labels = _form_str_list(raw_labels)
    if not named and not labels:
        return []
    if len(named) > _MAX_ACCOUNT_EXPORTS:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Add at most 6 account 1099 PDFs in one analysis.",
                "errors": [],
            },
        )
    if len(named) != len(labels):
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Each account 1099 needs the account it belongs to.",
                "errors": [],
            },
        )
    parts: list[tuple[bytes, str, str]] = []
    for upload, raw in zip(named, labels, strict=True):
        try:
            label = normalize_account_label(raw)
        except ValueError:
            label = None
        if label is None or is_ira_account(label):
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "IRAs don't get a 1099-B",
                    "errors": [raw],
                },
            )
        if not _is_pdf_upload(upload):
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "Account 1099 must be a PDF file.",
                    "errors": [upload.filename or ""],
                },
            )
        data = await upload.read(_MAX_SUPPLEMENTAL_PDF_BYTES + 1)
        parts.append((data, upload.filename or "1099.pdf", label))
    return parts


def _account_1099_warning(label: str, detail: str) -> str:
    name = account_display_name(label) or label
    return f"1099-B PDF for {name} {detail}"


def _summary_from_pdf_bytes(
    data: bytes,
    filename: str,
    symbols: set[str],
    dashboard_tax_year: int,
    account_label: str,
) -> tuple[Supplemental1099Summary | None, str | None]:
    if len(data) > _MAX_SUPPLEMENTAL_PDF_BYTES:
        return None, _account_1099_warning(
            account_label,
            "exceeds the 20 MB size limit and was ignored.",
        )
    try:
        summary = _parse_supplemental_1099_summary(
            data,
            filename,
            symbols,
            dashboard_tax_year - 1,
        )
    except Exception as exc:
        logger.warning("Failed to parse account 1099 PDF: %s", exc, exc_info=True)
        return None, _account_1099_warning(
            account_label,
            "could not be parsed and was ignored for this analysis.",
        )
    if _is_empty_supplemental_summary(summary):
        return None, _account_1099_warning(
            account_label,
            "could not be parsed and was ignored for this analysis.",
        )
    return summary, None


def _merged_same_year_1099(
    summaries: list[Supplemental1099Summary],
    tax_year: int,
) -> Supplemental1099Summary | None:
    """Lots from per-account PDFs for this tax year, when no legacy PDF was sent."""
    same_year = [summary for summary in summaries if summary.tax_year == tax_year]
    if not same_year:
        return None
    if len(same_year) == 1:
        return same_year[0]
    lots = [lot for summary in same_year for lot in summary.lots]
    return Supplemental1099Summary(
        source_filename=same_year[0].source_filename,
        broker_name=same_year[0].broker_name,
        tax_year=tax_year,
        short_term_proceeds=sum(summary.short_term_proceeds for summary in same_year),
        short_term_cost_basis=sum(summary.short_term_cost_basis for summary in same_year),
        short_term_wash_sale_disallowed=sum(
            summary.short_term_wash_sale_disallowed for summary in same_year
        ),
        short_term_net_gain=sum(summary.short_term_net_gain for summary in same_year),
        long_term_proceeds=sum(summary.long_term_proceeds for summary in same_year),
        long_term_cost_basis=sum(summary.long_term_cost_basis for summary in same_year),
        long_term_wash_sale_disallowed=sum(
            summary.long_term_wash_sale_disallowed for summary in same_year
        ),
        long_term_net_gain=sum(summary.long_term_net_gain for summary in same_year),
        lots=lots,
        contains_1099_da=any(summary.contains_1099_da for summary in same_year),
    )


def _stored_1099_summary(
    legacy: Supplemental1099Summary | None,
    labeled: dict[str, Supplemental1099Summary],
    taxable_labels: list[str],
    tax_year: int,
) -> Supplemental1099Summary | None:
    """Legacy PDF, or the merged per-account PDFs when every taxable account has one.

    A partial set stays off this field. Combined is unscored in that case, and
    the packet prints the accounts that do have a 1099.
    """
    if legacy is not None:
        return legacy
    if not taxable_labels:
        return None
    same_year = [
        labeled[label]
        for label in taxable_labels
        if label in labeled and labeled[label].tax_year == tax_year
    ]
    if len(same_year) != len(taxable_labels):
        return None
    return _merged_same_year_1099(same_year, tax_year)


def _merged_book_labels(
    upload_labels: list[str | None],
    transactions,
) -> list[str]:
    """Upload labels first, then accounts only the merged book still holds.

    Signed-in auto-merge keeps a saved account this upload left out. Coverage
    and the account tabs both use this list, so that account is not scored
    against another account's 1099.
    """
    labels: list[str] = []
    for label in upload_labels:
        if label and label not in labels:
            labels.append(label)
    for txn in transactions:
        label = txn.account_label or ""
        if label and label not in labels:
            labels.append(label)
    return labels


def _covered_1099_labels(
    labeled: dict[str, Supplemental1099Summary],
    tax_year: int,
) -> set[str]:
    return {
        label
        for label, summary in labeled.items()
        if summary.tax_year == tax_year and not is_ira_account(label)
    }


def _rows_for_accounts(rows, labels: set[str]):
    return [
        row
        for row in rows
        if (getattr(row, "account_label", None) or "") in labels
    ]


def _per_account_1099s(
    taxable_labels: list[str],
    legacy: Supplemental1099Summary | None,
    labeled: dict[str, Supplemental1099Summary],
    events: list[RealizedEvent],
    tax_year: int,
    analysis_tax_year: int | None,
) -> dict[str, Supplemental1099Summary] | None:
    """Comparable 1099 per account when a single PDF and labeled PDFs are both present.

    None keeps the single-PDF path. A labeled PDF wins for its account. The
    single PDF covers only the account ``_assign_summaries`` maps it to.
    """
    if legacy is None or not labeled:
        return None
    probe = None
    if legacy.tax_year == tax_year:
        probe = _lot_match_for_summary(legacy, events, analysis_tax_year, [])
    return _assign_summaries(
        taxable_labels,
        legacy,
        labeled,
        probe,
        events,
        tax_year,
    )


def _lot_match_for_summary(
    summary: Supplemental1099Summary | None,
    events: list[RealizedEvent],
    analysis_tax_year: int | None,
    warnings: list[str],
) -> LotMatchReport | None:
    if summary is None:
        return None
    report = match_1099b_lots(
        summary.lots,
        events,
        form_1099_tax_year=summary.tax_year,
        analysis_tax_year=analysis_tax_year,
        short_term_proceeds=summary.short_term_proceeds,
        long_term_proceeds=summary.long_term_proceeds,
        short_term_cost_basis=summary.short_term_cost_basis,
        long_term_cost_basis=summary.long_term_cost_basis,
        short_term_wash=summary.short_term_wash_sale_disallowed,
        long_term_wash=summary.long_term_wash_sale_disallowed,
    )
    if report is not None and not report.totals_ok:
        warnings.append(
            "Parsed 1099-B lots do not sum to the broker ST/LT totals. "
            "Summary totals are unchanged; lot rows are still listed."
        )
    return report


def _unique_chain_ids(chains):
    seen: set[str] = set()
    unique = []
    for chain in chains:
        chain_id = chain.chain_id
        if chain_id in seen:
            suffix = 2
            while f"{chain.chain_id}:{suffix}" in seen:
                suffix += 1
            chain_id = f"{chain.chain_id}:{suffix}"
            hops = list(chain.hops)
            if hops:
                hops[0] = hops[0].model_copy(update={"hop_id": chain_id})
            chain = chain.model_copy(update={"chain_id": chain_id, "hops": hops})
        seen.add(chain_id)
        unique.append(chain)
    return unique


def _normalize_merge_mode(value: object) -> str:
    raw = str(value or "auto").strip().lower()
    return "replace" if raw == "replace" else "auto"


def _counts_only_lot_match_report(report: LotMatchReport) -> LotMatchReport:
    """Keep teaser counts; drop lot rows until the $49 packet is unlocked."""
    return report.model_copy(
        update={"matched": [], "gap": [], "unmatched": []}
    )


def _harvest_detail_open(
    result: PortfolioAnalysis,
    filing_detail: Optional[bool],
    keep_harvest_detail: Optional[bool],
) -> bool:
    """Sample and a season unlock show dollars and dates. Everyone else gets counts."""
    if keep_harvest_detail is not None:
        return keep_harvest_detail
    if filing_detail is False:
        return False
    return bool(result.sample_run) or filing_detail is True


def _public_analysis(
    result: PortfolioAnalysis,
    *,
    keep_lot_rows: bool = False,
    keep_wash_chains: Optional[bool] = None,
    filing_detail: Optional[bool] = None,
    keep_harvest_detail: Optional[bool] = None,
) -> PortfolioAnalysis:
    """Hide raw trades, unpaid lot rows, and unpaid wash-sale chains.

    Unpaid/guest analyze JSON (and anything persisted from it) must not include
    lot dates, amounts, or statuses, or 1099-derived wash-chain figures.
    Counts stay so the $49 teaser still works. The in-app 2026 sample keeps
    lot rows and chains so the desk can show them; packet_unlocked stays false
    so download remains $49 gated. History forces packet_unlocked false so lot
    rows stay out. Sample history may keep chains. A year-grant row is written
    with keep_wash_chains false; chains are patched on only after the paid
    snapshot commits.

    filing_detail is set only while SEASON_UNLOCK is on for a non-sample run.
    True keeps the lot table and wash chains for a year receipt. False strips
    them even when packet_unlocked is true. None leaves the packet gate.
    """
    if filing_detail is True:
        keep_lot_rows = True
        keep_wash_chains = True
    elif filing_detail is False:
        keep_lot_rows = False
        keep_wash_chains = False
    if keep_wash_chains is None:
        keep_wash_chains = bool(result.packet_unlocked) or keep_lot_rows
    updates: dict = {}
    book = result.activity_book
    if book and book.transactions:
        updates["activity_book"] = book.model_copy(update={"transactions": []})
    hide_lots = filing_detail is False or (
        not result.packet_unlocked and not keep_lot_rows
    )
    if hide_lots:
        if result.lot_match_report is not None:
            updates["lot_match_report"] = _counts_only_lot_match_report(
                result.lot_match_report
            )
        supplemental = result.supplemental_1099
        if supplemental is not None and supplemental.lots:
            updates["supplemental_1099"] = supplemental.model_copy(
                update={"lots": []}
            )
    if not keep_wash_chains:
        updates["wash_sale_chains"] = []
    check = result.cost_basis_check
    sample_open = bool(result.sample_run) or keep_lot_rows
    detail_open = sample_open or (
        filing_detail is True
        or (filing_detail is None and bool(result.packet_unlocked))
    )
    if check is not None and not detail_open:
        updates["cost_basis_check"] = redact_cost_basis_check(check)
    if not _harvest_detail_open(result, filing_detail, keep_harvest_detail):
        updates["harvest_checks"] = redact_harvest_checks(result.harvest_checks)
    if filing_detail is not None:
        updates["season_detail"] = filing_detail
    if not updates:
        return result
    return result.model_copy(update=updates)


def _apply_packet_year_grant(result: PortfolioAnalysis, user_id: str) -> PortfolioAnalysis:
    """Repeat uploads in a paid tax year stay unlocked — no second $49."""
    # Never carry an authorization claim from history JSON into a fresh result.
    result = result.model_copy(
        update={"packet_unlocked": False, "packet_session_id": None}
    )
    if not user_id or not result.analysis_id:
        return result
    tax_year = result.tax_profile.tax_year if result.tax_profile else None
    if tax_year is None:
        return result
    # History JSON may have been writable under legacy client RLS policies.
    # Only service-role snapshots or verified Stripe receipts prove a grant.
    session_id, lookup_succeeded = lookup_packet_grant_for_tax_year(
        user_id,
        tax_year,
    )
    if not lookup_succeeded:
        logger.warning(
            "Could not load durable packet grant for user=%s year=%s",
            user_id,
            tax_year,
        )
    if not session_id:
        entitlement, entitlement_lookup_succeeded = (
            lookup_packet_entitlement_for_tax_year(user_id, tax_year)
        )
        if not entitlement_lookup_succeeded:
            logger.warning(
                "Could not load packet entitlement for user=%s year=%s",
                user_id,
                tax_year,
            )
        elif entitlement:
            try:
                packet_api_key = _configure_packet_stripe()
                prior_session = stripe.checkout.Session.retrieve(
                    entitlement["packet_session_id"],
                    api_key=packet_api_key,
                )
            except (HTTPException, stripe.StripeError) as exc:
                logger.warning("Could not verify prior packet entitlement: %s", exc)
                prior_session = None
            metadata_year = _packet_result_tax_year(
                {"analysis_tax_year": _session_metadata(prior_session).get("tax_year")}
            )
            if (
                prior_session is not None
                and packet_session_id(prior_session)
                == entitlement.get("packet_session_id")
                and packet_user_id_from_session(prior_session) == user_id
                and packet_analysis_id_from_session(prior_session)
                == entitlement.get("analysis_id")
                and metadata_year == tax_year
                and session_is_settled_packet(prior_session)
            ):
                session_id = packet_session_id(prior_session)
    if not session_id:
        session_id = paid_session_for_user_year(user_id, tax_year)
    if not session_id:
        return result
    if not packet_store_belongs_to_user(result.analysis_id, user_id):
        return result
    return result.model_copy(
        update={"packet_unlocked": True, "packet_session_id": session_id}
    )


def _json_book_transactions(book) -> list:
    """JSON rows from the in-memory book, not from a redacted public copy."""
    rows = []
    for txn in getattr(book, "transactions", None) or []:
        if hasattr(txn, "model_dump"):
            rows.append(txn.model_dump(mode="json"))
        else:
            rows.append(txn)
    return rows


def _private_rows_to_save(
    book,
    *,
    user_id: str,
    sample: bool,
    merge_mode: str,
    lookup: ActivityBookLookup,
) -> list | None:
    """Full trade list to upsert, or None when this upload must not write."""
    if not user_id or sample:
        return None
    if not lookup.ok or lookup.missing_schema or lookup.scan_incomplete:
        return None
    rows = _json_book_transactions(book)
    # Auto never writes an empty list over a book, and never creates one.
    if merge_mode != "replace" and not rows:
        return None
    return rows


def _claims_trades_added_to_saved_book(warning: str) -> bool:
    return warning.startswith("Added ") and "to your book" in warning


def _activity_book_not_saved(result: PortfolioAnalysis) -> PortfolioAnalysis:
    """The private ledger write failed. Do not describe this file as saved."""
    book = result.activity_book
    if book is not None:
        book = book.model_copy(
            update={"added_from_this_upload": 0, "replaced": False}
        )
    warnings = [
        warning
        for warning in (result.warnings or [])
        if not _claims_trades_added_to_saved_book(warning)
    ]
    if ACTIVITY_BOOK_SAVE_FAILED_WARNING not in warnings:
        warnings.append(ACTIVITY_BOOK_SAVE_FAILED_WARNING)
    return result.model_copy(update={"activity_book": book, "warnings": warnings})


def _redacted_stored_analysis(analysis: dict) -> dict:
    """Copy saved to portfolio_analyses.result. Trades stay out of that JSON."""
    redacted = strip_book_transactions_dict(analysis if isinstance(analysis, dict) else {})
    redacted.pop("transactions", None)
    return redacted


def _resolve_activity_book(
    *,
    user_id: str,
    filename: str,
    merge_mode: str,
    transactions: list,
    parse_errors: list[str],
    tax_lots: list,
    realized_events: list,
    csv_bytes: bytes | None = None,
):
    """Merge this upload with the saved book when the user is signed in.

    The fifth return value is the full transaction list to store privately,
    or None when this upload must not write the private book.
    """
    merge_mode = _normalize_merge_mode(merge_mode)
    sample = is_sample_csv_filename(filename) or is_trusted_sample_csv_bytes(csv_bytes)
    read_prior = bool(user_id) and merge_mode != "replace" and not sample
    lookup = ActivityBookLookup()
    if read_prior:
        lookup = load_activity_book_for_merge(user_id)
        if not lookup.ok and not lookup.missing_schema:
            parse_errors.append(ACTIVITY_BOOK_LOAD_FAILED_WARNING)
        elif lookup.unrecoverable and not lookup.scan_incomplete:
            parse_errors.append(HISTORICAL_BOOK_UNRECOVERABLE_WARNING)
    prior = lookup.book if lookup.ok and not lookup.scan_incomplete else None
    if prior and is_sample_csv_filename(prior.get("filename") or ""):
        prior = None
    prior_txns = transactions_from_stored((prior or {}).get("transactions"))

    if prior_txns and transactions:
        merged = merge_transaction_books(prior_txns, transactions)
        tax_lots, lot_warnings, realized_events = transactions_to_tax_lots(
            merged.transactions
        )
        dropped = (
            "no open lots at all",
            "exceeded the available open lot quantity",
            "none matched the required asset type",
        )
        kept = [
            error
            for error in parse_errors
            if not any(needle in error for needle in dropped)
        ]
        kept.extend(lot_warnings)
        warning = merge_warning(merged, (prior or {}).get("filename") or "")
        if warning:
            kept.append(warning)
        parse_errors[:] = kept
        book = ActivityBookSummary(
            transaction_count=len(merged.transactions),
            first_activity_date=merged.first_activity_date,
            last_activity_date=merged.last_activity_date,
            added_from_this_upload=merged.added,
            already_in_book=merged.already_in_book,
            merged_from_analysis_id=(prior or {}).get("analysis_id"),
            merged_from_filename=(prior or {}).get("filename") or "",
            gap_days=merged.gap_days,
            replaced=False,
            transactions=merged.transactions,
        )
        return (
            tax_lots,
            merged.transactions,
            realized_events,
            book,
            _private_rows_to_save(
                book,
                user_id=user_id,
                sample=sample,
                merge_mode=merge_mode,
                lookup=lookup,
            ),
            lookup,
        )

    stored_txns = list(transactions)
    if not stored_txns and prior_txns:
        stored_txns = prior_txns
        note = (
            "This file is a position snapshot, not a transaction export. "
            "Your saved trade book was kept. Upload a Robinhood activity CSV "
            "to add new trades."
        )
        parse_errors.append(note)
    first = min((txn.activity_date for txn in stored_txns), default=None)
    last = max((txn.activity_date for txn in stored_txns), default=None)
    kept_prior = bool(not transactions and prior_txns and prior)
    book = ActivityBookSummary(
        transaction_count=len(stored_txns),
        first_activity_date=first,
        last_activity_date=last,
        added_from_this_upload=len(transactions),
        already_in_book=0,
        merged_from_analysis_id=(prior or {}).get("analysis_id") if kept_prior else None,
        merged_from_filename=(prior or {}).get("filename") or "" if kept_prior else "",
        gap_days=0,
        replaced=merge_mode == "replace" or sample or not prior_txns,
        transactions=stored_txns,
    )
    return (
        tax_lots,
        transactions,
        realized_events,
        book,
        _private_rows_to_save(
            book,
            user_id=user_id,
            sample=sample,
            merge_mode=merge_mode,
            lookup=lookup,
        ),
        lookup,
    )


@app.post(
    "/api/portfolio/analyze",
    response_model=PortfolioAnalysis,
    responses={
        400: {"description": "Invalid user ID format or unparseable CSV"},
        413: {"description": "Guest CSV exceeds size limit"},
        429: {"description": "Guest analyze quota exceeded"},
    },
)
async def analyze_portfolio(
    request: Request,
    file: Annotated[UploadFile, File()],
    supplemental_1099: Annotated[Optional[UploadFile], File()] = None,
    filing_status: Annotated[Optional[str], Query()] = "single",
    estimated_income: Annotated[Optional[str], Query()] = None,
    tax_year: Annotated[Optional[str], Query()] = None,
    merge_mode: Annotated[Optional[str], Query()] = "auto",
    extra_files: Annotated[list[UploadFile] | None, File()] = None,
    account_labels: Annotated[list[str] | None, Form()] = None,
    account_1099s: Annotated[list[UploadFile] | None, File()] = None,
    account_1099_labels: Annotated[list[str] | None, Form()] = None,
    user_id: Annotated[str, Depends(get_optional_user)] = "",
):
    """
    Full portfolio analysis with tax-loss harvesting suggestions.

    Accepts a CSV file (Robinhood transaction history or simplified format),
    fetches live prices, runs tax engine, detects wash sales, and generates
    AI-powered harvesting suggestions.

    Authentication is optional. With a valid Supabase JWT the analysis is saved
    to the user's history. Guests still get a full analysis; it is not persisted.
    Guest uploads are size-capped and rate-limited.

    DISCLAIMER: For educational/simulation purposes only — not financial or tax advice.
    """
    # Validate user_id format if provided
    validate_user_id(user_id)

    guest = not user_id

    contents = await _read_csv_upload(file, guest=guest)
    named_extras = [
        extra
        for extra in (extra_files or [])
        if extra and (extra.filename or "").strip()
    ]
    # Reject before reading the surplus bodies. One guest POST must not
    # materialize more than the export cap in this process.
    if 1 + len(named_extras) > _MAX_ACCOUNT_EXPORTS:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Add at most 6 Robinhood CSV exports in one analysis.",
                "errors": [],
            },
        )
    uploads: list[bytes] = [contents]
    for extra in named_extras:
        extra_bytes = await _read_csv_upload(extra, guest=guest)
        if not extra_bytes:
            continue
        uploads.append(extra_bytes)
    labels = _account_labels_for_uploads(len(uploads), _form_str_list(account_labels))
    labeled_parts = None
    if labels is not None:
        labeled_parts = list(zip(uploads, labels, strict=True))
    account_1099_parts = await _read_account_1099s(account_1099s, account_1099_labels)
    # One decision for the guest exemption and for sample treatment.
    trusted_sample = await _request_is_in_app_sample(
        contents,
        supplemental_1099,
        labeled_parts,
        account_1099_parts,
    )
    # Try the sample is a public fixture. It must not spend a guest's allowance.
    if guest and not trusted_sample:
        _enforce_guest_analyze_quota(request)
    try:
        return await _run_portfolio_analysis(
            contents,
            filename=file.filename or "upload.csv",
            supplemental_1099=supplemental_1099,
            filing_status=filing_status,
            estimated_income=estimated_income,
            tax_year=tax_year,
            user_id=user_id,
            merge_mode=merge_mode,
            labeled_parts=labeled_parts,
            account_1099_parts=account_1099_parts,
            trusted_sample=trusted_sample,
        )
    except AnalysisSchemaError as exc:
        logger.error("Cannot save portfolio analysis history: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Portfolio analysis failed")
        raise HTTPException(
            status_code=500,
            detail={
                "message": "Analysis failed while processing the CSV. Please try again.",
                "errors": [str(exc)],
            },
        ) from exc


async def _run_portfolio_analysis(
    contents: bytes,
    *,
    filename: str,
    supplemental_1099: Optional[UploadFile],
    filing_status: Optional[str],
    estimated_income: object,
    tax_year: object,
    user_id: str,
    merge_mode: object = "auto",
    labeled_parts: list[tuple[bytes, str | None]] | None = None,
    account_1099_parts: list[tuple[bytes, str, str]] | None = None,
    trusted_sample: bool,
) -> PortfolioAnalysis:
    """Parse the CSV and run tax, wash-sale, and harvesting analysis."""
    if labeled_parts:
        decoded = [
            (_decode_csv_upload(raw), label) for raw, label in labeled_parts
        ]
        tax_lots, transactions, parse_errors, realized_events = parse_labeled_exports(
            decoded
        )
    else:
        csv_text = _decode_csv_upload(contents)
        tax_lots, transactions, parse_errors, realized_events = parse_csv(csv_text)

    if not tax_lots and not transactions:
        raise HTTPException(
            status_code=400,
            detail={
                "message": "Could not parse any positions from the CSV file.",
                "errors": parse_errors,
            },
        )

    (
        tax_lots,
        transactions,
        realized_events,
        activity_book,
        private_rows,
        activity_lookup,
    ) = _resolve_activity_book(
        user_id=user_id,
        filename=filename,
        merge_mode=_normalize_merge_mode(merge_mode),
        transactions=transactions,
        parse_errors=parse_errors,
        tax_lots=tax_lots,
        realized_events=realized_events,
        csv_bytes=contents,
    )

    tax_profile = _tax_profile_from_query(filing_status, estimated_income, tax_year)

    all_warnings = list(parse_errors)
    supplemental_1099_summary, supplemental_1099_warnings, _ = (
        await _maybe_parse_supplemental_1099(
            supplemental_1099,
            {lot.symbol for lot in tax_lots},
            tax_profile.tax_year or 2026,
        )
    )
    all_warnings.extend(supplemental_1099_warnings)
    labeled_1099s: dict[str, Supplemental1099Summary] = {}
    for data, pdf_name, label in account_1099_parts or []:
        summary, warning = _summary_from_pdf_bytes(
            data,
            pdf_name,
            {lot.symbol for lot in tax_lots},
            tax_profile.tax_year or 2026,
            label,
        )
        if warning:
            all_warnings.append(warning)
        if summary is not None:
            labeled_1099s[label] = summary

    csv_as_of = _csv_price_as_of(transactions, tax_lots)
    price_quotes: list[Quote] = []
    tax_lots = _apply_live_prices_to_tax_lots(
        tax_lots,
        all_warnings,
        allow_network=not trusted_sample,
        fixture_prices=SAMPLE_FIXTURE_PRICES if trusted_sample else None,
        csv_as_of=csv_as_of,
        price_quotes=price_quotes,
    )

    tax_lots = compute_lot_metrics(tax_lots)

    # Detect wash sales from transaction history
    wash_sale_flags = (
        detect_wash_sales(transactions, tax_year=tax_profile.tax_year)
        if transactions
        else []
    )
    if wash_sale_flags:
        tax_lots = adjust_lots_for_wash_sales(tax_lots, wash_sale_flags)

    tax_lots, residual_warnings = suppress_fractional_residual_positions(
        tax_lots,
        transactions,
    )
    all_warnings.extend(residual_warnings)

    suggestion_tax_lots, suggestion_filter_warnings = _filter_suggestion_tax_lots(
        tax_lots,
        transactions,
    )
    all_warnings.extend(suggestion_filter_warnings)

    if trusted_sample:
        ai_suggestions = None
    else:
        ai_suggestions, all_warnings = _process_ai_suggestions(
            suggestion_tax_lots,
            all_warnings,
        )

    suggestions = generate_suggestions(
        tax_lots=suggestion_tax_lots,
        transactions=transactions,
        tax_profile=tax_profile,
        ai_suggestions=ai_suggestions,
    )
    harvest_checks = build_harvest_checks(
        tax_lots,
        transactions,
        as_of=harvest_as_of(trusted_sample),
        wash_flags=wash_sale_flags,
    )

    positions = aggregate_positions(tax_lots)
    manual_review_notes = _build_manual_review_notes_by_symbol(transactions)
    _apply_manual_review_flags(positions, suggestions, manual_review_notes)
    price_basis = _stamp_price_provenance(
        tax_lots,
        positions,
        suggestions,
        price_quotes,
        csv_as_of,
    )
    summary = build_portfolio_summary(positions, suggestions, wash_sale_flags)

    # Compute realized gain/loss breakdown for the requested tax year
    summary.realized_summary = _compute_realized_summary(
        realized_events, tax_profile.tax_year
    )
    if activity_book:
        summary.activity_first_date = activity_book.first_activity_date
        summary.activity_last_date = activity_book.last_activity_date
        summary.activity_transaction_count = activity_book.transaction_count

    year = tax_profile.tax_year or 2026
    book_labels = _merged_book_labels(
        [label for _raw, label in labeled_parts] if labeled_parts else [],
        transactions,
    )
    taxable_labels = [
        label for label in book_labels if not is_ira_account(label)
    ]
    assigned = (
        _per_account_1099s(
            taxable_labels,
            supplemental_1099_summary,
            labeled_1099s,
            realized_events,
            year,
            tax_profile.tax_year,
        )
        if taxable_labels
        else None
    )
    if assigned is None:
        covered = _covered_1099_labels(labeled_1099s, year)
        covered_summaries = [
            labeled_1099s[label] for label in taxable_labels if label in covered
        ]
    else:
        covered = {label for label in taxable_labels if label in assigned}
        covered_summaries = [
            assigned[label] for label in taxable_labels if label in covered
        ]
    missing_1099 = any(label not in covered for label in taxable_labels)
    partial = bool(covered) and missing_1099 and (
        assigned is not None or supplemental_1099_summary is None
    )
    lot_match_report = None
    if partial:
        # A 1099 for some taxable accounts is not the whole book. Sales on
        # the accounts without one stay not_compared, not missing from Form 8949.
        covered_summary = _merged_same_year_1099(covered_summaries, year)
        covered_events = _rows_for_accounts(realized_events, covered)
        covered_report = _lot_match_for_summary(
            covered_summary,
            covered_events,
            tax_profile.tax_year,
            all_warnings,
        )
        lot_match_report = covered_report
        covered_chains = build_wash_sale_chains(
            transactions=_rows_for_accounts(transactions, covered),
            wash_sale_flags=_rows_for_accounts(wash_sale_flags, covered),
            realized_events=covered_events,
            tax_lots=_rows_for_accounts(tax_lots, covered),
            supplemental=covered_summary,
            lot_match_report=covered_report,
            tax_year=tax_profile.tax_year,
        )
        other_labels = {
            (getattr(row, "account_label", None) or "")
            for row in (
                *transactions,
                *realized_events,
                *wash_sale_flags,
                *tax_lots,
            )
        } - covered
        other_chains = build_wash_sale_chains(
            transactions=_rows_for_accounts(transactions, other_labels),
            wash_sale_flags=_rows_for_accounts(wash_sale_flags, other_labels),
            realized_events=_rows_for_accounts(realized_events, other_labels),
            tax_lots=_rows_for_accounts(tax_lots, other_labels),
            supplemental=None,
            lot_match_report=None,
            tax_year=tax_profile.tax_year,
        )
        wash_sale_chains = _unique_chain_ids(covered_chains + other_chains)
    else:
        if assigned is None:
            chain_summary = supplemental_1099_summary or _merged_same_year_1099(
                list(labeled_1099s.values()),
                year,
            )
        else:
            # Labeled PDFs stay on their own accounts. The single PDF is
            # included only when it was mapped onto an account that had none.
            # When nothing maps, a same-year single 1099 still covers the book.
            chain_summary = _merged_same_year_1099(covered_summaries, year)
            if (
                chain_summary is None
                and supplemental_1099_summary is not None
                and supplemental_1099_summary.tax_year == year
            ):
                chain_summary = supplemental_1099_summary
        lot_match_report = _lot_match_for_summary(
            chain_summary,
            realized_events,
            tax_profile.tax_year,
            all_warnings,
        )
        wash_sale_chains = build_wash_sale_chains(
            transactions=transactions,
            wash_sale_flags=wash_sale_flags,
            realized_events=realized_events,
            tax_lots=tax_lots,
            supplemental=chain_summary,
            lot_match_report=lot_match_report,
            tax_year=tax_profile.tax_year,
        )
    wash_sale_chains = stamp_chain_accounts(wash_sale_chains, transactions)
    cross_account_chains = build_cross_account_chains(
        transactions,
        wash_sale_flags,
        tax_year=tax_profile.tax_year,
    )
    if cross_account_chains:
        wash_sale_chains = list(wash_sale_chains) + cross_account_chains
    wash_sale_chains, code_w_count = annotate_code_w(wash_sale_chains)
    account_reconciles = build_account_reconciles(
        book_labels,
        realized_events,
        wash_sale_flags,
        tax_profile.tax_year or 2026,
        supplemental_1099_summary,
        labeled_1099s,
        lot_match_report,
        assigned_1099s=assigned,
    )

    stored_1099 = _stored_1099_summary(
        supplemental_1099_summary,
        labeled_1099s,
        taxable_labels,
        year,
    )
    cost_basis_check = build_cost_basis_check(
        transactions=transactions,
        realized_events=realized_events,
        supplemental=stored_1099 or supplemental_1099_summary,
        tax_year=tax_profile.tax_year or 2026,
        wash_flags=wash_sale_flags,
        wash_chains=wash_sale_chains,
    )

    analysis_id = str(uuid.uuid4())
    result = PortfolioAnalysis(
        positions=positions,
        tax_lots=tax_lots,
        suggestions=suggestions,
        wash_sale_flags=wash_sale_flags,
        wash_sale_chains=wash_sale_chains,
        cross_account_wash_count=len(cross_account_chains),
        account_reconciles=account_reconciles,
        code_w_count=code_w_count,
        harvest_checks=harvest_checks,
        summary=summary,
        tax_profile=tax_profile,
        supplemental_1099=stored_1099,
        lot_match_report=lot_match_report,
        cost_basis_check=cost_basis_check,
        analysis_id=analysis_id,
        activity_book=activity_book,
        warnings=_summarize_warnings(all_warnings),
        price_basis=price_basis,
    )
    result = _apply_packet_year_grant(result, user_id)
    wrote_private_book = False
    if private_rows is not None:
        saved_book = upsert_activity_book(
            user_id, analysis_id, filename, private_rows
        )
        if saved_book is None:
            logger.error(
                "Private activity book was not saved for analysis %s",
                analysis_id,
            )
            result = _activity_book_not_saved(result)
        else:
            wrote_private_book = True
    keep_lot_rows = trusted_sample
    if keep_lot_rows:
        result = result.model_copy(update={"sample_run": True})
    # Sample stays on keep_lot_rows. A real run uses the year receipt only
    # while SEASON_UNLOCK is on. Flag off leaves filing_detail None.
    filing_detail = None
    if not trusted_sample:
        tax_year = result.tax_profile.tax_year if result.tax_profile else None
        filing_detail = season_filing_detail_open(user_id, tax_year)
    full_dump = (
        result.model_dump(mode="json")
        if hasattr(result, "model_dump")
        else dict(result)
    )
    remember_analysis(analysis_id, user_id, full_dump)
    _remember_cost_basis_record(
        analysis_id,
        full_dump.get("cost_basis_check"),
        sample_run=bool(full_dump.get("sample_run")),
        tax_year=(
            (full_dump.get("tax_profile") or {}).get("tax_year")
            if isinstance(full_dump.get("tax_profile"), dict)
            else None
        ),
    )
    # Signed-in analyses attach chains on the durable snapshot below.
    # A guest keeps them on the in-memory payload so sign-in can persist
    # them. The paid PDF prints the wash-chain section from that key.
    durable_chains = full_dump.get("wash_sale_chains") or []
    durable_harvest_checks = full_dump.get("harvest_checks") or []
    public_result = _public_analysis(
        result,
        keep_lot_rows=keep_lot_rows,
        filing_detail=filing_detail,
    )

    # History is always redacted. Lot rows stay in PACKET_STORE and the paid
    # snapshot. Grant flags and wash chains are patched on only after that
    # snapshot commits, so a failed snapshot cannot leave chains in history.
    year_grant = bool(result.packet_unlocked and result.packet_session_id)
    history_result = _public_analysis(
        result.model_copy(update={"packet_unlocked": False, "packet_session_id": None}),
        keep_lot_rows=keep_lot_rows,
        keep_wash_chains=keep_lot_rows and not year_grant,
        keep_harvest_detail=bool(keep_lot_rows) or filing_detail is True,
    )
    history_summary = summary
    sample_upload = is_sample_csv_filename(filename) or is_trusted_sample_csv_bytes(
        contents
    )
    if _stored_history_hides_trade_counts(
        wrote_private_book=wrote_private_book,
        private_rows=private_rows,
        lookup=activity_lookup,
        sample=sample_upload,
    ):
        history_result, history_summary = _history_models_without_trade_counts(
            history_result,
            summary,
        )
    history_saved = _save_history_best_effort(
        user_id, filename, history_summary, history_result
    )
    if result.packet_unlocked and result.packet_session_id and not history_saved:
        # Paid documents must remain attached to a deletable history row.
        forget_packet_payload(result.analysis_id, user_id)
        result = result.model_copy(
            update={"packet_unlocked": False, "packet_session_id": None}
        )
        public_result = _public_analysis(
            result,
            keep_lot_rows=keep_lot_rows,
            filing_detail=filing_detail,
        )
        return public_result
    if user_id and not (result.packet_unlocked and result.packet_session_id):
        packet_payload = get_payload(result.analysis_id)
        tax_year = _packet_result_tax_year(packet_payload)
        if packet_payload and tax_year is not None:
            try:
                saved_unpaid = save_packet_snapshot(
                    result.analysis_id,
                    user_id,
                    tax_year,
                    _snapshot_payload_with_cost_basis(
                        result.analysis_id,
                        snapshot_payload_with_wash_sale_chains(
                            packet_payload,
                            durable_chains,
                            durable_harvest_checks,
                        ),
                    ),
                )
            except PacketSnapshotYearConflict:
                # A paid row for another year stays put. Analyze does not re-year it.
                saved_unpaid = None
            if not saved_unpaid:
                logger.warning(
                    "Could not persist unpaid packet snapshot for analysis %s",
                    result.analysis_id,
                )
    if result.packet_unlocked and result.packet_session_id:
        packet_payload = get_payload(result.analysis_id)
        tax_year = _packet_result_tax_year(packet_payload)
        snapshot_saved = False
        if packet_payload and tax_year is not None:
            try:
                snapshot_saved = bool(
                    save_packet_snapshot(
                        result.analysis_id,
                        user_id,
                        tax_year,
                        _snapshot_payload_with_cost_basis(
                            result.analysis_id,
                            snapshot_payload_with_wash_sale_chains(
                                packet_payload,
                                durable_chains,
                                durable_harvest_checks,
                            ),
                        ),
                        session_id=result.packet_session_id,
                        paid=True,
                    )
                )
            except PacketSnapshotYearConflict:
                snapshot_saved = False
        if snapshot_saved:
            mark_paid(
                result.analysis_id,
                result.packet_session_id,
                user_id=user_id,
            )
            if history_saved:
                patched = patch_analysis_result(
                    result.analysis_id,
                    user_id,
                    {
                        "packet_unlocked": True,
                        "packet_session_id": result.packet_session_id,
                        "wash_sale_chains": list(durable_chains),
                    },
                )
                if patched is not True:
                    logger.warning(
                        "Paid packet snapshot for %s has no history flag update",
                        result.analysis_id,
                    )
            return public_result
        if history_saved:
            # The row was written chain-free. Rewrite anyway so a chain that
            # landed before this failed commit cannot stay in history JSON.
            cleared = _public_analysis(
                history_result,
                keep_lot_rows=keep_lot_rows,
                keep_wash_chains=False,
                keep_harvest_detail=bool(keep_lot_rows) or filing_detail is True,
            )
            cleared_dump = (
                cleared.model_dump(mode="json")
                if hasattr(cleared, "model_dump")
                else dict(cleared)
            )
            cleared_chains = cleared_dump.get("wash_sale_chains")
            patch_analysis_result(
                result.analysis_id,
                user_id,
                {
                    "packet_unlocked": False,
                    "packet_session_id": None,
                    "wash_sale_chains": (
                        cleared_chains if isinstance(cleared_chains, list) else []
                    ),
                },
            )
        result = result.model_copy(
            update={"packet_unlocked": False, "packet_session_id": None}
        )
        public_result = _public_analysis(
            result,
            keep_lot_rows=keep_lot_rows,
            filing_detail=filing_detail,
        )

    return public_result


@app.post(
    "/api/portfolio/history",
    responses={
        401: {"description": "Authentication required"},
        503: {"description": "Could not save analysis history"},
    },
)
async def persist_portfolio_history(
    body: PersistGuestAnalysisBody,
    user_id: Annotated[str, Depends(get_current_user)],
):
    """Save a guest (or restored) analysis into the signed-in user's history."""
    validate_user_id(user_id)
    analysis = dict(body.analysis or {})
    # This endpoint stores browser-restored guest results. Never trust payment
    # state supplied by the client; only verified server paths may set it.
    analysis.pop("packet_unlocked", None)
    analysis.pop("packet_session_id", None)
    raw_analysis_id = analysis.get("analysis_id")
    # A present non-string id is not a missing id and must not be stringified
    # or replaced with a generated UUID.
    if raw_analysis_id is not None and not isinstance(raw_analysis_id, str):
        raise HTTPException(status_code=400, detail="analysis_id is required")
    analysis_id = (
        _canonical_analysis_id(raw_analysis_id)
        if isinstance(raw_analysis_id, str)
        else None
    ) or ""
    if _is_conflict_analysis_id(analysis_id):
        raise HTTPException(status_code=400, detail="analysis_id is reserved")
    if analysis_id:
        analysis["analysis_id"] = analysis_id
    guest_packet_payload = claimable_guest_packet_payload(
        analysis_id,
        user_id,
        analysis,
    )
    summary = analysis.get("summary") if isinstance(analysis.get("summary"), dict) else {}
    filename = Path(body.filename or "guest-run.csv").name.strip() or "guest-run.csv"
    if analysis_id:
        existing_history, lookup_succeeded = lookup_analysis_for_entitlement(
            analysis_id,
            user_id,
        )
        if not lookup_succeeded:
            raise HTTPException(
                status_code=503,
                detail="Could not check whether this analysis is already saved. Please retry.",
            )
    else:
        existing_history = None
    if existing_history and not guest_packet_payload:
        durable_snapshot, snapshot_lookup_succeeded = get_packet_snapshot(
            analysis_id,
            user_id,
        )
        if not snapshot_lookup_succeeded:
            raise HTTPException(
                status_code=503,
                detail="Could not restore this analysis snapshot. Please retry.",
            )
        if durable_snapshot and isinstance(durable_snapshot.get("packet_payload"), dict):
            return existing_history
        raise HTTPException(
            status_code=503,
            detail="This saved analysis is missing its private packet data. Please re-run the analysis.",
        )
    newly_inserted = False
    if existing_history:
        saved = existing_history
    else:
        try:
            stored_summary, stored_analysis = clear_unconfirmed_history_counts(
                summary,
                _redacted_stored_analysis(analysis),
            )
            saved = save_analysis_history(
                user_id=user_id,
                filename=filename[:255],
                summary=stored_summary,
                result_data=stored_analysis,
            )
        except HistoryInsertConflict:
            saved = None
            if analysis_id:
                raced, race_ok = lookup_analysis_for_entitlement(analysis_id, user_id)
                if not race_ok:
                    raise HTTPException(
                        status_code=503,
                        detail="Could not check whether this analysis is already saved. Please retry.",
                    )
                saved = raced
        else:
            newly_inserted = bool(saved)
    if not saved:
        raise HTTPException(
            status_code=503,
            detail="Could not save analysis history",
        )
    if guest_packet_payload:
        tax_year = _packet_result_tax_year(guest_packet_payload)
        saved_snapshot = None
        year_conflict = False
        if tax_year is not None:
            try:
                saved_snapshot = save_packet_snapshot(
                    analysis_id,
                    user_id,
                    tax_year,
                    _snapshot_payload_with_cost_basis(
                        analysis_id,
                        guest_packet_payload,
                    ),
                )
            except PacketSnapshotYearConflict:
                year_conflict = True
        if year_conflict:
            if newly_inserted:
                _rollback_inserted_history(saved, user_id)
            raise HTTPException(
                status_code=409,
                detail=(
                    "This analysis already has a paid packet for another tax year. "
                    "Start a new analysis for the year you want to save."
                ),
            )
        if tax_year is None or not saved_snapshot:
            if newly_inserted:
                _rollback_inserted_history(saved, user_id)
            raise HTTPException(
                status_code=503,
                detail="Could not securely save this analysis. Please retry.",
            )
        # Claim the already-validated server snapshot only after its durable,
        # owner-scoped copy has been saved successfully. Ownership moves only
        # because claimable_guest_packet_payload matched exactly.
        if not adopt_guest_packet(analysis_id, user_id, guest_packet_payload):
            raise HTTPException(
                status_code=503,
                detail="Could not securely save this analysis. Please retry.",
            )
        upsert_packet_payload(analysis_id, user_id, guest_packet_payload)
    return saved


@app.get(
    "/api/portfolio/history",
    responses={500: {"description": "Database connection failed"}},
)
async def get_portfolio_history(
    user_id: Annotated[str, Depends(get_current_user)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
):
    """
    Retrieve authenticated user's past portfolio analyses, newest first.

    Returns summary metadata (filename, date, positions count, market value)
    without the full position data (which is processed in-memory only).

    **Authentication Required**: Must provide valid Supabase JWT token.
    **Security**: user_id is extracted from the verified JWT; the query filters
    by user_id so users can only access their own analyses.
    """
    # Use service role client — security is enforced at the app level:
    # user_id comes from the verified JWT, and the query filters by user_id.
    db_client = get_supabase()

    if not db_client:
        raise HTTPException(
            status_code=500,
            detail="Database connection failed"
        )

    history = get_analysis_history(user_id, limit, client=db_client)
    return history


@app.get(
    "/api/portfolio/analysis/{analysis_id}",
    responses={
        404: {"description": "Analysis not found"},
        500: {"description": "Database connection failed"},
    },
)
async def get_portfolio_analysis(
    analysis_id: str,
    user_id: Annotated[str, Depends(get_current_user)],
):
    """
    Retrieve a single past portfolio analysis by ID, including the full result.

    Used when a user clicks a history item to reload that report.
    ``get_analysis_by_id`` resolves portfolio_analyses.id, then the embedded
    result.analysis_id, then portfolio_analysis_id_aliases. A missing alias
    table is a miss.

    **Authentication Required**: Must provide valid Supabase JWT token.
    **Security**: user_id is extracted from the verified JWT. The query filters
    by both analysis_id and user_id so users can only access their own analyses.
    """
    analysis_id = _require_canonical_analysis_id(analysis_id)
    # Use service role client — security enforced at app level via user_id filter.
    db_client = get_supabase()

    if not db_client:
        raise HTTPException(
            status_code=500,
            detail="Database connection failed"
        )

    record = get_analysis_by_id(analysis_id, user_id, client=db_client)
    if not record:
        raise HTTPException(status_code=404, detail="Analysis not found")
    # Enforce ownership (redundant with RLS, but good defense-in-depth)
    enforce_ownership(user_id, record.get("user_id", ""))
    if isinstance(record.get("result"), dict):
        result = strip_book_transactions_dict(record["result"])
        check = result.get("cost_basis_check")
        sample = bool(result.get("sample_run"))
        tax_year = (result.get("tax_profile") or {}).get("tax_year")
        stored_id = str(result.get("analysis_id") or analysis_id)
        paid = sample or is_packet_paid(stored_id, user_id) or (
            tax_year is not None and _user_paid_for_tax_year(user_id, int(tax_year))
        )
        if isinstance(check, dict) and not paid:
            try:
                parsed = CostBasisCheck.model_validate(check)
            except Exception:
                parsed = None
            if parsed is not None:
                redacted = redact_cost_basis_check(parsed)
                result = {
                    **result,
                    "cost_basis_check": redacted.model_dump(mode="json")
                    if redacted is not None
                    else None,
                }
        record = {
            **record,
            "result": result,
        }
    return record


def _lot_report_has_row_dicts(report: Any) -> bool:
    if not isinstance(report, dict):
        return False
    for key in ("matched", "gap", "unmatched"):
        rows = report.get(key) or []
        if isinstance(rows, list) and any(isinstance(row, dict) for row in rows):
            return True
    return False


def _season_filing_chains(analysis_id: str, user_id: str) -> dict[str, Any]:
    """Lots and chains for a season receipt, including an unpaid snapshot.

    SEASON_UNLOCK is on. Ownership is the snapshot row. has_season_unlock
    replaces the paid-download check. Flag-off callers never reach this.
    """
    rows, lookup_ok = list_packet_snapshots_for_identity(analysis_id, user_id)
    if not lookup_ok:
        _packet_download_entitlement_unavailable()
    row = next((item for item in rows if isinstance(item, dict)), None)
    if row is None:
        raise HTTPException(
            status_code=403,
            detail="Wash-sale chains are available after the year-close packet is paid.",
        )
    try:
        tax_year = int(row.get("tax_year"))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=403,
            detail="Wash-sale chains are available after the year-close packet is paid.",
        ) from None
    unlocked, unlock_ok = has_season_unlock(user_id, tax_year)
    if not unlock_ok:
        raise HTTPException(
            status_code=503,
            detail="Could not verify existing packet access. Please retry.",
        )
    if not unlocked:
        raise HTTPException(
            status_code=403,
            detail="Wash-sale chains are available after the year-close packet is paid.",
        )
    snapshot, snapshot_ok = get_packet_snapshot(
        analysis_id,
        user_id,
        tax_year=tax_year,
    )
    if not snapshot_ok or not isinstance(snapshot, dict):
        _packet_download_entitlement_unavailable()
    payload = snapshot.get("packet_payload")
    chains, hint = wash_sale_chains_from_snapshot_payload(payload)
    body: dict[str, Any] = {"wash_sale_chains": chains}
    stored_checks = harvest_checks_from_snapshot_payload(payload)
    if stored_checks:
        body["harvest_checks"] = stored_checks
    if hint:
        body["hint"] = hint
    if isinstance(payload, dict):
        report = payload.get("lot_match_report")
        if _lot_report_has_row_dicts(report):
            body["lot_match_report"] = report
    return body


@app.get(
    "/api/portfolio/analysis/{analysis_id}/wash-sale-chains",
    responses={
        403: {"description": "Year-close packet is not paid"},
    },
)
async def get_wash_sale_chains(
    analysis_id: str,
    user_id: Annotated[str, Depends(get_current_user)],
):
    """Return display wash-sale chains from the owned paid packet snapshot.

    History JSON stays redacted. This read does not rebuild tax figures.
    Process memory is not the source. A snapshot saved before chains were
    stored returns an empty list and a re-analyze hint.

    While SEASON_UNLOCK is on, a year receipt returns chains and lot rows
    from the owned snapshot even when that snapshot is unpaid.
    """
    analysis_id = _require_canonical_analysis_id(analysis_id)
    if season_unlock_enabled():
        return _season_filing_chains(analysis_id, user_id)
    rows, lookup_ok = list_packet_snapshots_for_identity(analysis_id, user_id)
    if not lookup_ok:
        _packet_download_entitlement_unavailable()
    paid = next(
        (
            row
            for row in rows
            if isinstance(row, dict) and row.get("paid_at")
        ),
        None,
    )
    if paid is None:
        raise HTTPException(
            status_code=403,
            detail="Wash-sale chains are available after the year-close packet is paid.",
        )
    try:
        tax_year = int(paid.get("tax_year"))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=403,
            detail="Wash-sale chains are available after the year-close packet is paid.",
        )
    # Same ownership and entitlement gate as the packet download. This does
    # not grant, unlock, or retrieve Checkout.
    _authorize_packet_download_identity(analysis_id, None, user_id)
    _authorized_packet_download(
        analysis_id,
        None,
        user_id,
        tax_year=tax_year,
    )
    snapshot, snapshot_ok = get_packet_snapshot(
        analysis_id,
        user_id,
        tax_year=tax_year,
    )
    if not snapshot_ok or not isinstance(snapshot, dict):
        _packet_download_entitlement_unavailable()
    chains, hint = wash_sale_chains_from_snapshot_payload(
        snapshot.get("packet_payload")
    )
    body: dict[str, Any] = {"wash_sale_chains": chains}
    if hint:
        body["hint"] = hint
    return body


class CostBasisCorrectionRequest(BaseModel):
    row_id: str
    kind: str
    total_basis: Optional[str] = None
    date_acquired: Optional[str] = None


def _payload_tax_year(payload: dict | None) -> Optional[int]:
    if not isinstance(payload, dict):
        return None
    raw = payload.get("analysis_tax_year")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _user_paid_for_tax_year(user_id: str, tax_year: int) -> bool:
    if not user_id or tax_year is None:
        return False
    if season_unlock_enabled():
        unlocked, lookup_ok = has_season_unlock(user_id, int(tax_year))
        return bool(lookup_ok and unlocked)
    session_id, grant_ok = lookup_packet_grant_for_tax_year(user_id, int(tax_year))
    if grant_ok and session_id:
        return True
    row, lookup_ok = lookup_packet_entitlement_for_tax_year(user_id, int(tax_year))
    return bool(lookup_ok and isinstance(row, dict) and row.get("packet_session_id"))


def _check_from_payload(payload: dict | None) -> Optional[CostBasisCheck]:
    if not isinstance(payload, dict):
        return None
    raw = payload.get("cost_basis_check")
    if not isinstance(raw, dict):
        return None
    try:
        return CostBasisCheck.model_validate(raw)
    except Exception:
        return None


def _snapshot_payload_with_cost_basis(analysis_id: str, payload: dict) -> dict:
    merged = dict(payload)
    rec = PACKET_STORE.get(analysis_id)
    if isinstance(rec, dict) and isinstance(rec.get("cost_basis_check"), dict):
        merged["cost_basis_check"] = rec.get("cost_basis_check")
    return merged


def _remember_cost_basis_record(
    analysis_id: str,
    check: Any,
    *,
    sample_run: bool,
    tax_year: Any,
) -> None:
    rec = PACKET_STORE.get(analysis_id)
    if not isinstance(rec, dict) or not isinstance(check, dict):
        return
    rec["cost_basis_check"] = check
    rec["sample_run"] = sample_run
    rec["analysis_tax_year"] = tax_year


def _cost_basis_access_payload(analysis_id: str, record: dict | None) -> dict:
    payload = get_payload(analysis_id) or {}
    access = dict(payload) if isinstance(payload, dict) else {}
    if isinstance(record, dict):
        if record.get("sample_run") is not None:
            access["sample_run"] = bool(record.get("sample_run"))
        if record.get("analysis_tax_year") is not None:
            access["analysis_tax_year"] = record.get("analysis_tax_year")
        if isinstance(record.get("cost_basis_check"), dict):
            access["cost_basis_check"] = record.get("cost_basis_check")
    return access


def _load_cost_basis_payload(analysis_id: str, user_id: str) -> tuple[dict, CostBasisCheck]:
    if not packet_store_belongs_to_user(analysis_id, user_id):
        raise HTTPException(status_code=404, detail="Analysis not found")
    record = PACKET_STORE.get(analysis_id)
    if isinstance(record, dict):
        check = _check_from_payload({"cost_basis_check": record.get("cost_basis_check")})
        if check is not None:
            return _cost_basis_access_payload(analysis_id, record), check
    if user_id:
        history = get_analysis_by_id(analysis_id, user_id)
        result = history.get("result") if isinstance(history, dict) else None
        history_payload = None
        history_check = None
        if isinstance(result, dict):
            history_check = _check_from_payload(result)
            if history_check is not None:
                history_payload = {
                    "analysis_id": analysis_id,
                    "analysis_tax_year": (result.get("tax_profile") or {}).get("tax_year"),
                    "sample_run": bool(result.get("sample_run")),
                    "cost_basis_check": result.get("cost_basis_check"),
                }
        if (
            history_payload is not None
            and history_check is not None
            and history_check.rows
        ):
            return history_payload, history_check
        rows, lookup_ok = list_packet_snapshots_for_identity(analysis_id, user_id)
        if lookup_ok:
            for row in rows:
                snap = row.get("packet_payload") if isinstance(row, dict) else None
                check = _check_from_payload(snap if isinstance(snap, dict) else None)
                if check is not None and isinstance(snap, dict) and check.rows:
                    return snap, check
        if history_payload is not None and history_check is not None:
            return history_payload, history_check
    raise HTTPException(status_code=404, detail="Analysis not found")


def _authorize_cost_basis_detail(
    analysis_id: str,
    user_id: str,
    payload: dict,
    check: CostBasisCheck,
) -> None:
    if not packet_store_belongs_to_user(analysis_id, user_id):
        raise HTTPException(status_code=404, detail="Analysis not found")
    sample = bool(payload.get("sample_run"))
    if sample:
        return
    if not user_id:
        raise HTTPException(status_code=401, detail="Sign in to open this cost basis check.")
    if PACKET_STORE.get(analysis_id) is None:
        record = get_analysis_by_id(analysis_id, user_id) if user_id else None
        if not record:
            raise HTTPException(status_code=404, detail="Analysis not found")
    tax_year = _payload_tax_year(payload)
    if tax_year is None:
        raise HTTPException(status_code=403, detail="Cost basis detail is locked.")
    if not (
        is_packet_paid(analysis_id, user_id)
        or _user_paid_for_tax_year(user_id, tax_year)
    ):
        raise HTTPException(status_code=403, detail="Cost basis detail is locked.")
    if not check.rows and check.flagged_count:
        raise HTTPException(
            status_code=403,
            detail="Re-analyze to see the cost basis check",
        )


def _store_cost_basis_check(analysis_id: str, user_id: str, check: CostBasisCheck) -> None:
    dumped = check.model_dump(mode="json")
    rec = PACKET_STORE.get(analysis_id)
    if isinstance(rec, dict) and packet_store_belongs_to_user(analysis_id, user_id):
        rec["cost_basis_check"] = dumped
    if not user_id:
        return
    patch_analysis_result(
        analysis_id,
        user_id,
        {"cost_basis_check": dumped},
    )
    rows, lookup_ok = list_packet_snapshots_for_identity(analysis_id, user_id)
    if not lookup_ok:
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        snap = row.get("packet_payload")
        if not isinstance(snap, dict):
            continue
        updated = dict(snap)
        updated["cost_basis_check"] = dumped
        try:
            tax_year = int(row.get("tax_year"))
        except (TypeError, ValueError):
            continue
        try:
            save_packet_snapshot(
                analysis_id,
                user_id,
                tax_year,
                updated,
                session_id=row.get("packet_session_id"),
                paid=bool(row.get("paid_at")),
            )
        except PacketSnapshotYearConflict:
            logger.warning(
                "Cost basis correction was not written to a snapshot for another tax year on %s",
                analysis_id,
            )


@app.get("/api/portfolio/analysis/{analysis_id}/cost-basis-check")
async def get_cost_basis_check(
    analysis_id: str,
    user_id: Annotated[str, Depends(get_optional_user)] = "",
):
    analysis_id = _require_canonical_analysis_id(analysis_id)
    payload, check = _load_cost_basis_payload(analysis_id, user_id)
    _authorize_cost_basis_detail(analysis_id, user_id, payload, check)
    if not check.rows and check.reanalyze_hint:
        return {"cost_basis_check": missing_cost_basis_check().model_dump(mode="json")}
    return {"cost_basis_check": check.model_dump(mode="json")}


@app.post("/api/portfolio/analysis/{analysis_id}/cost-basis-corrections")
async def post_cost_basis_correction(
    analysis_id: str,
    body: CostBasisCorrectionRequest,
    user_id: Annotated[str, Depends(get_optional_user)] = "",
):
    analysis_id = _require_canonical_analysis_id(analysis_id)
    payload, check = _load_cost_basis_payload(analysis_id, user_id)
    _authorize_cost_basis_detail(analysis_id, user_id, payload, check)
    updated, error = apply_correction_to_check(
        check,
        row_id=body.row_id,
        kind=body.kind,
        total_basis=body.total_basis,
        date_acquired=body.date_acquired,
    )
    if error:
        raise HTTPException(status_code=400, detail=error)
    _store_cost_basis_check(analysis_id, user_id, updated)
    return {"cost_basis_check": updated.model_dump(mode="json")}


@app.get("/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.pdf")
async def download_cost_basis_worksheet_pdf(
    analysis_id: str,
    user_id: Annotated[str, Depends(get_optional_user)] = "",
):
    analysis_id = _require_canonical_analysis_id(analysis_id)
    payload, check = _load_cost_basis_payload(analysis_id, user_id)
    _authorize_cost_basis_detail(analysis_id, user_id, payload, check)
    tax_year = _payload_tax_year(payload) or 2026
    pdf_bytes = render_worksheet_pdf(check, tax_year)
    filename = worksheet_filename(tax_year, "pdf")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/portfolio/analysis/{analysis_id}/cost-basis-worksheet.csv")
async def download_cost_basis_worksheet_csv(
    analysis_id: str,
    user_id: Annotated[str, Depends(get_optional_user)] = "",
):
    analysis_id = _require_canonical_analysis_id(analysis_id)
    payload, check = _load_cost_basis_payload(analysis_id, user_id)
    _authorize_cost_basis_detail(analysis_id, user_id, payload, check)
    tax_year = _payload_tax_year(payload) or 2026
    csv_text = render_worksheet_csv(check, tax_year)
    filename = worksheet_filename(tax_year, "csv")
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.delete("/api/portfolio/history/cleanup")
async def cleanup_orphan_history(
    user_id: Annotated[str, Depends(get_current_user)],
):
    """
    Delete portfolio analysis entries that have no stored result data.

    These are legacy rows created before the app started persisting
    the full analysis result. Returns the count of deleted rows.

    **Authentication Required**: Must provide valid Supabase JWT token.
    """
    deleted = delete_analyses_without_result(user_id)
    return {"deleted": deleted}


@app.delete(
    "/api/portfolio/analysis/{analysis_id}",
    responses={
        404: {"description": "Analysis not found"},
        503: {"description": "Analysis lookup failed"},
    },
)
async def delete_portfolio_analysis(
    analysis_id: str,
    user_id: Annotated[str, Depends(get_current_user)],
):
    """
    Delete a single portfolio analysis by ID.

    The id may be the row primary key, the embedded result.analysis_id, or a
    legacy id in portfolio_analysis_id_aliases. The delete uses the resolved
    primary key. A missing alias table is a miss and does not fail the delete.
    Any other alias error stays an outage so a schema-cache miss cannot hide
    a rewritten row's in-memory packet.

    **Authentication Required**: Must provide valid Supabase JWT token.
    **Authorization**: User can only delete their own analyses.
    """
    analysis_id = _require_canonical_analysis_id(analysis_id)
    record, lookup_succeeded = lookup_analysis_for_entitlement(analysis_id, user_id)
    if not lookup_succeeded:
        raise HTTPException(
            status_code=503,
            detail="Analysis could not be deleted. Please retry.",
        )
    if not record or not record.get("id"):
        raise HTTPException(status_code=404, detail="Analysis not found")
    result = record.get("result") if isinstance(record, dict) else None
    packet_analysis_id = (
        result.get("analysis_id") if isinstance(result, dict) else None
    )
    # Alias and embedded lookups can resolve a caller id that is not the
    # primary key. Read legacy ids before the delete: the row trigger removes
    # those alias rows as it clears snapshots.
    row_id = str(record["id"])
    legacy_ids = list_legacy_alias_ids(row_id, user_id)
    if legacy_ids is None:
        raise HTTPException(
            status_code=503,
            detail="Analysis could not be deleted. Please retry.",
        )
    deleted = delete_analysis_by_id(row_id, user_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Analysis not found")
    forgotten = []
    if isinstance(packet_analysis_id, str) and packet_analysis_id:
        forgotten.append(packet_analysis_id)
    forgotten.append(analysis_id)
    if row_id not in forgotten:
        forgotten.append(row_id)
    for legacy_id in legacy_ids:
        if legacy_id not in forgotten:
            forgotten.append(legacy_id)
    for forget_id in forgotten:
        forget_packet_payload(forget_id, user_id)
    return {"deleted": True}


@app.get(
    "/api/prices",
    responses={400: {"description": "No symbols provided"}},
)
async def get_prices(
    symbols: Annotated[str, Query(description="Comma-separated ticker symbols")],
):
    """Fetch current prices for given symbols via yfinance."""
    symbol_list = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    if not symbol_list:
        raise HTTPException(status_code=400, detail="No symbols provided")

    fetched = fetch_current_prices(symbol_list)
    prices, warnings = fetched
    quotes = [
        {
            "symbol": quote.symbol,
            "price": quote.price,
            "source": quote.source,
            "provider": quote.provider,
            "as_of": quote.as_of,
        }
        for quote in (getattr(fetched, "quotes", []) or [])
    ]
    return {"prices": prices, "warnings": warnings, "quotes": quotes}


def _parse_iso_date_query(value: str, field: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"{field} must be an ISO date (YYYY-MM-DD).",
        ) from exc


@app.get(
    "/api/options/leap-rank",
    responses={
        400: {"description": "Invalid query"},
        429: {"description": "Too many LEAP lookups"},
    },
)
async def get_leap_rank(
    request: Request,
    symbol: Annotated[str, Query(description="Underlying ticker")],
    right: Annotated[str, Query(description="call or put")],
    expiry_from: Annotated[str, Query(description="Window start YYYY-MM-DD")],
    expiry_to: Annotated[str, Query(description="Window end YYYY-MM-DD")],
    user_id: Annotated[str, Depends(get_optional_user)] = "",
):
    """
    Rank long LEAPs vs owning the stock. Free. Guests allowed.

    Lower implied CAGR (less annualized move to break even) ranks first.
    Missing quotes or chains return 200 with ok=false and no ranks.
    """
    symbol_clean = symbol.strip().upper()
    right_clean = right.strip().lower()
    if not _LEAP_RANK_SYMBOL_RE.fullmatch(symbol_clean):
        raise HTTPException(
            status_code=400,
            detail="Underlying ticker must be 1–10 letters.",
        )
    if right_clean not in ("call", "put"):
        raise HTTPException(
            status_code=400,
            detail="right must be call or put.",
        )

    start = _parse_iso_date_query(expiry_from, "expiry_from")
    end = _parse_iso_date_query(expiry_to, "expiry_to")
    if start > end:
        raise HTTPException(
            status_code=400,
            detail="expiry_from must be on or before expiry_to.",
        )
    if (end - start).days > _LEAP_RANK_MAX_WINDOW_DAYS:
        raise HTTPException(
            status_code=400,
            detail="Expiry window is too long.",
        )

    as_of = datetime.now(timezone.utc).date()
    if end < as_of:
        raise HTTPException(
            status_code=400,
            detail="Expiry window is in the past.",
        )

    _enforce_leap_rank_quota(request, user_id)

    prices, _price_warnings = fetch_current_prices([symbol_clean])
    spot = prices.get(symbol_clean)
    if not spot:
        return rank_from_chain(
            symbol=symbol_clean,
            right=right_clean,
            spot=None,
            as_of=as_of,
            expiry_from=start,
            expiry_to=end,
            rows=[],
            expirations_used=[],
            warnings=[],
        )

    rows, expirations_used, chain_warnings = fetch_option_chain_window(
        symbol_clean,
        right_clean,
        start.isoformat(),
        end.isoformat(),
        as_of=as_of.isoformat(),
    )
    return rank_from_chain(
        symbol=symbol_clean,
        right=right_clean,
        spot=spot,
        as_of=as_of,
        expiry_from=start,
        expiry_to=end,
        rows=rows,
        expirations_used=expirations_used,
        warnings=chain_warnings,
    )


def _enforce_rh_chain_quota(request: Request, user_id: str) -> None:
    _enforce_ip_quota(
        request,
        _rh_chain_hits,
        max_per_window=_AUTH_LEAP_RANK_MAX_PER_WINDOW if user_id else 20,
        window_seconds=_GUEST_LEAP_RANK_WINDOW_SECONDS,
        max_buckets=_LEAP_RANK_MAX_BUCKETS,
        detail="Too many Robinhood chain lookups. Try again later.",
    )


@app.get("/api/oth/options/rh-status")
async def get_oth_rh_status(
    user_id: Annotated[str, Depends(get_optional_user)] = "",
):
    """Whether this OTH user has a per-user RH credential. Never returns tokens."""
    if not user_id:
        return {
            "connected": False,
            "code": "RH_CONNECTION_REQUIRED",
            "message": RH_CONNECTION_REQUIRED_COPY,
        }
    try:
        cred = rh_credential_store.get_for_user(user_id)
    except RhChainError:
        return {"connected": False, "code": "RH_REVOKED"}
    return {"connected": cred is not None}


@app.get(
    "/api/oth/options/chain",
    responses={
        400: {"description": "Invalid query"},
        429: {"description": "Too many RH chain lookups"},
    },
)
async def get_oth_options_chain(
    request: Request,
    symbol: Annotated[str, Query(description="Underlying ticker")],
    min_expiry: Annotated[str, Query(description="Window start YYYY-MM-DD")],
    max_expiry: Annotated[str, Query(description="Window end YYYY-MM-DD")],
    side: Annotated[str, Query(description="call or put")] = "call",
    user_id: Annotated[str, Depends(get_optional_user)] = "",
):
    """RH-backed LEAP rank for the authenticated OTH user only.

    Guests and users without a per-user RH credential get an honest empty
    ranking. Never accepts a browser RH token. Never uses MCP or a shared
    trader session.
    """
    if request.query_params.get("token") or request.query_params.get("rh_token"):
        raise HTTPException(
            status_code=400,
            detail="Robinhood tokens are not accepted as query parameters.",
        )
    symbol_clean = symbol.strip().upper()
    side_clean = side.strip().lower()
    if not _LEAP_RANK_SYMBOL_RE.fullmatch(symbol_clean):
        raise HTTPException(
            status_code=400,
            detail="Underlying ticker must be 1–10 letters.",
        )
    if side_clean not in ("call", "put"):
        raise HTTPException(
            status_code=400,
            detail="side must be call or put.",
        )
    start = _parse_iso_date_query(min_expiry, "min_expiry")
    end = _parse_iso_date_query(max_expiry, "max_expiry")
    if start > end:
        raise HTTPException(
            status_code=400,
            detail="min_expiry must be on or before max_expiry.",
        )
    if (end - start).days > _LEAP_RANK_MAX_WINDOW_DAYS:
        raise HTTPException(
            status_code=400,
            detail="Expiry window is too long.",
        )
    as_of = datetime.now(timezone.utc).date()
    if end < as_of:
        raise HTTPException(
            status_code=400,
            detail="Expiry window is in the past.",
        )

    _enforce_rh_chain_quota(request, user_id)
    if not user_id:
        return connection_required_payload()

    return fetch_and_rank_chain(
        user_id=user_id,
        symbol=symbol_clean,
        side=side_clean,
        min_expiry=start,
        max_expiry=end,
        store=rh_credential_store,
        client=rh_chain_client,
        cache=rh_chain_cache,
        as_of=as_of,
    )


@app.get("/api/tax-brackets")
async def get_tax_brackets(
    year: Annotated[int, Query(ge=2024, le=2026)] = 2026,
    filing_status: Annotated[str, Query()] = "single",
    income: Annotated[float, Query(ge=0)] = 75000.0,
):
    """Return applicable tax brackets for the given parameters."""
    try:
        fs = FilingStatus(filing_status)
    except ValueError:
        fs = FilingStatus.SINGLE

    profile = TaxProfile(
        filing_status=fs,
        estimated_annual_income=income,
        tax_year=year,
    )

    return get_tax_brackets_summary(profile)


@app.post(
    "/api/tax-profile",
    responses={403: {"description": "Cannot save tax profile for another user"}},
)
async def save_tax_profile_endpoint(
    profile: TaxProfile,
    user_id: Annotated[str, Depends(get_current_user)],
):
    """
    Save authenticated user's tax profile settings to Supabase.

    Upserts the profile so each user has exactly one row.
    Falls back to echo-only if Supabase is unavailable.

    **Authentication Required**: Must provide valid Supabase JWT token.
    **Authorization**: User can only save their own tax profile.
    """
    # Enforce ownership: ensure authenticated user matches the profile owner
    if profile.user_id and profile.user_id != user_id:
        raise HTTPException(
            status_code=403,
            detail="Cannot save tax profile for another user"
        )

    saved = db_save_tax_profile(
        user_id=user_id,
        filing_status=profile.filing_status.value,
        estimated_annual_income=profile.estimated_annual_income,
        state=profile.state,
        tax_year=profile.tax_year,
    )

    if saved:
        normalized_profile = TaxProfile.model_validate(saved).model_dump(mode="json")
        return {"message": "Tax profile saved", "profile": normalized_profile}

    # Fallback: return the validated profile even if DB is unavailable
    return {"message": "Tax profile saved (not persisted)", "profile": profile.model_dump()}


@app.get("/api/tax-profile")
async def get_tax_profile_endpoint(
    user_id: Annotated[str, Depends(get_current_user)],
):
    """
    Retrieve authenticated user's saved tax profile from Supabase.

    Returns default profile if no saved profile exists.

    **Authentication Required**: Must provide valid Supabase JWT token.
    """
    saved = db_get_tax_profile(user_id)
    if saved:
        return TaxProfile.model_validate(saved).model_dump(mode="json")

    # No saved profile — return defaults
    default_profile = TaxProfile(user_id=user_id)
    return default_profile.model_dump()


# --- Stripe Tip/Donation Endpoints ---

import stripe

# Tip tiers: price_id → metadata
TIP_TIERS = {
    "coffee": {
        "price_id": "price_1T0mFVKjuEm9woaeLRWgYJBJ",
        "amount": 300,
        "label": "Coffee",
    },
    "lunch": {
        "price_id": "price_1T0mFVKjuEm9woaeTqeB2FCD",
        "amount": 1000,
        "label": "Lunch",
    },
    "generous": {
        "price_id": "price_1T0mFVKjuEm9woaemwHjU9ou",
        "amount": 2500,
        "label": "Generous",
    },
}


class TipRequest(BaseModel):
    tier: str  # "coffee", "lunch", or "generous"


@app.get("/api/tips/tiers")
async def get_tip_tiers():
    """Return available tip tiers for the frontend."""
    return [
        {"id": k, "label": v["label"], "amount": v["amount"]}
        for k, v in TIP_TIERS.items()
    ]


def _configure_tip_stripe() -> str:
    """Return the request-scoped tip key. Staging and local are TEST-only.

    Copy stays tip-specific. The packet helper names the year-close product.
    """
    key, reason = resolve_packet_stripe_secret_key(STRIPE_SECRET_KEY)
    if not key:
        if reason == "refused_live_key":
            raise HTTPException(
                status_code=503,
                detail=(
                    "Tip checkout on staging/local needs STRIPE_SECRET_KEY_TEST "
                    "as an sk_test_ key."
                ),
            )
        raise HTTPException(status_code=503, detail="Stripe is not configured")
    return key


def _tip_checkout_line_items(tier: dict) -> list[dict]:
    """Live Price ids cannot be loaded with a test secret."""
    if packet_requires_test_stripe():
        return [
            {
                "price_data": {
                    "currency": "usd",
                    "unit_amount": tier["amount"],
                    "product_data": {"name": tier["label"]},
                },
                "quantity": 1,
            }
        ]
    return [{"price": tier["price_id"], "quantity": 1}]


@app.post(
    "/api/tips/checkout",
    responses={
        400: {"description": "Invalid tip tier"},
        502: {"description": "Stripe checkout session creation failed"},
        503: {"description": "Stripe is not configured"},
    },
)
async def create_tip_checkout(tip: TipRequest):
    """
    Create a Stripe Checkout Session for a one-time tip.

    Returns the checkout URL to redirect the user to.
    """
    tier = TIP_TIERS.get(tip.tier)
    if not tier:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid tier '{tip.tier}'. Choose: {', '.join(TIP_TIERS.keys())}",
        )

    resolved_key = _configure_tip_stripe()

    try:
        session = stripe.checkout.Session.create(
            mode="payment",
            line_items=_tip_checkout_line_items(tier),
            success_url=f"{FRONTEND_URL}/tips/success",
            cancel_url=f"{FRONTEND_URL}/tips/cancel",
            api_key=resolved_key,
        )
        return {"checkout_url": session.url}
    except stripe.StripeError as e:
        logger.error(f"Stripe checkout error: {e}")
        raise HTTPException(status_code=502, detail="Failed to create checkout session")


# --- Year-close packet ($49 one-time, not a tip, not a subscription) ---


class PacketCheckoutRequest(BaseModel):
    analysis_id: str
    analysis: Optional[dict] = None


class PacketConfirmRequest(BaseModel):
    session_id: str
    analysis_id: Optional[str] = None
    packet_analysis: Optional[str] = None
    analysis: Optional[dict] = None


class PacketDownloadRequest(BaseModel):
    analysis_id: str
    session_id: Optional[str] = None
    analysis: Optional[dict] = None


def _rollback_inserted_history(saved: dict, user_id: str) -> None:
    """Drop a history row this request just inserted after a failed snapshot."""
    row_id = str((saved or {}).get("id") or "").strip()
    if not row_id:
        return
    try:
        delete_analysis_by_id(row_id, user_id)
    except Exception:
        logger.warning(
            "Could not roll back history row %s after packet snapshot failure",
            row_id,
            exc_info=True,
        )


def _require_canonical_analysis_id(value) -> str:
    """Ingress helper. Blank and non-strings are the same 400 as a missing id.

    ``conflict:`` is reserved for refund receipts and is a different 400.
    """
    canonical = _canonical_analysis_id(value) if isinstance(value, str) else None
    if not canonical:
        raise HTTPException(status_code=400, detail="analysis_id is required")
    if _is_conflict_analysis_id(canonical):
        raise HTTPException(status_code=400, detail="analysis_id is reserved")
    return canonical


# Bump when Checkout line-item copy changes so Stripe does not reject a
# reused key whose request parameters no longer match.
PACKET_CHECKOUT_COPY_VERSION = "diy1"


def _packet_checkout_idempotency_key(
    user_id: str,
    analysis_id: str,
    tax_year: int,
) -> str:
    """Stable Stripe idempotency key. Hashed when the raw key would exceed 255."""
    raw = (
        f"year-close-packet:{user_id}:{analysis_id}:{tax_year}:"
        f"{PACKET_CHECKOUT_COPY_VERSION}"
    )
    if len(raw) <= 255:
        return raw
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return f"year-close-packet:{digest}"


def _configure_packet_stripe() -> str:
    """Return the request-scoped packet key. Staging is TEST-only."""
    key, reason = resolve_packet_stripe_secret_key(STRIPE_SECRET_KEY)
    if not key:
        if reason == "refused_live_key":
            raise HTTPException(
                status_code=503,
                detail=(
                    "Year-close packet checkout on staging/local requires Stripe TEST "
                    "keys. Set STRIPE_SECRET_KEY_TEST to an sk_test_ key "
                    "(do not use live keys for this accept path)."
                ),
            )
        raise HTTPException(status_code=503, detail="Stripe is not configured")
    return key


PACKET_GRANT_MISSING_SOURCE = "missing_source"
PACKET_GRANT_YEAR_CONFLICT = "PACKET_GRANT_YEAR_CONFLICT"
PACKET_GRANT_CONFLICT_RECEIPT = "PACKET_GRANT_CONFLICT_RECEIPT"
PACKET_PAID_OTHER_YEAR_DETAIL = (
    "This analysis already has a paid packet for another tax year. "
    "Start a new analysis for the year you want to buy."
)
PACKET_HISTORY_YEAR_MISMATCH_DETAIL = (
    "This analysis is already saved for a different tax year. "
    "The unpaid packet draft was left on its original year."
)
PACKET_CONFLICT_RECEIPT_DETAIL = (
    "This checkout session was already recorded as a refund and does not grant a packet."
)
PACKET_SAME_YEAR_DUPLICATE_DETAIL = (
    "PACKET_GRANT_SAME_YEAR_DUPLICATE: this tax year was already paid under "
    "another checkout session. The new charge is recorded for a refund."
)
PACKET_GRANT_YEAR_UNKNOWN = "PACKET_GRANT_YEAR_UNKNOWN"
PACKET_GRANT_ALREADY_PAID_EXISTING = "PACKET_GRANT_ALREADY_PAID_EXISTING"
PACKET_MISSING_SOURCE_DETAIL = (
    "Payment was received, but this analysis has no source document. "
    "Run a new analysis for this tax year."
)
PACKET_ALREADY_PAID_EXISTING_DETAIL = (
    "This tax year is already paid. This extra charge was recorded for a refund. "
    "Download your existing packet."
)


class _StickyReceiptReadOutage:
    """The snapshot read failed while choosing the sticky conflict sentence.

    Callers test this by identity. It is not a 409 detail. ``_grant_packet_from_session``
    raises 503 so confirm can retry. Truthiness is refused so a stray ``if detail``
    cannot treat the outage as copy.
    """

    def __repr__(self) -> str:
        return "STICKY_RECEIPT_READ_OUTAGE"

    def __bool__(self) -> bool:
        raise TypeError(
            "test STICKY_RECEIPT_READ_OUTAGE by identity, not truthiness"
        )


STICKY_RECEIPT_READ_OUTAGE = _StickyReceiptReadOutage()
PACKET_FINALIZING_DETAIL = (
    "Payment is on file and the packet is still being finalized. "
    "Retry confirming the payment."
)
PACKET_YEAR_AMBIGUOUS_DETAIL = (
    "We found paid packets for more than one tax year for this analysis. "
    "Please pick the tax year and try again."
)
PACKET_SNAPSHOT_EXPIRED_DETAIL = (
    "The private packet snapshot has expired. Re-run this analysis before checkout."
)


def _resolve_packet_tax_year_for_identity(
    analysis_id: str,
    user_id: str,
) -> tuple[Optional[int], bool]:
    """History year, else one entitlement year, else one snapshot row.

    The second value is False on outage. (None, True) means no single year.
    More than one entitlement year is unknown immediately. A snapshot does not
    break that tie. One snapshot row is accepted when its stored id is the
    same analysis, including a legacy spelling of the same UUID.
    """
    record, lookup_ok = lookup_analysis_for_entitlement(analysis_id, user_id)
    if not lookup_ok:
        return None, False
    result = record.get("result") if isinstance(record, dict) else None
    year = _packet_result_tax_year(result if isinstance(result, dict) else None)
    if year is not None:
        return year, True

    entitlements, entitlements_ok = lookup_packet_entitlements_for_analysis(
        user_id,
        analysis_id,
    )
    if not entitlements_ok:
        return None, False
    years = set()
    for row in entitlements:
        if not isinstance(row, dict):
            continue
        try:
            years.add(int(row.get("tax_year")))
        except (TypeError, ValueError):
            continue
    if len(years) > 1:
        return None, True
    if len(years) == 1:
        return next(iter(years)), True

    snapshots, snapshots_ok = list_packet_snapshots_for_identity(analysis_id, user_id)
    if not snapshots_ok:
        return None, False
    if len(snapshots) == 1 and isinstance(snapshots[0], dict):
        row = snapshots[0]
        stored_id = str(row.get("analysis_id") or "")
        if _analysis_ids_match(stored_id, analysis_id):
            try:
                return int(row.get("tax_year")), True
            except (TypeError, ValueError):
                return None, True
    return None, True


def _snapshot_is_paid_full(snapshot) -> bool:
    """True when this row is paid and its payload is a sellable packet."""
    if not isinstance(snapshot, dict) or not snapshot.get("paid_at"):
        return False
    payload = snapshot.get("packet_payload")
    return isinstance(payload, dict) and packet_payload_rows_match_counts(payload)


def _other_session_owns_paid_snapshot(snapshot, session_id) -> bool:
    """True when ``paid_at`` is set and a different ``cs_`` owns the row."""
    if not isinstance(snapshot, dict) or not snapshot.get("paid_at"):
        return False
    owner = snapshot.get("packet_session_id")
    return isinstance(owner, str) and owner.startswith("cs_") and owner != session_id


def _sticky_entitlement_tax_year(analysis_id, user_id):
    """The single entitlement year for this analysis, and whether the read worked.

    ``(None, True)`` is no single year. ``(None, False)`` is an outage.
    Conflict receipts are not in this list. A non-dict row and a non-int
    ``tax_year`` are skipped.
    """
    rows, ok = lookup_packet_entitlements_for_analysis(user_id, analysis_id)
    if not ok:
        return None, False
    years = set()
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        try:
            years.add(int(row.get("tax_year")))
        except (TypeError, ValueError):
            continue
    if len(years) != 1:
        return None, True
    return next(iter(years)), True


def _sticky_paid_full_detail(snapshot) -> str:
    """Verified download sentence when this row is a paid full packet."""
    if _snapshot_is_paid_full(snapshot):
        return PACKET_ALREADY_PAID_EXISTING_DETAIL
    return PACKET_CONFLICT_RECEIPT_DETAIL


def _sticky_conflict_receipt_detail(analysis_id, user_id, tax_year):
    """409 text for a stored ``conflict:`` receipt, or a read outage.

    A paid full snapshot uses the download-existing sentence. A teaser, another
    year, and a real miss keep the does-not-grant sentence. ``get_packet_snapshot``
    returning ``(None, False)`` is ``STICKY_RECEIPT_READ_OUTAGE``, which
    ``_grant_packet_from_session`` turns into a retryable 503. It is not the
    final 409.

    Session metadata supplies the year when it has one. Otherwise the year is
    the unscoped snapshot row's ``tax_year``, then the single entitlement
    row's ``tax_year``.
    """
    parsed = _packet_result_tax_year({"analysis_tax_year": tax_year})
    if parsed is None:
        snapshot, ok = get_packet_snapshot(analysis_id, user_id)
        if not ok:
            return STICKY_RECEIPT_READ_OUTAGE
        if isinstance(snapshot, dict):
            return _sticky_paid_full_detail(snapshot)
        entitlement_year, entitlement_ok = _sticky_entitlement_tax_year(
            analysis_id,
            user_id,
        )
        if not entitlement_ok:
            return STICKY_RECEIPT_READ_OUTAGE
        if entitlement_year is None:
            return PACKET_CONFLICT_RECEIPT_DETAIL
        parsed = entitlement_year
    snapshot, ok = get_packet_snapshot(analysis_id, user_id, tax_year=parsed)
    if not ok:
        return STICKY_RECEIPT_READ_OUTAGE
    return _sticky_paid_full_detail(snapshot)


def _refund_claim_timestamp() -> str:
    """Unique timestamp written into ``created_at`` by one transition attempt."""
    instant = datetime.now(timezone.utc).replace(
        microsecond=uuid.uuid4().int % 1_000_000
    )
    return instant.isoformat(timespec="microseconds")


def _refund_timestamps_match(stored, claim: str) -> bool:
    """True when a re-read ``created_at`` is this attempt's claim.

    PostgREST may return the same instant with a ``Z`` suffix. A value that
    does not parse is a different claim.
    """
    if stored == claim:
        return True
    try:
        left = datetime.fromisoformat(str(stored).replace("Z", "+00:00"))
        right = datetime.fromisoformat(claim.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return False
    return left == right


def _refund_result_row(result):
    """First dict in a representation body, or None when the body is empty."""
    data = getattr(result, "data", None)
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return dict(data[0])
    return None


def _reread_losing_session_entitlement(client, user_id, year, session_id):
    """Read the cs_ entitlement back, including ``created_at``.

    ``(None, False)`` is an outage or a lost read body. ``(None, True)`` is a
    real miss. An empty list is a miss. ``data is None`` is not a miss.
    """
    try:
        result = (
            client.table("year_close_packet_entitlements")
            .select(
                "analysis_id, user_id, tax_year, packet_session_id, created_at"
            )
            .eq("user_id", user_id)
            .eq("tax_year", int(year))
            .eq("packet_session_id", session_id)
            .limit(1)
            .execute()
        )
    except Exception as exc:
        logger.error(
            "Failed to reread packet refund receipt %s: %s",
            session_id,
            exc,
        )
        return None, False
    data = getattr(result, "data", None)
    if isinstance(data, list):
        return _refund_result_row(result), True
    return None, False


def _log_losing_session_refund(analysis_id, user_id, year, session_id):
    """Log one refund ERROR. ``session_id`` is the cs_ dedupe key."""
    logger.error(
        "%s session_id=%s user_id=%s analysis_id=%s "
        "stored_tax_year=%s requested_tax_year=%s",
        PACKET_GRANT_ALREADY_PAID_EXISTING,
        session_id,
        user_id,
        analysis_id,
        year,
        year,
    )


def _store_losing_session_refund_receipt(analysis_id, user_id, tax_year, session_id):
    """Store one refund receipt for a second charge against an already-paid year.

    Refund requests are not a database row. ``db.py`` and the migrations have
    no refund-request table; the trail is this ERROR line. The entitlement
    primary key is (user, tax year, ``cs_``). There is no metadata column.
    ``created_at`` is the only extra field, so this attempt claims the
    normal → ``conflict:`` transition by setting ``created_at`` to its own
    timestamp in the same conditional update.

    The update matches ``packet_session_id`` and the stored normal
    ``analysis_id`` (not a ``conflict:`` id) and ``.select()`` asks for the
    row back. Only the caller whose update returns that row changed
    normal → conflict, and only that caller logs. Concurrent losers get an
    empty body, re-read a conflict row whose ``created_at`` is the other
    claim, and do not log.

    An empty body is not proof the write failed. Re-read after every write.
    When the re-read is ``conflict:`` and ``created_at`` matches this claim,
    the update landed and the response was lost, so this caller logs. A later
    retry sees conflict before it writes and does not log again.

    There is still no column that means the ERROR was emitted. A process that
    dies after the update and before the log looks like a caller that already
    logged, so retries stay quiet once the row is conflict. That keeps the
    common race at one line. The log's ``session_id`` is the cs_ id; ops
    dedupe on that key if a residual duplicate is emitted. False when the
    receipt is not stored.
    """
    import db as packet_db

    receipt_id = packet_db.conflict_receipt_analysis_id(analysis_id)
    if (
        not receipt_id
        or not user_id
        or not isinstance(session_id, str)
        or not session_id.startswith("cs_")
    ):
        return False
    try:
        year = int(tax_year)
    except (TypeError, ValueError):
        return False
    client = packet_db.get_supabase()
    if client is None:
        return False
    current, current_ok = packet_db.lookup_packet_session_entitlement(
        user_id,
        year,
        session_id,
        client=client,
    )
    if not current_ok:
        return False
    if not isinstance(current, dict):
        return False
    stored_id = current.get("analysis_id")
    if _is_conflict_analysis_id(stored_id):
        return True
    if not isinstance(stored_id, str) or not stored_id.strip():
        return False
    claim_at = _refund_claim_timestamp()
    try:
        result = (
            client.table("year_close_packet_entitlements")
            .update({
                "analysis_id": receipt_id,
                "created_at": claim_at,
            })
            .eq("user_id", user_id)
            .eq("tax_year", year)
            .eq("packet_session_id", session_id)
            .eq("analysis_id", stored_id)
            .select(
                "analysis_id, user_id, tax_year, packet_session_id, created_at"
            )
            .execute()
        )
    except Exception as exc:
        logger.error(
            "Failed to store packet refund receipt %s: %s",
            session_id,
            exc,
        )
        return False
    returned = _refund_result_row(result)
    reread, reread_ok = _reread_losing_session_entitlement(
        client,
        user_id,
        year,
        session_id,
    )
    transitioned = (
        isinstance(returned, dict)
        and returned.get("analysis_id") == receipt_id
    )
    claim_landed = (
        reread_ok
        and isinstance(reread, dict)
        and reread.get("analysis_id") == receipt_id
        and _refund_timestamps_match(reread.get("created_at"), claim_at)
    )
    if transitioned or claim_landed:
        _log_losing_session_refund(analysis_id, user_id, year, session_id)
        return True
    if not reread_ok:
        return False
    if isinstance(reread, dict) and _is_conflict_analysis_id(reread.get("analysis_id")):
        return True
    return False


def _already_owned_session_grant(analysis_id, user_id, tax_year, session_id):
    """Paid only when this ``cs_`` owns a paid full snapshot.

    ``ALREADY_GRANTED_ENTITLEMENT`` means this session already holds a real
    entitlement when the classifier starts. True requires
    ``packet_session_id ==`` this session and a payload that passes
    ``packet_payload_rows_match_counts``. A paid full snapshot owned by a
    different ``cs_`` is a second charge. Write one ``conflict:`` receipt and
    one refund ERROR, then return ``PACKET_GRANT_ALREADY_PAID_EXISTING``.
    ``None`` when that receipt is not stored, so confirm and the webhook retry.
    An unpaid row, a counts-only row, or any other owner is
    ``PACKET_GRANT_MISSING_SOURCE``. A failed re-read is an outage.
    """
    try:
        year = int(tax_year)
    except (TypeError, ValueError):
        return PACKET_GRANT_MISSING_SOURCE
    stored, stored_ok = get_packet_snapshot(analysis_id, user_id, tax_year=year)
    if not stored_ok:
        return None
    if isinstance(stored, dict) and _snapshot_is_paid_full(stored):
        owner = stored.get("packet_session_id")
        if owner == session_id:
            return True
        if isinstance(owner, str) and owner.startswith("cs_") and owner != session_id:
            if not _store_losing_session_refund_receipt(
                analysis_id, user_id, year, session_id
            ):
                return None
            return PACKET_GRANT_ALREADY_PAID_EXISTING
    return PACKET_GRANT_MISSING_SOURCE


def _same_year_duplicate_grant(analysis_id, user_id, tax_year, session_id):
    """Record a same-year second charge, or classify an already-owned session.

    ``None`` means the receipt write failed. ``PACKET_GRANT_SAME_YEAR_DUPLICATE``
    is returned only for a ``conflict:`` receipt. The insert writes the refund
    ERROR; a later read of that same receipt does not log again and still
    refuses the grant. ``ALREADY_GRANTED_ENTITLEMENT`` is this ``cs_`` already
    owning the entitlement — never the duplicate sentinel. Paid (True) only
    when this session's own snapshot is paid and full. A paid full snapshot
    owned by a different ``cs_`` is ``PACKET_GRANT_ALREADY_PAID_EXISTING`` only
    after that losing session's refund receipt is stored.
    """
    try:
        year = int(tax_year)
    except (TypeError, ValueError):
        return None
    if not isinstance(session_id, str) or not session_id.startswith("cs_"):
        return None
    receipt = save_packet_conflict_receipt(
        analysis_id,
        user_id,
        year,
        session_id,
        paid_tax_year=year,
        log_event=PACKET_GRANT_SAME_YEAR_DUPLICATE,
        entitlement_writer=save_packet_entitlement,
    )
    if receipt is None:
        return None
    if receipt is ALREADY_GRANTED_ENTITLEMENT:
        return _already_owned_session_grant(analysis_id, user_id, year, session_id)
    if isinstance(receipt, dict) and _is_conflict_analysis_id(receipt.get("analysis_id")):
        return PACKET_GRANT_SAME_YEAR_DUPLICATE
    return None


def _conflict_grant_result(result, analysis_id, user_id, tax_year, session_id):
    """Map an already-owned ``cs_`` read.

    ``_record_packet_year_conflict`` returns True only for
    ``ALREADY_GRANTED_ENTITLEMENT``: this session already owns a real
    entitlement. Re-read the stored row (not the snapshot captured at grant
    start). Counts-only, null, and a missing row are
    ``PACKET_GRANT_MISSING_SOURCE``. A sellable payload is not a missing
    document. ``mark`` returns ``ALREADY_GRANTED_ENTITLEMENT`` when this
    ``cs_`` already owns the entitlement and nothing was written; that is
    paid only for this session's own paid full snapshot, otherwise missing
    source. A paid full row owned by a different ``cs_`` is
    ``PACKET_GRANT_ALREADY_PAID_EXISTING``. A ``conflict:`` insert is
    ``PACKET_GRANT_SAME_YEAR_DUPLICATE``.
    A re-read paid under a different ``cs_`` uses the same receipt helper.
    A first-time other-year conflict writes a receipt and stays
    ``PACKET_GRANT_YEAR_CONFLICT``. An already-owned other-year conflict
    writes nothing new and still uses that year-conflict result; the receipt
    already on file is the one that blocks the stamp. Paid and full for this
    session is True.
    """
    if result is not True:
        return result
    try:
        year = int(tax_year)
    except (TypeError, ValueError):
        return PACKET_GRANT_MISSING_SOURCE
    stored, stored_ok = get_packet_snapshot(analysis_id, user_id, tax_year=year)
    if not stored_ok:
        return None
    payload = stored.get("packet_payload") if isinstance(stored, dict) else None
    if not isinstance(payload, dict) or not packet_payload_rows_match_counts(payload):
        return PACKET_GRANT_MISSING_SOURCE
    try:
        marked = mark_packet_snapshot_paid(analysis_id, user_id, year, session_id)
    except PacketSnapshotYearConflict as exc:
        # This year cannot be stamped. A written receipt stays a year
        # conflict. Already-owned inserts nothing; the sentence does not
        # claim a new refund, and the document is still the sellable row.
        recorded = _record_packet_year_conflict(
            exc,
            session_id,
            user_id,
            analysis_id,
        )
        if recorded is not True:
            return recorded
        return PACKET_GRANT_YEAR_CONFLICT
    if marked is None:
        return None
    # The duplicate string is a conflict: receipt. The already-granted sentinel
    # must not be treated as that string: the helper applies the snapshot rule.
    if (
        marked is ALREADY_GRANTED_ENTITLEMENT
        or marked == PACKET_GRANT_SAME_YEAR_DUPLICATE
    ):
        return _same_year_duplicate_grant(analysis_id, user_id, year, session_id)
    reread, reread_ok = get_packet_snapshot(analysis_id, user_id, tax_year=year)
    if not reread_ok:
        return None
    if not _snapshot_is_paid_full(reread):
        return None
    owner = reread.get("packet_session_id")
    if owner and owner != session_id:
        return _same_year_duplicate_grant(analysis_id, user_id, year, session_id)
    return True


def _persist_packet_grant(session, analysis_id: str, user_id: str) -> Optional[bool | str]:
    if not session_grants_packet(session, analysis_id):
        return False
    session_analysis_id = packet_analysis_id_from_session(session)
    session_user_id = packet_user_id_from_session(session)
    if not session_user_id or not user_id or session_user_id != user_id:
        logger.warning("Rejecting packet grant with missing or mismatched checkout owner")
        return False
    cache_belongs_to_user = packet_store_belongs_to_user(session_analysis_id, user_id)
    session_id = packet_session_id(session)
    metadata_year = _packet_result_tax_year(
        {"analysis_tax_year": _session_metadata(session).get("tax_year")}
    )
    if metadata_year is None:
        resolved_year, year_ok = _resolve_packet_tax_year_for_identity(
            session_analysis_id,
            session_user_id,
        )
        if not year_ok:
            return None
        if resolved_year is None:
            logger.error(
                "PACKET_GRANT_YEAR_UNKNOWN session_id=%s user_id=%s analysis_id=%s",
                session_id,
                session_user_id,
                session_analysis_id,
            )
            return PACKET_GRANT_YEAR_UNKNOWN
        grant_year = resolved_year
    else:
        grant_year = metadata_year

    def _save_grant_snapshot(payload, *, paid=False):
        try:
            return save_packet_snapshot(
                session_analysis_id,
                session_user_id,
                tax_year,
                payload,
                session_id=session_id if paid else None,
                paid=paid,
            )
        except PacketSnapshotYearConflict as exc:
            return _record_packet_year_conflict(
                exc,
                session_id,
                session_user_id,
                session_analysis_id,
            )

    snapshot, snapshot_lookup_succeeded = get_packet_snapshot(
        session_analysis_id,
        session_user_id,
        tax_year=grant_year,
    )
    if not snapshot_lookup_succeeded:
        return None
    # A year-scoped miss is not another year's document. Fall through and
    # rebuild this session's year from metadata, then history. Do not read
    # or stamp the other year's row.
    if snapshot:
        tax_year = snapshot.get("tax_year")
        packet_payload = snapshot.get("packet_payload")
        if isinstance(packet_payload, dict) and not packet_payload_rows_match_counts(
            packet_payload
        ):
            # A counts-only teaser is not a packet. An unpaid row can still take
            # this worker's owned full copy. A null payload is not this branch
            # and is never refilled from PACKET_STORE. A paid dict is not replaced.
            memory_payload = (
                get_payload(session_analysis_id) if cache_belongs_to_user else None
            )
            if (
                not snapshot.get("paid_at")
                and isinstance(memory_payload, dict)
                and packet_payload_rows_match_counts(memory_payload)
            ):
                saved_snapshot = _save_grant_snapshot(memory_payload)
                # True is this cs_ already owning a real entitlement. The row
                # may still be the teaser. Do not report a refund for that.
                if saved_snapshot is True or saved_snapshot == PACKET_GRANT_YEAR_CONFLICT:
                    return _conflict_grant_result(
                        saved_snapshot,
                        session_analysis_id,
                        session_user_id,
                        tax_year,
                        session_id,
                    )
                if not saved_snapshot:
                    return None
                # A truthy save can return the existing key and leave the teaser.
                stored_snapshot, stored_ok = get_packet_snapshot(
                    session_analysis_id,
                    session_user_id,
                    tax_year=tax_year,
                )
                if not stored_ok:
                    return None
                stored_payload = (
                    stored_snapshot.get("packet_payload")
                    if isinstance(stored_snapshot, dict)
                    else None
                )
                if (
                    not isinstance(stored_payload, dict)
                    or not packet_payload_rows_match_counts(stored_payload)
                ):
                    if isinstance(stored_snapshot, dict) and stored_snapshot.get("paid_at"):
                        owner_session = stored_snapshot.get("packet_session_id")
                        if owner_session and owner_session != session_id:
                            # Paid by a different cs_ while this worker was
                            # replacing the teaser. Record the refund receipt.
                            # Do not say the document is missing with nothing stored.
                            return _same_year_duplicate_grant(
                                session_analysis_id,
                                session_user_id,
                                tax_year,
                                session_id,
                            )
                        packet_payload = None
                    else:
                        return None
                else:
                    packet_payload = stored_payload
            else:
                owner_session = snapshot.get("packet_session_id")
                if (
                    snapshot.get("paid_at")
                    and owner_session
                    and owner_session != session_id
                ):
                    return _same_year_duplicate_grant(
                        session_analysis_id,
                        session_user_id,
                        tax_year,
                        session_id,
                    )
                packet_payload = None
    else:
        # Compatibility for sessions created before private snapshots existed.
        record, record_lookup_succeeded = lookup_analysis_for_entitlement(
            session_analysis_id,
            session_user_id,
        )
        if not record_lookup_succeeded:
            return None
        result = record.get("result") if isinstance(record, dict) else None
        history_year = _packet_result_tax_year(result)
        if metadata_year is not None:
            tax_year = metadata_year
        elif history_year is not None:
            tax_year = history_year
        else:
            tax_year = grant_year
        packet_payload = (
            get_payload(session_analysis_id) if cache_belongs_to_user else None
        )
        if isinstance(packet_payload, dict) and not packet_payload_rows_match_counts(
            packet_payload
        ):
            # Counts without lot rows are the redacted teaser, not a packet.
            packet_payload = None
        if tax_year is None:
            logger.error(
                "PACKET_GRANT_YEAR_UNKNOWN session_id=%s user_id=%s analysis_id=%s",
                session_id,
                session_user_id,
                session_analysis_id,
            )
            return PACKET_GRANT_YEAR_UNKNOWN
        # A deleted history row must not be replaced by a private snapshot
        # rebuilt from process memory.
        if not record:
            packet_payload = None
        elif isinstance(packet_payload, dict):
            saved_snapshot = _save_grant_snapshot(packet_payload)
            # True is an already-granted session. Do not continue into history.
            # A sellable stored row can still be marked paid. A miss cannot.
            if saved_snapshot is True or saved_snapshot == PACKET_GRANT_YEAR_CONFLICT:
                return _conflict_grant_result(
                    saved_snapshot,
                    session_analysis_id,
                    session_user_id,
                    tax_year,
                    session_id,
                )
            if not saved_snapshot:
                return None
    try:
        tax_year = int(tax_year)
    except (TypeError, ValueError):
        return False
    if metadata_year is not None and metadata_year != tax_year:
        logger.warning(
            "Rejecting packet session for mismatched tax year %s (snapshot %s)",
            metadata_year,
            tax_year,
        )
        return False
    # A conflict receipt for this session stays a conflict. Read it before any
    # snapshot stamp, including mark_packet_snapshot_paid below.
    sticky_row, sticky_ok = lookup_packet_session_entitlement(
        session_user_id,
        tax_year,
        session_id,
    )
    if not sticky_ok:
        return None
    if isinstance(sticky_row, dict) and _is_conflict_analysis_id(
        sticky_row.get("analysis_id")
    ):
        return PACKET_GRANT_CONFLICT_RECEIPT

    def _paid_other_year_conflict():
        identity_rows, identity_ok = list_packet_snapshots_for_identity(
            session_analysis_id,
            session_user_id,
        )
        if not identity_ok:
            return None
        for identity_row in identity_rows:
            if not isinstance(identity_row, dict) or not identity_row.get("paid_at"):
                continue
            try:
                stored_year = int(identity_row.get("tax_year"))
            except (TypeError, ValueError):
                continue
            if stored_year != tax_year:
                return _conflict_grant_result(
                    _record_packet_year_conflict(
                        PacketSnapshotYearConflict(
                            identity_row.get("analysis_id"),
                            stored_year,
                            tax_year,
                        ),
                        session_id,
                        session_user_id,
                        session_analysis_id,
                    ),
                    session_analysis_id,
                    session_user_id,
                    tax_year,
                    session_id,
                )
        return False

    def _paid_same_year_other_session():
        """A different ``cs_`` already holds this user's tax year.

        ``mark_packet_snapshot_paid`` loads only this run's snapshot rows.
        A paid snapshot on another analysis, or a non-conflict receipt with
        no snapshot, is invisible there. False means this session may mark
        the run. None is a lookup or receipt outage. Any other value is the
        duplicate helper's result and must not grant.
        """
        holder, holder_ok = lookup_packet_grant_for_tax_year(
            session_user_id,
            tax_year,
        )
        if not holder_ok:
            return None
        entitlement, entitlement_ok = lookup_packet_entitlement_for_tax_year(
            session_user_id,
            tax_year,
        )
        if not entitlement_ok:
            return None
        holders = []
        if isinstance(holder, str) and holder.startswith("cs_"):
            holders.append(holder)
        if isinstance(entitlement, dict) and not _is_conflict_analysis_id(
            entitlement.get("analysis_id")
        ):
            receipt_session = entitlement.get("packet_session_id")
            if isinstance(receipt_session, str) and receipt_session.startswith("cs_"):
                holders.append(receipt_session)
        if any(held != session_id for held in holders):
            return _same_year_duplicate_grant(
                session_analysis_id,
                session_user_id,
                tax_year,
                session_id,
            )
        return False

    def _save_grant_entitlement():
        """Insert this session's receipt, or the duplicate result if the year is taken.

        The partial unique index rejects a second non-conflict receipt.
        ``PACKET_YEAR_CLAIM_HELD`` means this ``cs_`` has no row. Clear a
        paid stamp this request may have just written, then store the
        ``conflict:`` receipt. A same-``cs_`` replay rereads its own row
        and is not this sentinel.
        """
        saved = save_packet_entitlement(
            session_analysis_id,
            session_user_id,
            tax_year,
            session_id,
        )
        if saved is not PACKET_YEAR_CLAIM_HELD:
            return saved
        released = release_packet_snapshot_paid_stamp(
            session_analysis_id,
            session_user_id,
            tax_year,
            session_id,
        )
        if released is None:
            return None
        return _same_year_duplicate_grant(
            session_analysis_id,
            session_user_id,
            tax_year,
            session_id,
        )

    if not isinstance(packet_payload, dict):
        # Keep the settled session as a same-year entitlement, but do not tell
        # confirm/webhook that a downloadable packet exists without its private
        # source document. A fresh analysis can reuse this receipt.
        # No document means save_packet_snapshot never runs, so the paid-other-year
        # scan has to happen here. A normal entitlement would unlock the charged year.
        paid_other_year = _paid_other_year_conflict()
        if paid_other_year is None:
            return None
        if paid_other_year:
            return paid_other_year
        same_year_other_session = _paid_same_year_other_session()
        if same_year_other_session is None:
            return None
        if same_year_other_session:
            return same_year_other_session
        saved_entitlement = _save_grant_entitlement()
        if saved_entitlement is STICKY_CONFLICT_RECEIPT:
            return PACKET_GRANT_CONFLICT_RECEIPT
        if not isinstance(saved_entitlement, dict):
            return saved_entitlement
        logger.error(
            "Persisted paid packet entitlement without its source document: %s",
            session_analysis_id,
        )
        return PACKET_GRANT_MISSING_SOURCE
    kind, history_ok = _history_year_disagreement(
        session_analysis_id,
        session_user_id,
        tax_year,
    )
    if not history_ok:
        return None
    try:
        history_ready = _ensure_packet_history_row(
            session_analysis_id,
            session_user_id,
            tax_year,
            ignore_profile_year=(kind == "profile"),
        )
    except PacketSnapshotYearConflict as exc:
        return _conflict_grant_result(
            _record_packet_year_conflict(
                exc,
                session_id,
                session_user_id,
                session_analysis_id,
            ),
            session_analysis_id,
            session_user_id,
            tax_year,
            session_id,
        )
    if history_ready is None:
        return None
    if not history_ready:
        paid_other_year = _paid_other_year_conflict()
        if paid_other_year is None:
            return None
        if paid_other_year:
            return paid_other_year
        same_year_other_session = _paid_same_year_other_session()
        if same_year_other_session is None:
            return None
        if same_year_other_session:
            return same_year_other_session
        saved_entitlement = _save_grant_entitlement()
        if saved_entitlement is STICKY_CONFLICT_RECEIPT:
            return PACKET_GRANT_CONFLICT_RECEIPT
        if not isinstance(saved_entitlement, dict):
            return saved_entitlement
        return PACKET_GRANT_MISSING_SOURCE
    # Another analysis may already hold this year under a different cs_.
    # Refuse before mark_packet_snapshot_paid stamps this run paid.
    same_year_other_session = _paid_same_year_other_session()
    if same_year_other_session is None:
        return None
    if same_year_other_session:
        return same_year_other_session
    try:
        entitlement_saved = mark_packet_snapshot_paid(
            session_analysis_id,
            session_user_id,
            tax_year,
            session_id,
        )
    except PacketSnapshotYearConflict as exc:
        return _conflict_grant_result(
            _record_packet_year_conflict(
                exc,
                session_id,
                session_user_id,
                session_analysis_id,
            ),
            session_analysis_id,
            session_user_id,
            tax_year,
            session_id,
        )
    if entitlement_saved is None:
        return None
    # Do not return the duplicate string blindly. mark used to collapse an
    # already-owned cs_ into that string without inserting a receipt. The
    # helper returns the duplicate sentinel only for a conflict: receipt.
    # ALREADY_GRANTED_ENTITLEMENT is paid, already-paid existing, or missing
    # source. Already-paid existing writes one refund receipt before it
    # returns. Paid and missing source do not.
    if (
        entitlement_saved is ALREADY_GRANTED_ENTITLEMENT
        or entitlement_saved == PACKET_GRANT_SAME_YEAR_DUPLICATE
    ):
        return _same_year_duplicate_grant(
            session_analysis_id,
            session_user_id,
            tax_year,
            session_id,
        )
    if not entitlement_saved:
        # The snapshot row disappeared (history delete, expiry). Do not INSERT
        # a replacement private document; keep the purchase as a receipt.
        latest_snapshot, latest_ok = get_packet_snapshot(
            session_analysis_id,
            session_user_id,
            tax_year=tax_year,
        )
        if not latest_ok:
            return None
        # The conditional paid update matched nothing. Another cs_ may have
        # stamped this row between the read and the write. Do not repair over
        # that owner or insert a normal entitlement for the loser.
        if _other_session_owns_paid_snapshot(latest_snapshot, session_id):
            return _same_year_duplicate_grant(
                session_analysis_id,
                session_user_id,
                tax_year,
                session_id,
            )
        history_row, history_ok = lookup_analysis_for_entitlement(
            session_analysis_id,
            session_user_id,
        )
        if not history_ok:
            return None
        if not latest_snapshot or not history_row:
            saved_entitlement = _save_grant_entitlement()
            if saved_entitlement is STICKY_CONFLICT_RECEIPT:
                return PACKET_GRANT_CONFLICT_RECEIPT
            if not isinstance(saved_entitlement, dict):
                return saved_entitlement
            return PACKET_GRANT_MISSING_SOURCE
        repaired = _save_grant_snapshot(packet_payload, paid=True)
        if repaired is True or repaired == PACKET_GRANT_YEAR_CONFLICT:
            return _conflict_grant_result(
                repaired,
                session_analysis_id,
                session_user_id,
                tax_year,
                session_id,
            )
        if not repaired:
            return None
    saved_entitlement = _save_grant_entitlement()
    if saved_entitlement is STICKY_CONFLICT_RECEIPT:
        return PACKET_GRANT_CONFLICT_RECEIPT
    if not isinstance(saved_entitlement, dict):
        return saved_entitlement
    # Success is a paid full snapshot. A teaser or unpaid row is not one,
    # even when the entitlement row was saved.
    stored_snapshot, stored_ok = get_packet_snapshot(
        session_analysis_id,
        session_user_id,
        tax_year=tax_year,
    )
    if not stored_ok:
        return None
    # Grant only a paid full row owned by this session. A different cs_ that
    # won the stamp is a second charge: one conflict receipt, then 409.
    if _other_session_owns_paid_snapshot(stored_snapshot, session_id):
        return _same_year_duplicate_grant(
            session_analysis_id,
            session_user_id,
            tax_year,
            session_id,
        )
    if (
        not _snapshot_is_paid_full(stored_snapshot)
        or stored_snapshot.get("packet_session_id") != session_id
    ):
        return PACKET_GRANT_MISSING_SOURCE
    # The independent entitlement/snapshot row is authoritative. History flags
    # help legacy clients but a deleted row or history outage cannot revoke a
    # settled purchase.
    history_patched = patch_analysis_result(
        session_analysis_id,
        session_user_id,
        {"packet_unlocked": True, "packet_session_id": session_id},
    )
    if history_patched is not True:
        logger.info("Packet entitlement saved without a history row: %s", session_analysis_id)
    mark_paid(
        session_analysis_id,
        session_id,
        user_id=session_user_id,
    )
    return True


def _grant_packet_from_session(session, analysis_id: str, user_id: str = "") -> bool:
    granted = _persist_packet_grant(session, analysis_id, user_id)
    if granted is None:
        raise HTTPException(
            status_code=503,
            detail="Payment was verified but could not be saved. Please retry.",
        )
    if granted == PACKET_GRANT_MISSING_SOURCE:
        raise HTTPException(status_code=409, detail=PACKET_MISSING_SOURCE_DETAIL)
    if granted == PACKET_GRANT_ALREADY_PAID_EXISTING:
        raise HTTPException(status_code=409, detail=PACKET_ALREADY_PAID_EXISTING_DETAIL)
    if granted == PACKET_GRANT_YEAR_CONFLICT:
        raise HTTPException(
            status_code=409,
            detail=(
                "PACKET_GRANT_YEAR_CONFLICT: this analysis already has a paid "
                "packet for a different tax year."
            ),
        )
    if granted == PACKET_GRANT_SAME_YEAR_DUPLICATE:
        raise HTTPException(status_code=409, detail=PACKET_SAME_YEAR_DUPLICATE_DETAIL)
    if granted == PACKET_GRANT_CONFLICT_RECEIPT:
        detail = _sticky_conflict_receipt_detail(
            analysis_id,
            user_id or packet_user_id_from_session(session) or "",
            _session_metadata(session).get("tax_year"),
        )
        if detail is STICKY_RECEIPT_READ_OUTAGE:
            raise HTTPException(
                status_code=503,
                detail=(
                    "Could not verify the saved packet for this charge. "
                    "Please retry."
                ),
            )
        raise HTTPException(status_code=409, detail=detail)
    if granted == PACKET_GRANT_YEAR_UNKNOWN:
        raise HTTPException(
            status_code=409,
            detail=(
                "PACKET_GRANT_YEAR_UNKNOWN: this checkout session has no tax year, "
                "and the saved packet does not name exactly one tax year."
            ),
        )
    return granted


def _analysis_with_history_suggestions(
    analysis_id: str,
    user_id: str,
    analysis: Optional[dict],
) -> Optional[dict]:
    """Fill harvest suggestions from saved analysis when compact JSON omits them."""
    if analysis and analysis.get("suggestions"):
        return analysis
    if not analysis_id or not user_id:
        return analysis
    record = get_analysis_by_id(analysis_id, user_id)
    if not record:
        record = get_analysis_by_result_analysis_id(analysis_id, user_id)
    result = record.get("result") if isinstance(record, dict) else None
    if not isinstance(result, dict) or not result.get("suggestions"):
        return analysis
    merged = dict(analysis or {})
    merged["suggestions"] = result["suggestions"]
    return merged


def _strict_packet_tax_year(value) -> Optional[int]:
    """Int year, or a digit string. Bool and float are not years.

    ``int(True)`` is 1 and ``int(2025.9)`` truncates. Checkout metadata still
    arrives as ``"2025"``, so strings keep parsing.
    """
    if isinstance(value, bool) or isinstance(value, float):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def _explicit_analysis_tax_year(analysis: Optional[dict]) -> tuple[Optional[int], bool]:
    """Parsed ``analysis_tax_year`` and whether a present value was rejected.

    A missing key or JSON null is not a veto. Bool, float, and any other
    non-integer are rejected. A digit string parses.
    """
    if not isinstance(analysis, dict) or analysis.get("analysis_tax_year") is None:
        return None, False
    parsed = _strict_packet_tax_year(analysis.get("analysis_tax_year"))
    if parsed is None:
        return None, True
    return parsed, False


def _packet_result_tax_year(result: Optional[dict]) -> Optional[int]:
    if not isinstance(result, dict):
        return None
    year = result.get("analysis_tax_year")
    profile = result.get("tax_profile")
    if year is None and isinstance(profile, dict):
        year = profile.get("tax_year")
    if year is None:
        return None
    return _strict_packet_tax_year(year)


def _record_packet_year_conflict(
    exc: PacketSnapshotYearConflict,
    session_id: str,
    user_id: str,
    analysis_id: str,
):
    """Store one refund receipt for a different tax year.

    The receipt helper is the only insert and the only ERROR log. None means
    that insert failed. Callers then retry (webhook 500, confirm 503). A later
    retry rereads the same primary key and does not log again.
    ``save_packet_entitlement`` is passed so tests can record the row.
    """
    try:
        charged_year = int(exc.requested_tax_year)
    except (TypeError, ValueError):
        return None
    try:
        stored_year = int(exc.stored_tax_year)
    except (TypeError, ValueError):
        stored_year = charged_year
    if not session_id:
        return None
    saved = save_packet_conflict_receipt(
        analysis_id,
        user_id,
        charged_year,
        session_id,
        paid_tax_year=stored_year,
        log_event=PACKET_GRANT_YEAR_CONFLICT,
        entitlement_writer=save_packet_entitlement,
    )
    if saved is ALREADY_GRANTED_ENTITLEMENT:
        # The session already granted. Do not stamp a snapshot or write again.
        return True
    if saved is None:
        return None
    return PACKET_GRANT_YEAR_CONFLICT


def _ensure_packet_history_row(
    analysis_id: str,
    user_id: str,
    tax_year: int,
    *,
    ignore_profile_year: bool = False,
) -> Optional[bool]:
    """Create or align a deletable history stub with the checkout tax year.

    True when a row is present and its year matches. False when it cannot be
    created or patched. None on outage. Does not change portfolio_analyses.id.

    ``ignore_profile_year`` is only for the grant path when the sole
    disagreement is ``tax_profile.tax_year``. The row is still created, a
    missing ``analysis_tax_year`` is still filled, and re-case still runs.
    The profile year is not raised on and not patched. Other callers keep
    the default and still treat a profile mismatch as a year conflict.
    """
    record, lookup_succeeded = lookup_analysis_for_entitlement(analysis_id, user_id)
    if not lookup_succeeded:
        return None
    if record:
        result = record.get("result") if isinstance(record.get("result"), dict) else {}
        profile = result.get("tax_profile") if isinstance(result.get("tax_profile"), dict) else {}
        try:
            stored_analysis_year = (
                int(result.get("analysis_tax_year"))
                if result.get("analysis_tax_year") is not None
                else None
            )
        except (TypeError, ValueError):
            stored_analysis_year = None
        try:
            stored_profile_year = (
                int(profile.get("tax_year")) if profile.get("tax_year") is not None else None
            )
        except (TypeError, ValueError):
            stored_profile_year = None
        embedded = result.get("analysis_id")
        embedded_needs_canonical = (
            isinstance(embedded, str)
            and _canonical_analysis_uuid(embedded) is not None
            and embedded != _canonical_analysis_uuid(embedded)
        )
        # A present int that differs is a conflict. Do not relabel the year.
        # A missing analysis_tax_year is not a disagreement when the profile
        # year matches. Fill year keys only when the resolved year is missing.
        stored_year = _packet_result_tax_year(result)
        analysis_disagrees = (
            stored_analysis_year is not None and stored_analysis_year != int(tax_year)
        )
        profile_disagrees = (
            stored_profile_year is not None and stored_profile_year != int(tax_year)
        )
        if analysis_disagrees or (profile_disagrees and not ignore_profile_year):
            disagreed = (
                stored_analysis_year if analysis_disagrees else stored_profile_year
            )
            raise PacketSnapshotYearConflict(
                embedded if isinstance(embedded, str) else analysis_id,
                disagreed,
                int(tax_year),
            )
        canonical_embedded = (
            _canonical_analysis_uuid(embedded) if embedded_needs_canonical else None
        )
        skip_recase = False
        if canonical_embedded is not None:
            other = canonical_history_embedded_on_other_row(
                user_id,
                canonical_embedded,
                str(record.get("id") or ""),
            )
            if other is None:
                return None
            skip_recase = other
        if stored_year == int(tax_year):
            if not embedded_needs_canonical or skip_recase:
                return True
            patched = patch_analysis_result(
                analysis_id,
                user_id,
                {"analysis_id": canonical_embedded},
            )
            if patched is None:
                return None
            return bool(patched)
        # Resolved year is missing. Fill only the missing year keys.
        patch = {}
        if stored_analysis_year is None:
            patch["analysis_tax_year"] = int(tax_year)
        if stored_profile_year is None and not ignore_profile_year:
            merged_profile = dict(profile)
            merged_profile["tax_year"] = int(tax_year)
            patch["tax_profile"] = merged_profile
        if embedded_needs_canonical and not skip_recase:
            patch["analysis_id"] = canonical_embedded
        if not patch:
            return True
        patched = patch_analysis_result(analysis_id, user_id, patch)
        if patched is None:
            return None
        return bool(patched)
    safe_result = {
        "analysis_id": analysis_id,
        "analysis_tax_year": int(tax_year),
        "tax_profile": {"tax_year": int(tax_year)},
        "packet_unlocked": False,
        "packet_session_id": None,
    }
    try:
        saved = save_analysis_history(
            user_id,
            "year-close-packet.csv",
            {},
            result_data=safe_result,
        )
    except HistoryInsertConflict:
        raced, race_ok = lookup_analysis_for_entitlement(analysis_id, user_id)
        if not race_ok:
            return None
        return bool(raced)
    return True if saved else False


def _history_year_disagreement(
    analysis_id: str,
    user_id: str,
    tax_year: int,
) -> tuple[Optional[str], bool]:
    """Classify a stored history year against the checkout year.

    Returns ``(kind, ok)``. ``ok`` is False on outage. ``kind`` is None when
    there is no row or no present int disagrees, ``"profile"`` when only
    ``tax_profile.tax_year`` disagrees, ``"analysis"`` when only
    ``analysis_tax_year`` disagrees, and ``"both"`` when both disagree.
    This read does not patch.
    """
    record, lookup_succeeded = lookup_analysis_for_entitlement(analysis_id, user_id)
    if not lookup_succeeded:
        return None, False
    if not isinstance(record, dict):
        return None, True
    result = record.get("result") if isinstance(record.get("result"), dict) else {}
    profile = result.get("tax_profile") if isinstance(result.get("tax_profile"), dict) else {}
    try:
        stored_analysis_year = (
            int(result.get("analysis_tax_year"))
            if result.get("analysis_tax_year") is not None
            else None
        )
    except (TypeError, ValueError):
        stored_analysis_year = None
    try:
        stored_profile_year = (
            int(profile.get("tax_year")) if profile.get("tax_year") is not None else None
        )
    except (TypeError, ValueError):
        stored_profile_year = None
    analysis_disagrees = (
        stored_analysis_year is not None and stored_analysis_year != int(tax_year)
    )
    profile_disagrees = (
        stored_profile_year is not None and stored_profile_year != int(tax_year)
    )
    if analysis_disagrees and profile_disagrees:
        return "both", True
    if analysis_disagrees:
        return "analysis", True
    if profile_disagrees:
        return "profile", True
    return None, True


def _checkout_blocks_before_snapshot_save(
    analysis_id: str,
    user_id: str,
    tax_year: int,
    *,
    paid_same_year: bool,
) -> bool:
    """Reject checkout conflicts before any snapshot write.

    True means a paid same-year snapshot whose only mismatch is
    ``tax_profile.tax_year``. The caller continues to ``already_paid`` and
    does not patch that profile. A paid snapshot in another int year uses
    ``PACKET_PAID_OTHER_YEAR_DETAIL``. Any other stored-year disagreement
    uses ``PACKET_HISTORY_YEAR_MISMATCH_DETAIL``.
    """
    rows, ok = list_packet_snapshots_for_identity(analysis_id, user_id)
    if not ok:
        raise HTTPException(
            status_code=503,
            detail="Could not load the saved packet snapshot. Please retry.",
        )
    for row in rows or []:
        if not isinstance(row, dict) or not row.get("paid_at"):
            continue
        try:
            stored_year = int(row.get("tax_year"))
        except (TypeError, ValueError):
            continue
        if stored_year != int(tax_year):
            raise HTTPException(status_code=409, detail=PACKET_PAID_OTHER_YEAR_DETAIL)
    kind, history_ok = _history_year_disagreement(analysis_id, user_id, int(tax_year))
    if not history_ok:
        raise HTTPException(
            status_code=503,
            detail="Could not save this analysis before checkout. Please retry.",
        )
    if kind is None:
        return False
    if paid_same_year and kind == "profile":
        return True
    raise HTTPException(status_code=409, detail=PACKET_HISTORY_YEAR_MISMATCH_DETAIL)


def _ensure_checkout_history(analysis_id: str, user_id: str, tax_year: int) -> None:
    """Fill a missing history year after the pre-save conflict check.

    A disagreeing year is 409 with the history-year detail and does not patch.
    A paid snapshot in another year is rejected before this runs.
    """
    try:
        ready = _ensure_packet_history_row(analysis_id, user_id, tax_year)
    except PacketSnapshotYearConflict:
        raise HTTPException(status_code=409, detail=PACKET_HISTORY_YEAR_MISMATCH_DETAIL)
    if not ready:
        raise HTTPException(
            status_code=503,
            detail="Could not save this analysis before checkout. Please retry.",
        )


def _is_persisted_same_year_packet_grant(
    analysis_id: str,
    session_id: str,
    user_id: str,
    session,
) -> Optional[bool]:
    """Accept a reused Checkout only when owner-scoped rows prove same-year entitlement."""
    source_analysis_id = packet_analysis_id_from_session(session)
    if (
        not session_id
        or not user_id
        or packet_session_id(session) != session_id
        or packet_user_id_from_session(session) != user_id
        or not source_analysis_id
        or source_analysis_id == "local-analysis"
        or not session_is_settled_packet(session)
    ):
        return False

    metadata = _session_metadata(session)
    session_year = _packet_result_tax_year(
        {"analysis_tax_year": metadata.get("tax_year")}
    )
    if session_year is None:
        session_year, year_ok = _resolve_packet_tax_year_for_identity(
            source_analysis_id,
            user_id,
        )
        if not year_ok:
            return None
    if session_year is None:
        return False

    packet_snapshot, snapshot_lookup_succeeded = get_packet_snapshot(
        analysis_id,
        user_id,
        tax_year=session_year,
    )
    if not snapshot_lookup_succeeded:
        return None
    if isinstance(packet_snapshot, dict):
        target_year = packet_snapshot.get("tax_year")
        try:
            target_year = int(target_year)
        except (TypeError, ValueError):
            target_year = None
        if (
            packet_snapshot.get("paid_at")
            and packet_snapshot.get("packet_session_id") == session_id
            and target_year == session_year
            and isinstance(packet_snapshot.get("packet_payload"), dict)
        ):
            return True
        return False

    # History JSON is user-writable in older installations. Only the private,
    # owner-scoped packet snapshot can prove a reused same-year grant.
    return False


def _payload_for_download(
    analysis_id: str,
    user_id: str,
    analysis: Optional[dict],
    tax_year: Optional[int] = None,
    session_id: Optional[str] = None,
    *,
    metadata_year: Optional[int] = None,
):
    """Read the paid year-scoped payload. Does not retrieve a Checkout session."""
    if isinstance(analysis, dict):
        supplied_id = str(analysis.get("analysis_id") or "").strip()
        if (
            supplied_id
            and supplied_id != "local-analysis"
            and not _analysis_ids_match(supplied_id, analysis_id)
        ):
            raise HTTPException(
                status_code=400,
                detail="The analysis ID does not match the paid packet.",
            )
    if tax_year is None:
        raise HTTPException(
            status_code=503,
            detail="Could not determine the packet tax year. Please retry.",
        )
    snapshot, lookup_succeeded = get_packet_snapshot(
        analysis_id,
        user_id,
        tax_year=tax_year,
    )
    if not lookup_succeeded:
        raise HTTPException(
            status_code=503,
            detail="Could not load the saved packet snapshot. Please retry.",
        )
    # Process memory is not payment. A missing or unpaid year-scoped row is 403.
    if not isinstance(snapshot, dict) or not snapshot.get("paid_at"):
        _packet_download_forbidden()
    payload = snapshot.get("packet_payload")
    if not isinstance(payload, dict) or not packet_payload_rows_match_counts(payload):
        # A paid teaser cannot be repaired in place. 409 matches a cleared row
        # and is not retried as an outage.
        raise HTTPException(status_code=409, detail=PACKET_MISSING_SOURCE_DETAIL)
    if session_id:
        stored_session_id = snapshot.get("packet_session_id")
        if stored_session_id and stored_session_id != session_id:
            # A different cs_ does not match, even when its metadata year does.
            _packet_download_forbidden()
        elif stored_session_id == session_id:
            # metadata_year is None for a legacy session and for Stripe outage
            # when the stored session already proved this row. Do not retrieve.
            if (
                metadata_year is not None
                and metadata_year != int(snapshot.get("tax_year"))
            ):
                _packet_download_forbidden()
        else:
            # No stored session. Only a readable metadata year can tie this cs_.
            if (
                metadata_year is None
                or metadata_year != int(snapshot.get("tax_year"))
            ):
                _packet_download_forbidden()
    return payload


def _checkout_session_id(value: object) -> str | None:
    if isinstance(value, str) and value.startswith("cs_"):
        return value
    return None


def _paid_entitlement_analysis_id(entitlement: object) -> str | None:
    """Analysis id on a real receipt. Missing and conflict rows stay unnamed."""
    if not isinstance(entitlement, dict) or _is_conflict_analysis_id(
        entitlement.get("analysis_id")
    ):
        return None
    raw = entitlement.get("analysis_id")
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    return cleaned or None


def _analysis_id_for_same_payment(
    user_id: str,
    tax_year: int,
    session_id: str,
) -> str | None:
    """Analysis id only when this Checkout Session's own receipt names one.

    The newest year receipt can belong to a different payment. A miss or
    outage omits the id. The grant already proved payment, so this lookup
    must not fail the entitlement response.
    """
    entitlement, entitlement_ok = lookup_packet_session_entitlement(
        user_id,
        tax_year,
        session_id,
    )
    if not entitlement_ok or not isinstance(entitlement, dict):
        return None
    if entitlement.get("packet_session_id") != session_id:
        return None
    return _paid_entitlement_analysis_id(entitlement)


def _paid_year_entitlement_body(
    tax_year: int,
    session_id: str,
    analysis_id: str | None,
) -> dict:
    body = {"paid": True, "tax_year": int(tax_year), "session_id": session_id}
    # Omit the id when no receipt row names one. Grant-only callers compare
    # the body exactly and must not see an empty field.
    if analysis_id:
        body["analysis_id"] = analysis_id
    return body


def _with_season_unlock(body: dict, user_id: str, tax_year: int) -> dict:
    """Add season_unlocked only while SEASON_UNLOCK is on."""
    if not season_unlock_enabled():
        return body
    unlocked, lookup_ok = has_season_unlock(user_id, tax_year)
    if not lookup_ok:
        raise HTTPException(
            status_code=503,
            detail="Could not verify existing packet access. Please retry.",
        )
    return {**body, "season_unlocked": unlocked}


@app.get(
    "/api/year-close-packet/entitlement",
    responses={
        503: {"description": "Could not verify existing packet access"},
    },
)
async def get_year_close_packet_entitlement(
    tax_year: Annotated[int, Query(ge=2000, le=2100)],
    user_id: Annotated[str, Depends(get_current_user)],
):
    """Whether this signed-in user already paid for the tax year.

    Reads the durable grant, then the entitlement row. Never calls Stripe,
    so a paid year cannot create a Checkout Session here. When the grant
    names a session, the analysis id is included only if that same payment's
    receipt names one. A different payment's receipt is not paired in.

    When SEASON_UNLOCK is on, the body includes season_unlocked from
    has_season_unlock. The flag is off by default, and then this body
    stays paid, tax_year, and session_id.
    """
    session_id, grant_ok = lookup_packet_grant_for_tax_year(user_id, tax_year)
    if not grant_ok:
        raise HTTPException(
            status_code=503,
            detail="Could not verify existing packet access. Please retry.",
        )
    session_id = _checkout_session_id(session_id)
    entitled_analysis_id = None
    if session_id:
        # The grant already proved payment. Naming the receipt's analysis is
        # optional, and only the receipt for this session counts. A lookup
        # failure must not turn this response into 503.
        entitled_analysis_id = _analysis_id_for_same_payment(
            user_id,
            tax_year,
            session_id,
        )
    else:
        entitlement, entitlement_ok = lookup_packet_entitlement_for_tax_year(
            user_id,
            tax_year,
        )
        if not entitlement_ok:
            raise HTTPException(
                status_code=503,
                detail="Could not verify existing packet access. Please retry.",
            )
        if isinstance(entitlement, dict):
            session_id = _checkout_session_id(entitlement.get("packet_session_id"))
            entitled_analysis_id = _paid_entitlement_analysis_id(entitlement)
    if session_id:
        return _with_season_unlock(
            _paid_year_entitlement_body(
                int(tax_year),
                session_id,
                entitled_analysis_id,
            ),
            user_id,
            int(tax_year),
        )
    return _with_season_unlock(
        {"paid": False, "tax_year": int(tax_year)},
        user_id,
        int(tax_year),
    )


@app.post(
    "/api/year-close-packet/checkout",
    responses={
        400: {"description": "Missing analysis_id"},
        502: {"description": "Stripe checkout session creation failed"},
        503: {"description": "Stripe TEST keys required or Stripe is not configured"},
    },
)
async def create_year_close_packet_checkout(
    body: PacketCheckoutRequest,
    user_id: Annotated[str, Depends(get_current_user)],
):
    """Create a NEW Stripe Checkout Session for the $49 Year-close packet.

    Does not reuse /api/tips/checkout or TipJar price IDs.
    Staging / local always uses Stripe TEST keys (never live).
    """
    requested_analysis_id = _require_canonical_analysis_id(body.analysis_id)

    analysis = body.analysis
    guest_packet_payload = None
    record = None
    if requested_analysis_id == "local-analysis":
        if not isinstance(analysis, dict):
            raise HTTPException(
                status_code=400,
                detail="This analysis has no stable ID. Reload it before starting checkout.",
            )
        analysis_id = _canonical_analysis_id(str(uuid.uuid4()))
        if not copy_packet_payload_to_id(
            requested_analysis_id,
            analysis_id,
            user_id,
            analysis,
        ):
            raise HTTPException(
                status_code=409,
                detail="This analysis has no owner-scoped private snapshot. Re-run it before checkout.",
            )
        analysis = {**analysis, "analysis_id": analysis_id}
    else:
        record, lookup_succeeded = lookup_analysis_for_entitlement(
            requested_analysis_id,
            user_id,
        )
        if not lookup_succeeded:
            raise HTTPException(
                status_code=503,
                detail="Could not verify this analysis before checkout. Please retry.",
            )
        analysis_id = requested_analysis_id
        if record:
            result = record.get("result")
            if isinstance(result, dict):
                stored_analysis_id = str(result.get("analysis_id") or "").strip()
                if stored_analysis_id and not _analysis_ids_match(
                    stored_analysis_id, analysis_id
                ):
                    raise HTTPException(
                        status_code=400,
                        detail="The analysis ID does not match the saved analysis.",
                    )
                if analysis is None:
                    analysis = result
        elif not isinstance(analysis, dict) or not _analysis_ids_match(
            str(analysis.get("analysis_id") or ""), analysis_id
        ):
            raise HTTPException(
                status_code=400,
                detail="This analysis has no matching stable ID. Reload it before checkout.",
            )
        if not isinstance(analysis, dict):
            analysis = {"analysis_id": analysis_id}
        elif not analysis.get("analysis_id"):
            analysis = {**analysis, "analysis_id": analysis_id}
        elif not _analysis_ids_match(str(analysis.get("analysis_id") or ""), analysis_id):
            raise HTTPException(
                status_code=400,
                detail="The analysis ID does not match the checkout request.",
            )
        analysis = {**analysis, "analysis_id": analysis_id}
        owner = packet_store_owner(analysis_id)
        if owner == "":
            # Blank guest rows are not owned by this caller. Adopt only after
            # an exact payload match, and only once checkout commits below.
            guest_packet_payload = claimable_guest_packet_payload(
                analysis_id,
                user_id,
                analysis,
            )
            if guest_packet_payload is None:
                raise HTTPException(
                    status_code=409,
                    detail="This guest snapshot must be restored from its matching analysis before checkout.",
                )
        elif not packet_store_belongs_to_user(analysis_id, user_id):
            raise HTTPException(
                status_code=409,
                detail="This analysis snapshot belongs to another user.",
            )

    analysis = _analysis_with_history_suggestions(analysis_id, user_id, analysis)
    packet_api_key = _configure_packet_stripe()
    scoped_tax_year = _packet_result_tax_year(analysis)
    if scoped_tax_year is None and isinstance(record, dict):
        history_result = record.get("result")
        scoped_tax_year = _packet_result_tax_year(
            history_result if isinstance(history_result, dict) else None
        )
    if scoped_tax_year is None:
        scoped_tax_year = _packet_result_tax_year(guest_packet_payload)
    durable_snapshot = None
    if scoped_tax_year is None:
        # No caller year. More than one entitlement year is ambiguous. A
        # snapshot must not break that tie or open Stripe.
        entitlements, entitlements_ok = lookup_packet_entitlements_for_analysis(
            user_id,
            analysis_id,
        )
        if not entitlements_ok:
            raise HTTPException(
                status_code=503,
                detail="Could not verify existing packet access. Please retry.",
            )
        entitlement_years = set()
        for row in entitlements:
            if not isinstance(row, dict):
                continue
            try:
                entitlement_years.add(int(row.get("tax_year")))
            except (TypeError, ValueError):
                continue
        if len(entitlement_years) > 1:
            raise HTTPException(status_code=409, detail=PACKET_YEAR_AMBIGUOUS_DETAIL)
        # Do not ilike + limit 1. One paid row can name the year. More than
        # one paid row is ambiguous and must not open Stripe.
        snapshot_rows, snapshots_ok = list_packet_snapshots_for_identity(
            analysis_id,
            user_id,
        )
        if not snapshots_ok:
            raise HTTPException(
                status_code=503,
                detail="Could not load the saved packet snapshot. Please retry.",
            )
        paid_rows = [
            row for row in snapshot_rows if isinstance(row, dict) and row.get("paid_at")
        ]
        if len(paid_rows) > 1:
            raise HTTPException(status_code=409, detail=PACKET_YEAR_AMBIGUOUS_DETAIL)
        if len(paid_rows) == 1:
            durable_snapshot = paid_rows[0]
        elif len(snapshot_rows) == 1:
            durable_snapshot = snapshot_rows[0]
        if isinstance(durable_snapshot, dict):
            try:
                scoped_tax_year = int(durable_snapshot.get("tax_year"))
            except (TypeError, ValueError):
                scoped_tax_year = None
            if scoped_tax_year is None:
                column_payload = durable_snapshot.get("packet_payload")
                scoped_tax_year = _packet_result_tax_year(
                    column_payload if isinstance(column_payload, dict) else None
                )
    else:
        durable_snapshot, snapshot_lookup_succeeded = get_packet_snapshot(
            analysis_id,
            user_id,
            tax_year=scoped_tax_year,
        )
        if not snapshot_lookup_succeeded:
            raise HTTPException(
                status_code=503,
                detail="Could not load the saved packet snapshot. Please retry.",
            )
    if isinstance(durable_snapshot, dict) and durable_snapshot.get("paid_at"):
        paid_payload = durable_snapshot.get("packet_payload")
        if (
            not isinstance(paid_payload, dict)
            or not packet_payload_rows_match_counts(paid_payload)
        ):
            # A cleared or counts-only paid row is not a source document.
            # Do not rebuild it from PACKET_STORE and do not call it expired.
            raise HTTPException(status_code=409, detail=PACKET_MISSING_SOURCE_DETAIL)
    packet_snapshot = (
        durable_snapshot.get("packet_payload")
        if isinstance(durable_snapshot, dict)
        else None
    )
    if not isinstance(packet_snapshot, dict) and guest_packet_payload is not None:
        packet_snapshot = guest_packet_payload
    if not isinstance(packet_snapshot, dict) and packet_store_belongs_to_user(
        analysis_id, user_id
    ):
        packet_snapshot = get_payload(analysis_id)
    if (
        isinstance(durable_snapshot, dict)
        and not durable_snapshot.get("paid_at")
        and isinstance(durable_snapshot.get("packet_payload"), dict)
        and not packet_payload_rows_match_counts(durable_snapshot.get("packet_payload"))
        and packet_store_belongs_to_user(analysis_id, user_id)
    ):
        memory_payload = get_payload(analysis_id)
        if isinstance(memory_payload, dict) and packet_payload_rows_match_counts(
            memory_payload
        ):
            # The unpaid save below overwrites the teaser with this full copy.
            packet_snapshot = memory_payload
    tax_year = scoped_tax_year
    if tax_year is None:
        raise HTTPException(status_code=409, detail=PACKET_SNAPSHOT_EXPIRED_DETAIL)
    existing_session_id, grant_lookup_succeeded = lookup_packet_grant_for_tax_year(
        user_id,
        tax_year,
    )
    if not grant_lookup_succeeded:
        raise HTTPException(
            status_code=503,
            detail="Could not verify existing packet access. Please retry.",
        )
    if not existing_session_id:
        entitlement, entitlement_lookup_succeeded = lookup_packet_entitlement_for_tax_year(
            user_id,
            tax_year,
        )
        if not entitlement_lookup_succeeded:
            raise HTTPException(
                status_code=503,
                detail="Could not verify existing packet access. Please retry.",
            )
        if entitlement:
            try:
                prior_session = stripe.checkout.Session.retrieve(
                    entitlement["packet_session_id"],
                    api_key=packet_api_key,
                )
            except stripe.StripeError as e:
                logger.error("Year-close packet entitlement retrieve error: %s", e)
                raise HTTPException(
                    status_code=503,
                    detail="Could not verify the prior packet payment. Please retry.",
                )
            prior_metadata = _session_metadata(prior_session)
            try:
                prior_tax_year = int(prior_metadata.get("tax_year"))
            except (TypeError, ValueError):
                prior_tax_year = None
            if (
                not session_is_settled_packet(prior_session)
                or packet_session_id(prior_session) != entitlement["packet_session_id"]
                or packet_user_id_from_session(prior_session) != user_id
                or prior_tax_year != tax_year
                or not _analysis_ids_match(
                    packet_analysis_id_from_session(prior_session),
                    str(entitlement.get("analysis_id") or ""),
                )
            ):
                raise HTTPException(
                    status_code=503,
                    detail="The prior packet payment could not be verified for this tax year.",
                )
            existing_session_id = entitlement["packet_session_id"]
    if existing_session_id:
        if (
            not isinstance(packet_snapshot, dict)
            or not packet_payload_rows_match_counts(packet_snapshot)
        ):
            # Year entitlement is known before the counts-only 409 below, so a
            # paid user is not told the snapshot expired. An unsellable copy
            # is still not stored as the paid packet.
            raise HTTPException(status_code=409, detail=PACKET_MISSING_SOURCE_DETAIL)
        paid_same_year = False
        if isinstance(durable_snapshot, dict) and durable_snapshot.get("paid_at"):
            try:
                paid_same_year = int(durable_snapshot.get("tax_year")) == int(tax_year)
            except (TypeError, ValueError):
                paid_same_year = False
        skip_history_fill = _checkout_blocks_before_snapshot_save(
            analysis_id,
            user_id,
            int(tax_year),
            paid_same_year=paid_same_year,
        )
        sticky_row, sticky_ok = lookup_packet_session_entitlement(
            user_id,
            int(tax_year),
            existing_session_id,
        )
        if not sticky_ok:
            raise HTTPException(
                status_code=503,
                detail="Could not verify existing packet access. Please retry.",
            )
        if isinstance(sticky_row, dict) and _is_conflict_analysis_id(
            sticky_row.get("analysis_id")
        ):
            raise HTTPException(status_code=409, detail=PACKET_CONFLICT_RECEIPT_DETAIL)
        try:
            saved = save_packet_snapshot(
                analysis_id,
                user_id,
                tax_year,
                packet_snapshot,
                session_id=existing_session_id,
                paid=True,
            )
        except PacketSnapshotYearConflict:
            raise HTTPException(status_code=409, detail=PACKET_PAID_OTHER_YEAR_DETAIL)
        if not saved:
            raise HTTPException(
                status_code=503,
                detail="Could not save the packet snapshot. Please retry.",
            )
        if not skip_history_fill:
            _ensure_checkout_history(analysis_id, user_id, tax_year)
        saved_entitlement = save_packet_entitlement(
            analysis_id,
            user_id,
            tax_year,
            existing_session_id,
        )
        if saved_entitlement is STICKY_CONFLICT_RECEIPT:
            raise HTTPException(status_code=409, detail=PACKET_CONFLICT_RECEIPT_DETAIL)
        if not saved_entitlement:
            raise HTTPException(
                status_code=503,
                detail="Could not save the packet entitlement. Please retry.",
            )
        if guest_packet_payload is not None and not adopt_guest_packet(
            analysis_id, user_id, guest_packet_payload
        ):
            raise HTTPException(
                status_code=503,
                detail="Could not save the packet snapshot. Please retry.",
            )
        upsert_packet_payload(analysis_id, user_id, packet_snapshot)
        mark_paid(analysis_id, existing_session_id, user_id=user_id)
        try:
            patch_analysis_result(
                analysis_id,
                user_id,
                {"packet_unlocked": True, "packet_session_id": existing_session_id},
            )
        except Exception as exc:
            logger.warning("Could not update packet-unlocked history flags: %s", exc)
        return {
            "already_paid": True,
            "session_id": existing_session_id,
            "analysis_id": analysis_id,
            "product": PACKET_PRODUCT_NAME,
            "amount": PACKET_AMOUNT_CENTS,
        }
    if (
        not isinstance(packet_snapshot, dict)
        or not packet_payload_rows_match_counts(packet_snapshot)
    ):
        raise HTTPException(status_code=409, detail=PACKET_SNAPSHOT_EXPIRED_DETAIL)
    _checkout_blocks_before_snapshot_save(
        analysis_id,
        user_id,
        int(tax_year),
        paid_same_year=False,
    )
    try:
        saved_checkout = save_packet_snapshot(
            analysis_id,
            user_id,
            tax_year,
            packet_snapshot,
        )
    except PacketSnapshotYearConflict:
        raise HTTPException(status_code=409, detail=PACKET_PAID_OTHER_YEAR_DETAIL)
    if not saved_checkout:
        raise HTTPException(
            status_code=503,
            detail="Could not securely save the packet before checkout. Please retry.",
        )
    _ensure_checkout_history(analysis_id, user_id, tax_year)

    success_url = (
        f"{FRONTEND_URL}/dashboard?packet_session={{CHECKOUT_SESSION_ID}}"
        f"&packet_analysis={quote(str(analysis_id), safe='')}"
    )
    cancel_url = f"{FRONTEND_URL}/dashboard?packet_canceled=1"
    # Idempotency key is the primary double-charge guard. Stripe returns the
    # original Checkout Session when this user, analysis, and tax year are
    # replayed. Packet calls pass api_key= and never assign stripe.api_key.
    idempotency_key = _packet_checkout_idempotency_key(
        user_id,
        analysis_id,
        int(tax_year),
    )

    try:
        session = stripe.checkout.Session.create(
            mode="payment",
            line_items=packet_checkout_line_items(int(tax_year)),
            custom_text=packet_checkout_custom_text(),
            success_url=success_url,
            cancel_url=cancel_url,
            metadata={
                "product": PACKET_METADATA_PRODUCT,
                "analysis_id": analysis_id,
                "user_id": user_id,
                "tax_year": str(tax_year),
            },
            idempotency_key=idempotency_key,
            api_key=packet_api_key,
        )
        if guest_packet_payload is not None and not adopt_guest_packet(
            analysis_id, user_id, guest_packet_payload
        ):
            raise HTTPException(
                status_code=503,
                detail="Could not save the packet snapshot. Please retry.",
            )
        upsert_packet_payload(analysis_id, user_id, packet_snapshot)
        return {
            "checkout_url": session.url,
            "session_id": session.id,
            "analysis_id": analysis_id,
            "product": PACKET_PRODUCT_NAME,
            "amount": PACKET_AMOUNT_CENTS,
            "stripe_mode": "test" if packet_requires_test_stripe() else "live",
        }
    except stripe.StripeError as e:
        logger.error(f"Year-close packet checkout error: {e}")
        raise HTTPException(status_code=502, detail="Failed to create checkout session")


@app.post("/api/year-close-packet/confirm")
async def confirm_year_close_packet(
    body: PacketConfirmRequest,
    user_id: Annotated[str, Depends(get_current_user)],
):
    """Unlock download after Stripe Checkout returns to staging (session_id)."""
    session_id = (body.session_id or "").strip()
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id is required")

    packet_api_key = _configure_packet_stripe()

    try:
        session = stripe.checkout.Session.retrieve(session_id, api_key=packet_api_key)
    except stripe.StripeError as e:
        logger.error(f"Year-close packet session retrieve error: {e}")
        raise HTTPException(status_code=502, detail="Failed to verify checkout session")

    metadata = _session_metadata(session)
    if metadata.get("product") != PACKET_METADATA_PRODUCT:
        raise HTTPException(status_code=403, detail="Checkout session is not a year-close packet.")

    # Checkout metadata is canonical. Client IDs may confirm that they are
    # returning to the same run, but can never supply a missing server ID.
    analysis_id = packet_analysis_id_from_session(session)
    if not analysis_id:
        raise HTTPException(status_code=400, detail="analysis_id is required")
    if analysis_id == "local-analysis" or packet_user_id_from_session(session) != user_id:
        raise HTTPException(
            status_code=403,
            detail="Checkout session does not belong to this analysis.",
        )
    for supplied_id in (body.packet_analysis, body.analysis_id):
        if not supplied_id or supplied_id == "local-analysis":
            continue
        supplied_canonical = (
            _canonical_analysis_id(supplied_id) if isinstance(supplied_id, str) else None
        )
        if supplied_canonical and not _analysis_ids_match(supplied_canonical, analysis_id):
            raise HTTPException(
                status_code=400,
                detail="The checkout session does not match this analysis.",
            )

    status_value = (
        session.get("status")
        if isinstance(session, dict)
        else getattr(session, "status", None)
    )
    payment_status_value = (
        session.get("payment_status")
        if isinstance(session, dict)
        else getattr(session, "payment_status", None)
    )
    status = str(status_value or "").lower()
    payment_status = str(payment_status_value or "").lower()
    if status == "expired":
        raise HTTPException(
            status_code=410,
            detail="This checkout session expired. Start a new checkout.",
        )
    if status == "open" or (status == "complete" and payment_status != "paid"):
        raise HTTPException(
            status_code=409,
            detail="This checkout session is still open. Resume it to finish payment.",
        )

    if isinstance(body.analysis, dict):
        raw_supplied = body.analysis.get("analysis_id")
        supplied_id = (
            _canonical_analysis_id(raw_supplied) if isinstance(raw_supplied, str) else ""
        ) or ""
        if supplied_id and not _analysis_ids_match(supplied_id, analysis_id):
            raise HTTPException(
                status_code=400,
                detail="The analysis ID does not match the paid packet.",
            )
        if packet_store_owner(analysis_id) == "":
            guest_payload = claimable_guest_packet_payload(
                analysis_id,
                user_id,
                body.analysis,
            )
            if guest_payload is not None:
                adopt_guest_packet(analysis_id, user_id, guest_payload)

    if not _grant_packet_from_session(session, analysis_id, user_id=user_id):
        logger.info(
            "year-close packet confirm 403 session_present=1 analysis_id=%s",
            analysis_id,
        )
        raise HTTPException(
            status_code=403,
            detail="Checkout session does not unlock the year-close packet.",
        )
    return {
        "paid": True,
        "product": PACKET_PRODUCT_NAME,
        "analysis_id": analysis_id,
    }


@app.post("/api/year-close-packet/webhook")
async def year_close_packet_webhook(request: Request):
    """Grant packet access only from a verified, settled Stripe Checkout event."""
    payload = await request.body()
    webhook_secret = os.environ.get("STRIPE_WEBHOOK_SECRET") or ""
    sig = request.headers.get("stripe-signature")

    if not webhook_secret:
        logger.error("STRIPE_WEBHOOK_SECRET is not configured")
        raise HTTPException(status_code=503, detail="Stripe webhook is not configured")
    if not sig:
        raise HTTPException(status_code=400, detail="Stripe-Signature header is required")
    try:
        event = stripe.Webhook.construct_event(payload, sig, webhook_secret)
    except stripe.SignatureVerificationError:
        raise HTTPException(status_code=400, detail="Invalid Stripe webhook signature")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid webhook payload")

    event_type = event.get("type") if isinstance(event, dict) else getattr(event, "type", "")
    data = event.get("data") if isinstance(event, dict) else getattr(event, "data", None)
    session_obj = (data or {}).get("object") if isinstance(data, dict) else getattr(data, "object", None)

    if event_type not in (
        "checkout.session.completed",
        "checkout.session.async_payment_succeeded",
    ):
        return {"received": True, "granted": False}

    analysis_id = packet_analysis_id_from_session(session_obj)
    if not analysis_id:
        return {"received": True, "granted": False}

    granted = _persist_packet_grant(session_obj, analysis_id, packet_user_id_from_session(session_obj))
    if granted is None:
        raise HTTPException(
            status_code=500,
            detail="Unable to persist packet payment; Stripe may retry this event.",
        )
    if granted == PACKET_GRANT_YEAR_UNKNOWN:
        raise HTTPException(
            status_code=500,
            detail=(
                "PACKET_GRANT_YEAR_UNKNOWN: this checkout session has no tax year, "
                "and the saved packet does not name exactly one tax year."
            ),
        )
    # Non-grant results ack with granted false. A losing session whose year is
    # already paid has its refund receipt written inside the grant, once per cs_.
    return {"received": True, "granted": granted is True}


def _identity_paid_snapshot(
    analysis_id: str,
    user_id: str,
    session_id: Optional[str] = None,
) -> Optional[bool]:
    """True when this user has a live paid snapshot for the analysis.

    None means the snapshot list is unavailable. A session id limits the check
    to a row tied to that Checkout session. This is an ownership probe, not a
    PDF source, and it does not unlock anything.
    """
    rows, ok = list_packet_snapshots_for_identity(analysis_id, user_id)
    if not ok:
        return None
    for row in rows:
        if not isinstance(row, dict) or not row.get("paid_at"):
            continue
        if session_id is not None and row.get("packet_session_id") != session_id:
            continue
        return True
    return False


def _packet_download_forbidden() -> None:
    raise HTTPException(
        status_code=403,
        detail="Year-close packet download requires payment.",
    )


def _packet_download_entitlement_unavailable() -> None:
    raise HTTPException(
        status_code=503,
        detail="Could not verify the saved packet entitlement. Please retry.",
    )


def _download_entitlement_row_matches(
    row: Any,
    analysis_id: str,
    tax_year: int,
    session_id: Optional[str],
) -> bool:
    """True for this user's analysis when the row is the same year or this cs_."""
    if not isinstance(row, dict) or _is_conflict_analysis_id(row.get("analysis_id")):
        return False
    stored_id = str(row.get("analysis_id") or "").strip()
    if not stored_id or not _analysis_ids_match(stored_id, analysis_id):
        return False
    stored_session = row.get("packet_session_id")
    if not isinstance(stored_session, str) or not stored_session.startswith("cs_"):
        return False
    if session_id and stored_session == session_id:
        return True
    try:
        return int(row.get("tax_year")) == int(tax_year)
    except (TypeError, ValueError):
        return False


def _download_session_entitlement_matches(
    row: Any,
    analysis_id: str,
    session_id: str,
) -> bool:
    """True when the (user, year, cs_) primary key is this analysis, not a refund."""
    if not isinstance(row, dict) or _is_conflict_analysis_id(row.get("analysis_id")):
        return False
    stored_id = str(row.get("analysis_id") or "").strip()
    if not stored_id or not _analysis_ids_match(stored_id, analysis_id):
        return False
    stored_session = row.get("packet_session_id")
    if isinstance(stored_session, str) and stored_session != session_id:
        return False
    return True


def _download_has_matching_entitlement(
    analysis_id: str,
    user_id: str,
    tax_year: int,
    session_id: Optional[str],
) -> Optional[bool]:
    """Same-year receipt or this cs_ receipt for this user and analysis.

    None is an outage. A conflict receipt and another analysis's year receipt
    are not a match. A live Checkout object is not a receipt.
    """
    rows, rows_ok = lookup_packet_entitlements_for_analysis(user_id, analysis_id)
    if rows_ok:
        for row in rows or []:
            if _download_entitlement_row_matches(row, analysis_id, tax_year, session_id):
                return True
    session_ok = True
    if isinstance(session_id, str) and session_id.startswith("cs_"):
        sticky, session_ok = lookup_packet_session_entitlement(
            user_id,
            int(tax_year),
            session_id,
        )
        if session_ok and _download_session_entitlement_matches(
            sticky,
            analysis_id,
            session_id,
        ):
            return True
    if not rows_ok or not session_ok:
        return None
    return False


def _refuse_download_without_paid_source(
    analysis_id: str,
    user_id: str,
    tax_year: int,
    session_id: Optional[str],
    payload: Any = None,
) -> None:
    """403 when nobody paid. 409 when a receipt has no downloadable PDF.

    Does not render a PDF. An unpaid row whose payload passes
    ``packet_payload_rows_match_counts`` is still being finalized: the receipt
    is on file and confirm must stamp ``paid_at``. Missing, null, and
    counts-only rows stay ``PACKET_MISSING_SOURCE_DETAIL``.
    """
    entitled = _download_has_matching_entitlement(
        analysis_id,
        user_id,
        tax_year,
        session_id,
    )
    if entitled is None:
        _packet_download_entitlement_unavailable()
    if entitled and packet_payload_rows_match_counts(payload):
        raise HTTPException(status_code=409, detail=PACKET_FINALIZING_DETAIL)
    if entitled:
        raise HTTPException(status_code=409, detail=PACKET_MISSING_SOURCE_DETAIL)
    _packet_download_forbidden()


def _owner_has_real_download_entitlement(analysis_id: str, user_id: str) -> bool:
    """True when this authenticated user holds a real receipt for the year.

    The key is (user, canonical analysis id, tax year). A conflict receipt,
    another analysis, and another user are not a match. False is a real miss.
    An outage raises 503. This does not render a PDF and does not grant.
    """
    tax_year, year_ok = _resolve_packet_tax_year_for_identity(analysis_id, user_id)
    if not year_ok:
        _packet_download_entitlement_unavailable()
    if tax_year is None:
        return False
    entitled = _download_has_matching_entitlement(
        analysis_id,
        user_id,
        int(tax_year),
        None,
    )
    if entitled is None:
        _packet_download_entitlement_unavailable()
    return bool(entitled)


def _authorize_packet_download_identity(
    analysis_id: str,
    session_id: Optional[str],
    user_id: str,
    session=None,
    *,
    durable_year: Optional[int] = None,
) -> str:
    """Authorize session, user, and analysis identity.

    Wrong identity is 403. This does not grant, unlock, or retrieve Checkout.
    Callers pass the one session object from the download handler. A Stripe
    outage with durable_year set is the paid row whose packet_session_id
    matches the caller. A request with no session id resolves a tax year only
    to tell a real receipt from a miss. The snapshot check still refuses a PDF
    when that receipt has no usable document.
    """
    if analysis_id == "local-analysis":
        raise HTTPException(
            status_code=400,
            detail="Re-run this analysis to download its packet.",
        )

    if session_id and session is None:
        if durable_year is None:
            raise HTTPException(
                status_code=503,
                detail="Could not verify the Checkout session. Please retry.",
            )
        owned = _identity_paid_snapshot(analysis_id, user_id, session_id=session_id)
        if owned is None:
            _packet_download_entitlement_unavailable()
        if owned:
            return analysis_id
        raise HTTPException(
            status_code=503,
            detail="Could not verify the Checkout session. Please retry.",
        )

    if session is not None:
        session_user = packet_user_id_from_session(session)
        if session_user and session_user != user_id:
            _packet_download_forbidden()
        if session_grants_packet(session, analysis_id):
            # Settled packet for this user and analysis. Do not unlock yet.
            return analysis_id
        if is_packet_paid(analysis_id, user_id=user_id):
            return analysis_id
        session_analysis = packet_analysis_id_from_session(session)
        names_this_analysis = bool(session_analysis) and _analysis_ids_match(
            session_analysis,
            analysis_id,
        )
        if names_this_analysis or not session_analysis:
            owned = _identity_paid_snapshot(analysis_id, user_id)
            if owned is None:
                _packet_download_entitlement_unavailable()
            if owned:
                return analysis_id
            _packet_download_forbidden()
        same_year_grant = _is_persisted_same_year_packet_grant(
            analysis_id,
            session_id,
            user_id,
            session,
        )
        if same_year_grant is None:
            _packet_download_entitlement_unavailable()
        if same_year_grant:
            return analysis_id
        tied = _identity_paid_snapshot(analysis_id, user_id, session_id=session_id)
        if tied is None:
            _packet_download_entitlement_unavailable()
        if tied:
            return analysis_id
        _packet_download_forbidden()

    if is_packet_paid(analysis_id, user_id=user_id):
        return analysis_id
    owned = _identity_paid_snapshot(analysis_id, user_id)
    if owned is None:
        _packet_download_entitlement_unavailable()
    if owned:
        return analysis_id
    # No session id reached this tail. Look up the owner's receipt before 403.
    # A real receipt continues into the year-scoped snapshot check, which
    # returns 409 for a missing, unpaid, null, or counts-only document and
    # still does not render a PDF. No receipt stays 403.
    if _owner_has_real_download_entitlement(analysis_id, user_id):
        return analysis_id
    _packet_download_forbidden()


def _authorized_packet_download(
    analysis_id: str,
    session_id: Optional[str],
    user_id: str,
    tax_year: Optional[int] = None,
    session=None,
) -> str:
    """Year-scoped paid check. Uses the session object already retrieved."""
    if analysis_id == "local-analysis":
        raise HTTPException(
            status_code=400,
            detail="Re-run this analysis to download its packet.",
        )
    if tax_year is None:
        raise HTTPException(
            status_code=503,
            detail="Could not determine the packet tax year. Please retry.",
        )
    snapshot, lookup_succeeded = get_packet_snapshot(
        analysis_id,
        user_id,
        tax_year=tax_year,
    )
    if not lookup_succeeded:
        raise HTTPException(
            status_code=503,
            detail="Could not verify the saved packet entitlement. Please retry.",
        )
    # The client confirms Checkout before download. Do not grant, stamp, or
    # rewrite the analysis id to the session spelling on this request. A
    # sticky in-memory paid flag is not a paid snapshot for this year.
    # An unpaid or missing row is 403 only when this user has no receipt for
    # the analysis. A receipt plus a payload that already passes the row check
    # is 409 finalizing, still not a PDF. Missing, null, and counts-only stay
    # the missing-source 409.
    if isinstance(snapshot, dict):
        if not snapshot.get("paid_at"):
            _refuse_download_without_paid_source(
                analysis_id,
                user_id,
                int(tax_year),
                session_id,
                snapshot.get("packet_payload"),
            )
        if not isinstance(snapshot.get("packet_payload"), dict):
            raise HTTPException(status_code=409, detail=PACKET_MISSING_SOURCE_DETAIL)
        stored_session_id = snapshot.get("packet_session_id")
        if stored_session_id:
            if session_id and session_id != stored_session_id:
                _packet_download_forbidden()
            # No session, or Stripe could not be read and the caller already
            # matched this stored session: do not retrieve. A readable session
            # is checked against the row before a PDF is authorized.
            if session_id and session is not None:
                metadata = _session_metadata(session)
                try:
                    settled_tax_year = int(metadata.get("tax_year"))
                except (TypeError, ValueError):
                    settled_tax_year = None
                if (
                    packet_session_id(session) != stored_session_id
                    or not session_is_settled_packet(session)
                    or packet_user_id_from_session(session) != user_id
                    or metadata.get("product") != PACKET_METADATA_PRODUCT
                    or (
                        settled_tax_year is not None
                        and settled_tax_year != int(snapshot.get("tax_year"))
                    )
                ):
                    _packet_download_forbidden()
        if not packet_payload_rows_match_counts(snapshot.get("packet_payload")):
            # A paid counts-only teaser is not a source document. 409, not a PDF.
            # A mismatched session already returned 403 above.
            raise HTTPException(status_code=409, detail=PACKET_MISSING_SOURCE_DETAIL)
        return analysis_id
    _refuse_download_without_paid_source(
        analysis_id,
        user_id,
        int(tax_year),
        session_id,
    )
    return analysis_id


def _resolve_download_tax_year(
    analysis_id: str,
    user_id: str,
    analysis: Optional[dict],
    session_id: Optional[str],
    *,
    metadata_year: Optional[int] = None,
    durable_year: Optional[int] = None,
) -> int:
    """Pick one tax year for a download. Never leave the snapshot read unscoped.

    A Stripe outage with a paid row for this session uses that row's year.
    When Checkout metadata names a tax year, that year wins. Only an explicit
    integer ``analysis_tax_year`` can veto it. Bool and float are rejected.
    ``tax_profile.tax_year`` is not a body year. With no session year, a
    profile-only body uses the identity year. An explicit integer that is not
    that identity year is a 403. History does not veto the session year.
    """
    if durable_year is not None:
        return int(durable_year)
    explicit_year, explicit_rejected = _explicit_analysis_tax_year(analysis)
    if session_id and metadata_year is not None:
        if explicit_rejected or (
            explicit_year is not None and explicit_year != metadata_year
        ):
            _packet_download_forbidden()
        return int(metadata_year)

    if explicit_rejected:
        _packet_download_forbidden()
    if explicit_year is not None:
        identity_year, year_ok = _resolve_packet_tax_year_for_identity(
            analysis_id, user_id
        )
        if not year_ok:
            raise HTTPException(
                status_code=503,
                detail="Could not verify the saved packet entitlement. Please retry.",
            )
        if identity_year is None or explicit_year != identity_year:
            _packet_download_forbidden()
        return int(explicit_year)

    year, year_ok = _resolve_packet_tax_year_for_identity(analysis_id, user_id)
    if not year_ok:
        raise HTTPException(
            status_code=503,
            detail="Could not verify the saved packet entitlement. Please retry.",
        )
    if year is None:
        raise HTTPException(
            status_code=503,
            detail="Could not determine the packet tax year. Please retry.",
        )
    return int(year)


def _retrieve_packet_download_session(session_id: str):
    """One Checkout retrieve for a download.

    Returns ``(session, metadata_year, failed)``. ``failed`` is configure or
    retrieve failure. Callers do not retrieve again.
    """
    try:
        api_key = _configure_packet_stripe()
    except HTTPException:
        return None, None, True
    try:
        session = stripe.checkout.Session.retrieve(session_id, api_key=api_key)
    except (stripe.StripeError, HTTPException):
        return None, None, True
    metadata_year = _packet_result_tax_year(
        {"analysis_tax_year": _session_metadata(session).get("tax_year")}
    )
    return session, metadata_year, False


def _durable_paid_snapshot_year(analysis_id: str, user_id: str, session_id: str):
    """Tax year of the paid row tied to this Checkout session.

    ``(year, True)`` is durable proof. ``(None, True)`` is a real miss.
    ``(None, False)`` is an outage, including a non-int tax year on the row.
    """
    rows, ok = list_packet_snapshots_for_identity(analysis_id, user_id)
    if not ok:
        return None, False
    for row in rows:
        if not isinstance(row, dict) or not row.get("paid_at"):
            continue
        if row.get("packet_session_id") != session_id:
            continue
        try:
            return int(row.get("tax_year")), True
        except (TypeError, ValueError):
            return None, False
    return None, True


def _download_packet_pdf(
    analysis_id: str,
    user_id: str,
    session_id: Optional[str],
    analysis: Optional[dict],
):
    """Authorize and render one download. At most one Session.retrieve."""
    analysis_id = _require_canonical_analysis_id(analysis_id)
    if isinstance(analysis, dict):
        raw_embedded = analysis.get("analysis_id")
        if isinstance(raw_embedded, str) and raw_embedded.strip():
            embedded = _canonical_analysis_id(raw_embedded)
            if embedded:
                analysis = {**analysis, "analysis_id": embedded}
    session = None
    metadata_year = None
    durable_year = None
    if session_id:
        session, metadata_year, failed = _retrieve_packet_download_session(session_id)
        if failed:
            durable_year, proof_ok = _durable_paid_snapshot_year(
                analysis_id,
                user_id,
                session_id,
            )
            if not proof_ok or durable_year is None:
                raise HTTPException(
                    status_code=503,
                    detail="Could not verify the Checkout session. Please retry.",
                )
            session = None
            metadata_year = None
    analysis_id = _authorize_packet_download_identity(
        analysis_id,
        session_id,
        user_id,
        session,
        durable_year=durable_year,
    )
    tax_year = _resolve_download_tax_year(
        analysis_id,
        user_id,
        analysis,
        session_id,
        metadata_year=metadata_year,
        durable_year=durable_year,
    )
    analysis_id = _authorized_packet_download(
        analysis_id,
        session_id,
        user_id,
        tax_year=tax_year,
        session=session,
    )
    payload = _payload_for_download(
        analysis_id,
        user_id,
        analysis,
        tax_year=tax_year,
        session_id=session_id,
        metadata_year=metadata_year,
    )
    payload = _payload_for_packet_render(
        payload,
        analysis_id,
        user_id,
        tax_year,
    )
    return render_packet_pdf(payload)


def _saved_analysis_result_for_packet(
    analysis_id: str,
    user_id: str,
    tax_year: int,
    payload: dict,
) -> Optional[dict]:
    """Owner-scoped saved analysis for a paid download. None if it does not match."""
    record = get_analysis_by_id(analysis_id, user_id)
    if not isinstance(record, dict):
        return None
    stored_owner = str(record.get("user_id") or "").strip()
    if stored_owner and stored_owner != user_id:
        return None
    result = record.get("result")
    if not isinstance(result, dict):
        return None
    payload_id = str(payload.get("analysis_id") or "").strip()
    result_id = str(result.get("analysis_id") or "").strip()
    record_id = str(record.get("id") or "").strip()
    # get_analysis_by_id already resolved this owner row by id, embedded
    # analysis_id, or alias. A canonical row returned for a legacy id is the
    # same analysis. Keep the payload on that download or the resolved row.
    if payload_id and not (
        _analysis_ids_match(payload_id, analysis_id)
        or (result_id and _analysis_ids_match(payload_id, result_id))
        or (record_id and _analysis_ids_match(payload_id, record_id))
    ):
        return None
    years: list[int] = []
    result_year = _packet_result_tax_year(result)
    if result_year is not None:
        years.append(result_year)
    summary = result.get("summary")
    realized = summary.get("realized_summary") if isinstance(summary, dict) else None
    if isinstance(realized, dict):
        realized_year = _strict_packet_tax_year(realized.get("tax_year"))
        if realized_year is not None:
            years.append(realized_year)
    if not years or any(year != int(tax_year) for year in years):
        return None
    return result


def _payload_for_packet_render(
    payload: dict,
    analysis_id: str,
    user_id: str,
    tax_year: Optional[int],
) -> dict:
    """Fill whole-export summary totals for a paid legacy partial-1099 packet.

    Loads the owner's saved analysis only after download authorization. The
    stored snapshot is left unchanged.
    """
    if tax_year is None or not legacy_partial_1099_summary(payload):
        return payload
    analysis = _saved_analysis_result_for_packet(
        analysis_id,
        user_id,
        int(tax_year),
        payload,
    )
    return payload_with_recomputed_summary_totals(
        payload,
        analysis,
        tax_year=int(tax_year),
    )


@app.get("/api/year-close-packet/download")
async def download_year_close_packet_get(
    analysis_id: Annotated[str, Query()],
    user_id: Annotated[str, Depends(get_current_user)],
    session_id: Annotated[Optional[str], Query()] = None,
):
    """Download the paid packet PDF. Unpaid requests are 403."""
    pdf_bytes = _download_packet_pdf(analysis_id, user_id, session_id, None)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="year-close-packet.pdf"',
            "Cache-Control": "private, no-store",
        },
    )


@app.post("/api/year-close-packet/download")
async def download_year_close_packet_post(
    body: PacketDownloadRequest,
    user_id: Annotated[str, Depends(get_current_user)],
):
    """Download the paid packet PDF. Unpaid requests are 403.

    The JSON body is not a PDF source. The owner-year snapshot is.
    """
    pdf_bytes = _download_packet_pdf(
        body.analysis_id,
        user_id,
        body.session_id,
        body.analysis,
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="year-close-packet.pdf"'
        },
    )


_PUSH_SAVE_ERRORS = {
    PUSH_INVALID: (400, "Push subscription is invalid."),
    PUSH_CONFLICT: (409, "Push subscription could not be saved."),
    PUSH_UNAVAILABLE: (503, "Could not save push subscription."),
    PUSH_LIMIT: (400, "Too many push devices are registered for this account."),
}


def _push_admin_or_error(request: Request) -> None:
    """Broadcasts stay closed unless a long server-only key matches the header."""
    configured = os.environ.get("PUSH_ADMIN_KEY", "")
    try:
        admin_key = configured.encode("ascii")
    except UnicodeEncodeError:
        admin_key = b""
    if len(admin_key) < _PUSH_ADMIN_MIN_BYTES:
        raise HTTPException(status_code=503, detail="Push broadcast is not configured.")
    provided = request.headers.get("x-push-admin-key", "")
    try:
        provided_key = provided.encode("ascii")
    except UnicodeEncodeError:
        provided_key = None
    if provided_key is None or not hmac.compare_digest(provided_key, admin_key):
        raise HTTPException(status_code=403, detail="Push broadcast is not authorized.")


def _deliver_owned_push(rows: list, notification: PushNotification) -> dict:
    if not VAPID_PRIVATE_KEY or not VAPID_PUBLIC_KEY:
        raise HTTPException(status_code=503, detail="VAPID keys are not configured.")
    return deliver_push(
        rows,
        notification.model_dump(),
        webpush=webpush,
        vapid_private_key=VAPID_PRIVATE_KEY,
        vapid_claims_sub=f"mailto:{VAPID_CLAIM_EMAIL}",
        delete_subscription=lambda row: db_delete_push_subscription(
            row.get("id"),
            user_id=row.get("user_id"),
        ),
    )


def _public_subscription(row: dict) -> dict:
    return {
        "id": row.get("id"),
        "created_at": row.get("created_at"),
        "expiration_time_ms": row.get("expiration_time_ms"),
    }


@app.post("/push/subscribe")
async def subscribe_to_push(
    subscription: PushSubscription,
    request: Request,
    user_id: Annotated[str, Depends(get_current_user)],
):
    """Store a push endpoint for the authenticated user only."""
    _enforce_push_mutation_quota(request)
    result = db_save_push_subscription(user_id, subscription.model_dump())
    if result in _PUSH_SAVE_ERRORS:
        status, detail = _PUSH_SAVE_ERRORS[result]
        raise HTTPException(status_code=status, detail=detail)
    return {"message": "Subscription stored"}

@app.post("/push/unsubscribe")
async def unsubscribe_from_push(
    subscription: PushSubscription,
    user_id: Annotated[str, Depends(get_current_user)],
):
    """Remove only the authenticated user's matching push endpoint."""
    row, lookup_ok = db_get_push_subscription_for_user(user_id, subscription.endpoint)
    if not lookup_ok:
        raise HTTPException(status_code=503, detail="Could not check push subscription.")
    if row is None:
        return {"message": "Subscription not found"}
    deleted = db_delete_push_subscription(row.get("id"), user_id=user_id)
    if deleted is None:
        raise HTTPException(status_code=503, detail="Could not remove push subscription.")
    if not deleted:
        return {"message": "Subscription not found"}
    return {"message": "Subscription removed"}

@app.get("/push/subscriptions")
async def get_subscriptions(user_id: Annotated[str, Depends(get_current_user)]):
    """Owner metadata only. Endpoint URLs and keys are not returned."""
    rows = db_list_push_subscriptions(user_id)
    if rows is None:
        raise HTTPException(status_code=503, detail="Could not load push subscriptions.")
    public_rows = [_public_subscription(row) for row in rows]
    return {"count": len(public_rows), "subscriptions": public_rows}

@app.post("/push/send")
async def send_push_notification(notification: PushNotification, request: Request):
    """Broadcast only with the server-only PUSH_ADMIN_KEY header."""
    _push_admin_or_error(request)
    rows = db_list_push_subscriptions()
    if rows is None:
        raise HTTPException(status_code=503, detail="Could not load push subscriptions.")
    return _deliver_owned_push(rows, notification)

@app.post("/push/test")
async def test_push_notification(
    request: Request,
    user_id: Annotated[str, Depends(get_current_user)],
    body: Optional[PushTestRequest] = None,
):
    """Send a test to the caller's own devices, never to anyone else's."""
    _enforce_push_mutation_quota(request)
    endpoint = body.endpoint if body is not None else None
    if endpoint:
        row, lookup_ok = db_get_push_subscription_for_user(user_id, endpoint)
        if not lookup_ok:
            raise HTTPException(status_code=503, detail="Could not verify push subscription.")
        if row is None:
            raise HTTPException(status_code=404, detail="Push subscription not found.")
        rows = [row]
    else:
        rows = db_list_push_subscriptions(user_id)
        if rows is None:
            raise HTTPException(status_code=503, detail="Could not load push subscriptions.")
    notification = PushNotification(
        title="Test Notification",
        body="This is a test notification from OptionsTaxHub!",
        tag="test",
    )
    return _deliver_owned_push(rows, notification)

def run():
    # Local default is 8011. Render injects $PORT — do not hardcode 8011 in production.
    port = int(os.environ.get("PORT", 8011))
    host = os.environ.get("HOST", "0.0.0.0")  # Bind to all interfaces for Render and other platforms
    # Only enable auto-reload in local development; never in production (breaks container envs)
    is_dev = os.environ.get("ENVIRONMENT", "production").lower() == "development"
    import uvicorn
    uvicorn.run("main:app", host=host, port=port, reload=is_dev)

if __name__ == "__main__":
    run()
