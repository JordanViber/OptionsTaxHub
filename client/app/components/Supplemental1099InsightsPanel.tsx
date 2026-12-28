"use client";

import { useState } from "react";
import { Box, Chip, Stack, TextField, Typography } from "@mui/material";
import type {
  AccountReconcile,
  LotMatchReport,
  LotMatchRow,
  LotMatchStatus,
  RealizedSummary,
  Supplemental1099Summary,
  WashSaleChain,
} from "@/lib/types";
import { washChainStatusLabel } from "./WashSaleChainPanel";
import GlossaryHint from "./GlossaryHint";
import {
  LOT_MATCHED_1099B_LOCKED_COPY,
  LOT_MATCHED_1099B_TITLE,
  LOT_MATCHED_1099B_UNLOCKED_COPY,
  SAMPLE_COMBINED_GAP_COPY,
  ST_GAP_EXPLANATION,
  SUPPLEMENTAL_1099_APPLIED_COPY,
  SUPPLEMENTAL_1099_APPLIED_TITLE,
  SUPPLEMENTAL_1099_BROKER_COLUMN,
  SUPPLEMENTAL_1099_COMPARE_COPY,
  SUPPLEMENTAL_1099_COMPARE_TITLE,
  SUPPLEMENTAL_1099_EXPORT_COLUMN,
  SUPPLEMENTAL_1099_GAP_COPY,
  SUPPLEMENTAL_1099_SETTLEMENT_FAQ,
  SUPPLEMENTAL_1099_UNKNOWN_YEAR_COPY,
  SUPPLEMENTAL_1099_UNKNOWN_YEAR_TITLE,
  SUPPLEMENTAL_1099_WASH_SALE_FAQ,
  combinedWashSaleDisallowed,
  csvWashSaleDisallowedTotal,
  exportLongTermNet,
  exportShortTermNet,
  formatUsd,
  isSameYear1099Compare,
  isUnknown1099Year,
  type ClassifiedWashInput,
  type WashSaleFlagLike,
} from "@/lib/supplemental1099";
import {
  SEASON_UNLOCK_YEAR,
  seasonLotTableLockedCopy,
  seasonUnlockEnabled,
} from "@/lib/seasonUnlock";

const insightPanelSx = {
  borderRadius: 2,
  px: 2,
  py: 1.75,
  bgcolor: "background.paper",
  color: "text.primary",
  boxShadow: "0 0 0 1px rgb(236 234 228 / 0.08)",
} as const;

const LOT_TABLE_LIMIT = 50;

const LOT_FILTERS = [
  { id: "all", label: "All" },
  { id: "matched", label: "Matched" },
  { id: "gap", label: "Gap" },
  { id: "unmatched", label: "Unmatched" },
] as const;

type LotFilterId = (typeof LOT_FILTERS)[number]["id"];

function lotFilterId(status: string): Exclude<LotFilterId, "all"> {
  if (status === "matched") return "matched";
  if (status === "matched_settlement_gap") return "gap";
  return "unmatched";
}

function lotMatchStatusLabel(status: LotMatchStatus): string {
  switch (status) {
    case "matched":
      return "Matched";
    case "matched_settlement_gap":
      return "Settlement date differs";
    case "1099_only":
      return "On the 1099 only";
    case "csv_only":
      return "In the export only";
    default: {
      const unexpected: never = status;
      return unexpected;
    }
  }
}

function lotStatusChip(status: LotMatchRow["status"]): string {
  if (
    status === "matched" ||
    status === "matched_settlement_gap" ||
    status === "1099_only" ||
    status === "csv_only"
  ) {
    return lotMatchStatusLabel(status);
  }
  return status;
}

function formatLotDate(value: string | null | undefined): string {
  if (!value) {
    return "—";
  }
  return String(value).slice(0, 10);
}

function LotRowCard({ row }: Readonly<{ row: LotMatchRow }>) {
  return (
    <Box
      className="hairline"
      data-testid={`lot-match-row-${row.symbol || "unknown"}`}
      sx={{ borderRadius: 1.5, px: 1.25, py: 1, bgcolor: "background.paper" }}
    >
      <Stack
        direction="row"
        spacing={1}
        alignItems="center"
        justifyContent="space-between"
        flexWrap="wrap"
        useFlexGap
      >
        <Typography variant="body2" sx={{ fontWeight: 700 }}>
          {row.symbol || "UNKNOWN"}
        </Typography>
        <Chip size="small" label={lotStatusChip(row.status)} />
      </Stack>
      <Typography variant="caption" sx={{ display: "block", color: "text.primary" }}>
        1099 sold {formatLotDate(row.date_sold_1099)} · export{" "}
        {formatLotDate(row.export_trade_date)} · qty {row.quantity}
      </Typography>
      <Typography variant="caption" sx={{ display: "block" }}>
        1099 {formatUsd(row.proceeds_1099)} · export {formatUsd(row.proceeds_export)}
      </Typography>
    </Box>
  );
}

function LotMatchSection({
  report,
  locked,
  taxYear,
}: Readonly<{
  report: LotMatchReport;
  locked: boolean;
  taxYear?: number | null;
}>) {
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<LotFilterId>("all");
  const full = !locked && seasonUnlockEnabled();
  const allRows = [...report.matched, ...report.gap, ...report.unmatched];
  const previewRows = allRows.slice(0, LOT_TABLE_LIMIT);
  const totalRows =
    report.matched_count + report.gap_count + report.unmatched_count;
  const needle = query.trim().toLowerCase();
  const visibleRows = full
    ? allRows.filter((row) => {
        if (filter !== "all" && lotFilterId(String(row.status)) !== filter) {
          return false;
        }
        if (!needle) return true;
        const haystack = `${row.symbol} ${row.status} ${row.description ?? ""}`.toLowerCase();
        return haystack.includes(needle);
      })
    : previewRows;

  return (
    <Box data-testid="lot-matched-1099b">
      <Typography variant="subtitle2" sx={{ fontWeight: 700 }}>
        {LOT_MATCHED_1099B_TITLE}
      </Typography>
      <Typography
        variant="body2"
        data-testid="lot-match-counts"
        sx={{ fontWeight: 600, mt: 0.5 }}
      >
        Matched {report.matched_count} · Gap {report.gap_count} · Unmatched{" "}
        {report.unmatched_count}
      </Typography>
      {locked ? (
        <Typography variant="body2" sx={{ mt: 0.75 }}>
          {seasonUnlockEnabled()
            ? seasonLotTableLockedCopy(taxYear ?? SEASON_UNLOCK_YEAR)
            : LOT_MATCHED_1099B_LOCKED_COPY}
        </Typography>
      ) : (
        <Stack spacing={1} sx={{ mt: 0.75 }}>
          <Typography variant="body2">
            {LOT_MATCHED_1099B_UNLOCKED_COPY}
          </Typography>
          {full && (
            <Stack spacing={1}>
              <TextField
                size="small"
                label="Search lots"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
                inputProps={{ "data-testid": "lot-table-search" }}
              />
              <Stack direction="row" spacing={0.75} flexWrap="wrap" useFlexGap>
                {LOT_FILTERS.map((item) => (
                  <Chip
                    key={item.id}
                    size="small"
                    label={item.label}
                    color={filter === item.id ? "primary" : "default"}
                    variant={filter === item.id ? "filled" : "outlined"}
                    onClick={() => setFilter(item.id)}
                    data-testid={`lot-table-filter-${item.id}`}
                  />
                ))}
              </Stack>
            </Stack>
          )}
          {visibleRows.map((row, index) => (
            <LotRowCard
              key={`${row.status}-${row.symbol}-${row.date_sold_1099}-${index}`}
              row={row}
            />
          ))}
          {full && allRows.length > 0 && visibleRows.length === 0 && (
            <Typography variant="body2" data-testid="lot-table-empty">
              No lots match that search.
            </Typography>
          )}
          {!full && totalRows > LOT_TABLE_LIMIT && (
            <Typography variant="caption" sx={{ color: "text.primary" }}>
              Showing {LOT_TABLE_LIMIT} of {totalRows} lots. Full list is in the
              PDF.
            </Typography>
          )}
        </Stack>
      )}
    </Box>
  );
}

function reconcileStatusLabel(status: AccountReconcile["status"]): string {
  switch (status) {
    case "matches":
      return "Matches";
    case "gap":
      return "Gap";
    case "no_1099":
      return "No 1099";
    case null:
    case undefined:
      return "";
    default: {
      const unexpected: never = status;
      return unexpected;
    }
  }
}

function crossAccountChains(
  chains: WashSaleChain[],
  row: AccountReconcile,
): WashSaleChain[] {
  switch (row.kind) {
    case "ira":
      return [];
    case "combined":
      return chains.filter((chain) => Boolean(chain.cross_account));
    case "taxable":
      return chains.filter((chain) => {
        if (!chain.cross_account) return false;
        const sale = chain.hops.find((hop) => hop.account_label) ?? chain.hops[0];
        return (sale?.account_label || "") === (row.account_label || "");
      });
    default: {
      const unexpected: never = row.kind;
      return unexpected;
    }
  }
}

function AccountReconcileView({
  rows,
  analysisTaxYear,
  lotMatchReport,
  locked,
  chains,
  sampleRun,
}: Readonly<{
  rows: AccountReconcile[];
  analysisTaxYear: number | null;
  lotMatchReport: LotMatchReport | null;
  locked: boolean;
  chains: WashSaleChain[];
  sampleRun: boolean;
}>) {
  const [accountKey, setAccountKey] = useState(rows[0]?.key ?? "combined");
  const selected = rows.find((row) => row.key === accountKey) ?? rows[0];
  if (!selected) return null;
  const crossed = crossAccountChains(chains, selected);

  return (
    <Box data-testid="1099-vs-export-panel" sx={insightPanelSx}>
      <Stack spacing={1.25}>
        <Box>
          <Typography variant="subtitle1" sx={{ fontWeight: 700 }}>
            {SUPPLEMENTAL_1099_COMPARE_TITLE}
          </Typography>
          <Typography variant="body2">{SUPPLEMENTAL_1099_COMPARE_COPY}</Typography>
        </Box>
        <Stack
          direction="row"
          spacing={0.75}
          useFlexGap
          data-testid="account-reconcile-switcher"
          sx={{ flexWrap: "wrap" }}
        >
          {rows.map((row) => (
            <Chip
              key={row.key}
              size="small"
              label={row.account_name}
              color={selected.key === row.key ? "primary" : "default"}
              variant={selected.key === row.key ? "filled" : "outlined"}
              onClick={() => setAccountKey(row.key)}
              data-testid={`account-reconcile-tab-${row.key}`}
            />
          ))}
        </Stack>
        {selected.kind === "ira" ? (
          <Typography variant="body2" data-testid="ira-no-1099">
            {selected.note || "IRAs don't get a 1099-B"}
          </Typography>
        ) : (
          <AccountTotals
            row={selected}
            lotMatchReport={selected.kind === "combined" ? lotMatchReport : null}
            locked={locked}
            analysisTaxYear={analysisTaxYear}
            sampleRun={sampleRun}
          />
        )}
        {crossed.map((chain) => (
          <Typography
            key={chain.chain_id}
            variant="body2"
            data-testid={`account-cross-wash-${chain.chain_id}`}
          >
            {washChainStatusLabel(
              chain.reconcile_status,
              chain.difference,
              true,
            )}
            {chain.symbol ? ` · ${chain.symbol}` : ""}
            {chain.hops[0]
              ? ` · ${formatUsd(chain.hops[0].disallowed_loss)}`
              : ""}
          </Typography>
        ))}
        {crossed.length > 0 ? (
          <Typography variant="body2" data-testid="cross-account-not-mismatch">
            Not counted as a 1099 mismatch.
          </Typography>
        ) : null}
      </Stack>
    </Box>
  );
}

function accountFormLine(
  row: AccountReconcile,
  analysisTaxYear: number | null,
): string | null {
  if (row.status === "no_1099" || row.kind === "ira") return null;
  const broker = row.form_broker_name;
  if (!broker) return null;
  if (!isSameYear1099Compare(row.form_tax_year, analysisTaxYear)) return null;
  return `Using ${broker} 1099 PDF for tax year ${row.form_tax_year} — same year as this export.`;
}

function AccountTotals({
  row,
  lotMatchReport,
  locked,
  analysisTaxYear,
  sampleRun,
}: Readonly<{
  row: AccountReconcile;
  lotMatchReport: LotMatchReport | null;
  locked: boolean;
  analysisTaxYear: number | null;
  sampleRun: boolean;
}>) {
  const status = reconcileStatusLabel(row.status);
  const formLine = accountFormLine(row, analysisTaxYear);
  return (
    <Stack spacing={1.25}>
      {row.note ? (
        <Typography variant="body2" data-testid="account-reconcile-note">
          {row.note}
        </Typography>
      ) : null}
      {formLine ? (
        <Typography variant="body2" data-testid="account-1099-source">
          {formLine}
        </Typography>
      ) : null}
      {status ? (
        <Chip
          size="small"
          label={status}
          data-testid="account-reconcile-status"
          color={row.status === "matches" ? "success" : "default"}
          sx={{ alignSelf: "flex-start" }}
        />
      ) : null}
      {sampleRun && row.kind === "combined" && row.status === "gap" ? (
        <Typography variant="body2" data-testid="sample-combined-gap-note">
          {SAMPLE_COMBINED_GAP_COPY}
        </Typography>
      ) : null}
      <Stack
        direction={{ xs: "column", sm: "row" }}
        spacing={3}
      >
        {row.status === "no_1099" ? (
          <Box data-testid="1099-broker-column" sx={{ flex: 1, minWidth: 160 }}>
            <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1 }}>
              {SUPPLEMENTAL_1099_BROKER_COLUMN}
            </Typography>
            <Typography variant="body2">No 1099</Typography>
          </Box>
        ) : row.status ? (
          <TotalsColumn
            title={SUPPLEMENTAL_1099_BROKER_COLUMN}
            testId="1099-broker-column"
            shortTerm={row.broker_short_term ?? 0}
            longTerm={row.broker_long_term ?? 0}
            washSale={row.broker_wash ?? 0}
          />
        ) : null}
        <TotalsColumn
          title={SUPPLEMENTAL_1099_EXPORT_COLUMN}
          testId="1099-export-column"
          shortTerm={row.export_short_term ?? 0}
          longTerm={row.export_long_term ?? 0}
          washSale={row.export_wash ?? 0}
        />
      </Stack>
      {lotMatchReport ? (
        <LotMatchSection
          report={lotMatchReport}
          locked={locked}
          taxYear={analysisTaxYear}
        />
      ) : null}
    </Stack>
  );
}

function TotalsColumn({
  title,
  testId,
  shortTerm,
  longTerm,
  washSale,
}: Readonly<{
  title: string;
  testId: string;
  shortTerm: number;
  longTerm: number;
  washSale: number;
}>) {
  return (
    <Box data-testid={testId} sx={{ flex: 1, minWidth: 160 }}>
      <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 1 }}>
        {title}
      </Typography>
      <Stack spacing={0.75}>
        <Box>
          <Typography variant="caption" sx={{ color: "text.primary" }}>
            Short-term
          </Typography>
          <Typography variant="body2" sx={{ fontWeight: 600 }}>
            {formatUsd(shortTerm)}
          </Typography>
        </Box>
        <Box>
          <Typography variant="caption" sx={{ color: "text.primary" }}>
            Long-term
          </Typography>
          <Typography variant="body2" sx={{ fontWeight: 600 }}>
            {formatUsd(longTerm)}
          </Typography>
        </Box>
        <Box>
          <Typography variant="caption" sx={{ color: "text.primary" }}>
            Wash-sale disallowed
          </Typography>
          <Typography variant="body2" sx={{ fontWeight: 600 }}>
            {formatUsd(washSale)}
          </Typography>
        </Box>
      </Stack>
    </Box>
  );
}

export default function Supplemental1099InsightsPanel({
  summary = null,
  analysisTaxYear = null,
  realizedSummary = null,
  csvWashSaleDisallowed = 0,
  csvWashSaleFlags,
  lotMatchReport = null,
  locked = true,
  accountReconciles = [],
  chains = [],
  sampleRun = false,
}: Readonly<{
  summary?: Supplemental1099Summary | null;
  analysisTaxYear?: number | null;
  realizedSummary?: RealizedSummary | null;
  csvWashSaleDisallowed?: number;
  csvWashSaleFlags?: WashSaleFlagLike[];
  lotMatchReport?: LotMatchReport | null;
  locked?: boolean;
  accountReconciles?: AccountReconcile[];
  chains?: WashSaleChain[];
  sampleRun?: boolean;
}>) {
  if (accountReconciles.length > 0) {
    return (
      <AccountReconcileView
        rows={accountReconciles}
        analysisTaxYear={analysisTaxYear}
        lotMatchReport={lotMatchReport}
        locked={locked}
        chains={chains}
        sampleRun={sampleRun}
      />
    );
  }
  if (!summary) return null;
  const washSaleDisallowed = combinedWashSaleDisallowed(summary);
  const exportWashInput: ClassifiedWashInput =
    csvWashSaleFlags ?? csvWashSaleDisallowed;
  const exportWashTotal =
    csvWashSaleFlags != null
      ? csvWashSaleDisallowedTotal(csvWashSaleFlags)
      : csvWashSaleDisallowed;
  const sameYear = isSameYear1099Compare(summary.tax_year, analysisTaxYear);
  const unknownYear = isUnknown1099Year(summary.tax_year);

  if (sameYear) {
    const showWashFaq =
      washSaleDisallowed > 0 || exportWashTotal > 0;

    return (
      <Box
        data-testid="1099-vs-export-panel"
        sx={insightPanelSx}
      >
        <Stack spacing={1.25}>
          <Box>
            <Typography variant="subtitle1" sx={{ fontWeight: 700 }}>
              {SUPPLEMENTAL_1099_COMPARE_TITLE}
            </Typography>
            <Typography variant="body2">
              {SUPPLEMENTAL_1099_COMPARE_COPY}
            </Typography>
          </Box>
          <Typography variant="body2">
            Using {summary.broker_name || "broker"} 1099 PDF for tax year{" "}
            {summary.tax_year ?? "unknown"} — same year as this export.
          </Typography>
          <Typography component="div" variant="body2">
            {SUPPLEMENTAL_1099_GAP_COPY}{" "}
            <GlossaryHint
              label="Why these totals disagree"
              explanation={ST_GAP_EXPLANATION}
            />
          </Typography>
          <Stack
            direction={{ xs: "column", sm: "row" }}
            spacing={3}
            divider={
              <Box
                sx={{
                  display: { xs: "none", sm: "block" },
                  borderLeft: "1px solid",
                  borderColor: "divider",
                }}
              />
            }
          >
            <TotalsColumn
              title={SUPPLEMENTAL_1099_BROKER_COLUMN}
              testId="1099-broker-column"
              shortTerm={summary.short_term_net_gain}
              longTerm={summary.long_term_net_gain}
              washSale={washSaleDisallowed}
            />
            <TotalsColumn
              title={SUPPLEMENTAL_1099_EXPORT_COLUMN}
              testId="1099-export-column"
              shortTerm={exportShortTermNet(realizedSummary, exportWashInput)}
              longTerm={exportLongTermNet(realizedSummary, exportWashInput)}
              washSale={exportWashTotal}
            />
          </Stack>
          {lotMatchReport && (
            <LotMatchSection
              report={lotMatchReport}
              locked={locked}
              taxYear={analysisTaxYear}
            />
          )}
          {showWashFaq && (
            <Typography variant="body2">
              {SUPPLEMENTAL_1099_WASH_SALE_FAQ}
            </Typography>
          )}
        </Stack>
      </Box>
    );
  }

  return (
    <Box
      data-testid={
        unknownYear
          ? "unknown-year-1099-supplement"
          : "previous-year-1099-supplement"
      }
      sx={insightPanelSx}
    >
      <Stack spacing={1.25}>
        <Box>
          <Typography variant="subtitle1" sx={{ fontWeight: 700 }}>
            {unknownYear
              ? SUPPLEMENTAL_1099_UNKNOWN_YEAR_TITLE
              : SUPPLEMENTAL_1099_APPLIED_TITLE}
          </Typography>
          <Typography variant="body2">
            {unknownYear
              ? SUPPLEMENTAL_1099_UNKNOWN_YEAR_COPY
              : SUPPLEMENTAL_1099_APPLIED_COPY}
          </Typography>
        </Box>
        <Typography variant="body2">
          Using {summary.broker_name || "broker"} 1099 PDF for tax year{" "}
          {summary.tax_year ?? "unknown"}.
        </Typography>
        <Stack direction="row" spacing={3} flexWrap="wrap" useFlexGap>
          <Box>
            <Typography variant="caption" sx={{ color: "text.primary" }}>
              Short-term proceeds
            </Typography>
            <Typography variant="body2" sx={{ fontWeight: 600 }}>
              {formatUsd(summary.short_term_proceeds)}
            </Typography>
          </Box>
          <Box>
            <Typography variant="caption" sx={{ color: "text.primary" }}>
              Long-term proceeds
            </Typography>
            <Typography variant="body2" sx={{ fontWeight: 600 }}>
              {formatUsd(summary.long_term_proceeds)}
            </Typography>
          </Box>
          <Box>
            <Typography variant="caption" sx={{ color: "text.primary" }}>
              Wash-sale disallowed
            </Typography>
            <Typography variant="body2" sx={{ fontWeight: 600 }}>
              {formatUsd(washSaleDisallowed)}
            </Typography>
          </Box>
        </Stack>
        <Typography component="div" variant="body2">
          {SUPPLEMENTAL_1099_SETTLEMENT_FAQ}{" "}
          <GlossaryHint
            label="Year-end short"
            explanation={ST_GAP_EXPLANATION}
          />
        </Typography>
        {washSaleDisallowed > 0 && (
          <Typography variant="body2">
            {SUPPLEMENTAL_1099_WASH_SALE_FAQ}
          </Typography>
        )}
        {summary.insights.length > 0 && (
          <Box component="ul" sx={{ pl: 2.5, my: 0 }}>
            {summary.insights.map((insight) => (
              <Typography component="li" variant="body2" key={insight}>
                {insight}
              </Typography>
            ))}
          </Box>
        )}
      </Stack>
    </Box>
  );
}
