import { fireEvent, render, screen } from "@testing-library/react";
import Supplemental1099InsightsPanel from "../../app/components/Supplemental1099InsightsPanel";
import type { AccountReconcile, Supplemental1099Summary, WashSaleChain } from "../../lib/types";

const summary: Supplemental1099Summary = {
  source_filename: "1099.pdf",
  broker_name: "Robinhood",
  tax_year: 2026,
  short_term_proceeds: 0,
  short_term_cost_basis: 0,
  short_term_wash_sale_disallowed: 300,
  short_term_net_gain: 0,
  long_term_proceeds: 0,
  long_term_cost_basis: 0,
  long_term_wash_sale_disallowed: 0,
  long_term_net_gain: 0,
  referenced_symbols: [],
  matched_symbols: [],
  insights: [],
};

function row(
  overrides: Partial<AccountReconcile> & Pick<AccountReconcile, "key" | "kind" | "account_name">,
): AccountReconcile {
  return {
    status: "matches",
    broker_short_term: 0,
    broker_long_term: 0,
    broker_wash: 300,
    export_short_term: 0,
    export_long_term: 0,
    export_wash: 300,
    ...overrides,
  };
}

const rows: AccountReconcile[] = [
  row({ key: "combined", kind: "combined", account_name: "Combined" }),
  row({
    key: "individual",
    kind: "taxable",
    account_name: "Individual",
    account_label: "individual",
  }),
  row({
    key: "ira_traditional",
    kind: "ira",
    account_name: "IRA (traditional)",
    account_label: "ira_traditional",
    status: null,
    note: "IRAs don't get a 1099-B",
    broker_short_term: null,
    broker_long_term: null,
    broker_wash: null,
    export_short_term: null,
    export_long_term: null,
    export_wash: null,
  }),
];

const cross: WashSaleChain = {
  chain_id: "qqq",
  symbol: "QQQ",
  reconcile_status: "not_on_1099",
  plain_english: "QQQ crossed accounts.",
  cross_account: true,
  hops: [
    {
      hop_id: "qqq-hop",
      hop_index: 0,
      symbol: "QQQ",
      asset_type: "stock",
      sale_date: "2026-02-10",
      sale_quantity: 4,
      proceeds: 1880,
      cost_basis: 2000,
      loss: 120,
      replacement_buys: [],
      disallowed_loss: 120,
      plain_english: "QQQ crossed accounts.",
      reconcile_status: "not_on_1099",
      account_label: "individual",
      account_name: "Individual",
    },
  ],
};

describe("per-account 1099 view", () => {
  it("keeps a single-account compare free of a switcher", () => {
    render(
      <Supplemental1099InsightsPanel summary={summary} analysisTaxYear={2026} />,
    );
    expect(screen.queryByTestId("account-reconcile-switcher")).not.toBeInTheDocument();
    expect(screen.getByTestId("1099-vs-export-panel")).toBeInTheDocument();
  });

  it("switches taxable tabs and shows the IRA note", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={summary}
        accountReconciles={rows}
        chains={[cross]}
      />,
    );
    expect(screen.getByTestId("account-reconcile-switcher")).toBeInTheDocument();
    expect(screen.getByTestId("account-reconcile-status")).toHaveTextContent("Matches");
    expect(screen.getByTestId("account-cross-wash-qqq")).toHaveTextContent(
      "Not on your 1099: cross-account",
    );
    expect(screen.getByTestId("cross-account-not-mismatch")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("account-reconcile-tab-ira_traditional"));
    expect(screen.getByTestId("ira-no-1099")).toHaveTextContent(
      "IRAs don't get a 1099-B",
    );
    expect(screen.queryByTestId("account-reconcile-status")).not.toBeInTheDocument();
    expect(screen.queryByTestId("account-cross-wash-qqq")).not.toBeInTheDocument();
  });

  it("names the 1099 that supplied the selected tab", () => {
    render(
      <Supplemental1099InsightsPanel
        summary={{ ...summary, broker_name: "Legacy Broker" }}
        analysisTaxYear={2026}
        accountReconciles={[
          row({
            key: "combined",
            kind: "combined",
            account_name: "Combined",
            form_broker_name: "Robinhood",
            form_tax_year: 2026,
          }),
          row({
            key: "individual",
            kind: "taxable",
            account_name: "Individual",
            account_label: "individual",
            form_broker_name: "Schwab",
            form_tax_year: 2026,
          }),
          row({
            key: "other",
            kind: "taxable",
            account_name: "Other/agentic",
            account_label: "other",
            status: "no_1099",
            broker_short_term: null,
            broker_long_term: null,
            broker_wash: null,
          }),
        ]}
      />,
    );
    expect(screen.getByTestId("account-1099-source")).toHaveTextContent(
      "Using Robinhood 1099 PDF for tax year 2026",
    );
    expect(screen.queryByText(/Legacy Broker/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("account-reconcile-tab-individual"));
    expect(screen.getByTestId("account-1099-source")).toHaveTextContent(
      "Using Schwab 1099 PDF for tax year 2026",
    );
    expect(screen.queryByText(/Legacy Broker/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Using Robinhood 1099 PDF/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("account-reconcile-tab-other"));
    expect(screen.queryByTestId("account-1099-source")).not.toBeInTheDocument();
  });

  it("explains a sample Combined Gap without changing the totals", () => {
    const combined = row({
      key: "combined",
      kind: "combined",
      account_name: "Combined",
      status: "gap",
      broker_short_term: 0,
      export_short_term: -120,
    });
    render(
      <Supplemental1099InsightsPanel
        sampleRun
        accountReconciles={[combined]}
        analysisTaxYear={2026}
      />,
    );
    expect(screen.getByTestId("account-reconcile-status")).toHaveTextContent("Gap");
    expect(screen.getByTestId("1099-export-column")).toHaveTextContent("-$120.00");
    expect(screen.getByTestId("1099-broker-column")).toHaveTextContent("$0.00");
    const note = screen.getByTestId("sample-combined-gap-note");
    expect(note).toHaveTextContent(/one-file sample/);
    expect(note).toHaveTextContent("−$924");
    expect(note).toHaveTextContent(/extra cross-account sample files/);
    expect(note).toHaveTextContent(/not that figure/);
    expect(note).toHaveTextContent(/Gap compares the broker column with this export/);
    expect(note).toHaveTextContent(/not an error in the demo files/);
  });

  it("leaves a real Combined Gap without the sample-file note", () => {
    render(
      <Supplemental1099InsightsPanel
        accountReconciles={[
          row({
            key: "combined",
            kind: "combined",
            account_name: "Combined",
            status: "gap",
            export_short_term: -120,
          }),
        ]}
      />,
    );
    expect(screen.getByTestId("account-reconcile-status")).toHaveTextContent("Gap");
    expect(screen.getByTestId("1099-export-column")).toHaveTextContent("-$120.00");
    expect(screen.queryByTestId("sample-combined-gap-note")).not.toBeInTheDocument();
  });
});
