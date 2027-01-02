"""
Pydantic models for OptionsTaxHub portfolio analysis and tax-loss harvesting.

These models define the data structures used throughout the tax engine,
CSV parsing, wash-sale detection, and harvesting suggestion pipeline.

DISCLAIMER: This is for educational/simulation purposes only — not financial or tax advice.
"""

from __future__ import annotations

from datetime import date, datetime
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_serializer


# --- Enums ---


class TransCode(str, Enum):
    """Transaction type codes matching Robinhood CSV export format."""

    BUY = "Buy"
    SELL = "Sell"
    # Options transaction codes
    STO = "STO"  # Sell to Open
    BTC = "BTC"  # Buy to Close
    BTO = "BTO"  # Buy to Open
    STC = "STC"  # Sell to Close
    OEXP = "OEXP"  # Option Expiration
    OASGN = "OASGN"  # Option Assignment
    OEXCS = "OEXCS"  # Option Exercise
    OCA = "OCA"  # Option Corporate Action
    # Corporate action / account activity codes
    SPR = "SPR"  # Stock Split / Reverse Split
    ROC = "ROC"  # Return of Capital
    # Robinhood income / corporate-action codes (silently skipped — no lot effect)
    CDIV = "CDIV"  # Cash Dividend payout
    SLIP = "SLIP"  # Stock Lending Income Payment
    SPL = "SPL"   # Stock Price / Split Adjustment (Robinhood variant)
    BCXL = "BCXL"  # Buy Order Cancelled — no lot created
    REC = "REC"   # Receive / Dividend Reinvestment deposit
    # Non-trading account activity (skipped during parsing)
    ACH = "ACH"  # ACH Deposit / Withdrawal
    RTP = "RTP"  # Instant Bank Transfer
    FUTSWP = "FUTSWP"  # Futures / Event Contract Sweep
    MINT = "MINT"  # Margin Interest


class FilingStatus(str, Enum):
    """IRS filing status for tax bracket determination."""

    SINGLE = "single"
    MARRIED_FILING_JOINTLY = "married_filing_jointly"
    MARRIED_FILING_SEPARATELY = "married_filing_separately"
    HEAD_OF_HOUSEHOLD = "head_of_household"


class AssetType(str, Enum):
    """Type of financial asset."""

    STOCK = "stock"
    OPTION = "option"


# --- Transaction & Position Models ---


class Transaction(BaseModel):
    """
    A single transaction from a Robinhood CSV export.

    Maps to columns: Activity Date, Process Date, Settle Date,
    Instrument, Description, Trans Code, Quantity, Price, Amount
    """

    activity_date: date
    process_date: Optional[date] = None
    settle_date: Optional[date] = None
    instrument: str = Field(..., description="Ticker symbol (e.g., AAPL)")
    description: str = ""
    trans_code: TransCode
    quantity: float = Field(..., ge=0)
    price: float = Field(..., ge=0)
    amount: float = Field(..., description="Total dollar amount (negative for buys)")
    asset_type: AssetType = AssetType.STOCK
    is_quantity_out: bool = Field(
        default=False,
        description="True when Robinhood Quantity ends in S (shares/contracts out)",
    )
    # Empty on a single unlabeled upload so today's book stays one account.
    account_label: Optional[str] = None


class TaxLot(BaseModel):
    """
    An individual tax lot representing shares purchased at a specific time and price.

    Tax lots are the fundamental unit for gain/loss calculations and
    wash-sale rule tracking. Uses FIFO (first-in, first-out) by default.
    """

    symbol: str
    description: str = ""  # Full contract description (e.g. "TSLA Call 1/17 $250")
    quantity: float = Field(..., ge=0)
    cost_basis_per_share: float = Field(..., ge=0)
    total_cost_basis: float = Field(..., ge=0)
    purchase_date: date
    current_price: Optional[float] = None
    asset_type: AssetType = AssetType.STOCK
    contract_label: Optional[str] = None

    # Computed fields populated during analysis
    unrealized_pnl: Optional[float] = None
    unrealized_pnl_pct: Optional[float] = None
    holding_period_days: Optional[int] = None
    is_long_term: Optional[bool] = None
    wash_sale_disallowed: float = 0.0  # Amount of loss disallowed by wash-sale rule
    is_short_position: bool = False  # True for STO (sold-to-open) short option lots
    # Quote provenance. Empty unless a price was applied for this lot.
    price_source: Optional[Literal["live", "csv"]] = None
    price_provider: Optional[str] = None
    price_as_of: Optional[str] = None
    # fill: seeded from the purchase. stated: a CSV current_price column.
    # fixture: the pinned sample price. Cleared when a live quote replaces it.
    price_kind: Optional[Literal["fill", "stated", "fixture"]] = None
    account_label: Optional[str] = None
    account_name: Optional[str] = None


class Position(BaseModel):
    """
    Aggregated position summary for a single symbol.

    Combines all tax lots for a symbol into a single view
    for dashboard display.
    """

    position_id: str  # Stable unique key: "{symbol}:{asset_type}" for DataGrid row IDs
    symbol: str
    display_label: Optional[str] = None
    quantity: float
    avg_cost_basis: float
    total_cost_basis: float
    current_price: Optional[float] = None
    market_value: Optional[float] = None
    unrealized_pnl: Optional[float] = None
    unrealized_pnl_pct: Optional[float] = None
    earliest_purchase_date: Optional[date] = None
    holding_period_days: Optional[int] = None
    is_long_term: Optional[bool] = None
    asset_type: AssetType = AssetType.STOCK
    tax_lots: list[TaxLot] = []
    wash_sale_risk: bool = False
    manual_review_required: bool = False
    manual_review_reason: str = ""
    price_source: Optional[Literal["live", "csv"]] = None
    price_provider: Optional[str] = None
    price_as_of: Optional[str] = None


# --- Wash-Sale Models ---


class WashSaleFlag(BaseModel):
    """
    Flags a transaction pair that triggers the IRS wash-sale rule.

    The wash-sale rule disallows a loss deduction when substantially identical
    securities are purchased within a 61-day window (30 days before or after the sale).
    The disallowed loss is added to the cost basis of the replacement shares.
    """

    symbol: str
    sale_date: date
    sale_quantity: float
    sale_loss: float  # The loss on the sale (positive number)
    repurchase_date: date
    repurchase_quantity: float
    disallowed_loss: float  # Amount of loss disallowed
    adjusted_cost_basis: float  # New cost basis for replacement shares
    explanation: str = ""
    # Original lot acquisition when present. Optional so wash_sale.py can stay
    # unchanged; 1099 vs export classifies term from this vs sale/repurchase.
    purchase_date: Optional[date] = None
    account_label: Optional[str] = None


# Worst-first rollup used by the chain chip: differs, then on_1099_only,
# then not_on_1099, then not_compared, then matches.
WashReconcileStatus = Literal[
    "matches",
    "differs",
    "not_on_1099",
    "on_1099_only",
    "not_compared",
]


class WashReplacementBuy(BaseModel):
    """One buy the explainer lists inside the 61-day window. Display only."""

    activity_date: date
    quantity: float
    price: float
    cash_cost: float
    allocated_quantity: float
    allocated_disallowed: float
    explained_basis: float
    account_label: Optional[str] = None
    account_name: Optional[str] = None


class WashClosedLot(BaseModel):
    """One FIFO lot closed by a hop. Display only. Does not feed tax totals."""

    quantity: float
    purchase_date: Optional[date] = None
    holding_days: Optional[int] = None


class WashSaleHop(BaseModel):
    """One loss sale in a wash chain. Does not feed tax totals."""

    hop_id: str
    hop_index: int
    symbol: str
    asset_type: str = "stock"
    sale_date: date
    sale_quantity: float
    # None when the sale could not be tied to one trade. Never a guessed zero.
    proceeds: Optional[float] = None
    cost_basis: Optional[float] = None
    loss: float
    replacement_buys: list[WashReplacementBuy] = []
    disallowed_loss: float
    engine_disallowed_loss: Optional[float] = None
    form_1099_wash: Optional[float] = None
    engine_adjusted_cost_basis: Optional[float] = None
    original_purchase_date: Optional[date] = None
    original_holding_days: Optional[int] = None
    carryover_days: Optional[int] = None
    tacked_acquisition_date: Optional[date] = None
    # Every closed lot. A single tacked date is set only when they all share one.
    closed_lots: list[WashClosedLot] = []
    # v1 does not carry a disallowance from an earlier sale. Left empty.
    carried_in_disallowed: Optional[float] = None
    engine_sale_loss: Optional[float] = None
    explained_loss_with_carry: Optional[float] = None
    plain_english: str = ""
    reconcile_status: WashReconcileStatus = "not_on_1099"
    difference: Optional[float] = None
    # Display only. "" | "no_1099" | "ambiguous" | "over_cap" | "unidentified"
    # | "unallocated" | "option" | "unclassified" | "overlap" | "unassigned"
    # | "unknown".
    # Not a tax field.
    not_compared_reason: str = ""
    account_label: Optional[str] = None
    account_name: Optional[str] = None
    cross_account: bool = False
    permanent_disallowance: bool = False


class WashSaleChain(BaseModel):
    """One wash-sale flag for the explainer.

    Each flag is its own hop: the loss sale, its replacement buys, the
    disallowed amount, the engine's adjusted basis and holding period for
    that replacement, and the 1099 reconcile. A later sale is a separate
    chain. The chip and the headline are that hop. chain_id is that hop.
    """

    chain_id: str
    symbol: str
    reconcile_status: WashReconcileStatus = "not_on_1099"
    difference: Optional[float] = None
    plain_english: str = ""
    hops: list[WashSaleHop] = []
    cross_account: bool = False
    permanent_disallowance: bool = False
    # Form 8949 guidance. Empty when this chain has nothing to say.
    code_w_line: str = ""


HarvestBuyKind = Literal[
    "regular_buy",
    "recurring_buy",
    "fractional_buy",
    "dividend_reinvestment",
    "bought_call",
    "short_put",
]


class HarvestTriggerBuy(BaseModel):
    """One replacement acquisition inside the 30-day window. Display only."""

    activity_date: date
    kind: HarvestBuyKind
    quantity: float
    share_equivalent: float
    disallowed_loss: float
    account_label: Optional[str] = None
    account_name: Optional[str] = None
    permanent_disallowance: bool = False


class HarvestCheck(BaseModel):
    """One ticker with an open losing stock lot.

    The free payload keeps the symbol and ``trigger_count``. Dollars, dates,
    and ``triggers`` are filled only for the sample or a season unlock.
    """

    symbol: str
    trigger_count: int = 0
    clean: bool = True
    open_loss: Optional[float] = None
    disallowed_loss: Optional[float] = None
    earliest_clean_sell_date: Optional[date] = None
    safe_rebuy_date: Optional[date] = None
    triggers: list[HarvestTriggerBuy] = []
    permanent_disallowance: bool = False
    line: str = ""
    as_of: date


# --- Tax Profile Models ---


class TaxProfile(BaseModel):
    """
    User's tax profile for estimating tax impact of harvesting decisions.

    Stored in Supabase linked to user account.
    """

    user_id: Optional[str] = None
    filing_status: FilingStatus = FilingStatus.SINGLE
    estimated_annual_income: float = Field(
        default=75000.0, ge=0, description="Estimated total annual income (W-2 + other)"
    )
    state: str = Field(default="", description="US state abbreviation for state tax rate")
    tax_year: int = Field(default=2026, ge=2024, le=2026)
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class TaxEstimate(BaseModel):
    """Estimated tax impact for a specific gain or loss."""

    short_term_rate: float = Field(..., description="Marginal short-term (ordinary income) rate")
    long_term_rate: float = Field(..., description="Long-term capital gains rate")
    niit_applies: bool = Field(
        default=False, description="Whether 3.8% Net Investment Income Tax applies"
    )
    effective_rate: float = Field(..., description="Effective rate for this specific gain/loss")
    estimated_tax: float = Field(
        ..., description="Estimated tax owed (positive) or saved (negative)"
    )


# --- Harvesting Suggestion Models ---


class ReplacementCandidate(BaseModel):
    """A suggested replacement security for tax-loss harvesting."""

    symbol: str
    name: str = ""
    reason: str = Field(
        ...,
        description="Why this is similar but not substantially identical (avoids wash-sale)",
    )


class HarvestingSuggestion(BaseModel):
    """
    A tax-loss harvesting recommendation for a specific position.

    Identifies positions with unrealized losses that can be sold to realize
    a tax-deductible loss, along with replacement candidates to maintain
    market exposure while avoiding the wash-sale rule.

    DISCLAIMER: For educational/simulation purposes only — not financial or tax advice.
    """

    symbol: str
    suggestion_id: str = ""
    display_label: str = ""
    lot_details: str = ""
    action: str = "SELL"
    quantity: float
    current_price: Optional[float] = None
    cost_basis_per_share: float
    estimated_loss: float = Field(
        ..., description="Total estimated loss from selling (positive number)"
    )
    tax_savings_estimate: float = Field(
        ..., description="Estimated tax savings from harvesting this loss"
    )
    holding_period_days: int
    is_long_term: bool
    wash_sale_risk: bool = Field(
        default=False,
        description="Whether selling now would trigger a wash-sale due to recent purchases",
    )
    wash_sale_explanation: str = ""
    manual_review_required: bool = False
    manual_review_reason: str = ""
    replacement_candidates: list[ReplacementCandidate] = []
    ai_explanation: str = Field(
        default="", description="AI-generated explanation of this suggestion"
    )
    ai_generated: bool = Field(
        default=False, description="Whether AI was used for this suggestion"
    )
    priority: int = Field(
        default=0, description="Priority ranking (1 = highest tax benefit)"
    )
    price_source: Optional[Literal["live", "csv"]] = None
    price_provider: Optional[str] = None
    price_as_of: Optional[str] = None
    price_note: str = ""


class Form1099BLot(BaseModel):
    """One 1099-B proceeds row parsed from a Robinhood consolidated statement."""

    symbol: str = ""
    cusip: str = ""
    description: str = ""
    quantity: float = 0.0
    date_sold: Optional[date] = None
    date_acquired: Optional[date] = None
    proceeds: float = 0.0
    # None means the 1099-B left basis blank or printed "...". Explicit 0.00 stays 0.0.
    cost_basis: Optional[float] = None
    cost_basis_blank: bool = False
    wash_sale_disallowed: float = 0.0
    gain_or_loss: float = 0.0
    term: str = "short"
    covered: bool = True
    form_8949_box: str = ""
    additional_info: str = ""
    is_aggregate: bool = False


class LotMatchRow(BaseModel):
    """One row of the lot-matched 1099-B worksheet."""

    status: str
    symbol: str = ""
    description: str = ""
    quantity: float = 0.0
    date_sold_1099: Optional[date] = None
    export_trade_date: Optional[date] = None
    export_settle_date: Optional[date] = None
    proceeds_1099: float = 0.0
    proceeds_export: float = 0.0
    cost_basis_1099: Optional[float] = None
    cost_basis_export: float = 0.0
    wash_sale_disallowed: float = 0.0


class LotMatchReport(BaseModel):
    """Same-year 1099-B lots matched to CSV FIFO closes."""

    matched: list[LotMatchRow] = Field(default_factory=list)
    gap: list[LotMatchRow] = Field(default_factory=list)
    unmatched: list[LotMatchRow] = Field(default_factory=list)
    matched_count: int = 0
    gap_count: int = 0
    unmatched_count: int = 0
    totals_ok: bool = True
    lot_proceeds_total: float = 0.0
    lot_cost_basis_total: float = 0.0
    lot_wash_total: float = 0.0


class Supplemental1099Summary(BaseModel):
    """Parsed reconciliation context from an optional Robinhood 1099 PDF."""

    source_filename: str = ""
    broker_name: str = ""
    tax_year: Optional[int] = None
    short_term_proceeds: float = 0.0
    short_term_cost_basis: float = 0.0
    short_term_wash_sale_disallowed: float = 0.0
    short_term_net_gain: float = 0.0
    long_term_proceeds: float = 0.0
    long_term_cost_basis: float = 0.0
    long_term_wash_sale_disallowed: float = 0.0
    long_term_net_gain: float = 0.0
    referenced_symbols: list[str] = []
    matched_symbols: list[str] = []
    insights: list[str] = []
    lots: list[Form1099BLot] = Field(default_factory=list)
    contains_1099_da: bool = False


class CostBasisCorrection(BaseModel):
    """One paid correction on a flagged cost-basis row."""

    kind: Literal["csv", "manual", "confirm_zero"]
    total_basis: Optional[float] = None
    date_acquired: Optional[date] = None


class CostBasisCheckRow(BaseModel):
    """One flagged sale on the cost basis check card."""

    row_id: str
    symbol: str = ""
    description: str = ""
    account: str = ""
    quantity: float = 0.0
    proceeds: float = 0.0
    date_sold: Optional[date] = None
    date_acquired: Optional[date] = None
    original_date_acquired: Optional[date] = None
    form_8949_box: str = ""
    box_assumed: bool = False
    reason: str = ""
    reported_basis: Optional[float] = None
    reported_basis_blank: bool = False
    csv_total_basis: Optional[float] = None
    csv_date_acquired: Optional[date] = None
    offer_csv_basis: bool = False
    review_needed: bool = False
    review_reason: str = ""
    is_option: bool = False
    is_aggregate: bool = False
    wash_amount: Optional[float] = None
    wash_permanent: bool = False
    correction: Optional[CostBasisCorrection] = None
    column_e_basis: Optional[float] = None
    adjustment_code: str = ""
    adjustment_amount: Optional[float] = None
    gain_loss: Optional[float] = None
    basis_source: str = ""
    unresolved: bool = True


class CostBasisCheck(BaseModel):
    """Missing-basis detection for one analysis run.

    Unpaid responses keep flagged_count and combined_proceeds only.
    """

    flagged_count: int = 0
    combined_proceeds: float = 0.0
    taxable_sale_count: int = 0
    rows: list[CostBasisCheckRow] = Field(default_factory=list)
    csv_only: bool = True
    contains_1099_da: bool = False
    da_notice: str = ""
    incomplete: bool = False
    unresolved_count: int = 0
    year_mismatch: bool = False
    corrections_apply_here_only: str = (
        "Corrections apply only to this card and its worksheet. "
        "Dashboard totals, FIFO, wash-sale, and the year-close PDF stay the same."
    )
    reanalyze_hint: str = ""


# --- Portfolio Analysis Response ---


class QuoteProvenance(BaseModel):
    """One price and the source that produced it."""

    symbol: str
    price: float
    source: Literal["live", "csv"]
    provider: Optional[str] = None
    as_of: str = ""


class PriceBasis(BaseModel):
    """Provenance for every price used in an analysis.

    ``label`` is empty when every quote is live. A purchase-fill fallback
    says so. Any other CSV price keeps the CSV date.
    """

    quotes: list[QuoteProvenance] = []
    live: bool = False
    provider: Optional[str] = None
    as_of: Optional[str] = None
    csv_as_of: Optional[str] = None
    label: str = ""


class PortfolioSummary(BaseModel):
    """High-level portfolio metrics for the dashboard summary cards."""

    total_market_value: float = 0.0
    total_cost_basis: float = 0.0
    total_unrealized_pnl: float = 0.0
    total_unrealized_pnl_pct: float = 0.0
    total_harvestable_losses: float = 0.0
    estimated_tax_savings: float = 0.0
    positions_count: int = 0
    lots_with_losses: int = 0
    lots_with_gains: int = 0
    wash_sale_flags_count: int = 0
    realized_summary: Optional["RealizedSummary"] = None
    activity_first_date: Optional[date] = None
    activity_last_date: Optional[date] = None
    activity_transaction_count: int = 0


class RealizedSummary(BaseModel):
    """Realized gain/loss breakdown for a specific tax year, derived from FIFO lot matching."""

    tax_year: int
    st_gains: float = 0.0   # Short-term gains (held ≤ 365 days)
    st_losses: float = 0.0  # Short-term losses (held ≤ 365 days, negative values)
    lt_gains: float = 0.0   # Long-term gains (held > 365 days)
    lt_losses: float = 0.0  # Long-term losses (held > 365 days, negative values)
    net_st: float = 0.0     # st_gains + st_losses
    net_lt: float = 0.0     # lt_gains + lt_losses
    total_net: float = 0.0  # net_st + net_lt
    transactions_count: int = 0  # Number of sell transactions contributing


class ActivityBookSummary(BaseModel):
    """Saved trade ledger for signed-in incremental uploads."""

    transaction_count: int = 0
    first_activity_date: Optional[date] = None
    last_activity_date: Optional[date] = None
    added_from_this_upload: int = 0
    already_in_book: int = 0
    merged_from_analysis_id: Optional[str] = None
    merged_from_filename: str = ""
    gap_days: int = 0
    replaced: bool = False
    transactions: list[Transaction] = Field(default_factory=list)


AccountReconcileKind = Literal["combined", "taxable", "ira"]
AccountReconcileStatus = Literal["matches", "gap", "no_1099"]


class AccountReconcile(BaseModel):
    """One tab of the 1099-vs-export compare. Empty on a single-account upload."""

    key: str
    account_label: Optional[str] = None
    account_name: str
    kind: AccountReconcileKind
    status: Optional[AccountReconcileStatus] = None
    note: str = ""
    broker_short_term: Optional[float] = None
    broker_long_term: Optional[float] = None
    broker_wash: Optional[float] = None
    export_short_term: Optional[float] = None
    export_long_term: Optional[float] = None
    export_wash: Optional[float] = None
    broker_short_term_proceeds: Optional[float] = None
    broker_long_term_proceeds: Optional[float] = None
    broker_short_term_wash: Optional[float] = None
    broker_long_term_wash: Optional[float] = None
    # Set when this row's broker totals come from one 1099. Mixed forms stay blank.
    form_broker_name: Optional[str] = None
    form_tax_year: Optional[int] = None


class PortfolioAnalysis(BaseModel):
    """
    Complete portfolio analysis response.

    Returned by POST /api/portfolio/analyze after processing a CSV upload.
    Contains positions, tax-loss harvesting suggestions, wash-sale flags,
    and summary metrics.

    DISCLAIMER: For educational/simulation purposes only — not financial or tax advice.
    """

    positions: list[Position] = []
    tax_lots: list[TaxLot] = []
    suggestions: list[HarvestingSuggestion] = []
    wash_sale_flags: list[WashSaleFlag] = []
    # Read-only explainer. Missing on older saved history; default empty.
    wash_sale_chains: list[WashSaleChain] = []
    summary: PortfolioSummary = PortfolioSummary()
    tax_profile: Optional[TaxProfile] = None
    supplemental_1099: Optional[Supplemental1099Summary] = None
    lot_match_report: Optional[LotMatchReport] = None
    analysis_id: Optional[str] = None
    activity_book: Optional[ActivityBookSummary] = None
    packet_unlocked: bool = False
    packet_session_id: Optional[str] = None
    # In-app 2026 sample: lot rows stay on the public payload for desk preview.
    # Download still requires packet_unlocked / $49.
    sample_run: bool = False
    # Set only while SEASON_UNLOCK is on, and only on a non-sample public body.
    # True: this response includes the lot table and wash chains.
    # False: those rows were stripped even if packet_unlocked is true.
    # Omitted when the flag is off.
    season_detail: Optional[bool] = None
    # Count stays on the free payload. Per-event rows live on wash_sale_chains
    # and follow the same season-unlock / sample gate as the JOR-50 chains.
    cross_account_wash_count: int = 0
    # Present when two or more labeled exports were analyzed. Empty otherwise,
    # so a single-account upload keeps today's compare with no switcher.
    account_reconciles: list[AccountReconcile] = []
    # Free teaser. The rows themselves follow the season-unlock / sample gate.
    code_w_count: int = 0
    # Per-ticker replacement-buy check. Counts stay on the free payload.
    # Dollars, dates, and trigger rows follow the sample / season-unlock gate.
    harvest_checks: list[HarvestCheck] = []
    # Cost basis check. Unpaid bodies keep only flagged_count and combined_proceeds.
    cost_basis_check: Optional["CostBasisCheck"] = None
    disclaimer: str = (
        "This analysis is for educational and simulation purposes only. "
        "It does not constitute financial, tax, or investment advice. "
        "Consult a qualified tax professional before making investment decisions."
    )
    errors: list[str] = []
    warnings: list[str] = []
    price_basis: PriceBasis = PriceBasis()

    @model_serializer(mode="wrap")
    def _omit_empty_season_detail(self, handler):
        data = handler(self)
        if isinstance(data, dict) and data.get("season_detail") is None:
            data.pop("season_detail", None)
        return data
