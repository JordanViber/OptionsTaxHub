import {
  flaggedSummary,
  formatUnknownMoney,
  reportedBasisLabel,
} from "@/lib/costBasisCheck";
import { realized2026SaleCount } from "@/lib/seasonUnlock";
import type { PortfolioAnalysis } from "@/lib/types";

describe("cost basis check helpers", () => {
  it("shows Unknown for blank basis and $0.00 for explicit zero", () => {
    expect(formatUnknownMoney(null)).toBe("Unknown");
    expect(formatUnknownMoney(0)).toBe("$0.00");
    expect(
      reportedBasisLabel({
        row_id: "1",
        symbol: "DDD",
        quantity: 10,
        proceeds: 1000,
        reason: "Blank on your 1099-B",
        reported_basis: null,
        reported_basis_blank: true,
      }),
    ).toBe("Unknown");
    expect(
      reportedBasisLabel({
        row_id: "2",
        symbol: "EEE",
        quantity: 10,
        proceeds: 900,
        reason: "$0.00 on your 1099-B",
        reported_basis: 0,
        reported_basis_blank: false,
      }),
    ).toBe("$0.00");
  });

  it("counts flagged CSV sales toward the 2026 pay gate", () => {
    const analysis = {
      summary: {
        realized_summary: {
          tax_year: 2026,
          transactions_count: 0,
        },
      },
      cost_basis_check: {
        flagged_count: 1,
        combined_proceeds: 100,
        taxable_sale_count: 1,
      },
    } as unknown as PortfolioAnalysis;
    expect(realized2026SaleCount(analysis)).toBe(1);
    expect(flaggedSummary(analysis.cost_basis_check)).toContain("1 flagged sale");
  });
});
