import { codeWCountText, codeWLine } from "../../lib/codeW";
import type { WashSaleChain } from "../../lib/types";

function chain(overrides: Partial<WashSaleChain>): WashSaleChain {
  return {
    chain_id: "c",
    symbol: "QQQ",
    reconcile_status: "matches",
    plain_english: "plain",
    hops: [],
    ...overrides,
  };
}

describe("code W copy", () => {
  it("tells an unreported wash to use column (f) and column (g)", () => {
    const line = codeWLine(
      chain({ reconcile_status: "not_on_1099", cross_account: true }),
    );
    expect(line).toContain("code W in column (f)");
    expect(line).toContain("positive adjustment in column (g)");
    expect(line).toContain("This may apply, ask a tax pro.");
  });

  it("leaves an incomplete compare off Form 8949", () => {
    const line = codeWLine(
      chain({
        reconcile_status: "not_compared",
        hops: [
          {
            hop_id: "h",
            hop_index: 0,
            symbol: "QQQ",
            asset_type: "stock",
            sale_date: "2026-02-10",
            sale_quantity: 1,
            proceeds: 0,
            cost_basis: 0,
            loss: 10,
            replacement_buys: [],
            disallowed_loss: 10,
            plain_english: "plain",
            reconcile_status: "not_compared",
            not_compared_reason: "no_1099",
          },
        ],
      }),
    );
    expect(line).toBe("");
  });

  function hop(formWash: number, disallowed: number) {
    return {
      hop_id: "h",
      hop_index: 0,
      symbol: "QQQ",
      asset_type: "stock",
      sale_date: "2026-02-10",
      sale_quantity: 1,
      proceeds: 0,
      cost_basis: 0,
      loss: disallowed,
      replacement_buys: [],
      disallowed_loss: disallowed,
      plain_english: "plain",
      reconcile_status: "differs" as const,
      form_1099_wash: formWash,
    };
  }

  it("treats an exact 1099 wash as already applied", () => {
    const line = codeWLine(
      chain({
        reconcile_status: "matches",
        hops: [hop(100, 100)],
      }),
    );
    expect(line).toContain("Your broker already applied this wash.");
    expect(line).not.toContain("column (f)");
  });

  it("counts a $0 1099 wash as the full remainder", () => {
    const line = codeWLine(
      chain({
        reconcile_status: "differs",
        hops: [hop(0, 100)],
      }),
    );
    expect(line).toContain("The 1099 shows $0.00 of this $100.00 disallowance.");
    expect(line).toContain("unreported remainder, $100.00");
    expect(line).not.toContain("already applied");
  });

  it("counts only the unreported remainder of a partial 1099 wash", () => {
    const line = codeWLine(
      chain({
        reconcile_status: "differs",
        hops: [hop(40, 100)],
      }),
    );
    expect(line).toContain("The 1099 shows $40.00 of this $100.00 disallowance.");
    expect(line).toContain("unreported remainder, $60.00");
    expect(line).not.toContain("already applied");
  });

  it("says the broker already applied a reported wash", () => {
    const line = codeWLine(chain({ reconcile_status: "matches" }));
    expect(line).toContain("Your broker already applied this wash.");
    expect(line).toContain("This may apply, ask a tax pro.");
    expect(line).not.toContain("column (f)");
  });

  it("says an IRA replacement does not carry into basis", () => {
    const line = codeWLine(
      chain({
        reconcile_status: "not_on_1099",
        cross_account: true,
        permanent_disallowance: true,
      }),
    );
    expect(line).toContain(
      "The loss is disallowed and does not carry into the IRA's basis.",
    );
  });

  it("counts free-tier rows", () => {
    expect(codeWCountText(1)).toBe(
      "1 row may need code W on Form 8949. This may apply, ask a tax pro.",
    );
    expect(codeWCountText(2)).toBe(
      "2 rows may need code W on Form 8949. This may apply, ask a tax pro.",
    );
    expect(codeWCountText(0)).toBeNull();
  });
});
