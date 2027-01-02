"""Build synthetic Robinhood-layout 1099 PDFs for JOR-244."""

from year_close_packet import _assemble_pdf, _page_streams_from_text


def pdf_from_text(text: str) -> bytes:
    return _assemble_pdf(_page_streams_from_text(text))


def broker_1099_text(
    *,
    tax_year: int,
    lots: list[str],
    short_proceeds: str,
    short_basis: str,
    short_wash: str = "0.00",
    short_gain: str = "0.00",
    long_proceeds: str = "0.00",
    long_basis: str = "0.00",
    long_wash: str = "0.00",
    long_gain: str = "0.00",
    extra: str = "",
) -> str:
    padded = []
    for line in lots:
        if "/ CUSIP:" in line:
            padded.append("." * 100)
        padded.append(line)
    lot_block = "\n".join(padded)
    return f"""Robinhood Securities LLC
Robinhood
Enclosed is your {tax_year} Consolidated Tax Statement
SUMMARY OF PROCEEDS, GAINS & LOSSES, ADJUSTMENTS AND WITHHOLDING
Term Form 8949 type Proceeds Cost basis Market discount Wash sale loss disallowed Net gain or loss(-)
Total Short-term {short_proceeds} {short_basis} 0.00 {short_wash} {short_gain}
Total Long-term {long_proceeds} {long_basis} 0.00 {long_wash} {long_gain}
Proceeds from Broker and Barter Exchange Transactions
{tax_year} 1099-B* OMB No. 1545-0715
Sales transactions are organized into sections according to term and covered status.
1a- Description of property/CUSIP/Symbol
1c- Date sold or disposed Quantity
1d- Proceeds
1b- Date acquired
1e- Cost or other basis
1g- Wash sale loss disallowed (W)
Gain or loss(-)
Additional information
{lot_block}
{extra}
"""


DA_SECTION = """
Form 1099-DA
Digital Asset Proceeds
Proceeds from Broker and Barter Exchange Transactions
SHORT TERM TRANSACTIONS FOR COVERED TAX LOTS
Report on Form 8949, Part I with Box A checked.
BTC / CUSIP: 000000000 / Symbol: BTC
06/02/26 1.000 100.00 01/05/26 0.00 ... 100.00 Sale
Security total: 100.00
"""


F2_LOTS = [
    "SHORT TERM TRANSACTIONS FOR NONCOVERED TAX LOTS",
    "Report on Form 8949, Part I with Box B checked. Basis is NOT provided to the IRS.",
    "DDD CORP / CUSIP: 111111111 / Symbol: DDD",
    "06/02/26 10.000 1,000.00 02/02/26 ... ... 1,000.00 Sale",
    "Security total: 1,000.00",
    "SHORT TERM TRANSACTIONS FOR COVERED TAX LOTS",
    "Report on Form 8949, Part I with Box A checked. Basis is provided to the IRS.",
    "EEE CORP / CUSIP: 222222222 / Symbol: EEE",
    "06/02/26 10.000 900.00 03/02/26 0.00 ... 900.00 Sale",
    "Security total: 900.00",
    "GGG CORP / CUSIP: 444444444 / Symbol: GGG",
    "06/02/26 1.000 120.00 03/02/26 100.00 ... 20.00 Sale",
    "Security total: 120.00",
    "LONG TERM TRANSACTIONS FOR NONCOVERED TAX LOTS",
    "Report on Form 8949, Part II with Box E checked. Basis is NOT provided to the IRS.",
    "FFF CORP / CUSIP: 333333333 / Symbol: FFF",
    "06/02/26 2.000 300.00 01/05/24 0.00 ... 300.00 Sale",
    "Security total: 300.00",
]


def f2_pdf_bytes() -> bytes:
    text = broker_1099_text(
        tax_year=2026,
        lots=F2_LOTS,
        short_proceeds="2,020.00",
        short_basis="100.00",
        short_gain="1,920.00",
        long_proceeds="300.00",
        long_basis="0.00",
        long_gain="300.00",
    )
    return pdf_from_text(text)


def f2_da_pdf_bytes(*, da_first: bool) -> bytes:
    body = broker_1099_text(
        tax_year=2026,
        lots=F2_LOTS,
        short_proceeds="2,020.00",
        short_basis="100.00",
        short_gain="1,920.00",
        long_proceeds="300.00",
        long_basis="0.00",
        long_gain="300.00",
    )
    text = (DA_SECTION + "\n" + body) if da_first else (body + "\n" + DA_SECTION)
    return pdf_from_text(text)


def prior_year_pdf_bytes() -> bytes:
    text = broker_1099_text(
        tax_year=2025,
        lots=F2_LOTS,
        short_proceeds="2,020.00",
        short_basis="100.00",
        short_gain="1,920.00",
        long_proceeds="300.00",
        long_basis="0.00",
        long_gain="300.00",
    )
    return pdf_from_text(text)


def aggregate_pdf_bytes() -> bytes:
    lots = [
        "SHORT TERM TRANSACTIONS FOR NONCOVERED TAX LOTS",
        "Report on Form 8949, Part I with Box B checked.",
        "HHH CORP / CUSIP: 555555555 / Symbol: HHH",
        "06/02/26 10.000 1,000.00 Various ... ... 1,000.00 Total of 3 transactions",
        "Security total: 1,000.00",
    ]
    text = broker_1099_text(
        tax_year=2026,
        lots=lots,
        short_proceeds="1,000.00",
        short_basis="0.00",
        short_gain="1,000.00",
    )
    return pdf_from_text(text)


def option_pdf_bytes() -> bytes:
    lots = [
        "SHORT TERM TRANSACTIONS FOR COVERED TAX LOTS",
        "Report on Form 8949, Part I with Box A checked.",
        "XYZ 12/18/2026 CALL $15.00 / CUSIP:   / Symbol: XYZ 12/18/26 C 15.000",
        "08/12/26 1.000 200.00 08/10/26 0.00 ... 200.00 Option sale",
        "Security total: 200.00",
    ]
    text = broker_1099_text(
        tax_year=2026,
        lots=lots,
        short_proceeds="200.00",
        short_basis="0.00",
        short_gain="200.00",
    )
    return pdf_from_text(text)
