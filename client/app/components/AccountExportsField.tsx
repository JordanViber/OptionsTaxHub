"use client";

import { useId, useState } from "react";
import { Button, Stack, Typography } from "@mui/material";
import {
  ACCOUNT_LABEL_OPTIONS,
  type AccountExport,
  type AccountLabel,
  isAccountLabel,
  isIraLabel,
} from "@/lib/accountLabels";

export default function AccountExportsField({
  disabled = false,
  onAnalyze,
}: Readonly<{
  disabled?: boolean;
  onAnalyze: (exports: AccountExport[]) => void;
}>) {
  const inputId = useId();
  const [exports, setExports] = useState<AccountExport[]>([]);

  const addFiles = (list: FileList | null) => {
    if (!list || list.length === 0) return;
    const next = Array.from(list).map((file) => ({
      file,
      label: "individual" as AccountLabel,
    }));
    setExports((current) => [...current, ...next].slice(0, 6));
  };

  return (
    <Stack spacing={1} data-testid="account-exports">
      <Typography variant="body2" sx={{ fontWeight: 600 }}>
        More than one Robinhood account
      </Typography>
      <Typography variant="caption" color="text.secondary">
        Add 2 or more CSV exports for the same tax year. Label each one
        Individual, IRA (traditional or Roth), or Other/agentic. Exports only.
      </Typography>
      <input
        id={inputId}
        data-testid="account-exports-input"
        className="file-input-hidden"
        type="file"
        accept=".csv"
        multiple
        disabled={disabled}
        onChange={(event) => {
          addFiles(event.target.files);
          event.target.value = "";
        }}
      />
      <Button
        component="label"
        htmlFor={inputId}
        variant="outlined"
        size="small"
        disabled={disabled}
        data-testid="account-exports-add"
        sx={{ alignSelf: "flex-start", textTransform: "none" }}
      >
        Add account exports
      </Button>
      {exports.map((item, index) => (
        <Stack
          key={`${item.file.name}-${item.file.size}-${index}`}
          direction={{ xs: "column", sm: "row" }}
          spacing={1}
          sx={{ alignItems: { sm: "center" } }}
        >
          <Typography variant="body2" sx={{ minWidth: 0, overflowWrap: "anywhere" }}>
            {item.file.name}
          </Typography>
          <select
            data-testid={`account-label-${index}`}
            aria-label={`Account label for ${item.file.name}`}
            value={item.label}
            disabled={disabled}
            onChange={(event) => {
              const value = event.target.value;
              if (!isAccountLabel(value)) return;
              setExports((current) =>
                current.map((row, rowIndex) => {
                  if (rowIndex !== index) return row;
                  if (isIraLabel(value)) {
                    return { file: row.file, label: value };
                  }
                  return { ...row, label: value };
                }),
              );
            }}
            style={{ font: "inherit", padding: "4px 8px", maxWidth: "100%" }}
          >
            {ACCOUNT_LABEL_OPTIONS.map((option) => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
          {isIraLabel(item.label) ? null : (
            <input
              data-testid={`account-1099-${index}`}
              aria-label={`1099-B PDF for ${item.file.name}`}
              type="file"
              accept=".pdf,application/pdf"
              disabled={disabled}
              onChange={(event) => {
                const file = event.target.files?.[0];
                event.target.value = "";
                if (!file) return;
                setExports((current) =>
                  current.map((row, rowIndex) =>
                    rowIndex === index ? { ...row, form1099: file } : row,
                  ),
                );
              }}
            />
          )}
          <Button
            size="small"
            disabled={disabled}
            onClick={() =>
              setExports((current) => current.filter((_, rowIndex) => rowIndex !== index))
            }
            sx={{ textTransform: "none" }}
          >
            Remove
          </Button>
        </Stack>
      ))}
      <Button
        variant="contained"
        size="small"
        data-testid="analyze-accounts"
        disabled={disabled || exports.length < 2}
        onClick={() =>
          onAnalyze(
            exports.map(({ file, label, form1099 }) =>
              form1099 ? { file, label, form1099 } : { file, label },
            ),
          )
        }
        sx={{ alignSelf: "flex-start", textTransform: "none" }}
      >
        Analyze these accounts
      </Button>
    </Stack>
  );
}
