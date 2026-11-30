# Portfolio Rebalance & Asset Allocation Tracker

A lightweight, terminal-based Python tool engineered to manage a **60/25/15**
asset allocation strategy using a **20% relative tolerance band** dynamic.
It fetches live prices from Interactive Brokers TWS, tracks drift, and
calculates precision order execution sizes.

> **Disclaimer:** This tool is provided for informational and educational
> purposes only.  It does **not** constitute financial advice.  All
> investment decisions and associated risks are solely your own.  Verify
> every trade independently before placing it with real funds.

## Strategy Architecture

The default strategy is a **60 / 25 / 15** allocation with a **20%**
relative tolerance band.  Both the targets and the band are configurable
in `.pinvest` (see below).

| Asset Class          | Target Allocation | Lower Trigger Band | Upper Trigger Band |
| :------------------- | :---------------: | :----------------: | :----------------: |
| **Global Equities**  |      60.0%        |       48.0%        |       72.0%        |
| **Eurozone Bonds**   |      25.0%        |       20.0%        |       30.0%        |
| **Physical Gold**    |      15.0%        |       12.0%        |       18.0%        |

---

## Key Features

- **Live Pricing via TWS:** Pulls bid/ask/last/close from Interactive Brokers.
  Uses a 6-tier fallback chain (midprice → bid → ask → last → close → manual
  entry) so you always get a usable price even when the exchange is closed.
  Pricing is **leg-aware**: midprice values the portfolio and drives the
  tolerance-band audit, while order sizing uses the **ask** for buys and the
  **bid** for sells — so the cash figures reflect what you'll actually pay or
  receive, not a symmetric fair-value guess.
- **Dual-Mode Execution:** Alternates automatically between smart cash
  placement and threshold rebalancing based on your inputs.
- **Smart Lump-Sum Injection (Cash > 0):** Automatically routes fresh
  capital directly into underweighted asset classes to fix portfolio drift,
  minimizing the need to sell assets and cross expensive bid-ask spreads.
- **Rebalance Audit (Cash = 0):** Runs a targeted check against your 20%
  relative thresholds. Alerts you and outputs exact buy/sell orders in
  whole shares only if a boundary has been crossed.
- **Integer Rounding Control:** Uses floor (buy) / ceil (sell) logic to
  guarantee you don't accidentally overdraw your broker's cash balance.

---

## Requirements

- **Python 3.13+**
- [Interactive Brokers TWS](https://www.interactivebrokers.com/) or IB
  Gateway running locally (API port 7496)
- [`uv`](https://docs.astral.sh/uv/) for dependency management

```bash
uv sync
```

The only runtime dependency is `ib-insync`.

### Tests

Install the dev dependencies (adds `pytest` and `pyright`) and run the suite:

```bash
uv sync --extra dev
uv run pytest
```

Tests use isolated temp directories and never touch your real `.pinvest`.

### Type checking

The same dev install also provides `pyright`, configured via
`pyrightconfig.json` to use the project's `.venv`:

```bash
uv run pyright
```

---

## Configuration (`.pinvest`)

Copy `.pinvest.example` to `.pinvest` and edit to match your portfolio:

```toml
[strategy]
band = 0.20               # 20 % relative tolerance

[strategy.targets]
Equity = 0.60             # must sum to 1.0
Bonds  = 0.25
Gold   = 0.15

[holdings]
Equity = 150
Bonds  = 85
Gold   = 60
Cash   = 1000            # EUR side fund (see below)

[vehicles]
Equity = "SPYY"
Bonds  = "XGLE"
Gold   = { symbol = "EWG2", primary_exchange = "SWB" }
```

- **`[strategy]`** — target allocations and tolerance band.  Lower and
  upper trigger bands are derived automatically (target ± band).
- **`[holdings]`** — number of shares you own per asset class.  Assets
  listed here skip the interactive prompt.  An optional `Cash` key (a EUR
  amount, not shares) declares a cash side fund; omit it to be prompted
  at runtime.  Cash is *not* counted toward the invested-asset weights —
  it's reported alongside the portfolio and used to fund buy orders in
  the rebalance case before selling overweight assets, so the sells can
  be smaller.  Cash is ignored in the lump-sum (investment) case.
- **`[vehicles]`** — which ETF / ETC ticker to use for each asset class.
  Each entry may be a plain string (e.g. `Equity = "SPYY"`) or a table
  with an explicit `primary_exchange` override for tickers whose main
  listing is on a non-default exchange
  (e.g. `Gold = { symbol = "EWG2", primary_exchange = "SWB" }`).  Change
  a ticker here only; holdings stay untouched.

`.pinvest` is git-ignored so your personal holdings stay local.  If the
file is absent the tool falls back to hardcoded defaults (60/25/15 with
20 % band; SPYY / XGLE / EWG2) and prompts for everything interactively.

---

## Usage

```bash
uv run main.py
```

---

## Scenario A: Smart Lump-Sum Injection

When you have fresh capital to deploy (e.g., monthly savings), enter the
Euro amount at the prompt.  The tool routes cash proportionally to
underweighted assets without selling any current shares.

```text
--- 1. CURRENT PORTFOLIO HOLDINGS ---
  Equity  : 150 shares of SPYY (from .pinvest)
  Bonds   : 85 shares of XGLE (from .pinvest)
  Gold    : 60 shares of EWG2 (from .pinvest)

--- 2. CURRENT MARKET PRICES (EUR) ---
🔌 Fetching live quotes from TWS …
  Equity   (SPYY): €105.50
  Bonds    (XGLE): €52.20
  Gold     (EWG2): €121.05

💰 Current Portfolio Value: €27,525.00, incl. Cash: €27,525.00
  Equity  : 150 shares × €105.50 = €15,825.00
  Bonds   : 85 shares × €52.20 = €4,437.00
  Gold    : 60 shares × €121.05 = €7,263.00
  Cash    : €0.00 (side fund — not counted in weights)

--- 3. INVESTMENT CASH ---
Amount of new cash to invest (€) [Enter 0 to run Rebalance Audit]: 3000

Existing Portfolio Value : €27,525.00
Target Post-Investment   : €30,525.00

====================================================
ASSET CLASS  | CASH TO ROUTE    | SHARES TO BUY
====================================================
Equity       | €1,314.16        | 12 shares
Bonds        | €1,685.84        | 32 shares
Gold         | €0.00            | 0 shares
====================================================
Uninvested leftover cash (due to rounding): €63.60
```

> Gold receives €0 because it is already above its target weight when
> the new cash is included — the tool never sells in lump-sum mode.

---

## Scenario B: Threshold Rebalance Audit

During your quarterly review enter **0** as the cash amount.  The script
evaluates current weights and only triggers actionable trades when a 20%
relative band has been breached.

```text
💰 Current Portfolio Value: €27,525.00, incl. Cash: €27,525.00
  Equity  : 150 shares × €105.50 = €15,825.00
  Bonds   : 85 shares × €52.20 = €4,437.00
  Gold    : 60 shares × €121.05 = €7,263.00
  Cash    : €0.00 (side fund — not counted in weights)

--- 3. INVESTMENT CASH ---
Amount of new cash to invest (€) [Enter 0 to run Rebalance Audit]: 0

================================================================================
RUNNING REBALANCE AUDIT (Total Portfolio Value: €27,525.00)
================================================================================
Asset Class  | Current €     | Current %  | Target %   | Allowed Band   | Status    
------------------------------------------------------------------------------------
Equity       | €15,825.00    | 57.49%     | 60.00%     | 48.0% - 72.0%  | OK        
Bonds        | €4,437.00     | 16.12%     | 25.00%     | 20.0% - 30.0%  | TRIGGERED 
Gold         | €7,263.00     | 26.39%     | 15.00%     | 12.0% - 18.0%  | TRIGGERED 
------------------------------------------------------------------------------------

[!] ALERT: One or more asset classes have breached the 20% relative
    tolerance bands.
Required trades to return portfolio to perfect target allocation:
============================================================
  -> SELL Gold         : ~25   shares for €120.95  (Raising €3,023.75)
  -> BUY  Bonds        : ~46   shares for €52.20  (Cost: €2,401.20)
  -> BUY  Equity       : ~5    shares for €105.50  (Cost: €527.50)
============================================================
Note: Execute sales first to generate the liquidity before placing
      buy orders.
```

---

## Vorabsteuer / Vorabpauschale (`vorabsteuer.py`)

A second, standalone tool estimates the German **Vorabpauschale** and the
resulting *Vorabsteuer* (§ 18 InvStG) for **every ETF / vehicle listed in
`[vehicles]`**, valued at the share counts in `[holdings]`:

```bash
uv run vorabsteuer.py
```

Per share and year the script computes

```
Basisertrag    = Rücknahmepreis zu Jahresbeginn × 70 % × Basiszins
realer Gewinn  = (letzter Kurs − erster Kurs) + Ausschüttungen
Kappung        = Basisertrag ≤ max(0, realer Gewinn)   (§ 18 Abs. 1 S. 3)
Vorabpauschale = max(0, Basisertrag − Ausschüttungen) × Monate/12
steuerfrei     = Teilfreistellung (§ 20 InvStG) nach Fondsart
Vorabsteuer    = steuerpflichtiger Betrag × 26,375 %
```

The cap is **mandatory**: the Vorabpauschale, and therefore the
Abgeltungsteuer on it, can never exceed a fund's real profit for that
calendar year — in a loss year no Vorabsteuer arises. The cap applies
*per fund* (a loss in one ETF cannot offset a gain in another). At a later
sale the already-taxed Vorabpauschalen are credited against the gain
(§ 19 InvStG). The Vorabpauschale for a year is deemed received on the
first working day of the *following* year (§ 18 Abs. 3 InvStG).

**Bought during the year?** § 18 Abs. 2 InvStG (BMF application letter
Rz. 18.11) reduces the Vorabpauschale by 1/12 for every full month before
the purchase month — the purchase month itself counts fully:

```bash
uv run vorabsteuer.py --year 2026 --kaufdatum 2026-06-15
# 15.06.2026 → 7/12 of the full-year Vorabpauschale
uv run vorabsteuer.py --year 2026 --kaufdatum SPYY=2026-06-15
# per-ETF date; repeatable
```

`--kaufdatum YYYY-MM-DD` (global) and `--kaufdatum TICKER=YYYY-MM-DD`
(per ETF, takes precedence) replace the global `--monate 0..12` fallback.
A purchase before 1 January leaves the factor at 12/12; a purchase after
the tax year gives 0. Only the month matters, not the day. Note the cap
itself stays **fund-level** over the whole calendar year (first/last NAV),
not investor-level from the purchase date — the law only time-apportions
the final Vorabpauschale. If you bought several tranches on different
dates, the factor applies per tranche: `.pinvest` holds one position per
vehicle, so split those manually or compute per tranche.

Where the inputs come from:

- **`.pinvest`** — `[vehicles]` (which funds) and `[holdings]` (share counts).
  The same config plumbing as `main.py` is reused, including the
  `{ symbol = ..., primary_exchange = ... }` vehicle form.
- **`basiszins.toml`** — the BMF's annual *Basiszins zum 2. Januar*
  (2018–2026), stored as percent values (`2026 = 3.20`). This is public
  tax data, not personal holdings, so unlike `.pinvest` it **is tracked by
  git** — edit it when the BMF publishes a new rate. Negative years
  (2021, 2022) correctly produce zero. Use `--basiszins-file PATH` for a
  different file or `--basiszins PCT` to override the rate entirely.
- **`FUNDS`** — a table keyed by ticker with the fund name, its § 20 InvStG
  category (30 % Aktienfonds, 15 % Mischfonds, 60 % Immobilienfonds, 80 %
  Auslands-Immobilienfonds, 0 % sonstige) and its distributions. Unknown
  tickers default to 0 % Teilfreistellung. Edit this table (or use
  `--teilfreistellung TICKER=PCT` / `--ausschuettung TICKER=EUR`) when you
  swap a vehicle. **Gold ETCs such as `EWG2` are not investment funds**, so
  they are reported with no Vorabpauschale.
- **Prices (two per fund)** — the cap needs both the *first* and the *last*
  Rücknahmepreis fixed in the calendar year. By default (`--live`) both are
  read from TWS daily history (MIDPOINT daily closes, used as the
  Börsen-/Marktpreis allowed by § 18 Abs. 1 S. 4). For the running year the
  "last" price is provisional. `--nav TICKER=EUR` / `--nav-ende TICKER=EUR`
  override them with exact values; `--no-live` disables TWS and prompts for
  both. There is no mode that skips the cap and estimates a higher tax.

Other useful flags: `--year`, `--kirchensteuer 8|9`, `--sparbetrag EUR`,
`--gemeinsam` (Zusammenveranlagung), `--monate 0..12` (global fallback for
the § 18 Abs. 2 time factor), `--config PATH`, `--basiszins-file PATH`.
All rates on the command line and in `basiszins.toml` are in percent.
Example with exact prices:

```bash
uv run vorabsteuer.py --year 2025 --no-live \
    --nav SPYY=98.40 --nav XGLE=214.10 --nav EWG2=105.00 \
    --nav-ende SPYY=110.20 --nav-ende XGLE=210.00 \
    --nav-ende EWG2=118.00
```

> **Assumptions / disclaimer:** informational only, not tax advice. The
> fund classification, distributions, NAVs and available
> Sparer-Pauschbetrag must be checked against your broker's tax statement.
> Distributions are assumed to be 0 (thesaurierend) unless overridden and
> are not themselves taxed here; the allowance is assumed fully available.
> The daily MIDPOINT closes are exchange-price proxies, not the funds'
> official NAVs.

