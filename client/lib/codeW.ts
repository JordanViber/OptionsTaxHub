import type { WashSaleChain, WashSaleHop } from "@/lib/types";

export const CODE_W_UNREPORTED =
  "Form 8949 may use code W in column (f) and the disallowed amount as a positive adjustment in column (g).";

export const CODE_W_REPORTED = "Your broker already applied this wash.";

export const CODE_W_PERMANENT =
  "The loss is disallowed and does not carry into the IRA's basis.";

export const CODE_W_MAY = "This may apply, ask a tax pro.";

const BROKER_APPLIED = new Set(["matches", "on_1099_only"]);
const CENTS = 0.02;

function hops(chain: WashSaleChain): WashSaleHop[] {
  return chain.hops ?? [];
}

function money(value: number | null | undefined): number | null {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function shortfall(
  chain: WashSaleChain,
): { reported: number; disallowed: number; remainder: number } | null {
  if (chain.cross_account) return null;
  if (chain.reconcile_status !== "differs") return null;
  let reported = 0;
  let disallowed = 0;
  let sawWash = false;
  for (const hop of hops(chain)) {
    const wash = money(hop.form_1099_wash);
    if (wash === null) continue;
    sawWash = true;
    reported += wash;
    const loss = money(hop.disallowed_loss);
    if (loss !== null) disallowed += loss;
  }
  if (!sawWash) return null;
  const remainder = Math.round((disallowed - reported) * 100) / 100;
  if (remainder <= CENTS) return null;
  return {
    reported: Math.round(reported * 100) / 100,
    disallowed: Math.round(disallowed * 100) / 100,
    remainder,
  };
}

function shortfallLine(reported: number, disallowed: number, remainder: number): string {
  const shown = (amount: number) =>
    amount.toLocaleString("en-US", { style: "currency", currency: "USD" });
  return (
    `The 1099 shows ${shown(reported)} of this ${shown(disallowed)} disallowance. ` +
    "Form 8949 may use code W in column (f) and the unreported remainder, " +
    `${shown(remainder)}, as a positive adjustment in column (g).`
  );
}

export function chainNeedsCodeW(chain: WashSaleChain): boolean {
  if (shortfall(chain)) return true;
  if (chain.cross_account) return true;
  if (chain.reconcile_status === "not_on_1099") return true;
  return hops(chain).some(
    (hop) => hop.cross_account || hop.reconcile_status === "not_on_1099",
  );
}

function brokerReported(chain: WashSaleChain): boolean {
  if (chain.cross_account) return false;
  if (hops(chain).some((hop) => hop.cross_account)) return false;
  return BROKER_APPLIED.has(chain.reconcile_status);
}

function permanent(chain: WashSaleChain): boolean {
  if (chain.permanent_disallowance) return true;
  return hops(chain).some((hop) => hop.permanent_disallowance);
}

export function codeWLine(chain: WashSaleChain): string {
  const parts: string[] = [];
  const short = shortfall(chain);
  if (short) {
    parts.push(shortfallLine(short.reported, short.disallowed, short.remainder));
  } else if (chainNeedsCodeW(chain)) {
    parts.push(CODE_W_UNREPORTED);
  } else if (brokerReported(chain)) {
    parts.push(CODE_W_REPORTED);
  }
  if (permanent(chain)) {
    parts.push(CODE_W_PERMANENT);
  }
  if (parts.length === 0) return "";
  parts.push(CODE_W_MAY);
  return parts.join(" ");
}

export function chainCodeWLine(chain: WashSaleChain): string {
  const stored = (chain.code_w_line || "").trim();
  return stored || codeWLine(chain);
}

export function codeWCountText(count: number): string | null {
  if (!Number.isFinite(count) || count <= 0) return null;
  const rows =
    count === 1 ? "1 row may need code W" : `${count} rows may need code W`;
  return `${rows} on Form 8949. ${CODE_W_MAY}`;
}
