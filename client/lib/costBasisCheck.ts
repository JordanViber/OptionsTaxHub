import type { CostBasisCheck, CostBasisCheckRow, PortfolioAnalysis } from "@/lib/types";

export const COST_BASIS_CHECK_TITLE = "Cost basis check";
export const COST_BASIS_REANALYZE = "Re-analyze to see the cost basis check";
export const COST_BASIS_LOCKED_COPY =
  "Unlock this tax year to see flagged sales, corrections, and the worksheet.";
export const WORKSHEET_DISCLAIMER =
  "Basis correction worksheet, not a filed Form 8949. Not tax advice.";
export const CSV_ONLY_MARK =
  "Prepared before your 1099-B. Upload your 1099-B when it arrives and download again.";
export const IMPORT_FIRST_COPY =
  "Import the Robinhood 1099 directly into TurboTax or H&R Block first, then edit the corresponding sale or enter it only if it's missing. Do not enter the same sale twice.";
export const TURBOTAX_ONLINE_COPY =
  "TurboTax Online: Federal → Wages & Income → Investment Income → Stocks, Mutual Funds, Bonds, Other. Copy the worksheet values into the matching sale.";
export const TURBOTAX_DESKTOP_COPY =
  "TurboTax Desktop: Federal Taxes → Wages & Income → Investment Income → Stocks, Mutual Funds, Bonds, Other. Copy the worksheet values into the matching sale.";
export const HRBLOCK_COPY =
  "H&R Block: Income → Investments → Stocks and bonds. Copy the worksheet values into the matching sale.";
export const CORRECTIONS_SCOPE_COPY =
  "Corrections apply only to this card and its worksheet. Dashboard totals, FIFO, wash-sale, and the year-close PDF stay the same.";

export function formatUnknownMoney(value: number | null | undefined): string {
  if (value == null || Number.isNaN(value)) {
    return "Unknown";
  }
  const sign = value < 0 ? "-" : "";
  return `${sign}$${Math.abs(value).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

export function reportedBasisLabel(row: CostBasisCheckRow): string {
  if (row.reported_basis_blank || row.reported_basis == null) {
    return "Unknown";
  }
  return formatUnknownMoney(row.reported_basis);
}

export function costBasisDetailOpen(
  analysis: PortfolioAnalysis,
  filingOpen: boolean,
): boolean {
  if (analysis.sample_run) {
    return true;
  }
  return filingOpen;
}

export function flaggedSummary(check: CostBasisCheck | null | undefined): string {
  const count = check?.flagged_count ?? 0;
  const proceeds = formatUnknownMoney(check?.combined_proceeds ?? 0);
  return `${count} flagged sale${count === 1 ? "" : "s"} · combined proceeds ${proceeds}`;
}
