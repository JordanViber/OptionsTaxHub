"""Tests for incremental trade-book merge."""

from datetime import date
from pathlib import Path

from ledger import (
    gap_days_between,
    is_sample_csv_filename,
    merge_transaction_books,
    merge_warning,
    transaction_fingerprint,
    transactions_from_stored,
)
from models import AssetType, TransCode, Transaction


def _txn(
    day: str,
    code: str = "Buy",
    instrument: str = "AAPL",
    qty: float = 10,
    price: float = 100,
    amount: float | None = None,
    description: str = "Apple",
) -> Transaction:
    d = date.fromisoformat(day)
    if amount is None:
        amount = -qty * price if code == "Buy" else qty * price
    return Transaction(
        activity_date=d,
        process_date=d,
        settle_date=d,
        instrument=instrument,
        description=description,
        trans_code=TransCode(code),
        quantity=qty,
        price=price,
        amount=amount,
        asset_type=AssetType.STOCK,
    )


class TestFingerprint:
    def test_whitespace_in_description_does_not_fork_identity(self):
        a = _txn("2026-01-02", description="Tesla\nCUSIP: 88160R101")
        b = _txn("2026-01-02", description="Tesla CUSIP: 88160R101")
        assert transaction_fingerprint(a) == transaction_fingerprint(b)

    def test_price_difference_is_a_different_row(self):
        a = _txn("2026-03-27", code="Sell", qty=5, price=365.04, amount=1825.2)
        b = _txn("2026-03-27", code="Sell", qty=5, price=365.63, amount=1828.15)
        assert transaction_fingerprint(a) != transaction_fingerprint(b)


class TestMerge:
    def test_continuation_with_overlap_does_not_double_count(self):
        prior = [
            _txn("2023-06-01", qty=10, price=100),
            _txn("2026-01-01", qty=2, price=180),
        ]
        incoming = [
            _txn("2026-01-01", qty=2, price=180),
            _txn("2026-03-01", qty=5, price=150),
        ]
        merged = merge_transaction_books(prior, incoming)
        assert merged.added == 1
        assert merged.already_in_book == 1
        assert merged.gap_days == 0
        assert len(merged.transactions) == 3
        assert merged.first_activity_date == date(2023, 6, 1)
        assert merged.last_activity_date == date(2026, 3, 1)

    def test_identical_same_day_fills_keep_multiset_count(self):
        prior = [_txn("2026-02-04", qty=1, price=400), _txn("2026-02-04", qty=1, price=400)]
        incoming = [_txn("2026-02-04", qty=1, price=400), _txn("2026-02-04", qty=1, price=400)]
        merged = merge_transaction_books(prior, incoming)
        assert merged.added == 0
        assert merged.already_in_book == 2
        assert len(merged.transactions) == 2

    def test_incoming_can_add_a_third_identical_fill(self):
        prior = [_txn("2026-02-04", qty=1, price=400)]
        incoming = [
            _txn("2026-02-04", qty=1, price=400),
            _txn("2026-02-04", qty=1, price=400),
        ]
        merged = merge_transaction_books(prior, incoming)
        assert merged.added == 1
        assert len(merged.transactions) == 2

    def test_gap_is_reported_when_ranges_do_not_touch(self):
        prior = [_txn("2023-06-01"), _txn("2026-01-01")]
        incoming = [_txn("2026-03-01")]
        merged = merge_transaction_books(prior, incoming)
        assert merged.gap_days == (date(2026, 3, 1) - date(2026, 1, 1)).days - 1
        warning = merge_warning(merged, "full.csv")
        assert warning is not None
        assert "missing" in warning.lower()

    def test_unlabeled_saved_rows_adopt_one_reuploaded_label(self):
        buy = _txn("2026-01-06", qty=4, price=500)
        sell = _txn("2026-02-10", code="Sell", qty=4, price=470)
        prior = [buy, sell]
        incoming = [
            buy.model_copy(update={"account_label": "individual"}),
            sell.model_copy(update={"account_label": "individual"}),
            _txn("2026-02-20", qty=4, price=480).model_copy(
                update={"account_label": "ira_traditional"}
            ),
        ]
        merged = merge_transaction_books(prior, incoming)
        assert merged.added == 1
        assert merged.already_in_book == 2
        assert len(merged.transactions) == 3
        labels = [txn.account_label for txn in merged.transactions]
        assert labels[:2] == ["individual", "individual"]
        assert labels[2] == "ira_traditional"

    def test_labeled_book_absorbs_a_later_unlabeled_copy(self):
        labeled = _txn("2026-01-06").model_copy(update={"account_label": "individual"})
        merged = merge_transaction_books([labeled], [_txn("2026-01-06")])
        assert merged.added == 0
        assert len(merged.transactions) == 1
        assert merged.transactions[0].account_label == "individual"

    def test_older_unlabeled_history_adopts_the_only_taxable_label(self):
        older = _txn("2025-06-01", qty=4, price=400)
        overlap = _txn("2026-01-06", qty=4, price=500)
        incoming = [
            overlap.model_copy(update={"account_label": "individual"}),
            _txn("2026-02-20", qty=4, price=480).model_copy(
                update={"account_label": "ira_traditional"}
            ),
        ]
        merged = merge_transaction_books([older, overlap], incoming)
        assert [txn.account_label for txn in merged.transactions[:2]] == [
            "individual",
            "individual",
        ]
        assert merged.transactions[2].account_label == "ira_traditional"
        assert len(merged.transactions) == 3

    def test_ambiguous_reupload_drops_the_unlabeled_leftover(self):
        prior = _txn("2026-01-06", qty=4, price=500)
        incoming = [
            prior.model_copy(update={"account_label": "individual"}),
            prior.model_copy(update={"account_label": "other"}),
        ]
        merged = merge_transaction_books([prior], incoming)
        assert len(merged.transactions) == 2
        assert {txn.account_label for txn in merged.transactions} == {
            "individual",
            "other",
        }

    def test_partial_same_day_upgrade_labels_the_sibling_copy(self):
        fill = _txn("2026-02-04", qty=1, price=400)
        merged = merge_transaction_books(
            [fill, fill],
            [fill.model_copy(update={"account_label": "individual"})],
        )
        assert len(merged.transactions) == 2
        assert [txn.account_label for txn in merged.transactions] == [
            "individual",
            "individual",
        ]

    def test_empty_prior_is_just_the_new_file(self):
        incoming = [_txn("2026-03-01")]
        merged = merge_transaction_books([], incoming)
        assert merged.added == 1
        assert merged.transactions == incoming

    def test_round_trip_stored_json(self):
        original = [_txn("2025-07-15", code="Sell", qty=5, price=90, amount=450)]
        dumped = [t.model_dump(mode="json") for t in original]
        restored = transactions_from_stored(dumped)
        assert len(restored) == 1
        assert transaction_fingerprint(restored[0]) == transaction_fingerprint(original[0])


class TestHelpers:
    def test_sample_filename(self):
        assert is_sample_csv_filename("sample-robinhood-transactions.csv")
        assert is_sample_csv_filename("path/Sample-Robinhood-Transactions.csv")
        assert not is_sample_csv_filename("robinhood-2026.csv")

    def test_sample_1099_filename(self):
        from ledger import is_sample_1099_filename

        assert is_sample_1099_filename("sample-robinhood-1099-2026.pdf")
        assert is_sample_1099_filename("path/Sample-Robinhood-1099-2026.pdf")
        assert not is_sample_1099_filename("2024-robinhood-1099.pdf")

    def test_in_app_sample_is_authenticated_by_content_hash(self):
        from ledger import (
            SAMPLE_1099_SHA256,
            SAMPLE_CSV_SHA256,
            is_trusted_in_app_sample,
            is_trusted_sample_csv_bytes,
            sha256_hex,
        )

        repo = Path(__file__).resolve().parents[2]
        csv = (repo / "client" / "public" / "sample-robinhood-transactions.csv").read_bytes()
        pdf = (repo / "client" / "public" / "sample-robinhood-1099-2026.pdf").read_bytes()
        assert sha256_hex(csv.replace(b"\r\n", b"\n")) == SAMPLE_CSV_SHA256
        assert sha256_hex(pdf) == SAMPLE_1099_SHA256
        assert is_trusted_sample_csv_bytes(csv)
        canonical_csv = csv.replace(b"\r\n", b"\n")
        assert is_trusted_sample_csv_bytes(canonical_csv.replace(b"\n", b"\r\n"))
        assert not is_trusted_sample_csv_bytes(csv + b"modified")
        assert is_trusted_in_app_sample(csv, pdf)
        assert is_trusted_in_app_sample(csv, pdf, account_pdfs=[pdf])
        assert not is_trusted_in_app_sample(csv, b"%PDF-1.4 not-the-fixture")
        assert not is_trusted_in_app_sample(b"Activity Date,not-sample\n", pdf)
        assert not is_trusted_in_app_sample(
            csv, pdf, account_pdfs=[b"%PDF-1.4 not-the-fixture"]
        )

    def test_touching_dates_are_not_a_gap(self):
        prior = [_txn("2026-01-01")]
        incoming = [_txn("2026-01-02")]
        assert gap_days_between(prior, incoming) == 0

    def test_book_warnings_pass_through_summary(self):
        from ledger import (
            ACTIVITY_BOOK_LOAD_FAILED_WARNING,
            ACTIVITY_BOOK_SAVE_FAILED_WARNING,
            HISTORICAL_BOOK_UNRECOVERABLE_WARNING,
        )
        from main import _summarize_warnings

        summarized = _summarize_warnings([
            HISTORICAL_BOOK_UNRECOVERABLE_WARNING,
            ACTIVITY_BOOK_LOAD_FAILED_WARNING,
            ACTIVITY_BOOK_SAVE_FAILED_WARNING,
            "Row 2: bad quantity",
        ])
        assert HISTORICAL_BOOK_UNRECOVERABLE_WARNING in summarized
        assert ACTIVITY_BOOK_LOAD_FAILED_WARNING in summarized
        assert ACTIVITY_BOOK_SAVE_FAILED_WARNING in summarized
