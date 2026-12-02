"""
vorabpauschale.py — German Vorabpauschale for every ETF in .pinvest.

The **Vorabpauschale** is a deemed minimum distribution for (mostly
accumulating) investment funds, introduced by the Investmentsteuergesetz
2018 (§ 18 InvStG). It is the assessment basis on which the
Kapitalertragsteuer is levied annually; this script reports both the
Vorabpauschale and the tax due on it. It is assessed for a calendar year
but deemed received on the first working day of the *following* year
(§ 18 Abs. 3 InvStG).

Per share and calendar year (§ 18 Abs. 1 InvStG)::

    Basisertrag    = Rücknahmepreis at the START of the year × 70 % × Basiszins
    Wertsteigerung = (last NAV of the year − first NAV of the year)
                     + distributions paid during the year   [the REAL profit]
    capped         = Basisertrag ≤ max(0, Wertsteigerung)   (§ 18 Abs. 1 S. 3)
    Vorabpauschale = max(0, capped Basisertrag − distributions)
                     × months_held / 12        (§ 18 Abs. 2, year of purchase)

The cap is **mandatory**: the Vorabpauschale — and therefore the
Abgeltungsteuer on it — can never exceed the fund's real profit for that
year. In a loss year no Vorabpauschale arises at all. § 19 InvStG then
credits the already-taxed Vorabpauschalen against the gain on a later sale.

For shares bought **during** the tax year, § 18 Abs. 2 InvStG (BMF
application letter Rz. 18.11) reduces the Vorabpauschale by 1/12 for every
full month before the purchase month: `--kaufdatum TICKER=2026-06-15`
gives a 7/12 factor. Note the cap itself stays **fund-level** over the
whole calendar year (first/last NAV of the fund), not investor-level from
the purchase date — the law only time-apportions the final amount.

This is why the script always needs TWO prices per fund: the first and the
last Rücknahmepreis fixed in the calendar year. Both are fetched from TWS
daily history by default (``--live``), or supplied with ``--nav`` /
``--nav-ende``; with ``--no-live`` they are prompted for. There is no
"estimate" mode that would produce tax above the real profit.

A negative Basiszins means no Vorabpauschale at all. The resulting
Investmentertrag is partly tax-free depending on the fund type (§ 20 InvStG:
30 % Aktienfonds, 15 % Mischfonds, 60 % Immobilienfonds, 80 %
Auslands-Immobilienfonds, 0 % everything else). The remainder is taxed at
26.375 % (25 % Abgeltungsteuer + 5.5 % Solidaritätszuschlag thereon); with
church tax the published effective rates are 27.8186 % / 27.9951 %. A
Sparer-Pauschbetrag / Freistellungsauftrag can absorb the tax completely.

What this script reads from ``.pinvest``:

- ``[vehicles]`` → the ticker of every fund (the "all ETFs" list)
- ``[holdings]`` → how many shares of each are held

Everything else the law needs comes from elsewhere, because ``.pinvest``
deliberately carries no tax metadata:

- **``basiszins.toml``** — the BMF's annual Basiszins (public tax data,
  tracked in git, unlike the git-ignored ``.pinvest``). Loaded by
  :func:`load_basiszins`; override the file with ``--basiszins-file`` or
  the rate itself with ``--basiszins PCT``.
- **``FUNDS`` / CLI overrides** — fund classification and distributions.
- **TWS daily history** — first/last Rücknahmepreis of the year.

Nothing is fetched from the internet: the only network access is the
optional TWS daily history (``--live``). For exact figures pass
``--nav TICKER=<erster Kurs>`` and ``--nav-ende TICKER=<letzter Kurs>``.

All rates on the command line and in ``basiszins.toml`` are given in
**percent** (e.g. ``--basiszins 3.20``, ``2026 = 3.20``). The pure
``compute_*`` functions use fractions internally (0.032 == 3.2 %).

> Disclaimer: informational / educational only, **not tax advice**. Verify
> fund classification, distributions and NAVs against your broker's tax
> statement before relying on any number printed here.

Usage::

    uv run vorabpauschale.py
    uv run vorabpauschale.py --year 2026 --kaufdatum 2026-06-15
    uv run vorabpauschale.py --year 2025
    uv run vorabpauschale.py --year 2025 --no-live \
        --nav SPYY=98.40 --nav XGLE=214.10 --nav EWG2=105.00 \
        --nav-ende SPYY=110.20 --nav-ende XGLE=210.00 \
        --nav-ende EWG2=118.00
"""

from __future__ import annotations

import argparse
import datetime as dt
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ib_insync import IB

import main as pinvest

# ══════════════════════════════════════════════════════════════════════
#  Legal parameters (§ 18 / § 20 InvStG, EStG)
# ══════════════════════════════════════════════════════════════════════

# The annual "Basiszins zum 2. Januar" (§ 18 Abs. 4 InvStG) lives in
# basiszins.toml, next to this script. It holds PERCENT values and is
# tracked in git: public tax data, not personal holdings. A year's rate
# applies to that year's Vorabpauschale, which flows on the first working
# day of the NEXT year.
BASISZINS_FILE = Path(__file__).parent / "basiszins.toml"


def load_basiszins(path: Path | None = None) -> dict[int, float]:
    """Load the BMF Basiszins table from ``basiszins.toml``.

    The file holds a ``[basiszins]`` table keyed by a 4-digit year with
    values in **percent** (``2.53`` == 2.53 %). The returned dict uses
    **fractions** (``0.0253``), which is what every ``compute_*`` function
    and the ``basiszins`` argument expect. Negative entries are kept
    as-is; :func:`compute_vorabpauschale` floors them to zero (BMF 2021/2022).

    Raises ``ValueError`` (including ``tomllib.TOMLDecodeError``) for a
    missing/empty table, a bad key or a non-numeric value, and ``OSError``
    for I/O problems. It fails loudly rather than silently falling back
    to a stale hardcoded rate — a wrong Basiszins would corrupt every
    downstream number.
    """
    file_path = path or BASISZINS_FILE
    with open(file_path, "rb") as f:
        data = tomllib.load(f)
    raw = data.get("basiszins")
    if not isinstance(raw, dict) or not raw:
        raise ValueError(
            f"{file_path} must contain a non-empty [basiszins] table")

    table: dict[int, float] = {}
    for key, value in raw.items():
        key_s = str(key)
        if not (key_s.isdigit() and len(key_s) == 4):
            raise ValueError(
                f"{file_path}: [basiszins] key must be a 4-digit year, "
                f"got {key!r}")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f"{file_path}: Basiszins for {key_s} is not a number: "
                f"{value!r}")
        table[int(key_s)] = float(value) / 100.0
    return table


BASISERTRAG_FAKTOR = 0.70          # § 18 Abs. 1 S. 2 InvStG
MONTHS_IN_YEAR = 12                 # § 18 Abs. 2 InvStG

ABGELTUNGSTEUER = 0.25
SOLIDARITAETSZUSCHLAG = 0.055
STEUERSATZ = ABGELTUNGSTEUER * (1 + SOLIDARITAETSZUSCHLAG)  # 0.26375

# Steuerfreier Anteil der Investmenterträge im Privatvermögen (§ 20 InvStG)
TEILFREISTELLUNG: dict[str, float] = {
    "Aktienfonds": 0.30,                # § 20 Abs. 1
    "Mischfonds": 0.15,                 # § 20 Abs. 2
    "Immobilienfonds": 0.60,            # § 20 Abs. 3
    "Auslands-Immobilienfonds": 0.80,   # § 20 Abs. 3
    "Sonstiger Fonds": 0.00,            # z. B. Renten-/Geldmarktfonds
}

# Sparer-Pauschbetrag (§ 20 Abs. 9 EStG), Einzelperson / pro Jahr
SPARER_PAUSCHBETRAG_BIS_2022 = 801.0
SPARER_PAUSCHBETRAG_AB_2023 = 1000.0

DISCLAIMER = (
    "Keine Steuerberatung: Fondsart, Ausschüttungen, Rücknahmepreise und "
    "Freistellungsauftrag bitte mit der Steuerbescheinigung des Brokers "
    "abgleichen."
)


# ══════════════════════════════════════════════════════════════════════
#  Per-fund metadata
#
#  .pinvest knows tickers and share counts, but not the fund's legal
#  classification. Edit this table (or use --teilfreistellung /
#  --ausschuettung) when you change a vehicle. Unknown tickers are treated
#  conservatively as "Sonstiger Fonds" (0 % Teilfreistellung).
# ══════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class FundMeta:
    name: str
    category: str
    is_fund: bool = True
    distribution: float = 0.0  # EUR per share paid out during the year
    note: str = ""


FUNDS: dict[str, FundMeta] = {
    "SPYY": FundMeta(
        name="SPDR MSCI ACWI UCITS ETF (Acc)",
        category="Aktienfonds",
        note="Thesaurierender Aktien-ETF mit >= 51 % Aktienquote "
             "-> 30 % Teilfreistellung.",
    ),
    "XGLE": FundMeta(
        name="Xtrackers II Eurozone Government Bond UCITS ETF 1C (Acc)",
        category="Sonstiger Fonds",
        note="Renten-ETF: keine Teilfreistellung (keine Aktien-/Immobilienquote).",
    ),
    "EWG2": FundMeta(
        name="EUWAX Gold II (Gold-ETC)",
        category="Sonstiger Fonds",
        is_fund=False,
        note="ETC / Inhaberschuldverschreibung, kein Investmentfonds -> "
             "keine Vorabpauschale nach § 18 InvStG; Veräußerungsgewinne "
             "ggf. nach § 23 EStG steuerfrei.",
    ),
}

UNKNOWN_FUND_NOTE = (
    "unbekannter Ticker: Fondsart nicht in FUNDS hinterlegt, konservativ "
    "mit 0 % Teilfreistellung gerechnet (--teilfreistellung TICKER=30)."
)


def fund_meta(ticker: str) -> FundMeta:
    """Return metadata for *ticker*, falling back to a conservative default."""
    return FUNDS.get(ticker.upper()) or FundMeta(
        name=f"{ticker} (unbekannt)",
        category="Sonstiger Fonds",
        note=UNKNOWN_FUND_NOTE,
    )


# ══════════════════════════════════════════════════════════════════════
#  Pure calculation core (no I/O) — unit-testable
# ══════════════════════════════════════════════════════════════════════

def months_held(purchase_date: dt.date | None, year: int) -> int:
    """Months of *year* the share was held (§ 18 Abs. 2, BMF Rz. 18.11).

    The Vorabpauschale is reduced by 1/12 for every **full month before the
    purchase month**; the purchase month itself counts fully. So:

    - ``None`` or a purchase before 1 January of *year* → 12 (whole year).
    - a purchase in *year* → ``13 - month`` (e.g. 15.06. → 7, 31.12. → 1).
    - a purchase after *year* → 0 (shares not held in the tax year).

    Only the month matters, not the day. Returns an integer in 0..12.
    """
    if purchase_date is None or purchase_date.year < year:
        return MONTHS_IN_YEAR
    if purchase_date.year > year:
        return 0
    return MONTHS_IN_YEAR + 1 - purchase_date.month


def effective_tax_rate(kirchensteuer: float = 0.0) -> float:
    """Effective Kapitalertragsteuer rate including church tax.

    Without church tax: 25 % × (1 + 5.5 %) = 26.375 %. With church tax the
    Kirchensteuer is deductible as a Sonderausgabe, so the combined burden
    is ``(0.26375 + 0.25·k) / (1 + 0.25·k)`` — 27.8186 % (k=8 %) and
    27.9951 % (k=9 %), the rates published by the tax authorities.

    ``kirchensteuer`` is a fraction (0.09 == 9 %).
    """
    if kirchensteuer < 0:
        raise ValueError("kirchensteuer must be non-negative")
    if kirchensteuer == 0:
        return STEUERSATZ
    return (STEUERSATZ + ABGELTUNGSTEUER * kirchensteuer) / (
        1 + ABGELTUNGSTEUER * kirchensteuer
    )


def compute_vorabpauschale(
    nav_start: float,
    basiszins: float,
    *,
    nav_end: float,
    distributions: float = 0.0,
    months: int = MONTHS_IN_YEAR,
) -> dict:
    """Compute the Vorabpauschale for ONE share (§ 18 InvStG), per share.

    All amounts are **per share**; ``basiszins`` is a fraction (0.032 ==
    3.2 %). A negative Basiszins yields zero (BMF: "effektiv 0").

    ``nav_end`` is **required** — the last Rücknahmepreis fixed in the
    calendar year. § 18 Abs. 1 S. 3 caps the Basisertrag at the fund's
    real profit for the year, ``(nav_end - nav_start) + distributions``
    floored at zero. Without it the tax could exceed the real profit, which
    the law forbids, so there is deliberately no "uncapped estimate" mode.
    Consequence: in a loss year the Vorabpauschale is always zero.

    ``distributions`` — EUR per share paid out during the year. They are
    added to the cap (a distribution lowers the NAV) and subtracted from
    the Basisertrag; a distributing fund with payouts above the Basisertrag
    has no Vorabpauschale.

    ``months`` — months the share was held in the year (0..12, see
    :func:`months_held`). In the year of purchase the Vorabpauschale drops
    by 1/12 per full month before the purchase (§ 18 Abs. 2); 0 means the
    shares were not held at all in the tax year → no Vorabpauschale.

    Returns a dict with: ``basiszins`` (floored at 0),
    ``basis_ertrag_uncapped``, ``basis_ertrag`` (capped),
    ``wertsteigerung`` (the signed real profit per share), ``cap``
    (= max(0, Wertsteigerung)), ``cap_binding``, ``distributions``,
    ``vorabpauschale``, ``months``, ``months_factor``. Invariant:
    ``0 <= vorabpauschale <= cap``.
    """
    if nav_start < 0:
        raise ValueError("nav_start must be non-negative")
    if nav_end < 0:
        raise ValueError("nav_end must be non-negative")
    if distributions < 0:
        raise ValueError("distributions must be non-negative")
    if not 0 <= months <= MONTHS_IN_YEAR:
        raise ValueError(f"months must be 0..{MONTHS_IN_YEAR}, got {months}")

    eff_zins = max(basiszins, 0.0)
    uncapped = nav_start * BASISERTRAG_FAKTOR * eff_zins

    # § 18 Abs. 1 S. 3 — the real (possibly negative) profit of the year.
    wertsteigerung = (nav_end - nav_start) + distributions
    cap = max(0.0, wertsteigerung)
    basis_ertrag = min(uncapped, cap)

    pauschale = max(0.0, basis_ertrag - distributions)
    factor = months / MONTHS_IN_YEAR
    pauschale *= factor

    assert 0.0 <= pauschale <= cap + 1e-9, "Vorabpauschale > realer Gewinn"

    return {
        "basiszins": eff_zins,
        "basis_ertrag_uncapped": uncapped,
        "basis_ertrag": basis_ertrag,
        "wertsteigerung": wertsteigerung,
        "cap": cap,
        "cap_binding": basis_ertrag < uncapped - 1e-12,
        "distributions": distributions,
        "vorabpauschale": pauschale,
        "months": months,
        "months_factor": factor,
    }


def compute_steuer(vorabpauschale: float, shares: float,
                   teilfreistellung: float, tax_rate: float) -> dict:
    """Apply § 20 InvStG Teilfreistellung and the Abgeltungsteuer.

    ``vorabpauschale`` is the per-share figure from
    :func:`compute_vorabpauschale`; ``teilfreistellung`` and ``tax_rate``
    are fractions. Returns ``vorabpauschale_total``, ``steuerfrei``,
    ``steuerpflichtig`` and ``steuer`` (all EUR, total for the holding).
    """
    if vorabpauschale < 0 or shares < 0:
        raise ValueError("vorabpauschale and shares must be non-negative")
    if not 0.0 <= teilfreistellung <= 1.0:
        raise ValueError(
            f"teilfreistellung must be between 0 and 1, got {teilfreistellung}")
    if tax_rate < 0:
        raise ValueError("tax_rate must be non-negative")

    total = vorabpauschale * shares
    steuerfrei = total * teilfreistellung
    steuerpflichtig = total - steuerfrei
    return {
        "vorabpauschale_total": total,
        "steuerfrei": steuerfrei,
        "steuerpflichtig": steuerpflichtig,
        "steuer": steuerpflichtig * tax_rate,
    }


# ══════════════════════════════════════════════════════════════════════
#  Report assembly
# ══════════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class Holding:
    asset: str
    ticker: str
    shares: float
    meta: FundMeta


def compute_holding(
    holding: Holding,
    nav_start: float,
    *,
    nav_end: float,
    basiszins: float,
    tax_rate: float,
    distributions: float | None = None,
    teilfreistellung: float | None = None,
    months: int = MONTHS_IN_YEAR,
) -> dict:
    """Combine § 18, § 20 and the tax rate into one printable row.

    ``nav_start`` / ``nav_end`` are the first and last Rücknahmepreis of the
    calendar year; both are required so the § 18 Abs. 1 S. 3 cap can never
    be skipped. ``distributions`` / ``teilfreistellung`` overrides (per
    share / fraction) take precedence over the ``FUNDS`` metadata. Non-funds
    (ETCs) are reported with zeroes: § 18 InvStG only applies to funds.
    """
    if nav_start < 0 or nav_end < 0:
        raise ValueError("nav_start and nav_end must be non-negative")

    dist = holding.meta.distribution if distributions is None else distributions
    tfs = (TEILFREISTELLUNG[holding.meta.category]
           if teilfreistellung is None else teilfreistellung)
    if not 0.0 <= tfs <= 1.0:
        raise ValueError(f"Invalid Teilfreistellung for {holding.ticker}: {tfs}")

    notes: list[str] = []
    if holding.meta.note:
        notes.append(holding.meta.note)

    if not holding.meta.is_fund:
        return {
            "asset": holding.asset, "ticker": holding.ticker,
            "name": holding.meta.name, "category": holding.meta.category,
            "is_fund": False, "shares": holding.shares,
            "nav_start": nav_start, "nav_end": nav_end,
            "value_start": holding.shares * nav_start,
            "wertsteigerung": nav_end - nav_start,
            "wertsteigerung_total": (nav_end - nav_start) * holding.shares,
            "basiszins": max(basiszins, 0.0),
            "basis_ertrag": 0.0, "cap": 0.0, "cap_binding": False,
            "distributions": 0.0, "months": months,
            "months_factor": months / MONTHS_IN_YEAR,
            "vorabpauschale_per_share": 0.0, "vorabpauschale_total": 0.0,
            "teilfreistellung": tfs, "steuerfrei": 0.0,
            "steuerpflichtig": 0.0, "steuer": 0.0,
            "notes": notes,
        }

    vp = compute_vorabpauschale(
        nav_start, basiszins, nav_end=nav_end,
        distributions=dist, months=months)
    tax = compute_steuer(
        vp["vorabpauschale"], holding.shares, tfs, tax_rate)

    if vp["wertsteigerung"] <= 0:
        notes.append("Keine Wertsteigerung im Kalenderjahr → keine "
                     "Vorabpauschale (§ 18 Abs. 1 S. 3).")
    elif vp["cap_binding"]:
        notes.append("Basisertrag auf die tatsächliche Wertsteigerung "
                     "gekappt (§ 18 Abs. 1 S. 3): "
                     f"€{vp['cap']:.2f}/Anteil.")
    if vp["distributions"] > 0:
        notes.append(f"Ausschüttungen €{vp['distributions']:.2f}/Anteil "
                     "abgezogen (separat steuerpflichtig, hier nicht "
                     "berechnet).")
    if months == 0:
        notes.append("Anteile im Steuerjahr nicht gehalten → keine "
                     "Vorabpauschale.")
    elif months != MONTHS_IN_YEAR:
        notes.append(f"Unterjähriger Erwerb: {months}/12 berücksichtigt "
                     "(§ 18 Abs. 2).")

    return {
        "asset": holding.asset, "ticker": holding.ticker,
        "name": holding.meta.name, "category": holding.meta.category,
        "is_fund": True, "shares": holding.shares,
        "nav_start": nav_start, "nav_end": nav_end,
        "value_start": holding.shares * nav_start,
        "wertsteigerung": vp["wertsteigerung"],
        "wertsteigerung_total": vp["wertsteigerung"] * holding.shares,
        "basiszins": vp["basiszins"],
        "basis_ertrag": vp["basis_ertrag"],
        "cap": vp["cap"], "cap_binding": vp["cap_binding"],
        "distributions": vp["distributions"], "months": months,
        "months_factor": vp["months_factor"],
        "vorabpauschale_per_share": vp["vorabpauschale"],
        "vorabpauschale_total": tax["vorabpauschale_total"],
        "teilfreistellung": tfs,
        "steuerfrei": tax["steuerfrei"],
        "steuerpflichtig": tax["steuerpflichtig"],
        "steuer": tax["steuer"],
        "notes": notes,
    }


def compute_report(
    holdings: list[Holding],
    nav_starts: dict[str, float],
    *,
    nav_ends: dict[str, float],
    year: int,
    basiszins: float,
    tax_rate: float,
    sparbetrag: float,
    distributions: dict[str, float] | None = None,
    teilfreistellung: dict[str, float] | None = None,
    months: int = MONTHS_IN_YEAR,
    purchase_dates: dict[str, dt.date] | None = None,
    price_notes: list[str] | None = None,
) -> dict:
    """Compute the full report for all holdings (pure, no I/O).

    ``nav_starts`` and ``nav_ends`` are both required for every ticker: they
    are the first and last Rücknahmepreis of the year, needed for the
    mandatory § 18 Abs. 1 S. 3 cap. ``purchase_dates`` maps ticker →
    acquisition date; for those holdings the § 18 Abs. 2 time factor is
    derived from the date instead of the global ``months`` default. The
    Sparer-Pauschbetrag is applied at the **aggregate** level (a personal
    allowance, not a per-fund one):
    ``max(0, steuerpflichtig_total - sparbetrag) × tax_rate``.
    """
    distributions = distributions or {}
    teilfreistellung = teilfreistellung or {}
    purchase_dates = purchase_dates or {}

    rows = []
    for h in holdings:
        date = purchase_dates.get(h.ticker)
        held = months_held(date, year) if date is not None else months
        rows.append(compute_holding(
            h, nav_starts[h.ticker],
            nav_end=nav_ends[h.ticker],
            basiszins=basiszins, tax_rate=tax_rate,
            distributions=distributions.get(h.ticker),
            teilfreistellung=teilfreistellung.get(h.ticker),
            months=held,
        ))

    total_value = sum(r["value_start"] for r in rows)
    total_wertsteigerung = sum(r["wertsteigerung_total"] for r in rows)
    total_cap = sum(r["cap"] * r["shares"] for r in rows)
    total_vp = sum(r["vorabpauschale_total"] for r in rows)
    total_frei = sum(r["steuerfrei"] for r in rows)
    total_pflichtig = sum(r["steuerpflichtig"] for r in rows)
    brutto = sum(r["steuer"] for r in rows)
    used = min(max(sparbetrag, 0.0), total_pflichtig)
    netto = max(0.0, total_pflichtig - used) * tax_rate

    # The law caps each fund individually, so the portfolio-wide invariant
    # is checked per row and the sum is bounded by the sum of the caps.
    assert total_vp <= total_cap + 1e-6, "Vorabpauschale > realer Gewinn"

    notes: list[str] = []
    for r in rows:
        for n in r["notes"]:
            notes.append(f"{r['ticker']}: {n}")
    for ticker, date in purchase_dates.items():
        notes.append(
            f"{ticker}: Erwerb am {date:%d.%m.%Y} → "
            f"{months_held(date, year)}/12 der Vorabpauschale "
            "(§ 18 Abs. 2 InvStG, BMF Rz. 18.11).")
    if purchase_dates:
        notes.append(
            "Bei unterjährigem Erwerb: Die Kappung bleibt fondsbezogen auf "
            "das gesamte Kalenderjahr (erster/letzter Rücknahmepreis), "
            "nicht auf den individuellen Gewinn seit Kauf: § 18 Abs. 2 "
            "kürzt nur die Vorabpauschale zeitanteilig (BMF Rz. 18.11). "
            "Mehrere Tranchen mit unterschiedlichen Käufen sind je Tranche "
            "zu betrachten.")
    notes.extend(price_notes or [])
    notes.append(
        "Kappung je Fonds (§ 18 Abs. 1 S. 3): die Vorabpauschale kann nie "
        "höher sein als die tatsächliche Wertsteigerung des Kalenderjahres "
        "zuzüglich Ausschüttungen; entsprechend fällt in einem "
        "Verlustjahr keine Steuer auf die Vorabpauschale an. Ein Verlust "
        "eines Fonds kann nicht mit dem Gewinn eines anderen verrechnet "
        "werden.")
    notes.append(
        f"Basiszins {basiszins * 100:.2f} % (§ 18 Abs. 4 InvStG); "
        "negative Werte (BMF 2021/2022) bedeuten effektiv 0 — "
        "keine Vorabpauschale.")
    notes.append(
        "Sparer-Pauschbetrag als voll verfügbar angenommen. Andere "
        "Kapitalerträge, ein Freistellungsauftrag oder ein "
        "Verlustverrechnungstopf können die tatsächliche Belastung ändern.")
    notes.append(
        "Gilt am 1. Werktag " + str(year + 1) +
        " als zugeflossen (§ 18 Abs. 3 InvStG); bereits versteuerte "
        "Vorabpauschalen werden beim späteren Verkauf angerechnet (§ 19).")

    return {
        "year": year, "basiszins": basiszins, "tax_rate": tax_rate,
        "sparbetrag": sparbetrag, "rows": rows,
        "total_value": total_value,
        "total_wertsteigerung": total_wertsteigerung,
        "total_cap": total_cap,
        "total_vorabpauschale": total_vp,
        "total_steuerfrei": total_frei,
        "total_steuerpflichtig": total_pflichtig,
        "total_steuer_brutto": brutto,
        "sparbetrag_genutzt": used,
        "total_steuer_netto": netto,
        "notes": notes,
    }


# ══════════════════════════════════════════════════════════════════════
#  .pinvest loading and price/NAV gathering (I/O)
# ══════════════════════════════════════════════════════════════════════

def collect_holdings(config_path: Path | None = None,
                      prompt_missing: bool = True
                      ) -> tuple[list[Holding], dict[str, str]]:
    """Read ``.pinvest`` and return (holdings, primary_exchanges).

    Reuses main.py's config plumbing so the same ``[vehicles]`` forms (plain
    string or ``{symbol=..., primary_exchange=...}``), ``[holdings]`` share
    counts and fallback defaults apply as in the rebalance tool. A vehicle
    without a declared holding is prompted for (unless ``prompt_missing`` is
    False, in which case it is reported with 0 shares).
    """
    cfg = pinvest.resolve_config(pinvest.load_config(config_path))
    holdings: list[Holding] = []
    for asset, ticker in cfg["vehicles"].items():
        shares = cfg["preloaded"].get(asset)
        if shares is None:
            if prompt_missing:
                shares = pinvest.get_float_input(
                    f"{asset} ({ticker}) Anteile : ")
            else:
                shares = 0.0
        holdings.append(Holding(asset, ticker, float(shares),
                                fund_meta(ticker)))
    return holdings, cfg["primary_exchanges"]


HIST_CLIENT_ID = 12


def _year_bar(ib: Any, contract, year: int, *, first: bool) -> float:
    """First or last daily MIDPOINT close fixed in *year* for one contract.

    ``ib`` is duck-typed (an ``IB``-like object with ``reqHistoricalData``)
    so the year-bar selection can be unit-tested without a TWS connection.
    """
    if first:
        end, duration = f"{year}0110 23:59:59", "15 D"
    elif year == dt.date.today().year:
        end, duration = "", "5 D"  # most recent bar of the running year
    else:
        end, duration = f"{year}1231 23:59:59", "15 D"
    bars = ib.reqHistoricalData(
        contract, endDateTime=end, durationStr=duration,
        barSizeSetting="1 day", whatToShow="MIDPOINT",
        useRTH=True, formatDate=1)
    in_year = [b for b in bars if str(b.date).startswith(str(year))]
    if not in_year:
        raise ValueError(f"no {year} daily bars for {contract.symbol}")
    bar = in_year[0] if first else in_year[-1]
    return float(bar.close)


def fetch_year_prices(symbols: list[str],
                      primary_exchanges: dict[str, str],
                      year: int) -> dict[str, tuple[float, float]]:
    """Return ``{symbol: (first_nav, last_nav)}`` for the calendar year.

    § 18 Abs. 1 S. 3 needs BOTH the first and the last Rücknahmepreis fixed
    in the year to cap the Basisertrag at the real profit. A single live
    quote cannot do that. Daily MIDPOINT closes serve as the exchange /
    market price that § 18 Abs. 1 S. 4 allows when no NAV is published.
    """
    if not symbols:
        return {}
    ib = IB()
    try:
        ib.connect("127.0.0.1", 7496, clientId=HIST_CLIENT_ID, readonly=True)
        contracts = pinvest.build_contracts(symbols, primary_exchanges)
        ib.qualifyContracts(*contracts)
        out: dict[str, tuple[float, float]] = {}
        for ct in contracts:
            try:
                out[ct.symbol] = (
                    _year_bar(ib, ct, year, first=True),
                    _year_bar(ib, ct, year, first=False),
                )
            except Exception as e:  # noqa: BLE001 — one bad ticker is not fatal
                print(f"  ⚠️  {ct.symbol}: keine Historie für {year} ({e})")
        return out
    finally:
        if ib.isConnected():
            ib.disconnect()


def gather_navs(holdings: list[Holding],
                 primary_exchanges: dict[str, str],
                 year: int,
                 *,
                 live: bool = True,
                 start_overrides: dict[str, float] | None = None,
                 end_overrides: dict[str, float] | None = None,
                 ) -> tuple[dict[str, float], dict[str, float], list[str]]:
    """Resolve first and last Rücknahmepreis of the year for every ticker.

    Priority: ``--nav`` / ``--nav-ende`` overrides → TWS daily history →
    manual prompt. BOTH prices are always resolved: the cap is mandatory,
    so there is no fallback that would let the tax exceed the real profit.
    Returns ``(starts, ends, notes)``.
    """
    starts = dict(start_overrides or {})
    ends = dict(end_overrides or {})
    notes: list[str] = []
    symbols = sorted({h.ticker for h in holdings
                       if h.ticker not in starts or h.ticker not in ends})

    if live and symbols:
        print(f"🔌 Fetching first/last Rücknahmepreis {year} "
              "from TWS history …")
        try:
            hist = fetch_year_prices(symbols, primary_exchanges, year)
        except Exception as e:  # noqa: BLE001 — mirror main.py's fallback
            print(f"❌ TWS history failed: {e}")
            print("   Falling back to manual price entry.\n")
            hist = {}
        for ticker, (first, last) in hist.items():
            starts.setdefault(ticker, first)
            ends.setdefault(ticker, last)
            print(f"  {ticker}: erster €{first:.2f} / letzter €{last:.2f}")
        if hist:
            notes.append(
                "Kurse: erster und letzter im Kalenderjahr festgesetzter "
                "Rücknahmepreis aus der TWS-Tageshistorie (MIDPOINT) als "
                "Börsen-/Marktpreis nach § 18 Abs. 1 S. 4 InvStG; für das "
                "laufende Jahr ist der letzte Kurs vorläufig.")
        print()

    for h in holdings:
        if h.ticker not in starts:
            starts[h.ticker] = pinvest.get_float_input(
                f"Erster Rücknahmepreis {h.ticker} {year} (€) : ")
        if h.ticker not in ends:
            ends[h.ticker] = pinvest.get_float_input(
                f"Letzter Rücknahmepreis {h.ticker} {year} (€) : ")
    return starts, ends, notes


# ══════════════════════════════════════════════════════════════════════
#  Rendering
# ══════════════════════════════════════════════════════════════════════

def _eur(value: float) -> str:
    return f"€{value:,.2f}"


def _eur_signed(value: float) -> str:
    return f"-€{abs(value):,.2f}" if value < 0 else f"€{value:,.2f}"


def print_report(report: dict) -> None:
    """Render the report as an aligned terminal table (main.py style)."""
    year = report["year"]
    header = (
        f"{'Asset':<8} | {'Ticker':<7} | {'Anteile':>7} | "
        f"{'1. Kurs':>10} | {'letzter Kurs':>12} | "
        f"{'realer Gewinn':>14} | {'Vorabpausch.':>14} | "
        f"{'Mon.':>5} | {'TFS':>5} | {'Steuer':>12}"
    )
    rule = "-" * len(header)

    print()
    print("=" * len(header))
    print(f" VORABPAUSCHALE {year}")
    print(f" Basiszins {report['basiszins'] * 100:.2f} %   ·   "
          f"Basisertrag-Faktor 70 %   ·   "
          f"Steuersatz {report['tax_rate'] * 100:.3f} %")
    print(" Kappung: Vorabpauschale ≤ realer Gewinn des Jahres "
          "(§ 18 Abs. 1 S. 3) · Zufluss 1. Werktag "
          f"{year + 1}")
    print("=" * len(header))
    print(header)
    print(rule)
    for r in report["rows"]:
        cells = [
            f"{r['asset']:<8}",
            f"{r['ticker']:<7}",
            f"{r['shares']:>7.0f}",
            f"{_eur(r['nav_start']):>10}",
            f"{_eur(r['nav_end']):>12}",
            f"{_eur_signed(r['wertsteigerung_total']):>14}",
            f"{_eur(r['vorabpauschale_total']):>14}",
            f"{r['months']:>2}/12",
            f"{r['teilfreistellung'] * 100:>4.0f}%",
            f"{_eur(r['steuer']):>12}",
        ]
        print(" | ".join(cells))
    print(rule)

    print(f"\n  {'Depotwert zu Jahresbeginn (Anteile × 1. Kurs)':<50}: "
          f"{_eur(report['total_value']):>16}")
    print(f"  {'Tatsächliche Wertsteigerung des Jahres':<50}: "
          f"{_eur_signed(report['total_wertsteigerung']):>16}")
    print(f"  {'Kappungsgrenze je Fonds (§ 18 Abs. 1 S. 3)':<50}: "
          f"{_eur(report['total_cap']):>16}")
    print(f"  {'Summe Vorabpauschalen (≤ Kappungsgrenze)':<50}: "
          f"{_eur(report['total_vorabpauschale']):>16}")
    print(f"  {'davon steuerfrei (§ 20 InvStG)':<50}: "
          f"{_eur(report['total_steuerfrei']):>16}")
    print(f"  {'steuerpflichtige Kapitalerträge':<50}: "
          f"{_eur(report['total_steuerpflichtig']):>16}")
    print(f"  {'Steuer auf die Vorabpauschale (brutto)':<50}: "
          f"{_eur(report['total_steuer_brutto']):>16}")
    print(f"  {'Sparer-Pauschbetrag (angenommen, genutzt)':<50}: "
          f"{_eur(report['sparbetrag_genutzt']):>16}")
    print(f"  {'Steuer nach Sparer-Pauschbetrag':<50}: "
          f"{_eur(report['total_steuer_netto']):>16}")

    if report["notes"]:
        print("\nHinweise:")
        for note in report["notes"]:
            print(f"  • {note}")
    print(f"\n  {DISCLAIMER}\n")


# ══════════════════════════════════════════════════════════════════════
#  CLI
# ══════════════════════════════════════════════════════════════════════

def parse_pairs(values: list[str] | None, flag: str) -> dict[str, float]:
    """Parse repeatable ``TICKER=VALUE`` flags into an uppercased dict."""
    out: dict[str, float] = {}
    for raw in values or []:
        if "=" not in raw:
            raise argparse.ArgumentTypeError(
                f"{flag} expects TICKER=VALUE, got {raw!r}")
        key, value = raw.split("=", 1)
        try:
            out[key.strip().upper()] = float(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"{flag}: {value!r} is not a number") from exc
    return out


def parse_purchase_dates(
    values: list[str] | None, flag: str = "--kaufdatum",
) -> tuple[dt.date | None, dict[str, dt.date]]:
    """Parse ``YYYY-MM-DD`` (global) or ``TICKER=YYYY-MM-DD`` (per ticker).

    Returns ``(global_date, {ticker: date})``. A bare date applies to every
    holding; a keyed date overrides it for that ticker.
    """
    global_date: dt.date | None = None
    per_ticker: dict[str, dt.date] = {}
    for raw in values or []:
        if "=" in raw:
            key, value = raw.split("=", 1)
            key = key.strip().upper()
        else:
            key, value = None, raw.strip()
        try:
            parsed = dt.date.fromisoformat(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"{flag}: {value!r} is not a date in YYYY-MM-DD format") from exc
        if key is None:
            global_date = parsed
        else:
            per_ticker[key] = parsed
    return global_date, per_ticker


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Compute the German Vorabpauschale (§ 18 InvStG) and "
                    "the tax on it for every ETF in .pinvest. Rates on the "
                    "command line are in percent.")
    p.add_argument("--year", type=int, default=dt.date.today().year,
                   help="Steuerjahr / calendar year (default: current year).")
    p.add_argument("--basiszins", type=float, default=None,
                   help="Override the BMF Basiszins in percent, e.g. 3.20, "
                        "instead of reading basiszins.toml. A negative "
                        "value (BMF 2021/2022) means no tax.")
    p.add_argument("--basiszins-file", type=Path, default=None,
                   help="Path to the Basiszins TOML file (default: "
                        "basiszins.toml next to this script).")
    p.add_argument("--kirchensteuer", type=float, choices=(0.0, 8.0, 9.0),
                   default=0.0,
                   help="Kirchensteuer in percent (0, 8 or 9).")
    p.add_argument("--sparbetrag", type=float, default=None,
                   help="Override the Sparer-Pauschbetrag in EUR "
                        "(0 to disable).")
    p.add_argument("--gemeinsam", action="store_true",
                   help="Zusammenveranlagung: doppelter Sparer-Pauschbetrag.")
    p.add_argument("--live", action=argparse.BooleanOptionalAction,
                   default=True,
                   help="Fetch the first and last NAV of the year from TWS "
                        "daily history (default on; --no-live to skip).")
    p.add_argument("--nav", action="append", metavar="TICKER=EUR",
                   help="Erster Rücknahmepreis des Jahres, per share. "
                        "Repeatable.")
    p.add_argument("--nav-ende", action="append", metavar="TICKER=EUR",
                   help="Letzter Rücknahmepreis des Jahres, per share; both "
                        "prices are needed for the § 18 Abs. 1 S. 3 cap. "
                        "Repeatable.")
    p.add_argument("--ausschuettung", action="append", metavar="TICKER=EUR",
                   help="Ausschüttung je Anteil im Steuerjahr (EUR). "
                        "Repeatable; default 0 = thesaurierend.")
    p.add_argument("--teilfreistellung", action="append",
                   metavar="TICKER=PCT",
                   help="Override the § 20 InvStG rate in percent, e.g. 30. "
                        "Repeatable.")
    p.add_argument("--kaufdatum", action="append",
                   metavar="[TICKER=]YYYY-MM-DD",
                   help="Erwerbsdatum. Bare date applies to all holdings, "
                        "TICKER=DATE to one ETF (repeatable). § 18 Abs. 2: "
                        "e.g. 2026-06-15 -> 7/12 of the Vorabpauschale. "
                        "Takes precedence over --monate.")
    p.add_argument("--monate", type=int, default=MONTHS_IN_YEAR,
                   help="Global fallback: Monate im Steuerjahr gehalten, "
                        "0..12 (default 12; § 18 Abs. 2 unterjähriger "
                        "Erwerb). Overridden by --kaufdatum per ticker.")
    p.add_argument("--config", type=Path, default=None,
                   help="Path to .pinvest (default: next to this script).")
    return p


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    year = args.year
    if args.basiszins is not None:
        # Explicit override: no need to read the TOML file at all.
        basiszins = args.basiszins / 100.0
    else:
        try:
            table = load_basiszins(args.basiszins_file)
        except (OSError, ValueError) as e:
            parser.error(
                f"basiszins.toml unreadable ({e}); fix the file or pass "
                "--basiszins PCT.")
        if year not in table:
            parser.error(
                f"No Basiszins for {year} in basiszins.toml "
                f"(known: {min(table)}–{max(table)}); add the newly "
                "published rate to the file or pass --basiszins PCT.")
        basiszins = table[year]

    if not 0 <= args.monate <= MONTHS_IN_YEAR:
        parser.error(f"--monate must be 0..{MONTHS_IN_YEAR}.")

    tax_rate = effective_tax_rate(args.kirchensteuer / 100.0)
    if args.sparbetrag is not None:
        sparbetrag = max(0.0, args.sparbetrag)
    else:
        sparbetrag = (SPARER_PAUSCHBETRAG_AB_2023 if year >= 2023
                      else SPARER_PAUSCHBETRAG_BIS_2022)
    if args.gemeinsam:
        sparbetrag *= 2

    try:
        navs_cli = parse_pairs(args.nav, "--nav")
        nav_ends = parse_pairs(args.nav_ende, "--nav-ende")
        dists = parse_pairs(args.ausschuettung, "--ausschuettung")
        tfs = {k: v / 100.0 for k, v in
               parse_pairs(args.teilfreistellung,
                           "--teilfreistellung").items()}
        global_date, per_ticker_dates = parse_purchase_dates(args.kaufdatum)
    except argparse.ArgumentTypeError as e:
        parser.error(str(e))
    for ticker, rate in tfs.items():
        if not 0.0 <= rate <= 1.0:
            parser.error(f"--teilfreistellung {ticker} must be 0..100.")

    holdings, primary_exchanges = collect_holdings(args.config)
    starts, ends, price_notes = gather_navs(
        holdings, primary_exchanges, year,
        live=args.live, start_overrides=navs_cli,
        end_overrides=nav_ends)

    purchase_dates = (
        {h.ticker: global_date for h in holdings}
        if global_date is not None else {})
    purchase_dates.update(per_ticker_dates)

    # Warn (don't fail) about dates for tickers not in .pinvest.
    known = {h.ticker for h in holdings}
    for ticker in per_ticker_dates:
        if ticker not in known:
            print(f"⚠️  --kaufdatum {ticker}: nicht in .pinvest gefunden.")

    report = compute_report(
        holdings, starts,
        nav_ends=ends, year=year, basiszins=basiszins,
        tax_rate=tax_rate, sparbetrag=sparbetrag,
        distributions=dists, teilfreistellung=tfs,
        months=args.monate, purchase_dates=purchase_dates,
        price_notes=price_notes)
    print_report(report)


if __name__ == "__main__":
    main()
