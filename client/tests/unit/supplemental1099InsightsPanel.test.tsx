import { fireEvent, render, screen } from "@testing-library/react";
import Supplemental1099InsightsPanel from "../../app/components/Supplemental1099InsightsPanel";
import type { RealizedSummary, Supplemental1099Summary } from "../../lib/types";
import {
  SUPPLEMENTAL_1099_APPLIED_COPY,
  SUPPLEMENTAL_1099_APPLIED_TITLE,
  SUPPLEMENTAL_1099_BROKER_COLUMN,
  SUPPLEMENTAL_1099_COMPARE_COPY,
  SUPPLEMENTAL_1099_COMPARE_TITLE,
  SUPPLEMENTAL_1099_EXPORT_COLUMN,
  SUPPLEMENTAL_1099_GAP_COPY,
  SUPPLEMENTAL_1099_SETTLEMENT_FAQ,
  WASH_ACCOUNT_SCOPE_COPY,
  SUPPLEMENTAL_1099_UNKNOWN_YEAR_COPY,
  SUPPLEMENTAL_1099_UNKNOWN_YEAR_TITLE,
  SUPPLEMENTAL_1099_WASH_SALE_FAQ,
} from "../../lib/supplemental1099";

const fixtureSummary: Supplemental1099Summary = {
  source_filename: "c15f7458-e9d5-4dfb-a985-351df5a36cde.pdf",
  broker_name: "Robinhood",
  tax_year: 2024,
  short_term_proceeds: 281823.83,
  short_term_cost_basis: 264439.89,
  short_term_wash_sale_disallowed: 17409.64,
  short_term_net_gain: 34793.58,
  long_term_proceeds: 108.56,
  long_term_cost_basis: 141.72,
  long_term_wash_sale_disallowed: 33.16,
  long_term_net_gain: 0,
  referenced_symbols: ["CLSK", "TSLL"],
  matched_symbols: ["CLSK"],
  insights: [
    "The supplemental Robinhood 1099 matches the expected prior tax year (2024).",
  ],
};

describe("Supplemental1099InsightsPanel", () => {
  it("shows applied copy, tax year, ST/LT totals, and combined wash-sale from the fixture", () => {
    render(<Supplemental1099InsightsPanel summary={fixtureSummary} />);

    expect(screen.getByText(SUPPLEMENTAL_1099_APPLIED_TITLE)).toBeInTheDocument();
    expect(screen.getByText(SUPPLEMENTAL_1099_APPLIED_COPY)).toBeInTheDocument();
    expect(
      screen.getByText(/Using Robinhood 1099 PDF for tax year 2024/i),
    ).toBeInTheDocument();
    expect(screen.getByText("Short-term proceeds")).toBeInTheDocument();
    expect(screen.getByText("$281,823.83")).toBeInTheDocument();
    expect(screen.getByText("Long-term proceeds")).toBeInTheDocument();
    expect(screen.getByText("$108.56")).toBeInTheDocument();
    expect(screen.getByText("Wash-sale disallowed")).toBeInTheDocument();
    expect(screen.getByText("$17,442.80")).toBeInTheDocument();
  });

  it("always shows the settlement-date FAQ as totals-only context", () => {
    render(<Supplemental1099InsightsPanel summary={fixtureSummary} />);

    expect(screen.getByText(SUPPLEMENTAL_1099_SETTLEMENT_FAQ)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Year-end short" })).toHaveAttribute(
      "title",
      expect.stringMatching(/SPX expiring 12\/31/i),
    );
    expect(
      screen.getByRole("button", { name: "Year-end short" }).getAttribute("title") ??
        "",
    ).not.toMatch(/2,699/);
    expect(
      screen.getByText(/Matched lots still show both dates/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/do not parse settlement-date lots from the PDF/i),
    ).not.toBeInTheDocument();
  });

  it("shows the wash-sale gray-area FAQ when the 1099 reported disallowed wash-sale", () => {
    render(<Supplemental1099InsightsPanel summary={fixtureSummary} />);

    expect(screen.getByText(SUPPLEMENTAL_1099_WASH_SALE_FAQ)).toBeInTheDocument();
  });

  it("hides the wash-sale gray-area FAQ when disallowed wash-sale is zero", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={{
          ...fixtureSummary,
          short_term_wash_sale_disallowed: 0,
          long_term_wash_sale_disallowed: 0,
        }}
      />,
    );

    expect(
      screen.queryByText(SUPPLEMENTAL_1099_WASH_SALE_FAQ),
    ).not.toBeInTheDocument();
    expect(screen.getByText(SUPPLEMENTAL_1099_SETTLEMENT_FAQ)).toBeInTheDocument();
  });

  it("keeps a year mismatch visible instead of treating a 2023 1099 as 2024", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={{
          ...fixtureSummary,
          tax_year: 2023,
          insights: [
            "The supplemental Robinhood 1099 is for tax year 2023, not the expected prior year (2024).",
          ],
        }}
      />,
    );

    expect(
      screen.getByText(/Using Robinhood 1099 PDF for tax year 2023/i),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /for tax year 2023, not the expected prior year \(2024\)/i,
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Using Robinhood 1099 PDF for tax year 2024/i),
    ).not.toBeInTheDocument();
  });

  const realized2024: RealizedSummary = {
    tax_year: 2024,
    st_gains: 0,
    st_losses: -300,
    lt_gains: 0,
    lt_losses: 0,
    net_st: -300,
    net_lt: 0,
    total_net: -300,
    transactions_count: 1,
  };

  it("shows a first-class 1099 vs export compare when tax years match", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={fixtureSummary}
        analysisTaxYear={2024}
        realizedSummary={realized2024}
        csvWashSaleDisallowed={300}
      />,
    );

    expect(screen.getByText(SUPPLEMENTAL_1099_COMPARE_TITLE)).toBeInTheDocument();
    expect(screen.getByText(SUPPLEMENTAL_1099_COMPARE_COPY)).toBeInTheDocument();
    expect(screen.getByText(SUPPLEMENTAL_1099_GAP_COPY)).toBeInTheDocument();
    expect(screen.getByText(WASH_ACCOUNT_SCOPE_COPY, { exact: false })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Why these totals disagree" }),
    ).toHaveAttribute("title", expect.stringMatching(/SPX expiring 12\/31/i));
    expect(screen.getByText(SUPPLEMENTAL_1099_BROKER_COLUMN)).toBeInTheDocument();
    expect(screen.getByText(SUPPLEMENTAL_1099_EXPORT_COLUMN)).toBeInTheDocument();
    expect(screen.getByTestId("1099-vs-export-panel")).toBeInTheDocument();
    expect(screen.getByTestId("1099-broker-column")).toHaveTextContent(
      "$34,793.58",
    );
    expect(screen.getByTestId("1099-broker-column")).toHaveTextContent("$0.00");
    expect(screen.getByTestId("1099-broker-column")).toHaveTextContent(
      "$17,442.80",
    );
    expect(screen.getByTestId("1099-export-column")).toHaveTextContent("$0.00");
    expect(screen.getByTestId("1099-export-column")).toHaveTextContent("$300.00");
    expect(screen.getByTestId("1099-export-column")).not.toHaveTextContent(
      "-$300.00",
    );
    expect(
      screen.queryByText(SUPPLEMENTAL_1099_APPLIED_TITLE),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText(/same year as this export/i),
    ).toBeInTheDocument();
    const totalsHint = screen.getByRole("button", {
      name: "Why these totals disagree",
    });
    expect(totalsHint).toHaveAttribute(
      "title",
      expect.stringMatching(/settlement date/i),
    );
    expect(totalsHint).toHaveAttribute(
      "title",
      expect.stringMatching(/SPX expiring 12\/31/i),
    );
    expect(totalsHint).toHaveAttribute(
      "title",
      expect.stringMatching(/not a software bug/i),
    );
    expect(totalsHint.getAttribute("title") ?? "").not.toMatch(/2,699/);
    expect(screen.queryByText(/r\/options/i)).not.toBeInTheDocument();
    expect(screen.queryByTestId("glossary-hint-panel")).not.toBeInTheDocument();
    expect(SUPPLEMENTAL_1099_GAP_COPY).toMatch(
      /packages the reconciliation, wash chains, and harvest notes/i,
    );
    expect(SUPPLEMENTAL_1099_GAP_COPY).not.toMatch(/is in the \$49 PDF/i);
    fireEvent.click(totalsHint);
    expect(totalsHint).toHaveAttribute("aria-expanded", "true");
    const opened = screen.getByTestId("glossary-hint-panel");
    expect(opened).toBeVisible();
    expect(opened).toHaveTextContent(/can settle in January/i);
    expect(opened).toHaveTextContent(/SPX expiring 12\/31/i);
    expect(opened.textContent ?? "").not.toMatch(/2,699/);
  });

  it("always shows the named gap copy on the same-year compare, even when totals match", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={{
          ...fixtureSummary,
          short_term_proceeds: 1200,
          short_term_cost_basis: 1500,
          short_term_net_gain: 0,
          long_term_net_gain: 0,
          short_term_wash_sale_disallowed: 300,
          long_term_wash_sale_disallowed: 0,
        }}
        analysisTaxYear={2024}
        realizedSummary={realized2024}
        csvWashSaleDisallowed={300}
      />,
    );

    expect(screen.getByText(SUPPLEMENTAL_1099_GAP_COPY)).toBeInTheDocument();
  });

  it("classifies a long-term disallowed sale as LT on the export column", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={{
          ...fixtureSummary,
          short_term_proceeds: 5000,
          short_term_cost_basis: 6000,
          short_term_net_gain: -1000,
          long_term_proceeds: 1200,
          long_term_cost_basis: 1500,
          long_term_net_gain: 0,
          short_term_wash_sale_disallowed: 0,
          long_term_wash_sale_disallowed: 300,
        }}
        analysisTaxYear={2024}
        realizedSummary={{
          ...realized2024,
          st_gains: 0,
          st_losses: -1000,
          lt_gains: 0,
          lt_losses: -300,
          net_st: -1000,
          net_lt: -300,
          total_net: -1300,
        }}
        csvWashSaleFlags={[
          {
            purchase_date: "2023-01-01",
            sale_date: "2024-07-15",
            repurchase_date: "2024-07-24",
            disallowed_loss: 300,
          },
        ]}
      />,
    );

    const exportCol = screen.getByTestId("1099-export-column");
    expect(exportCol.textContent).toMatch(/Short-term\s*-\$1,000\.00/);
    expect(exportCol.textContent).toMatch(/Long-term\s*\$0\.00/);
    expect(exportCol.textContent).not.toMatch(/Short-term\s*-\$700\.00/);
    expect(exportCol).toHaveTextContent("$300.00");
  });

  it("does not synthesize +$300 ST net when realized_summary is missing", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={{
          ...fixtureSummary,
          short_term_proceeds: 1200,
          short_term_cost_basis: 1500,
          short_term_net_gain: 0,
          long_term_proceeds: 0,
          long_term_cost_basis: 0,
          long_term_net_gain: 0,
          short_term_wash_sale_disallowed: 300,
          long_term_wash_sale_disallowed: 0,
        }}
        analysisTaxYear={2024}
        realizedSummary={null}
        csvWashSaleDisallowed={300}
      />,
    );

    const exportCol = screen.getByTestId("1099-export-column");
    expect(exportCol.textContent).toMatch(/Short-term\s*\$0\.00/);
    expect(exportCol.textContent).not.toMatch(/Short-term\s*\$300\.00/);
    expect(exportCol.textContent).toMatch(/Wash-sale disallowed\s*\$300\.00/);
  });

  it("does not treat a $300 loss + $300 disallowed as a settlement gap", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={{
          ...fixtureSummary,
          short_term_proceeds: 1200,
          short_term_cost_basis: 1500,
          short_term_net_gain: 0,
          long_term_proceeds: 0,
          long_term_cost_basis: 0,
          long_term_net_gain: 0,
          short_term_wash_sale_disallowed: 300,
          long_term_wash_sale_disallowed: 0,
        }}
        analysisTaxYear={2024}
        realizedSummary={realized2024}
        csvWashSaleDisallowed={300}
      />,
    );

    const broker = screen.getByTestId("1099-broker-column");
    const exportCol = screen.getByTestId("1099-export-column");
    expect(broker).toHaveTextContent("$0.00");
    expect(broker).toHaveTextContent("$300.00");
    expect(exportCol).toHaveTextContent("$0.00");
    expect(exportCol).toHaveTextContent("$300.00");
    expect(exportCol).not.toHaveTextContent("-$300.00");
    expect(broker).not.toHaveTextContent("-$300.00");
  });

  it("shows unknown 1099 year as distinct copy, not a mismatch or same-year compare", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={{
          ...fixtureSummary,
          tax_year: null,
          insights: [],
        }}
        analysisTaxYear={2024}
        realizedSummary={realized2024}
        csvWashSaleDisallowed={300}
      />,
    );

    expect(
      screen.getByText(SUPPLEMENTAL_1099_UNKNOWN_YEAR_TITLE),
    ).toBeInTheDocument();
    expect(
      screen.getByText(SUPPLEMENTAL_1099_UNKNOWN_YEAR_COPY),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Using Robinhood 1099 PDF for tax year unknown/i),
    ).toBeInTheDocument();
    expect(screen.getByTestId("unknown-year-1099-supplement")).toBeInTheDocument();
    expect(
      screen.queryByText(SUPPLEMENTAL_1099_APPLIED_TITLE),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(SUPPLEMENTAL_1099_APPLIED_COPY),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/previous-year supplement/i),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(SUPPLEMENTAL_1099_COMPARE_TITLE),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("1099-vs-export-panel")).not.toBeInTheDocument();
    expect(screen.queryByText(/same year as this export/i)).not.toBeInTheDocument();
  });

  it("keeps 2026 sample + 2024 fixture as previous-year supplement, not a same-year compare", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={fixtureSummary}
        analysisTaxYear={2026}
        realizedSummary={{
          ...realized2024,
          tax_year: 2026,
        }}
        csvWashSaleDisallowed={300}
      />,
    );

    expect(screen.getByText(SUPPLEMENTAL_1099_APPLIED_TITLE)).toBeInTheDocument();
    expect(screen.getByText(SUPPLEMENTAL_1099_APPLIED_COPY)).toBeInTheDocument();
    expect(
      screen.getByText(/Using Robinhood 1099 PDF for tax year 2024/i),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(SUPPLEMENTAL_1099_COMPARE_TITLE),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(SUPPLEMENTAL_1099_GAP_COPY)).not.toBeInTheDocument();
    expect(screen.queryByTestId("1099-vs-export-panel")).not.toBeInTheDocument();
    expect(screen.getByTestId("previous-year-1099-supplement")).toBeInTheDocument();
    expect(screen.queryByTestId("lot-matched-1099b")).not.toBeInTheDocument();
  });

  const sampleReport = {
    matched: [
      {
        status: "matched",
        symbol: "AMD",
        quantity: 10,
        date_sold_1099: "2026-07-15",
        export_trade_date: "2026-07-15",
        proceeds_1099: 1200,
        proceeds_export: 1200,
      },
    ],
    gap: [
      {
        status: "matched_settlement_gap",
        symbol: "NVDA",
        quantity: 12,
        date_sold_1099: "2026-02-20",
        export_trade_date: "2026-02-18",
        proceeds_1099: 2976,
        proceeds_export: 2976,
      },
    ],
    unmatched: [
      {
        status: "1099_only",
        symbol: "SPX",
        quantity: 1,
        date_sold_1099: "2027-01-02",
        export_trade_date: null,
        proceeds_1099: 2699,
        proceeds_export: 0,
      },
      {
        status: "csv_only",
        symbol: "META",
        quantity: 2,
        date_sold_1099: null,
        export_trade_date: "2026-04-02",
        proceeds_1099: 0,
        proceeds_export: 400,
      },
    ],
    matched_count: 1,
    gap_count: 1,
    unmatched_count: 1,
  };

  it("shows match counts for a counts-only sample report with empty row arrays", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={{ ...fixtureSummary, tax_year: 2026 }}
        analysisTaxYear={2026}
        lotMatchReport={{
          matched: [],
          gap: [],
          unmatched: [],
          matched_count: 0,
          gap_count: 3,
          unmatched_count: 1,
        }}
        locked
      />,
    );

    expect(screen.getByTestId("1099-vs-export-panel")).toBeInTheDocument();
    expect(screen.getByTestId("lot-match-counts")).toHaveTextContent(
      "Matched 0 · Gap 3 · Unmatched 1",
    );
    expect(screen.queryByText("NVDA")).not.toBeInTheDocument();
  });

  it("keeps totals free and teasers lot-matched 1099-B when locked", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={{ ...fixtureSummary, tax_year: 2026 }}
        analysisTaxYear={2026}
        lotMatchReport={sampleReport}
        locked
      />,
    );

    expect(screen.getByTestId("1099-vs-export-panel")).toBeInTheDocument();
    expect(screen.getByTestId("lot-matched-1099b")).toBeInTheDocument();
    expect(screen.getByTestId("lot-match-counts")).toHaveTextContent(
      "Matched 1 · Gap 1 · Unmatched 1",
    );
    expect(
      screen.getByText(/Pay \$49 for lot-matched 1099-B/i),
    ).toBeInTheDocument();
    expect(screen.queryByText("NVDA")).not.toBeInTheDocument();
  });

  it("shows matched and gap lot rows when unlocked", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={{ ...fixtureSummary, tax_year: 2026 }}
        analysisTaxYear={2026}
        lotMatchReport={sampleReport}
        locked={false}
      />,
    );

    expect(screen.getByText("AMD")).toBeInTheDocument();
    expect(screen.getByText("NVDA")).toBeInTheDocument();
    expect(screen.getByTestId("lot-match-row-AMD")).toHaveTextContent("Matched");
    expect(screen.getByTestId("lot-match-row-NVDA")).toHaveTextContent(
      "Settlement date differs",
    );
    expect(screen.getByTestId("lot-match-row-SPX")).toHaveTextContent(
      "On the 1099 only",
    );
    expect(screen.getByTestId("lot-match-row-SPX")).toHaveTextContent("$2,699.00");
    expect(screen.getByTestId("lot-match-row-META")).toHaveTextContent(
      "In the export only",
    );
    expect(screen.queryByText("matched_settlement_gap")).not.toBeInTheDocument();
    expect(screen.queryByText("1099_only")).not.toBeInTheDocument();
    expect(screen.queryByText("csv_only")).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Pay \$49 for lot-matched 1099-B/i),
    ).not.toBeInTheDocument();
  });

  it("shows every lot and filters them when the season flag is on", () => {
    const previous = process.env.NEXT_PUBLIC_SEASON_UNLOCK;
    process.env.NEXT_PUBLIC_SEASON_UNLOCK = "1";
    const matched = Array.from({ length: 51 }, (_, index) => ({
      status: "matched",
      symbol: `L${String(index).padStart(2, "0")}`,
      quantity: 1,
      date_sold_1099: "2026-07-15",
      export_trade_date: "2026-07-15",
      proceeds_1099: 10,
      proceeds_export: 10,
    }));
    matched.push({
      status: "matched_settlement_gap",
      symbol: "AMD",
      quantity: 10,
      date_sold_1099: "2026-07-17",
      export_trade_date: "2026-07-15",
      proceeds_1099: 1200,
      proceeds_export: 1200,
    });
    try {
      render(
        <Supplemental1099InsightsPanel
          summary={{ ...fixtureSummary, tax_year: 2026 }}
          analysisTaxYear={2026}
          lotMatchReport={{
            matched: matched.slice(0, 51),
            gap: [matched[51]],
            unmatched: [],
            matched_count: 51,
            gap_count: 1,
            unmatched_count: 0,
          }}
          locked={false}
        />,
      );
      expect(screen.getByTestId("lot-match-row-L50")).toBeInTheDocument();
      expect(screen.getByTestId("lot-table-search")).toBeInTheDocument();
      expect(screen.queryByText(/Full list is in the/i)).not.toBeInTheDocument();
      fireEvent.click(screen.getByTestId("lot-table-filter-gap"));
      expect(screen.getByTestId("lot-match-row-AMD")).toBeInTheDocument();
      expect(screen.queryByTestId("lot-match-row-L50")).not.toBeInTheDocument();
      fireEvent.change(screen.getByTestId("lot-table-search"), {
        target: { value: "nope" },
      });
      expect(screen.getByTestId("lot-table-empty")).toHaveTextContent(
        "No lots match that search.",
      );
    } finally {
      if (previous === undefined) {
        delete process.env.NEXT_PUBLIC_SEASON_UNLOCK;
      } else {
        process.env.NEXT_PUBLIC_SEASON_UNLOCK = previous;
      }
    }
  });
});
