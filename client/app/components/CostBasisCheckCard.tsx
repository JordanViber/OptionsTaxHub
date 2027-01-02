"use client";

import { useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import type { CostBasisCheck, CostBasisCheckRow, PortfolioAnalysis } from "@/lib/types";
import {
  CORRECTIONS_SCOPE_COPY,
  COST_BASIS_CHECK_TITLE,
  COST_BASIS_LOCKED_COPY,
  COST_BASIS_REANALYZE,
  CSV_ONLY_MARK,
  HRBLOCK_COPY,
  IMPORT_FIRST_COPY,
  TURBOTAX_DESKTOP_COPY,
  TURBOTAX_ONLINE_COPY,
  WORKSHEET_DISCLAIMER,
  costBasisDetailOpen,
  flaggedSummary,
  formatUnknownMoney,
  reportedBasisLabel,
} from "@/lib/costBasisCheck";
import {
  costBasisWorksheetUrl,
  postCostBasisCorrection,
} from "@/lib/api";
import { getSession } from "@/lib/supabase";

function moneyOrUnknown(value: number | null | undefined, unresolved?: boolean): string {
  if (unresolved || value == null) {
    return "Unknown";
  }
  return formatUnknownMoney(value);
}

export default function CostBasisCheckCard({
  analysis,
  filingOpen,
  onCheckChange,
}: Readonly<{
  analysis: PortfolioAnalysis;
  filingOpen: boolean;
  onCheckChange?: (check: CostBasisCheck) => void;
}>) {
  const check = analysis.cost_basis_check;
  const detailOpen = costBasisDetailOpen(analysis, filingOpen);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [drafts, setDrafts] = useState<
    Record<string, { basis: string; acquired: string }>
  >({});
  const analysisId = analysis.analysis_id || "";
  const analysisIdRef = useRef(analysisId);
  analysisIdRef.current = analysisId;

  const rows = check?.rows ?? [];
  const missingSnapshot = Boolean(
    analysis.analysis_id && check == null && !analysis.sample_run,
  );

  const grouped = useMemo(() => {
    const map = new Map<string, CostBasisCheckRow[]>();
    for (const row of rows) {
      const box = row.form_8949_box || "Unboxed";
      map.set(box, [...(map.get(box) ?? []), row]);
    }
    return Array.from(map.entries());
  }, [rows]);

  if (!check && !missingSnapshot) {
    return null;
  }

  const apply = async (
    row: CostBasisCheckRow,
    kind: string,
    extra?: { total_basis?: string; date_acquired?: string },
  ) => {
    if (!analysisId) {
      return;
    }
    setBusyId(row.row_id);
    setErrors((current) => ({ ...current, [row.row_id]: "" }));
    try {
      const startedId = analysisId;
      const next = await postCostBasisCorrection(analysisId, {
        row_id: row.row_id,
        kind,
        ...extra,
      });
      if (analysisIdRef.current !== startedId) {
        return;
      }
      onCheckChange?.(next);
    } catch (error) {
      setErrors((current) => ({
        ...current,
        [row.row_id]:
          error instanceof Error ? error.message : "Could not save that correction.",
      }));
    } finally {
      setBusyId(null);
    }
  };

  const download = async (kind: "pdf" | "csv") => {
    if (!analysisId) {
      return;
    }
    const headers: HeadersInit = {};
    try {
      const session = await getSession();
      if (session?.access_token) {
        headers.Authorization = `Bearer ${session.access_token}`;
      }
    } catch {
      // Sample downloads can proceed without a session.
    }
    const response = await fetch(costBasisWorksheetUrl(analysisId, kind), {
      headers,
    });
    if (!response.ok) {
      return;
    }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `basis-correction-worksheet-${analysis.tax_profile?.tax_year || 2026}.${kind}`;
    link.click();
    URL.revokeObjectURL(url);
  };

  return (
    <Card data-testid="cost-basis-check" sx={{ overflowX: "hidden" }}>
      <CardContent>
        <Typography variant="h6" sx={{ fontWeight: 700 }}>
          {COST_BASIS_CHECK_TITLE}
        </Typography>
        {missingSnapshot ? (
          <Typography sx={{ mt: 1 }} data-testid="cost-basis-reanalyze">
            {COST_BASIS_REANALYZE}
          </Typography>
        ) : (
          <>
            <Typography sx={{ mt: 1 }} data-testid="cost-basis-summary">
              {flaggedSummary(check)}
            </Typography>
            <Typography variant="body2" color="text.secondary" sx={{ mt: 1 }}>
              {check?.corrections_apply_here_only || CORRECTIONS_SCOPE_COPY}
            </Typography>
            {check?.da_notice ? (
              <Alert severity="info" sx={{ mt: 1.5 }} data-testid="cost-basis-da-notice">
                {check.da_notice}
              </Alert>
            ) : null}
            {check?.year_mismatch ? (
              <Alert severity="warning" sx={{ mt: 1.5 }}>
                The supplemental 1099 PDF was parsed successfully, but its tax year
                does not match the expected prior year for this analysis.
              </Alert>
            ) : analysis.supplemental_1099?.tax_year != null &&
              analysis.tax_profile?.tax_year != null &&
              analysis.supplemental_1099.tax_year !== analysis.tax_profile.tax_year ? (
              <Alert severity="info" sx={{ mt: 1.5 }} data-testid="cost-basis-prior-year">
                Included as a previous-year 1099 supplement — not a same-year lot match.
              </Alert>
            ) : null}
            {!detailOpen ? (
              <Box
                data-testid="cost-basis-locked"
                sx={{
                  mt: 2,
                  p: 2,
                  borderRadius: 2,
                  bgcolor: "action.hover",
                }}
              >
                <Typography>{COST_BASIS_LOCKED_COPY}</Typography>
              </Box>
            ) : (
              <Stack spacing={2} sx={{ mt: 2 }}>
                <Typography variant="body2">{WORKSHEET_DISCLAIMER}</Typography>
                <Typography variant="body2">{IMPORT_FIRST_COPY}</Typography>
                <Typography variant="body2">{TURBOTAX_ONLINE_COPY}</Typography>
                <Typography variant="body2">{TURBOTAX_DESKTOP_COPY}</Typography>
                <Typography variant="body2">{HRBLOCK_COPY}</Typography>
                {check?.csv_only ? (
                  <Typography variant="body2">{CSV_ONLY_MARK}</Typography>
                ) : null}
                {grouped.map(([box, boxRows]) => (
                  <Box key={box}>
                    <Typography sx={{ fontWeight: 700, mb: 1 }}>
                      Form 8949 box {box}
                    </Typography>
                    {boxRows.map((row) => {
                      const draft = drafts[row.row_id] ?? {
                        basis: "",
                        acquired: row.date_acquired || "",
                      };
                      return (
                        <Box
                          key={row.row_id}
                          data-testid={`cost-basis-row-${row.symbol}`}
                          sx={{
                            border: "1px solid",
                            borderColor: "divider",
                            borderRadius: 2,
                            p: 1.5,
                            mb: 1.5,
                          }}
                        >
                          <Typography sx={{ fontWeight: 700 }}>
                            {row.symbol} · {row.quantity} · proceeds{" "}
                            {formatUnknownMoney(row.proceeds)}
                          </Typography>
                          <Typography variant="body2">{row.reason}</Typography>
                          {row.review_needed ? (
                            <Typography variant="body2">Review needed</Typography>
                          ) : null}
                          {row.box_assumed ? (
                            <Typography variant="body2">
                              Assumed: check your 1099-B
                            </Typography>
                          ) : null}
                          <Typography variant="body2">
                            Original 1099 basis: {reportedBasisLabel(row)}
                          </Typography>
                          <Typography variant="body2">
                            Total basis:{" "}
                            {moneyOrUnknown(row.column_e_basis, row.unresolved)}
                          </Typography>
                          <Typography variant="body2">
                            Gain/loss: {moneyOrUnknown(row.gain_loss, row.unresolved)}
                          </Typography>
                          {row.wash_amount ? (
                            <Typography variant="body2">
                              Wash-sale adjustment W {formatUnknownMoney(row.wash_amount)}
                              {row.wash_permanent ? " · Permanent" : ""}
                            </Typography>
                          ) : null}
                          {row.is_option ? (
                            <Typography variant="body2">
                              Option total basis is the whole-contract amount.
                            </Typography>
                          ) : null}
                          {!row.review_needed ? (
                            <Stack
                              direction={{ xs: "column", sm: "row" }}
                              spacing={1}
                              sx={{ mt: 1 }}
                              useFlexGap
                              flexWrap="wrap"
                            >
                              {row.offer_csv_basis ? (
                                <Button
                                  size="small"
                                  variant="outlined"
                                  disabled={busyId === row.row_id}
                                  onClick={() => apply(row, "csv")}
                                >
                                  Use basis from your CSV
                                  {row.csv_date_acquired
                                    ? ` (${row.csv_date_acquired}, ${formatUnknownMoney(row.csv_total_basis)})`
                                    : ""}
                                </Button>
                              ) : null}
                              <Button
                                size="small"
                                variant="outlined"
                                disabled={busyId === row.row_id}
                                onClick={() => apply(row, "confirm_zero")}
                              >
                                Confirm $0 basis
                              </Button>
                              {row.correction ? (
                                <>
                                  <Button
                                    size="small"
                                    onClick={() => apply(row, "clear")}
                                  >
                                    Clear correction
                                  </Button>
                                </>
                              ) : null}
                            </Stack>
                          ) : null}
                          {!row.review_needed ? (
                            <Stack
                              direction={{ xs: "column", sm: "row" }}
                              spacing={1}
                              sx={{ mt: 1 }}
                            >
                              <TextField
                                size="small"
                                label="Total basis"
                                value={draft.basis}
                                onChange={(event) =>
                                  setDrafts((current) => ({
                                    ...current,
                                    [row.row_id]: {
                                      ...draft,
                                      basis: event.target.value,
                                    },
                                  }))
                                }
                              />
                              <TextField
                                size="small"
                                label="Acquisition date"
                                placeholder="YYYY-MM-DD"
                                value={draft.acquired}
                                onChange={(event) =>
                                  setDrafts((current) => ({
                                    ...current,
                                    [row.row_id]: {
                                      ...draft,
                                      acquired: event.target.value,
                                    },
                                  }))
                                }
                              />
                              <Button
                                size="small"
                                variant="contained"
                                disabled={busyId === row.row_id}
                                onClick={() =>
                                  apply(row, "manual", {
                                    total_basis: draft.basis,
                                    date_acquired: draft.acquired,
                                  })
                                }
                              >
                                {row.correction ? "Edit correction" : "Save total basis"}
                              </Button>
                            </Stack>
                          ) : null}
                          {errors[row.row_id] ? (
                            <Typography
                              color="error"
                              variant="body2"
                              data-testid={`cost-basis-error-${row.symbol}`}
                            >
                              {errors[row.row_id]}
                            </Typography>
                          ) : null}
                          <Button
                            size="small"
                            sx={{ mt: 1 }}
                            data-testid={`cost-basis-copy-${row.symbol}`}
                            onClick={() => {
                              const text = [
                                row.account || "",
                                row.description || row.symbol,
                                String(row.quantity),
                                row.date_acquired || "Unknown",
                                row.date_sold || "",
                                row.form_8949_box || "",
                                formatUnknownMoney(row.proceeds),
                                moneyOrUnknown(row.column_e_basis, row.unresolved),
                                row.adjustment_code || "",
                                moneyOrUnknown(row.adjustment_amount, row.unresolved),
                                moneyOrUnknown(row.gain_loss, row.unresolved),
                                row.basis_source || "Unknown",
                              ].join("\t");
                              void navigator.clipboard?.writeText(text);
                            }}
                          >
                            Copy worksheet values
                          </Button>
                        </Box>
                      );
                    })}
                  </Box>
                ))}
                {check?.incomplete ? (
                  <Typography variant="body2">
                    Worksheet incomplete: {check.unresolved_count} unresolved row
                    {check.unresolved_count === 1 ? "" : "s"} excluded from the
                    subtotal.
                  </Typography>
                ) : null}
                <Stack direction={{ xs: "column", sm: "row" }} spacing={1}>
                  <Button
                    variant="outlined"
                    data-testid="cost-basis-download-pdf"
                    onClick={() => download("pdf")}
                  >
                    Download PDF
                  </Button>
                  <Button
                    variant="outlined"
                    data-testid="cost-basis-download-csv"
                    onClick={() => download("csv")}
                  >
                    Download CSV
                  </Button>
                  <Button
                    variant="text"
                    data-testid="cost-basis-copy-all"
                    onClick={() => {
                      const text = rows
                        .map((row) =>
                          [
                            row.symbol,
                            row.form_8949_box || "",
                            formatUnknownMoney(row.proceeds),
                            moneyOrUnknown(row.column_e_basis, row.unresolved),
                            row.adjustment_code || "",
                            moneyOrUnknown(row.gain_loss, row.unresolved),
                          ].join("\t"),
                        )
                        .join("\n");
                      void navigator.clipboard?.writeText(text);
                    }}
                  >
                    Copy worksheet values
                  </Button>
                </Stack>
              </Stack>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}
