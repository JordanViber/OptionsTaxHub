import type { WashSaleChain, WashSaleHop } from "@/lib/types";

export const CODE_W_UNREPORTED =
  "Form 8949 may use code W in column (f) and the disallowed amount as a positive adjustment in column (g).";

export const CODE_W_REPORTED = "Your broker already applied this wash.";

export const CODE_W_PERMANENT =
  "The loss is disallowed and does not carry into the IRA's basis.";

export const CODE_W_MAY = "This may apply, ask a tax pro.";

const BROKER_STATUSES = new Set(["matches", "differs", "on_1099_only"]);

function hops(chain: WashSaleChain): WashSaleHop[] {
  return chain.hops ?? [];
}

export function chainNeedsCodeW(chain: WashSaleChain): boolean {
  if (chain.cross_account) return true;
  if (chain.reconcile_status === "not_on_1099") return true;
  return hops(chain).some(
    (hop) =>
      hop.cross_account ||
      hop.reconcile_status === "not_on_1099" ||
      hop.not_compared_reason === "no_1099",
  );
}

function brokerReported(chain: WashSaleChain): boolean {
  if (chain.cross_account) return false;
  if (hops(chain).some((hop) => hop.cross_account)) return false;
  return BROKER_STATUSES.has(chain.reconcile_status);
}

function permanent(chain: WashSaleChain): boolean {
  if (chain.permanent_disallowance) return true;
  return hops(chain).some((hop) => hop.permanent_disallowance);
}

export function codeWLine(chain: WashSaleChain): string {
  const parts: string[] = [];
  if (chainNeedsCodeW(chain)) {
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
