import { render, screen, fireEvent } from "@testing-library/react";
import WashSaleChainPanel, {
  WASH_SALE_CHAIN_DISCLAIMER,
  crossAccountWashCountText,
  washChainsVisible,
  washChainStatusLabel,
  washSaleWindowText,
} from "../../app/components/WashSaleChainPanel";
import type { WashSaleChain, WashSaleHop } from "../../lib/types";

const amdPlain =
  "You sold 10 AMD at a $300 loss on Jul 15 and bought 10 back on Jul 24, so $300 moved into the new lot's basis. This matches your 1099 wash adjustment of $300.";

function hop(overrides: Partial<WashSaleHop> = {}): WashSaleHop {
  return {
    hop_id: "AMD:2026-07-15:10:e0",
    hop_index: 0,
    symbol: "AMD",
    asset_type: "stock",
    sale_date: "2026-07-15",
    sale_quantity: 10,
    proceeds: 1200,
    cost_basis: 1500,
    loss: 300,
    replacement_buys: [
      {
        activity_date: "2026-07-24",
        quantity: 10,
        price: 125,
        cash_cost: 1250,
        allocated_quantity: 10,
        allocated_disallowed: 300,
        explained_basis: 1550,
      },
    ],
    disallowed_loss: 300,
    engine_disallowed_loss: 300,
    form_1099_wash: 300,
    engine_adjusted_cost_basis: 1550,
    original_purchase_date: "2026-06-01",
    original_holding_days: 44,
    carryover_days: 44,
    tacked_acquisition_date: "2026-06-01",
    carried_in_disallowed: 0,
    engine_sale_loss: 300,
    explained_loss_with_carry: 300,
    plain_english: amdPlain,
    reconcile_status: "matches",
    difference: null,
    ...overrides,
  };
}

function chain(overrides: Partial<WashSaleChain> = {}): WashSaleChain {
  const head = hop();
  return {
    chain_id: head.hop_id,
    symbol: "AMD",
    reconcile_status: "matches",
    difference: null,
    plain_english: amdPlain,
    hops: [head],
    ...overrides,
  };
}

function stubMatchMedia(matches: boolean) {
  Object.defineProperty(globalThis, "matchMedia", {
    writable: true,
    value: jest.fn().mockImplementation((query: string) => ({
      matches,
      media: query,
      onchange: null,
      addListener: jest.fn(),
      removeListener: jest.fn(),
      addEventListener: jest.fn(),
      removeEventListener: jest.fn(),
      dispatchEvent: jest.fn(),
    })),
  });
}

describe("washChainsVisible", () => {
  const sample = chain();

  it("shows chains for the guest sample and a paid packet", () => {
    expect(
      washChainsVisible({ sample_run: true, wash_sale_chains: [sample] }, false),
    ).toBe(true);
    expect(
      washChainsVisible({ sample_run: false, wash_sale_chains: [sample] }, true),
    ).toBe(true);
  });

  it("hides chains on an unpaid upload and when history has no chains", () => {
    expect(
      washChainsVisible({ sample_run: false, wash_sale_chains: [sample] }, false),
    ).toBe(false);
    expect(washChainsVisible({ sample_run: true }, false)).toBe(false);
    expect(
      washChainsVisible({ sample_run: true, wash_sale_chains: [] }, true),
    ).toBe(false);
    expect(washChainsVisible({ wash_sale_chains: null }, true)).toBe(false);
  });

  it("follows the year receipt while the season flag is on", () => {
    const previous = process.env.NEXT_PUBLIC_SEASON_UNLOCK;
    process.env.NEXT_PUBLIC_SEASON_UNLOCK = "1";
    try {
      expect(
        washChainsVisible(
          { sample_run: true, wash_sale_chains: [sample] },
          false,
        ),
      ).toBe(true);
      expect(
        washChainsVisible(
          { season_detail: true, wash_sale_chains: [sample] },
          false,
        ),
      ).toBe(true);
      expect(
        washChainsVisible(
          { season_detail: false, wash_sale_chains: [sample] },
          true,
        ),
      ).toBe(false);
      expect(
        washChainsVisible({ wash_sale_chains: [sample] }, false, true),
      ).toBe(true);
    } finally {
      if (previous === undefined) {
        delete process.env.NEXT_PUBLIC_SEASON_UNLOCK;
      } else {
        process.env.NEXT_PUBLIC_SEASON_UNLOCK = previous;
      }
    }
  });
});

describe("washChainStatusLabel", () => {
  it("formats each reconcile status", () => {
    expect(washChainStatusLabel("matches", null)).toBe("Matches");
    expect(washChainStatusLabel("differs", 20)).toBe("Differs by $20");
    expect(washChainStatusLabel("differs", 20.5)).toBe("Differs by $20.50");
    expect(washChainStatusLabel("differs", null)).toBe("Differs by $0");
    expect(washChainStatusLabel("not_on_1099", null)).toBe("Not on your 1099");
    expect(washChainStatusLabel("on_1099_only", null)).toBe("On your 1099 only");
    expect(washChainStatusLabel("not_compared", null)).toBe("Not compared");
    expect(washChainStatusLabel("other", null)).toBe("other");
  });
});

describe("WashSaleChainPanel", () => {
  it("filters chains when the season flag is on", () => {
    const previous = process.env.NEXT_PUBLIC_SEASON_UNLOCK;
    process.env.NEXT_PUBLIC_SEASON_UNLOCK = "1";
    const nvda = chain({
      chain_id: "NVDA:2026-02-18:12:e0",
      symbol: "NVDA",
      plain_english: "NVDA wash stayed in this file.",
      reconcile_status: "differs",
      hops: [hop({ hop_id: "NVDA:2026-02-18:12:e0", symbol: "NVDA" })],
    });
    try {
      render(<WashSaleChainPanel chains={[chain(), nvda]} />);
      expect(screen.getByTestId("wash-chain-search")).toBeInTheDocument();
      expect(screen.getByText(/You sold 10 AMD/)).toBeInTheDocument();
      fireEvent.change(screen.getByTestId("wash-chain-search"), {
        target: { value: "NVDA" },
      });
      expect(screen.queryByText(/You sold 10 AMD/)).not.toBeInTheDocument();
      expect(screen.getByText(/NVDA wash stayed/)).toBeInTheDocument();
      fireEvent.click(screen.getByTestId("wash-chain-filter-matches"));
      expect(screen.getByTestId("wash-chain-empty")).toHaveTextContent(
        "No chains match that search.",
      );
    } finally {
      if (previous === undefined) {
        delete process.env.NEXT_PUBLIC_SEASON_UNLOCK;
      } else {
        process.env.NEXT_PUBLIC_SEASON_UNLOCK = previous;
      }
    }
  });

  afterEach(() => {
    stubMatchMedia(false);
  });

  it("renders nothing when there are no chains", () => {
    const { container } = render(<WashSaleChainPanel chains={[]} />);
    expect(container.firstChild).toBeNull();
  });

  it("shows the AMD headline, Matches, and the disclaimer", () => {
    render(<WashSaleChainPanel chains={[chain()]} />);
    expect(screen.getByTestId("wash-sale-chain-card")).toBeInTheDocument();
    expect(screen.getByText("Wash-sale chains")).toBeInTheDocument();
    expect(screen.getByText(amdPlain)).toBeInTheDocument();
    expect(screen.getByText("Matches")).toBeInTheDocument();
    const disclaimer = screen.getByTestId("wash-sale-chain-disclaimer");
    expect(disclaimer).toHaveTextContent(/not tax advice/i);
    expect(disclaimer).toHaveTextContent("IRAs");
    expect(disclaimer.textContent).not.toMatch(/we detected every wash/i);
    expect(disclaimer.textContent).not.toMatch(/other accounts are included/i);
    expect(disclaimer).toHaveTextContent(WASH_SALE_CHAIN_DISCLAIMER);
  });

  it("shows Window Jun 15 – Aug 14 for a Jul 15 sale", () => {
    const windowText =
      "Window Jun 15 \u2013 Aug 14 (30 days before/after sale)";
    expect(washSaleWindowText("2026-07-15")).toBe(windowText);
    render(<WashSaleChainPanel chains={[chain()]} />);
    expect(screen.getByTestId("wash-sale-window-AMD:2026-07-15:10:e0")).toHaveTextContent(
      windowText,
    );
    expect(screen.getAllByText(windowText)).toHaveLength(1);
    fireEvent.click(
      screen.getByTestId("wash-sale-chain-open-AMD:2026-07-15:10:e0"),
    );
    expect(screen.getAllByText(windowText)).toHaveLength(2);
  });

  it("does not show a bogus window for a quiet hop or a hop with no sale date", () => {
    const quiet = chain({
      chain_id: "QUIET",
      symbol: "SPX",
      plain_english: "Quiet option",
      hops: [
        hop({
          hop_id: "QUIET",
          symbol: "SPX",
          asset_type: "option",
          sale_date: "",
          plain_english: "Quiet option",
          replacement_buys: [],
        }),
      ],
    });
    const noDate = chain({
      chain_id: "NODATE",
      plain_english: "No sale date",
      hops: [
        hop({
          hop_id: "NODATE",
          sale_date: "",
          plain_english: "No sale date",
        }),
      ],
    });
    const notADate = chain({
      chain_id: "JUNK",
      plain_english: "Bad sale date",
      hops: [
        hop({
          hop_id: "JUNK",
          sale_date: "not-a-date",
          plain_english: "Bad sale date",
        }),
      ],
    });
    expect(washSaleWindowText("")).toBeNull();
    expect(washSaleWindowText(null)).toBeNull();
    expect(washSaleWindowText(undefined)).toBeNull();
    expect(washSaleWindowText("not-a-date")).toBeNull();
    expect(washSaleWindowText("2026-02-31")).toBeNull();
    render(<WashSaleChainPanel chains={[quiet, noDate, notADate]} />);
    expect(screen.queryByText(/^Window /)).not.toBeInTheDocument();
    expect(screen.queryByText(/Invalid Date/i)).not.toBeInTheDocument();
    expect(screen.queryByTestId("wash-sale-window-QUIET")).not.toBeInTheDocument();
    expect(screen.queryByTestId("wash-sale-window-NODATE")).not.toBeInTheDocument();
    expect(screen.queryByTestId("wash-sale-window-JUNK")).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("wash-sale-chain-open-QUIET"));
    expect(screen.queryByText(/^Window /)).not.toBeInTheDocument();
    expect(screen.queryByText(/Invalid Date/i)).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Close wash-sale chain"));

    fireEvent.click(screen.getByTestId("wash-sale-chain-open-NODATE"));
    expect(screen.queryByText(/^Window /)).not.toBeInTheDocument();
    expect(screen.queryByText(/Invalid Date/i)).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Close wash-sale chain"));

    fireEvent.click(screen.getByTestId("wash-sale-chain-open-JUNK"));
    expect(screen.getByText("not-a-date")).toBeInTheDocument();
    expect(screen.queryByText(/^Window /)).not.toBeInTheDocument();
    expect(screen.queryByText(/Invalid Date/i)).not.toBeInTheDocument();
  });

  it("lists each closed lot when acquired dates differ", () => {
    const mixed = chain({
      chain_id: "MIX",
      hops: [
        hop({
          hop_id: "MIX",
          tacked_acquisition_date: null,
          carryover_days: null,
          original_purchase_date: null,
          closed_lots: [
            { quantity: 40, purchase_date: "2026-01-01", holding_days: 151 },
            { quantity: 60, purchase_date: "2026-02-01", holding_days: 120 },
          ],
        }),
      ],
    });
    render(<WashSaleChainPanel chains={[mixed]} />);
    fireEvent.click(screen.getByTestId("wash-sale-chain-open-MIX"));
    const firstLot = screen.getByTestId("wash-sale-closed-lot-MIX-0");
    const secondLot = screen.getByTestId("wash-sale-closed-lot-MIX-1");
    expect(firstLot).toHaveTextContent("40");
    expect(firstLot).toHaveTextContent("Jan 1, 2026");
    expect(secondLot).toHaveTextContent("60");
    expect(secondLot).toHaveTextContent("Feb 1, 2026");
    expect(screen.queryByText(/Holding period starts/)).not.toBeInTheDocument();
    expect(
      screen.queryByText("Holding-period carryover is not in this export."),
    ).not.toBeInTheDocument();
  });

  it("does not show a holding period when every lot shares a date", () => {
    const shared = chain({
      chain_id: "SAME",
      hops: [
        hop({
          hop_id: "SAME",
          tacked_acquisition_date: "2026-06-01",
          carryover_days: 44,
          closed_lots: [
            { quantity: 40, purchase_date: "2026-06-01", holding_days: 44 },
            { quantity: 60, purchase_date: "2026-06-01", holding_days: 44 },
          ],
        }),
      ],
    });
    render(<WashSaleChainPanel chains={[shared]} />);
    fireEvent.click(screen.getByTestId("wash-sale-chain-open-SAME"));
    expect(screen.queryByText(/Holding period/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/carried from the sold lot/)).not.toBeInTheDocument();
    expect(screen.queryByTestId("wash-sale-closed-lot-SAME-0")).not.toBeInTheDocument();
  });

  it("omits the holding-period sentence when a closed lot has no date", () => {
    const blank = chain({
      chain_id: "BLANK",
      hops: [
        hop({
          hop_id: "BLANK",
          tacked_acquisition_date: "2026-06-01",
          carryover_days: 44,
          closed_lots: [
            { quantity: 40, purchase_date: "2026-01-01", holding_days: 151 },
            { quantity: 60, purchase_date: null, holding_days: null },
          ],
        }),
      ],
    });
    render(<WashSaleChainPanel chains={[blank]} />);
    fireEvent.click(screen.getByTestId("wash-sale-chain-open-BLANK"));
    expect(screen.getByTestId("wash-sale-closed-lot-BLANK-0")).toHaveTextContent(
      "Jan 1, 2026",
    );
    expect(screen.getByTestId("wash-sale-closed-lot-BLANK-1")).toHaveTextContent("60");
    expect(screen.queryByText(/Holding period starts/)).not.toBeInTheDocument();
    expect(
      screen.queryByText("Holding-period carryover is not in this export."),
    ).not.toBeInTheDocument();
  });

  it("shows no Holding period text in the chain dialog", () => {
    render(<WashSaleChainPanel chains={[chain()]} />);
    fireEvent.click(
      screen.getByTestId("wash-sale-chain-open-AMD:2026-07-15:10:e0"),
    );
    expect(screen.getByTestId("wash-sale-chain-dialog")).toBeInTheDocument();
    expect(screen.getByText(/Jul 24, 2026/)).toBeInTheDocument();
    expect(screen.queryByText(/Holding period/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/carried from the sold lot/)).not.toBeInTheDocument();
    expect(
      screen.queryByText("Holding-period carryover is not in this export."),
    ).not.toBeInTheDocument();
  });

  it("opens the AMD chain with basis and the 1099 figure", () => {
    render(<WashSaleChainPanel chains={[chain()]} />);
    fireEvent.click(screen.getByTestId("wash-sale-chain-open-AMD:2026-07-15:10:e0"));
    expect(screen.getByTestId("wash-sale-chain-dialog")).toBeInTheDocument();
    expect(screen.getByText("$1,200.00")).toBeInTheDocument();
    expect(screen.getByText("$1,500.00")).toBeInTheDocument();
    expect(screen.getAllByText("$300.00").length).toBeGreaterThan(0);
    expect(screen.getAllByText("$1,550.00").length).toBeGreaterThan(0);
    expect(screen.getByText(/Jul 24, 2026/)).toBeInTheDocument();
    expect(screen.getByText(/explained basis/i)).toHaveTextContent("10");
    expect(screen.queryByText(/Holding period/i)).not.toBeInTheDocument();
    expect(
      screen.getByText("Adjusted basis"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/in your tax totals/i)).not.toBeInTheDocument();
    expect(
      screen.queryByText("Per-buy basis split is illustrative."),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Open lot basis now")).not.toBeInTheDocument();
    expect(screen.getByText("1099 wash adjustment")).toBeInTheDocument();
    expect(screen.getAllByTestId("wash-sale-chain-disclaimer")).toHaveLength(1);
    expect(
      screen.getByTestId("wash-sale-chain-dialog-disclaimer"),
    ).toHaveTextContent(WASH_SALE_CHAIN_DISCLAIMER);
  });

  it("labels Differs, Not on your 1099, and On your 1099 only", () => {
    const differs = chain({
      chain_id: "DIFF",
      symbol: "NVDA",
      reconcile_status: "differs",
      difference: 20,
      plain_english: "Differs example",
      hops: [
        hop({
          hop_id: "DIFF",
          symbol: "NVDA",
          reconcile_status: "differs",
          difference: 20,
          plain_english: "Differs example",
          form_1099_wash: 280,
        }),
      ],
    });
    const absent = chain({
      chain_id: "MISS",
      symbol: "TSLA",
      reconcile_status: "not_on_1099",
      plain_english: "Export only example",
      hops: [
        hop({
          hop_id: "MISS",
          symbol: "TSLA",
          reconcile_status: "not_on_1099",
          plain_english: "Export only example",
          form_1099_wash: null,
          engine_adjusted_cost_basis: null,
          tacked_acquisition_date: null,
          carryover_days: null,
          replacement_buys: [],
        }),
      ],
    });
    const brokerOnly = chain({
      chain_id: "ONLY",
      symbol: "QQQ",
      reconcile_status: "on_1099_only",
      plain_english: "1099 only example",
      hops: [
        hop({
          hop_id: "ONLY",
          symbol: "QQQ",
          reconcile_status: "on_1099_only",
          plain_english: "1099 only example",
          engine_disallowed_loss: null,
          engine_adjusted_cost_basis: null,
          disallowed_loss: 50,
        }),
      ],
    });
    render(<WashSaleChainPanel chains={[differs, absent, brokerOnly]} />);
    expect(screen.getAllByText("Differs by $20").length).toBeGreaterThan(0);
    expect(screen.getByText("Not on your 1099")).toBeInTheDocument();
    expect(screen.getByText("On your 1099 only")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("wash-sale-chain-open-MISS"));
    expect(screen.queryByText(/Holding period/i)).not.toBeInTheDocument();
    expect(
      screen.getByText("No replacement buy in this Robinhood export."),
    ).toBeInTheDocument();
    expect(
      screen.queryByText("Adjusted basis"),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/in your tax totals/i)).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Close wash-sale chain"));
    expect(screen.queryByText(/Holding period/i)).not.toBeInTheDocument();
    expect(
      screen.queryByText("No replacement buy in this Robinhood export."),
    ).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("wash-sale-chain-open-MISS"));
    expect(
      screen.getByText("No replacement buy in this Robinhood export."),
    ).toBeInTheDocument();
    fireEvent.keyDown(screen.getByRole("dialog"), {
      key: "Escape",
      code: "Escape",
    });
    expect(
      screen.queryByText("No replacement buy in this Robinhood export."),
    ).not.toBeInTheDocument();
  });

  it("omits replacement buys on a 1099-only hop with no allocated buy", () => {
    const only = chain({
      chain_id: "ONLY-LOT",
      symbol: "QQQ",
      reconcile_status: "on_1099_only",
      plain_english: "1099 only example",
      hops: [
        hop({
          hop_id: "ONLY-LOT",
          symbol: "QQQ",
          reconcile_status: "on_1099_only",
          plain_english: "1099 only example",
          engine_disallowed_loss: null,
          engine_adjusted_cost_basis: null,
          disallowed_loss: 50,
          replacement_buys: [],
          closed_lots: [
            { quantity: 10, purchase_date: "2026-06-01", holding_days: 44 },
          ],
          tacked_acquisition_date: "2026-06-01",
          carryover_days: 44,
        }),
      ],
    });
    render(<WashSaleChainPanel chains={[only]} />);
    fireEvent.click(screen.getByTestId("wash-sale-chain-open-ONLY-LOT"));
    expect(
      screen.queryByText("No replacement buy in this Robinhood export."),
    ).not.toBeInTheDocument();
    expect(screen.queryByText(/replacement shares/)).not.toBeInTheDocument();
    expect(screen.queryByText("Replacement buys")).not.toBeInTheDocument();
    expect(screen.queryByText(/Holding period starts/)).not.toBeInTheDocument();
  });

  it("lists both buys on a partial replacement", () => {
    const partial = chain({
      chain_id: "AAPL:2026-06-01:100",
      symbol: "AAPL",
      reconcile_status: "not_on_1099",
      plain_english: "Partial headline",
      hops: [
        hop({
          hop_id: "AAPL:2026-06-01:100",
          symbol: "AAPL",
          sale_date: "2026-06-01",
          sale_quantity: 100,
          reconcile_status: "not_on_1099",
          plain_english: "Partial headline",
          replacement_buys: [
            {
              activity_date: "2026-06-06",
              quantity: 30,
              price: 160,
              cash_cost: 4800,
              allocated_quantity: 30,
              allocated_disallowed: 1500,
              explained_basis: 6300,
            },
            {
              activity_date: "2026-06-11",
              quantity: 20,
              price: 158,
              cash_cost: 3160,
              allocated_quantity: 20,
              allocated_disallowed: 1000,
              explained_basis: 4160,
            },
          ],
        }),
      ],
    });
    render(<WashSaleChainPanel chains={[partial]} />);
    fireEvent.click(
      screen.getByTestId("wash-sale-chain-open-AAPL:2026-06-01:100"),
    );
    expect(screen.getByText(/Jun 6, 2026 · 30/)).toBeInTheDocument();
    expect(screen.getByText(/Jun 11, 2026 · 20/)).toBeInTheDocument();
  });

  it("does not render carry figures or a hop number", () => {
    const first = hop({ plain_english: "First sale headline" });
    const second = hop({
      hop_id: "AAPL:2026-06-20:10",
      hop_index: 1,
      symbol: "AAPL",
      sale_date: "2026-06-20",
      proceeds: 700,
      cost_basis: 900,
      loss: 200,
      disallowed_loss: 200,
      engine_sale_loss: 200,
      explained_loss_with_carry: 400,
      carried_in_disallowed: 200,
      plain_english: "You sold 10 AAPL at a $200 loss on Jun 20.",
    });
    render(
      <WashSaleChainPanel
        chains={[
          chain({
            chain_id: first.hop_id,
            plain_english: first.plain_english,
            hops: [first, second],
          }),
        ]}
      />,
    );
    expect(screen.getByText("First sale headline")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId(`wash-sale-chain-open-${first.hop_id}`));
    expect(screen.getAllByText("This sale").length).toBeGreaterThan(0);
    expect(screen.queryByText("Hop 2")).not.toBeInTheDocument();
    expect(screen.queryByText("Carried in")).not.toBeInTheDocument();
    expect(screen.queryByText("Engine loss on this sale")).not.toBeInTheDocument();
    expect(screen.queryByText("Explained loss with carry")).not.toBeInTheDocument();
    expect(screen.queryByText(/prior hop/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/in your tax totals/i)).not.toBeInTheDocument();
  });

  it("shows the allocated buy quantity, not the full order", () => {
    render(
      <WashSaleChainPanel
        chains={[
          chain({
            chain_id: "AAPL:2026-06-01:100",
            symbol: "AAPL",
            hops: [
              hop({
                hop_id: "AAPL:2026-06-01:100",
                symbol: "AAPL",
                sale_date: "2026-06-01",
                sale_quantity: 100,
                replacement_buys: [
                  {
                    activity_date: "2026-06-06",
                    quantity: 80,
                    price: 10,
                    cash_cost: 800,
                    allocated_quantity: 80,
                    allocated_disallowed: 160,
                    explained_basis: 960,
                  },
                  {
                    activity_date: "2026-06-11",
                    quantity: 80,
                    price: 10,
                    cash_cost: 800,
                    allocated_quantity: 20,
                    allocated_disallowed: 40,
                    explained_basis: 240,
                  },
                ],
              }),
            ],
          }),
        ]}
      />,
    );
    fireEvent.click(
      screen.getByTestId("wash-sale-chain-open-AAPL:2026-06-01:100"),
    );
    expect(screen.getByText(/Jun 6, 2026 · 80/)).toBeInTheDocument();
    expect(screen.getByText(/Jun 11, 2026 · 20/)).toBeInTheDocument();
    expect(screen.queryByText(/Jun 11, 2026 · 80/)).not.toBeInTheDocument();
  });

  it("renders an unidentified sale as a quiet hop", () => {
    const copy =
      "This sale could not be tied to one trade's proceeds and loss, so it was not compared.";
    render(
      <WashSaleChainPanel
        chains={[
          chain({
            chain_id: "AAPL:2026-06-01:10:f0",
            symbol: "AAPL",
            reconcile_status: "not_compared",
            plain_english: copy,
            hops: [
              hop({
                hop_id: "AAPL:2026-06-01:10:f0",
                symbol: "AAPL",
                sale_date: "2026-06-01",
                sale_quantity: 10,
                proceeds: null,
                cost_basis: null,
                loss: 0,
                replacement_buys: [],
                disallowed_loss: 0,
                engine_disallowed_loss: null,
                form_1099_wash: null,
                engine_adjusted_cost_basis: null,
                plain_english: copy,
                reconcile_status: "not_compared",
                not_compared_reason: "unidentified",
              }),
            ],
          }),
        ]}
      />,
    );
    fireEvent.click(
      screen.getByTestId("wash-sale-chain-open-AAPL:2026-06-01:10:f0"),
    );
    expect(screen.getAllByText(copy).length).toBeGreaterThan(0);
    expect(screen.getAllByText("AAPL").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Jun 1, 2026").length).toBeGreaterThan(0);
    expect(screen.queryByText("Proceeds")).not.toBeInTheDocument();
    expect(screen.queryByText("Basis")).not.toBeInTheDocument();
    expect(screen.queryByText("Disallowed")).not.toBeInTheDocument();
    expect(screen.queryByText(/No replacement buy/)).not.toBeInTheDocument();
    expect(screen.queryByText(/illustrative/i)).not.toBeInTheDocument();
    expect(screen.queryByText("Instrument")).not.toBeInTheDocument();
    expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
  });

  it("renders an unallocated sale as a quiet Not compared hop", () => {
    const copy =
      "This sale's replacement shares could not be allocated, so it was not compared.";
    render(
      <WashSaleChainPanel
        chains={[
          chain({
            chain_id: "AAPL:2026-06-01:10:e0",
            symbol: "AAPL",
            reconcile_status: "not_compared",
            plain_english: copy,
            hops: [
              hop({
                hop_id: "AAPL:2026-06-01:10:e0",
                symbol: "AAPL",
                sale_date: "2026-06-01",
                sale_quantity: 10,
                proceeds: 800,
                cost_basis: 1000,
                loss: 200,
                replacement_buys: [],
                disallowed_loss: 200,
                engine_disallowed_loss: 200,
                form_1099_wash: null,
                engine_adjusted_cost_basis: null,
                tacked_acquisition_date: null,
                carryover_days: null,
                plain_english: copy,
                reconcile_status: "not_compared",
                not_compared_reason: "unallocated",
              }),
            ],
          }),
        ]}
      />,
    );
    fireEvent.click(
      screen.getByTestId("wash-sale-chain-open-AAPL:2026-06-01:10:e0"),
    );
    expect(screen.getAllByText("Not compared").length).toBeGreaterThan(0);
    expect(screen.getAllByText(copy).length).toBeGreaterThan(0);
    expect(screen.queryByText("Proceeds")).not.toBeInTheDocument();
    expect(screen.queryByText("Basis")).not.toBeInTheDocument();
    expect(screen.queryByText("Disallowed")).not.toBeInTheDocument();
    expect(screen.queryByText("$800.00")).not.toBeInTheDocument();
    expect(screen.queryByText("$200.00")).not.toBeInTheDocument();
    expect(screen.queryByText(/illustrative/i)).not.toBeInTheDocument();
  });

  it("uses a full-screen dialog at phone width and still shows an empty hop list", () => {
    stubMatchMedia(true);
    render(
      <WashSaleChainPanel
        chains={[
          chain({
            hops: [],
            plain_english: "Headline only",
          }),
        ]}
      />,
    );
    fireEvent.click(screen.getByTestId("wash-sale-chain-open-AMD:2026-07-15:10:e0"));
    expect(document.querySelector(".MuiDialog-paperFullScreen")).toBeTruthy();
    expect(screen.getAllByText("Headline only").length).toBeGreaterThan(0);
  });

  it("leaves a non-ISO sale date as typed", () => {
    render(
      <WashSaleChainPanel
        chains={[
          chain({
            hops: [
              hop({
                sale_date: "not-a-date",
                tacked_acquisition_date: "also-bad",
                carryover_days: 3,
                replacement_buys: [
                  {
                    activity_date: "nope",
                    quantity: 1.5,
                    price: 1,
                    cash_cost: 1.5,
                    allocated_quantity: 1.5,
                    allocated_disallowed: 0,
                    explained_basis: 1.5,
                  },
                  {
                    activity_date: "2026-06-02",
                    quantity: 4,
                    price: 1,
                    cash_cost: 0,
                    allocated_quantity: 0,
                    allocated_disallowed: 0,
                    explained_basis: 0,
                  },
                ],
              }),
            ],
          }),
        ]}
      />,
    );
    fireEvent.click(screen.getByTestId("wash-sale-chain-open-AMD:2026-07-15:10:e0"));
    expect(screen.getByText("not-a-date")).toBeInTheDocument();
    expect(screen.queryByText(/Holding period/i)).not.toBeInTheDocument();
    expect(screen.getByText(/nope · 1.5/)).toBeInTheDocument();
    expect(screen.queryByText(/Jun 2, 2026 · 4/)).not.toBeInTheDocument();
  });

  it("marks a per-buy split as illustrative and keeps duplicate buy keys", () => {
    render(
      <WashSaleChainPanel
        chains={[
          chain({
            reconcile_status: "not_compared",
            hops: [
              hop({
                reconcile_status: "not_compared",
                engine_adjusted_cost_basis: 1550,
                replacement_buys: [
                  {
                    activity_date: "2026-07-24",
                    quantity: 10,
                    price: 125,
                    cash_cost: 1250,
                    allocated_quantity: 6,
                    allocated_disallowed: 180,
                    explained_basis: 930,
                  },
                  {
                    activity_date: "2026-07-24",
                    quantity: 10,
                    price: 130,
                    cash_cost: 1300,
                    allocated_quantity: 4,
                    allocated_disallowed: 120,
                    explained_basis: 640,
                  },
                ],
              }),
            ],
          }),
        ]}
      />,
    );
    expect(screen.getByText("Not compared")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("wash-sale-chain-open-AMD:2026-07-15:10:e0"));
    expect(
      screen.getByText("Per-buy basis split is illustrative."),
    ).toBeInTheDocument();
    expect(screen.getByText(/explained basis \$930\.00/)).toBeInTheDocument();
    expect(screen.getByText(/explained basis \$640\.00/)).toBeInTheDocument();
    expect(screen.queryByText(/in your tax totals/i)).not.toBeInTheDocument();
  });

  it("names the Open chain button with the symbol and sale date", () => {
    render(<WashSaleChainPanel chains={[chain()]} />);
    expect(
      screen.getByRole("button", { name: "Open chain AMD Jul 15, 2026" }),
    ).toBeInTheDocument();
    expect(screen.getByText("Open chain")).toBeInTheDocument();
  });

  it("renders an option wash with the sale date and no dollar figure", () => {
    const copy = "Option wash sales aren't explained here yet.";
    const withEngine = chain({
      chain_id: "SPX:2026-06-10:1:f0",
      symbol: "SPX",
      reconcile_status: "not_compared",
      plain_english: copy,
      hops: [
        hop({
          hop_id: "SPX:2026-06-10:1:f0",
          symbol: "SPX",
          asset_type: "option",
          sale_date: "2026-06-10",
          sale_quantity: 1,
          proceeds: 0,
          cost_basis: 0,
          loss: 0,
          replacement_buys: [],
          disallowed_loss: 6,
          engine_disallowed_loss: 6,
          form_1099_wash: null,
          engine_adjusted_cost_basis: null,
          original_purchase_date: null,
          carryover_days: null,
          tacked_acquisition_date: null,
          carried_in_disallowed: null,
          engine_sale_loss: null,
          explained_loss_with_carry: null,
          plain_english: copy,
          reconcile_status: "not_compared",
        }),
      ],
    });
    const brokerOnly = chain({
      chain_id: "SPX:2026-06-10:1:r0",
      symbol: "SPX",
      reconcile_status: "not_compared",
      plain_english: copy,
      hops: [
        hop({
          hop_id: "SPX:2026-06-10:1:r0",
          symbol: "SPX",
          asset_type: "option",
          sale_date: "2026-06-10",
          sale_quantity: 1,
          proceeds: 0,
          cost_basis: 0,
          loss: 0,
          replacement_buys: [],
          disallowed_loss: 0,
          engine_disallowed_loss: null,
          form_1099_wash: null,
          engine_adjusted_cost_basis: null,
          carried_in_disallowed: null,
          engine_sale_loss: null,
          explained_loss_with_carry: null,
          plain_english: copy,
          reconcile_status: "not_compared",
        }),
      ],
    });
    render(<WashSaleChainPanel chains={[withEngine, brokerOnly]} />);
    expect(screen.getAllByText(copy).length).toBeGreaterThan(0);
    fireEvent.click(screen.getByTestId("wash-sale-chain-open-SPX:2026-06-10:1:f0"));
    expect(screen.getByText("Instrument")).toBeInTheDocument();
    expect(screen.getByText("Option")).toBeInTheDocument();
    expect(screen.getByText("Sale date")).toBeInTheDocument();
    expect(screen.getByText("Jun 10, 2026")).toBeInTheDocument();
    expect(screen.queryByText("Disallowed")).not.toBeInTheDocument();
    expect(screen.queryByText("$6.00")).not.toBeInTheDocument();
    expect(screen.queryByText("Proceeds")).not.toBeInTheDocument();
    expect(screen.queryByText("Basis")).not.toBeInTheDocument();
    expect(screen.queryByText("Loss")).not.toBeInTheDocument();
    expect(screen.queryByText("Replacement buys")).not.toBeInTheDocument();
    expect(screen.queryByText("1099 wash adjustment")).not.toBeInTheDocument();
    expect(
      screen.queryByText("No replacement buy in this Robinhood export."),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/Holding period starts/),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText("Holding-period carryover is not in this export."),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Close wash-sale chain"));
    fireEvent.click(screen.getByTestId("wash-sale-chain-open-SPX:2026-06-10:1:r0"));
    expect(screen.getByText("Option")).toBeInTheDocument();
    expect(screen.getByText("Jun 10, 2026")).toBeInTheDocument();
    expect(screen.queryByText("Disallowed")).not.toBeInTheDocument();
    expect(screen.queryByText("Proceeds")).not.toBeInTheDocument();
    expect(screen.queryByText("Basis")).not.toBeInTheDocument();
    expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
    expect(screen.queryByText("1099 wash adjustment")).not.toBeInTheDocument();
  });

  it("renders an unclassified 1099 sale without dollar facts", () => {
    const copy =
      "This 1099 sale is not labeled as stock or an option, so it was not compared.";
    render(
      <WashSaleChainPanel
        chains={[
          chain({
            chain_id: "SPX:2026-09-01:1:r0",
            symbol: "SPX",
            reconcile_status: "not_compared",
            plain_english: copy,
            hops: [
              hop({
                hop_id: "SPX:2026-09-01:1:r0",
                symbol: "SPX",
                asset_type: "unclassified",
                sale_date: "2026-09-01",
                sale_quantity: 1,
                proceeds: 0,
                cost_basis: 0,
                loss: 0,
                replacement_buys: [],
                disallowed_loss: 0,
                engine_disallowed_loss: null,
                form_1099_wash: null,
                plain_english: copy,
                reconcile_status: "not_compared",
              }),
            ],
          }),
        ]}
      />,
    );
    fireEvent.click(screen.getByTestId("wash-sale-chain-open-SPX:2026-09-01:1:r0"));
    expect(screen.getByText("Unclassified")).toBeInTheDocument();
    expect(screen.getByText("Sep 1, 2026")).toBeInTheDocument();
    expect(screen.getAllByText(copy).length).toBeGreaterThan(0);
    expect(screen.queryByText("Proceeds")).not.toBeInTheDocument();
    expect(screen.queryByText("Basis")).not.toBeInTheDocument();
    expect(screen.queryByText("Loss")).not.toBeInTheDocument();
    expect(screen.queryByText("Disallowed")).not.toBeInTheDocument();
    expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
  });

  it("renders overlap and unassigned hops without a dollar grid", () => {
    const overlapCopy =
      "AAPL on Jun 1, 2026 has a stock sale and an option close of the same quantity, so neither was compared.";
    const unassignedCopy =
      "AAPL on Jun 1, 2026 overlapped more than one possible sale, so it was not compared.";
    const quietHop = (
      hopId: string,
      copy: string,
      reason: string,
      formWash: number | null,
    ) =>
      hop({
        hop_id: hopId,
        symbol: "AAPL",
        asset_type: "stock",
        sale_date: "2026-06-01",
        sale_quantity: 25,
        proceeds: 250,
        cost_basis: 300,
        loss: 50,
        replacement_buys: [],
        disallowed_loss: 0,
        engine_disallowed_loss: null,
        form_1099_wash: formWash,
        engine_adjusted_cost_basis: null,
        carried_in_disallowed: null,
        engine_sale_loss: null,
        explained_loss_with_carry: null,
        plain_english: copy,
        reconcile_status: "not_compared",
        not_compared_reason: reason,
      });
    render(
      <WashSaleChainPanel
        chains={[
          chain({
            chain_id: "AAPL:2026-06-01:10:f0",
            symbol: "AAPL",
            reconcile_status: "not_compared",
            plain_english: overlapCopy,
            hops: [
              quietHop("AAPL:2026-06-01:10:f0", overlapCopy, "overlap", null),
            ],
          }),
          chain({
            chain_id: "AAPL:2026-06-01:25:u2",
            symbol: "AAPL",
            reconcile_status: "not_compared",
            plain_english: unassignedCopy,
            hops: [
              quietHop(
                "AAPL:2026-06-01:25:u2",
                unassignedCopy,
                "unassigned",
                null,
              ),
            ],
          }),
          chain({
            chain_id: "AAPL:2026-06-01:25:u3",
            symbol: "AAPL",
            reconcile_status: "not_compared",
            plain_english: unassignedCopy,
            hops: [
              quietHop("AAPL:2026-06-01:25:u3", unassignedCopy, "unassigned", 5),
            ],
          }),
        ]}
      />,
    );

    fireEvent.click(
      screen.getByTestId("wash-sale-chain-open-AAPL:2026-06-01:10:f0"),
    );
    expect(screen.getAllByText(overlapCopy).length).toBeGreaterThan(0);
    expect(screen.getByText("Symbol")).toBeInTheDocument();
    expect(screen.getByText("Jun 1, 2026")).toBeInTheDocument();
    expect(screen.queryByText("Proceeds")).not.toBeInTheDocument();
    expect(screen.queryByText("Disallowed")).not.toBeInTheDocument();
    expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
    expect(screen.queryByText("1099 wash adjustment")).not.toBeInTheDocument();
    expect(screen.queryByText("$5.00")).not.toBeInTheDocument();
    expect(
      screen.queryByText("No replacement buy in this Robinhood export."),
    ).not.toBeInTheDocument();
    expect(screen.queryByText("Instrument")).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Close wash-sale chain"));

    fireEvent.click(
      screen.getByTestId("wash-sale-chain-open-AAPL:2026-06-01:25:u2"),
    );
    expect(screen.getAllByText(unassignedCopy).length).toBeGreaterThan(0);
    expect(screen.queryByText("Proceeds")).not.toBeInTheDocument();
    expect(screen.queryByText("Disallowed")).not.toBeInTheDocument();
    expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
    expect(screen.queryByText("1099 wash adjustment")).not.toBeInTheDocument();
    expect(screen.queryByText("$5.00")).not.toBeInTheDocument();
    expect(
      screen.queryByText("No replacement buy in this Robinhood export."),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByLabelText("Close wash-sale chain"));

    fireEvent.click(
      screen.getByTestId("wash-sale-chain-open-AAPL:2026-06-01:25:u3"),
    );
    expect(screen.getByText("1099 wash adjustment")).toBeInTheDocument();
    expect(screen.getByText("$5.00")).toBeInTheDocument();
    expect(screen.queryByText("Proceeds")).not.toBeInTheDocument();
    expect(screen.queryByText("Disallowed")).not.toBeInTheDocument();
    expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
    expect(
      screen.queryByText("No replacement buy in this Robinhood export."),
    ).not.toBeInTheDocument();
  });

  it("hides basis when a 1099 quantity is unknown", () => {
    const copy = "This 1099 sale has no quantity, so it was not compared.";
    render(
      <WashSaleChainPanel
        chains={[
          chain({
            chain_id: "IBM:2026-06-01:0:r0",
            symbol: "IBM",
            reconcile_status: "not_compared",
            plain_english: copy,
            hops: [
              hop({
                hop_id: "IBM:2026-06-01:0:r0",
                symbol: "IBM",
                sale_date: "2026-06-01",
                sale_quantity: 0,
                proceeds: null,
                cost_basis: null,
                loss: 0,
                replacement_buys: [],
                disallowed_loss: 0,
                engine_disallowed_loss: null,
                form_1099_wash: 25,
                engine_adjusted_cost_basis: null,
                plain_english: copy,
                reconcile_status: "not_compared",
                not_compared_reason: "unknown",
              }),
            ],
          }),
        ]}
      />,
    );
    fireEvent.click(
      screen.getByTestId("wash-sale-chain-open-IBM:2026-06-01:0:r0"),
    );
    expect(screen.getAllByText(copy).length).toBeGreaterThan(0);
    expect(screen.queryByText("Basis")).not.toBeInTheDocument();
    expect(screen.queryByText("Loss")).not.toBeInTheDocument();
    expect(screen.queryByText("Disallowed")).not.toBeInTheDocument();
    expect(screen.queryByText("explained basis")).not.toBeInTheDocument();
    expect(
      screen.queryByText("No replacement buy in this Robinhood export."),
    ).not.toBeInTheDocument();
    expect(screen.getByText("1099 wash adjustment")).toBeInTheDocument();
    expect(screen.getByText("$25.00")).toBeInTheDocument();
  });

  it("labels a cross-account IRA replacement without changing the default disclaimer", () => {
    expect(crossAccountWashCountText(0)).toBeNull();
    expect(crossAccountWashCountText(1)).toBe(
      "1 cross-account wash event is not on your 1099.",
    );
    expect(crossAccountWashCountText(2)).toBe(
      "2 cross-account wash events are not on your 1099.",
    );
    expect(washChainStatusLabel("not_on_1099", null, true)).toBe(
      "Not on your 1099: cross-account",
    );

    const copy =
      "Not on your 1099: cross-account. An Individual sale of 4 QQQ on Feb 10 lost $120. A buy in an IRA (traditional) within 30 days before or after that sale covers 4 shares. Estimated disallowed amount $120. Permanent: a loss washed by an IRA buy is lost for good. It does not add to the IRA's basis.";
    render(
      <WashSaleChainPanel
        chains={[
          {
            chain_id: "cross-qqq",
            symbol: "QQQ",
            reconcile_status: "not_on_1099",
            cross_account: true,
            permanent_disallowance: true,
            plain_english: copy,
            hops: [
              hop({
                hop_id: "cross-qqq:h0",
                symbol: "QQQ",
                sale_date: "2026-02-10",
                plain_english: copy,
                reconcile_status: "not_on_1099",
                account_name: "Individual",
                cross_account: true,
                permanent_disallowance: true,
                replacement_buys: [
                  {
                    activity_date: "2026-02-20",
                    quantity: 4,
                    price: 480,
                    cash_cost: 1920,
                    allocated_quantity: 4,
                    allocated_disallowed: 120,
                    explained_basis: 1920,
                    account_name: "IRA (traditional)",
                  },
                ],
              }),
            ],
          },
        ]}
      />,
    );

    expect(screen.getByText("Not on your 1099: cross-account")).toBeInTheDocument();
    expect(screen.getByTestId("wash-chain-permanent-cross-qqq")).toHaveTextContent(
      "Permanent",
    );
    expect(screen.getByText(/An Individual sale of 4 QQQ/)).toBeInTheDocument();
    expect(screen.getByText(/a buy in an IRA \(traditional\)/i)).toBeInTheDocument();
    expect(
      screen.getAllByText(/Permanent: a loss washed by an IRA buy is lost for good/).length,
    ).toBeGreaterThan(0);
    expect(screen.getByTestId("wash-chain-account-cross-qqq")).toHaveTextContent(
      "Individual",
    );
    expect(screen.getByTestId("wash-sale-chain-disclaimer")).toHaveTextContent(
      WASH_SALE_CHAIN_DISCLAIMER,
    );
    expect(screen.getByTestId("wash-sale-chain-disclaimer")).toHaveTextContent(
      "lost for good",
    );
    expect(screen.getByTestId("wash-sale-chain-disclaimer")).not.toHaveTextContent(
      "may apply, ask a tax pro",
    );
    fireEvent.click(screen.getByTestId("wash-sale-chain-open-cross-qqq"));
    expect(screen.getAllByText(/IRA \(traditional\)/).length).toBeGreaterThan(0);
    expect(
      screen.getByTestId("wash-chain-permanent-cross-qqq:h0"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/No basis carryover/)).not.toBeInTheDocument();
  });

  it("shows one box 1g note for a no-1099 wash and no code W line", () => {
    const note =
      "Same-account washes should already be on the Robinhood 1099-B (box 1g).";
    const plain = `You sold 10 AMD at a $300 loss on Jul 15 and bought 10 back on Jul 24, so $300 moved into the new lot's basis. ${note}`;
    render(
      <WashSaleChainPanel
        chains={[
          chain({
            chain_id: "no-1099",
            reconcile_status: "not_compared",
            plain_english: plain,
            code_w_line: "",
            hops: [
              hop({
                hop_id: "no-1099:h0",
                reconcile_status: "not_compared",
                not_compared_reason: "no_1099",
                plain_english: plain,
                form_1099_wash: null,
              }),
            ],
          }),
        ]}
      />,
    );

    const card = screen.getByTestId("wash-sale-chain-card");
    expect(card.textContent?.split(note).length).toBe(2);
    expect(screen.queryByTestId("code-w-no-1099")).not.toBeInTheDocument();
  });
});
