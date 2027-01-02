import { render, screen } from "@testing-library/react";
import CostBasisCheckCard from "@/app/components/CostBasisCheckCard";
import type { PortfolioAnalysis } from "@/lib/types";

function analysis(overrides: Partial<PortfolioAnalysis> = {}): PortfolioAnalysis {
  return {
    positions: [],
    tax_lots: [],
    suggestions: [],
    wash_sale_flags: [],
    summary: {
      total_market_value: 0,
      total_cost_basis: 0,
      total_unrealized_pnl: 0,
      total_unrealized_pnl_pct: 0,
      total_harvestable_losses: 0,
      estimated_tax_savings: 0,
      positions_count: 0,
      lots_with_losses: 0,
      wash_sale_flags_count: 0,
    },
    tax_profile: {
      filing_status: "single",
      estimated_annual_income: 0,
      state: "",
      tax_year: 2026,
    },
    disclaimer: "",
    errors: [],
    warnings: [],
    analysis_id: "run-1",
    cost_basis_check: {
      flagged_count: 2,
      combined_proceeds: 116,
      rows: [],
    },
    ...overrides,
  };
}

describe("CostBasisCheckCard", () => {
  it("shows a locked preview without flagged rows for unpaid users", () => {
    render(<CostBasisCheckCard analysis={analysis()} filingOpen={false} />);
    expect(screen.getByTestId("cost-basis-check")).toBeInTheDocument();
    expect(screen.getByTestId("cost-basis-summary")).toHaveTextContent(
      "2 flagged sales",
    );
    expect(screen.getByTestId("cost-basis-locked")).toBeInTheDocument();
    expect(screen.queryByText("Purchase not in your CSV")).not.toBeInTheDocument();
    expect(screen.queryByText("1099_only")).not.toBeInTheDocument();
  });

  it("shows Unknown rather than $0.00 for unresolved paid rows", () => {
    render(
      <CostBasisCheckCard
        filingOpen
        analysis={analysis({
          packet_unlocked: true,
          cost_basis_check: {
            flagged_count: 1,
            combined_proceeds: 100,
            rows: [
              {
                row_id: "bbb",
                symbol: "BBB",
                quantity: 5,
                proceeds: 100,
                reason: "Purchase not in your CSV",
                reported_basis: null,
                reported_basis_blank: true,
                unresolved: true,
                column_e_basis: null,
                gain_loss: null,
                form_8949_box: "A",
                box_assumed: true,
              },
            ],
          },
        })}
      />,
    );
    expect(screen.getByText("Purchase not in your CSV")).toBeInTheDocument();
    expect(screen.getByText(/Original 1099 basis:\s*Unknown/)).toBeInTheDocument();
    expect(screen.getByText(/Total basis:\s*Unknown/)).toBeInTheDocument();
    expect(screen.getByText(/Gain\/loss:\s*Unknown/)).toBeInTheDocument();
    expect(screen.getByText("Assumed: check your 1099-B")).toBeInTheDocument();
    expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
    expect(screen.getByTestId("cost-basis-copy-BBB")).toBeInTheDocument();
    expect(screen.getByTestId("cost-basis-download-pdf")).toBeInTheDocument();
    expect(screen.getByTestId("cost-basis-download-csv")).toBeInTheDocument();
  });

  it("shows an explicit $0.00 basis separately from Unknown", () => {
    render(
      <CostBasisCheckCard
        filingOpen
        analysis={analysis({
          packet_unlocked: true,
          cost_basis_check: {
            flagged_count: 1,
            combined_proceeds: 900,
            rows: [
              {
                row_id: "eee",
                symbol: "EEE",
                quantity: 10,
                proceeds: 900,
                reason: "$0.00 on your 1099-B",
                reported_basis: 0,
                reported_basis_blank: false,
                unresolved: true,
                column_e_basis: null,
                gain_loss: null,
                form_8949_box: "A",
              },
            ],
          },
        })}
      />,
    );
    expect(screen.getByText(/Original 1099 basis:\s*\$0\.00/)).toBeInTheDocument();
    expect(screen.getByText(/Total basis:\s*Unknown/)).toBeInTheDocument();
    expect(screen.getByText("$0.00 on your 1099-B")).toBeInTheDocument();
  });

  it("shows the previous-year supplement copy for a prior-year 1099", () => {
    render(
      <CostBasisCheckCard
        filingOpen={false}
        analysis={analysis({
          supplemental_1099: {
            source_filename: "2025.pdf",
            broker_name: "Robinhood",
            tax_year: 2025,
            short_term_proceeds: 0,
            short_term_cost_basis: 0,
            short_term_wash_sale_disallowed: 0,
            short_term_net_gain: 0,
            long_term_proceeds: 0,
            long_term_cost_basis: 0,
            long_term_wash_sale_disallowed: 0,
            long_term_net_gain: 0,
            referenced_symbols: [],
            matched_symbols: [],
            insights: [],
          },
          cost_basis_check: {
            flagged_count: 2,
            combined_proceeds: 116,
            rows: [],
            csv_only: true,
            year_mismatch: false,
          },
        })}
      />,
    );
    expect(screen.getByTestId("cost-basis-prior-year")).toHaveTextContent(
      "Included as a previous-year 1099 supplement",
    );
    expect(
      screen.queryByText(/does not match the expected prior year/i),
    ).not.toBeInTheDocument();
  });

  it("shows the crypto notice and the free flagged count without rows", () => {
    render(
      <CostBasisCheckCard
        filingOpen={false}
        analysis={analysis({
          cost_basis_check: {
            flagged_count: 3,
            combined_proceeds: 2200,
            rows: [],
            da_notice:
              "This PDF also contains a 1099-DA section. Crypto is not included in this check.",
          },
        })}
      />,
    );
    expect(screen.getByTestId("cost-basis-summary")).toHaveTextContent(
      "3 flagged sales",
    );
    expect(screen.getByTestId("cost-basis-summary")).toHaveTextContent(
      "$2,200.00",
    );
    expect(screen.getByTestId("cost-basis-da-notice")).toHaveTextContent(
      "This PDF also contains a 1099-DA section. Crypto is not included in this check.",
    );
    expect(screen.queryByText("BTC")).not.toBeInTheDocument();
    expect(screen.getByTestId("cost-basis-locked")).toBeInTheDocument();
  });

  it("asks to re-analyze older snapshots without this card data", () => {
    render(
      <CostBasisCheckCard
        filingOpen
        analysis={analysis({ cost_basis_check: undefined })}
      />,
    );
    expect(screen.getByTestId("cost-basis-reanalyze")).toHaveTextContent(
      "Re-analyze to see the cost basis check",
    );
  });
});
