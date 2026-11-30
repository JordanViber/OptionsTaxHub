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
