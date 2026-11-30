"""Tests for vorabsteuer.py — the German Vorabpauschale / Vorabsteuer math.

Golden values are cross-checked against the worked example in
https://de.wikipedia.org/wiki/Vorabpauschale (20,000 EUR at 1.1.2026,
21,000 EUR at 31.12.2026, Basiszins 3.20 %, Aktienfonds):

    Basisertrag = 20000 x 3.20 % x 0.7 = 448.00 EUR
    448.00 x (1 - 30 % Teilfreistellung) = 313.60 EUR
    313.60 x 26.375 % = 82.71 EUR Steuer

The central invariant (§ 18 Abs. 1 S. 3 InvStG) is that the
Vorabpauschale — and therefore the Vorabsteuer — can NEVER exceed the
fund's real profit for the calendar year. In a loss year it is zero. These
tests cover that cap, negative Basiszinsse, Ausschüttungen, unterjährigen
Erwerb, § 20 InvStG Teilfreistellung, Kirchensteuer, ETC exceptions and the
.pinvest / TWS-history integration.
"""
import argparse
import datetime as dt
from typing import Any

import pytest

import vorabsteuer as vs
from vorabsteuer import (
    BASISZINS_FILE,
    STEUERSATZ,
    load_basiszins,
    Holding,
    _year_bar,
    collect_holdings,
    compute_holding,
    compute_report,
    compute_vorabpauschale,
    compute_vorabsteuer,
    effective_tax_rate,
    fund_meta,
    gather_navs,
    months_held,
    parse_pairs,
    parse_purchase_dates,
)

# The BMF rates now live in basiszins.toml; keep a module-level loaded
# fixture so the golden-value tests below read the real tracked data.
BASISZINS = vs.load_basiszins()


def equity(shares: float = 1.0, ticker: str = "SPYY") -> Holding:
    return Holding("Equity", ticker, shares, fund_meta(ticker))


# ── BMF Basiszins table ────────────────────────────────────────────────

def test_basiszins_table_matches_bmf_values():
    assert BASISZINS[2018] == pytest.approx(0.0087)
    assert BASISZINS[2020] == pytest.approx(0.0007)
    assert BASISZINS[2023] == pytest.approx(0.0255)
    assert BASISZINS[2024] == pytest.approx(0.0229)
    assert BASISZINS[2025] == pytest.approx(0.0253)
    assert BASISZINS[2026] == pytest.approx(0.0320)


def test_negative_basiszins_years_are_stored_as_negative():
    # 2021 / 2022 were negative; the BMF clarified no Vorabpauschale is due.
    assert BASISZINS[2021] < 0
    assert BASISZINS[2022] < 0


# ── basiszins.toml loading ─────────────────────────────────────────────

def test_tracked_basiszins_file_exists_and_is_complete():
    assert BASISZINS_FILE.exists()
    assert set(BASISZINS) == set(range(2018, 2027))
    assert all(isinstance(v, float) for v in BASISZINS.values())


def test_load_basiszins_converts_percent_to_fractions(tmp_path):
    p = tmp_path / "basiszins.toml"
    p.write_text("[basiszins]\n2026 = 3.20\n2021 = -0.45\n")
    table = load_basiszins(p)
    assert set(table) == {2026, 2021}
    assert table[2026] == pytest.approx(0.032)
    assert table[2021] == pytest.approx(-0.0045)


def test_load_basiszins_accepts_quoted_year_keys(tmp_path):
    p = tmp_path / "basiszins.toml"
    p.write_text('[basiszins]\n"2027" = 3.45\n')
    assert load_basiszins(p)[2027] == pytest.approx(0.0345)


def test_load_basiszins_uses_default_file_when_no_path_given():
    assert load_basiszins() == BASISZINS


@pytest.mark.parametrize("content", [
    "not toml [[[",            # malformed TOML
    "[other]\n2026 = 3.20\n",  # no [basiszins] table
    "[basiszins]\n",           # empty table
    "[basiszins]\nyear_2026 = 3.20\n",   # bad key
    "[basiszins]\n2026 = \"3.20\"\n",     # non-numeric value
    "[basiszins]\n2026 = true\n",        # bool is not a number
])
def test_load_basiszins_rejects_bad_files(tmp_path, content):
    p = tmp_path / "basiszins.toml"
    p.write_text(content)
    with pytest.raises(ValueError):
        load_basiszins(p)


def test_load_basiszins_missing_file_raises_oserror(tmp_path):
    with pytest.raises(OSError):
        load_basiszins(tmp_path / "does-not-exist.toml")


# ── § 18 InvStG: Basisertrag / Vorabpauschale / Kappung ────────────────

def test_wikipedia_golden_example_basisertrag():
    r = compute_vorabpauschale(20000.0, 0.032, nav_end=21000.0)
    assert r["basis_ertrag_uncapped"] == pytest.approx(448.00)
    assert r["wertsteigerung"] == pytest.approx(1000.0)
    assert r["cap"] == pytest.approx(1000.0)
    assert r["cap_binding"] is False
    assert r["basis_ertrag"] == pytest.approx(448.00)
    assert r["vorabpauschale"] == pytest.approx(448.00)


def test_wikipedia_golden_example_full_tax():
    vp = compute_vorabpauschale(20000.0, 0.032, nav_end=21000.0)
    tax = compute_vorabsteuer(vp["vorabpauschale"], 1.0, 0.30, STEUERSATZ)
    assert tax["vorabpauschale_total"] == pytest.approx(448.00)
    assert tax["steuerfrei"] == pytest.approx(134.40)
    assert tax["steuerpflichtig"] == pytest.approx(313.60)
    assert tax["steuer"] == pytest.approx(82.71, abs=0.005)


def test_nav_end_is_required():
    """No price for the year's end → no cap → tax could exceed the real
    profit. The API must refuse that rather than silently estimate."""
    with pytest.raises(TypeError):
        compute_vorabpauschale(100.0, 0.032)  # pyright: ignore[reportCallIssue]


def test_negative_basiszins_yields_zero_vorabpauschale():
    """BMF: negative Basiszins -> keine Vorabpauschale (effektiv 0)."""
    r = compute_vorabpauschale(1000.0, BASISZINS[2021], nav_end=1200.0)
    assert r["basiszins"] == 0.0
    assert r["basis_ertrag_uncapped"] == 0.0
    assert r["vorabpauschale"] == 0.0


def test_cap_limits_basisertrag_to_actual_value_increase():
    """§ 18 Abs. 1 S. 3: cap = (last NAV − first NAV) + Ausschüttungen."""
    r = compute_vorabpauschale(100.0, 0.032, nav_end=101.0)
    assert r["basis_ertrag_uncapped"] == pytest.approx(2.24)
    assert r["wertsteigerung"] == pytest.approx(1.0)
    assert r["cap"] == pytest.approx(1.0)
    assert r["cap_binding"] is True
    assert r["basis_ertrag"] == pytest.approx(1.0)
    assert r["vorabpauschale"] == pytest.approx(1.0)


def test_loss_year_has_no_vorabpauschale():
    """A fund that lost value cannot be taxed on a deemed gain."""
    r = compute_vorabpauschale(100.0, 0.032, nav_end=90.0)
    assert r["wertsteigerung"] == pytest.approx(-10.0)
    assert r["cap"] == 0.0
    assert r["cap_binding"] is True
    assert r["basis_ertrag"] == 0.0
    assert r["vorabpauschale"] == 0.0


def test_distribution_is_added_back_to_cap():
    """A payout lowers the NAV; § 18 Abs. 1 S. 3 adds it back to the cap."""
    # NAV 100 -> 99 while 1.00 was paid out: total return is zero.
    r = compute_vorabpauschale(100.0, 0.032, nav_end=99.0,
                               distributions=1.0)
    assert r["wertsteigerung"] == pytest.approx(0.0)
    assert r["cap"] == pytest.approx(0.0)
    assert r["basis_ertrag"] == 0.0
    assert r["vorabpauschale"] == 0.0


def test_distributions_reduce_vorabpauschale():
    r = compute_vorabpauschale(100.0, 0.032, nav_end=200.0,
                               distributions=1.0)
    assert r["vorabpauschale"] == pytest.approx(1.24)  # 2.24 − 1.00


def test_distributions_above_basisertrag_give_no_vorabpauschale():
    r = compute_vorabpauschale(100.0, 0.032, nav_end=200.0,
                               distributions=5.0)
    assert r["vorabpauschale"] == 0.0


def test_flat_fund_without_gain_has_no_vorabpauschale():
    r = compute_vorabpauschale(100.0, 0.032, nav_end=100.0)
    assert r["cap"] == 0.0
    assert r["vorabpauschale"] == 0.0


def test_partial_year_holding_reduces_by_twelfths():
    """§ 18 Abs. 2: 1/12 less per full month before the purchase."""
    full = compute_vorabpauschale(100.0, 0.032, nav_end=200.0)
    half = compute_vorabpauschale(100.0, 0.032, nav_end=200.0, months=6)
    assert half["months_factor"] == pytest.approx(0.5)
    assert half["vorabpauschale"] == pytest.approx(full["vorabpauschale"] / 2)


def test_months_zero_means_not_held_in_tax_year():
    r = compute_vorabpauschale(100.0, 0.032, nav_end=200.0, months=0)
    assert r["months_factor"] == 0.0
    assert r["vorabpauschale"] == 0.0


# ── § 18 Abs. 2: purchase date → 1/12 factor ──────────────────────────

@pytest.mark.parametrize("date,expected", [
    (None, 12),
    (dt.date(2024, 3, 10), 12),   # before the tax year
    (dt.date(2025, 12, 31), 12),  # before the tax year
    (dt.date(2026, 1, 1), 12),    # January
    (dt.date(2026, 1, 31), 12),
    (dt.date(2026, 2, 1), 11),
    (dt.date(2026, 6, 15), 7),     # the user's purchase: 15.06.2026
    (dt.date(2026, 6, 1), 7),
    (dt.date(2026, 6, 30), 7),
    (dt.date(2026, 7, 10), 6),    # BMF Rz. 18.11 example (10.7. → 6/12)
    (dt.date(2026, 12, 31), 1),
    (dt.date(2027, 1, 5), 0),     # after the tax year
])
def test_months_held_derives_twelfths_from_purchase_date(date, expected):
    assert months_held(date, 2026) == expected


def test_parse_purchase_dates_global_and_per_ticker():
    global_date, per_ticker = parse_purchase_dates([
        "2026-06-15", "spyy=2026-03-01"])
    assert global_date == dt.date(2026, 6, 15)
    assert per_ticker == {"SPYY": dt.date(2026, 3, 1)}


def test_parse_purchase_dates_rejects_bad_date():
    with pytest.raises(argparse.ArgumentTypeError):
        parse_purchase_dates(["2026-13-01"])
    with pytest.raises(argparse.ArgumentTypeError):
        parse_purchase_dates(["SPYY=not-a-date"])


def test_report_applies_purchase_date_per_ticker():
    """Kauf am 15.06.2026 → 7/12; SPYY bought earlier in the year → 11/12."""
    dates = {"SPYY": dt.date(2026, 2, 1), "XGLE": dt.date(2026, 6, 15)}
    r = compute_report(PORTFOLIO, NAVS, nav_ends=NAV_ENDS, year=2026,
                       basiszins=0.032, tax_rate=STEUERSATZ,
                       sparbetrag=0.0, purchase_dates=dates)
    rows = {row["ticker"]: row for row in r["rows"]}
    assert rows["SPYY"]["months"] == 11
    assert rows["XGLE"]["months"] == 7
    assert rows["EWG2"]["months"] == 12  # no date → global default
    assert rows["XGLE"]["vorabpauschale_per_share"] == pytest.approx(
        1.16928 * 7 / 12)
    assert rows["SPYY"]["vorabpauschale_per_share"] == pytest.approx(
        2.3632 * 11 / 12)
    joined = " ".join(r["notes"])
    assert "Erwerb am 15.06.2026 → 7/12" in joined
    assert "Kappung bleibt fondsbezogen" in joined


def test_report_purchase_after_tax_year_gives_no_vorabpauschale():
    r = compute_report([PORTFOLIO[0]], {"SPYY": 100.0},
                       nav_ends={"SPYY": 200.0}, year=2026,
                       basiszins=0.032, tax_rate=STEUERSATZ,
                       sparbetrag=0.0,
                       purchase_dates={"SPYY": dt.date(2027, 2, 1)})
    assert r["rows"][0]["months"] == 0
    assert r["total_vorabpauschale"] == 0.0
    assert any("nicht gehalten" in n for n in r["notes"])


@pytest.mark.parametrize("override", [
    {"nav_start": -1.0},
    {"nav_end": -1.0},
    {"distributions": -1.0},
    {"months": -1},
    {"months": 13},
])
def test_compute_vorabpauschale_rejects_invalid_inputs(override):
    kwargs: dict[str, Any] = {
        "nav_start": 100.0, "basiszins": 0.032, "nav_end": 200.0}
    kwargs.update(override)
    with pytest.raises(ValueError):
        compute_vorabpauschale(**kwargs)


# ── The invariant: Vorabsteuer ≤ Steuer auf den realen Gewinn ──────────

@pytest.mark.parametrize("nav_end", [0.0, 50.0, 99.0, 100.0, 101.0, 110.0, 500.0])
@pytest.mark.parametrize("basiszins", [-0.0045, 0.0, 0.0007, 0.0253, 0.032, 0.20])
@pytest.mark.parametrize("distributions", [0.0, 0.5, 5.0])
@pytest.mark.parametrize("months", [0, 1, 6, 12])
def test_vorabpauschale_never_exceeds_real_profit(
        nav_end, basiszins, distributions, months):
    """The § 18 Abs. 1 S. 3 cap must hold for every input combination."""
    r = compute_vorabpauschale(100.0, basiszins, nav_end=nav_end,
                               distributions=distributions, months=months)
    real_profit = max(0.0, r["wertsteigerung"])
    assert r["cap"] == pytest.approx(real_profit)
    assert 0.0 <= r["vorabpauschale"] <= real_profit + 1e-9
    tax = compute_vorabsteuer(r["vorabpauschale"], 100.0, 0.30, 0.279951)
    assert 0.0 <= tax["steuer"] <= real_profit * 100.0 * 0.279951 + 1e-6
    if r["wertsteigerung"] <= 0:
        assert r["vorabpauschale"] == 0.0


def test_report_invariant_total_vorabpauschale_le_total_cap():
    r = compute_report(PORTFOLIO, NAVS, nav_ends=NAV_ENDS,
                       year=2026, basiszins=0.032,
                       tax_rate=STEUERSATZ, sparbetrag=0.0)
    assert r["total_vorabpauschale"] <= r["total_cap"] + 1e-6
    for row in r["rows"]:
        assert row["vorabpauschale_total"] <= row["cap"] * row["shares"] + 1e-6


# ── § 20 InvStG + Abgeltungsteuer ─────────────────────────────────────

def test_effective_tax_rate_without_church_tax_is_26_375_percent():
    assert STEUERSATZ == pytest.approx(0.26375)
    assert effective_tax_rate() == pytest.approx(0.26375)
    assert effective_tax_rate(0.0) == pytest.approx(0.26375)


def test_effective_tax_rate_with_church_tax_matches_published_rates():
    assert effective_tax_rate(0.08) == pytest.approx(0.278186, abs=1e-6)
    assert effective_tax_rate(0.09) == pytest.approx(0.279951, abs=1e-6)
    assert effective_tax_rate(0.09) < 0.25 + 0.25 * 0.055 + 0.25 * 0.09


def test_teilfreistellung_rates_for_all_fund_types():
    assert vs.TEILFREISTELLUNG["Aktienfonds"] == pytest.approx(0.30)
    assert vs.TEILFREISTELLUNG["Mischfonds"] == pytest.approx(0.15)
    assert vs.TEILFREISTELLUNG["Immobilienfonds"] == pytest.approx(0.60)
    assert vs.TEILFREISTELLUNG["Auslands-Immobilienfonds"] == pytest.approx(0.80)
    assert vs.TEILFREISTELLUNG["Sonstiger Fonds"] == 0.0


def test_compute_vorabsteuer_applies_teilfreistellung_and_rate():
    r = compute_vorabsteuer(10.0, 100.0, 0.30, STEUERSATZ)
    assert r["vorabpauschale_total"] == pytest.approx(1000.0)
    assert r["steuerfrei"] == pytest.approx(300.0)
    assert r["steuerpflichtig"] == pytest.approx(700.0)
    assert r["steuer"] == pytest.approx(184.625)


@pytest.mark.parametrize("kwargs", [
    {"vorabpauschale": -1.0, "shares": 1.0,
     "teilfreistellung": 0.3, "tax_rate": 0.26375},
    {"vorabpauschale": 1.0, "shares": -1.0,
     "teilfreistellung": 0.3, "tax_rate": 0.26375},
    {"vorabpauschale": 1.0, "shares": 1.0,
     "teilfreistellung": 1.5, "tax_rate": 0.26375},
    {"vorabpauschale": 1.0, "shares": 1.0,
     "teilfreistellung": 0.3, "tax_rate": -1.0},
])
def test_compute_vorabsteuer_rejects_invalid_inputs(kwargs):
    with pytest.raises(ValueError):
        compute_vorabsteuer(**kwargs)


# ── Fund metadata / ETC handling ───────────────────────────────────────

def test_fund_meta_for_known_tickers():
    assert fund_meta("SPYY").category == "Aktienfonds"
    assert fund_meta("XGLE").category == "Sonstiger Fonds"
    assert fund_meta("EWG2").is_fund is False
    assert fund_meta("ewg2").is_fund is False  # case-insensitive lookup


def test_unknown_ticker_defaults_to_zero_teilfreistellung():
    meta = fund_meta("NOPE")
    assert meta.category == "Sonstiger Fonds"
    assert meta.is_fund is True
    assert "unbekannter Ticker" in meta.note


def test_etc_is_excluded_from_vorabpauschale():
    """Gold ETCs are Inhaberschuldverschreibungen, not investment funds."""
    h = Holding("Gold", "EWG2", 263.0, fund_meta("EWG2"))
    r = compute_holding(h, 121.05, nav_end=130.0,
                        basiszins=0.032, tax_rate=STEUERSATZ)
    assert r["is_fund"] is False
    assert r["vorabpauschale_total"] == 0.0
    assert r["steuerpflichtig"] == 0.0
    assert r["steuer"] == 0.0
    assert any("keine Vorabpauschale" in n for n in r["notes"])


def test_overrides_take_precedence_over_metadata():
    h = equity(shares=100.0)
    r = compute_holding(h, 100.0, nav_end=200.0,
                        basiszins=0.032, tax_rate=STEUERSATZ,
                        distributions=2.24, teilfreistellung=0.0)
    # 2.24 Basisertrag − 2.24 Ausschüttung = 0 → no Vorabpauschale.
    assert r["vorabpauschale_total"] == 0.0
    assert r["teilfreistellung"] == 0.0


# ── Full report / Sparer-Pauschbetrag ──────────────────────────────────

PORTFOLIO = [
    Holding("Equity", "SPYY", 455.0, fund_meta("SPYY")),
    Holding("Bonds", "XGLE", 236.0, fund_meta("XGLE")),
    Holding("Gold", "EWG2", 263.0, fund_meta("EWG2")),
]
NAVS = {"SPYY": 105.50, "XGLE": 52.20, "EWG2": 121.05}
# Year-end NAVs chosen well above the Basisertrag so the cap is NOT binding
# → the hand-computed golden values below stay valid.
NAV_ENDS = {"SPYY": 200.0, "XGLE": 100.0, "EWG2": 200.0}


def test_report_matches_hand_computed_pinvert_portfolio():
    r = compute_report(PORTFOLIO, NAVS, nav_ends=NAV_ENDS, year=2026,
                       basiszins=BASISZINS[2026], tax_rate=STEUERSATZ,
                       sparbetrag=0.0)
    rows = {row["ticker"]: row for row in r["rows"]}

    # SPYY: 105.50 x 0.7 x 0.032 = 2.3632 per share x 455 shares.
    assert rows["SPYY"]["vorabpauschale_per_share"] == pytest.approx(2.3632)
    assert rows["SPYY"]["vorabpauschale_total"] == pytest.approx(1075.256)
    assert rows["SPYY"]["steuerpflichtig"] == pytest.approx(752.6792)

    # XGLE: 52.20 x 0.7 x 0.032 = 1.16928 per share x 236 shares, 0 % TFS.
    assert rows["XGLE"]["vorabpauschale_total"] == pytest.approx(275.95008)
    assert rows["XGLE"]["steuerpflichtig"] == pytest.approx(275.95008)

    # EWG2 is an ETC → no Vorabpauschale.
    assert rows["EWG2"]["vorabpauschale_total"] == 0.0

    assert r["total_steuerpflichtig"] == pytest.approx(1028.62928)
    assert r["total_steuer_brutto"] == pytest.approx(1028.62928 * 0.26375)
    assert r["total_steuer_netto"] == pytest.approx(r["total_steuer_brutto"])


def test_xgle_2026_loss_year_produces_no_vorabsteuer():
    """Real 2026 TWS prices: XGLE fell 221.57 -> 219.82. Despite a positive
    Basiszins (3.20 %) no Vorabsteuer may be charged on that loss."""
    starts = {"SPYY": 248.03, "XGLE": 221.57, "EWG2": 121.00}
    ends = {"SPYY": 285.38, "XGLE": 219.82, "EWG2": 110.19}
    r = compute_report(PORTFOLIO, starts, nav_ends=ends, year=2026,
                        basiszins=BASISZINS[2026], tax_rate=STEUERSATZ,
                        sparbetrag=0.0)
    rows = {row["ticker"]: row for row in r["rows"]}
    assert rows["XGLE"]["wertsteigerung"] < 0
    assert rows["XGLE"]["vorabpauschale_total"] == 0.0
    assert rows["XGLE"]["steuer"] == 0.0
    assert any("Keine Wertsteigerung" in n for n in rows["XGLE"]["notes"])
    # SPYY did gain → its Vorabpauschale is still due, but capped at its gain.
    assert rows["SPYY"]["vorabpauschale_total"] > 0
    assert rows["SPYY"]["vorabpauschale_total"] <= (
        rows["SPYY"]["cap"] * rows["SPYY"]["shares"])


def test_loss_year_note_and_zero_tax_at_report_level():
    r = compute_report([PORTFOLIO[0]], {"SPYY": 100.0},
                       nav_ends={"SPYY": 80.0}, year=2026,
                       basiszins=0.032, tax_rate=STEUERSATZ,
                       sparbetrag=0.0)
    assert r["total_wertsteigerung"] < 0
    assert r["total_vorabpauschale"] == 0.0
    assert r["total_steuer_brutto"] == 0.0
    assert any("Keine Wertsteigerung" in n for n in r["notes"])


def test_sparer_pauschbetrag_is_applied_at_aggregate_level():
    r = compute_report(PORTFOLIO, NAVS, nav_ends=NAV_ENDS, year=2026,
                       basiszins=BASISZINS[2026], tax_rate=STEUERSATZ,
                       sparbetrag=1000.0)
    assert r["sparbetrag_genutzt"] == pytest.approx(1000.0)
    assert r["total_steuer_netto"] == pytest.approx(
        (r["total_steuerpflichtig"] - 1000.0) * 0.26375)
    assert r["total_steuer_netto"] < r["total_steuer_brutto"]


def test_sparer_pauschbetrag_never_creates_negative_tax():
    r = compute_report(PORTFOLIO, NAVS, nav_ends=NAV_ENDS, year=2026,
                       basiszins=BASISZINS[2026], tax_rate=STEUERSATZ,
                       sparbetrag=1_000_000.0)
    assert r["sparbetrag_genutzt"] == pytest.approx(r["total_steuerpflichtig"])
    assert r["total_steuer_netto"] == 0.0


def test_cap_applies_to_single_holding():
    r = compute_report([PORTFOLIO[0]], {"SPYY": 100.0},
                       nav_ends={"SPYY": 100.50}, year=2026,
                       basiszins=0.032, tax_rate=STEUERSATZ,
                       sparbetrag=0.0)
    row = r["rows"][0]
    assert row["wertsteigerung"] == pytest.approx(0.50)
    assert row["cap"] == pytest.approx(0.50)
    assert row["cap_binding"] is True
    assert row["basis_ertrag"] == pytest.approx(0.50)
    assert row["vorabpauschale_per_share"] == pytest.approx(0.50)


def test_months_override_scales_all_holdings():
    kwargs: dict[str, Any] = dict(
        nav_ends=NAV_ENDS, year=2026, basiszins=0.032,
        tax_rate=STEUERSATZ, sparbetrag=0.0)
    full = compute_report(PORTFOLIO, NAVS, **kwargs)
    half = compute_report(PORTFOLIO, NAVS, months=6, **kwargs)
    assert half["total_vorabpauschale"] == pytest.approx(
        full["total_vorabpauschale"] / 2)


def test_report_notes_flag_unknown_ticker_and_cap_invariant():
    r = compute_report([Holding("X", "NOPE", 1.0, fund_meta("NOPE"))],
                       {"NOPE": 100.0}, nav_ends={"NOPE": 150.0},
                       year=2026, basiszins=0.032,
                       tax_rate=STEUERSATZ, sparbetrag=0.0)
    joined = " ".join(r["notes"])
    assert "unbekannter Ticker" in joined
    assert "Kappung je Fonds" in joined
    assert "1. Werktag 2027" in joined
    assert "§ 18 Abs. 1 S. 3" in joined


# ── .pinvest integration ──────────────────────────────────────────────

PINVEST = """\
[strategy]
band = 0.20
[strategy.targets]
Equity = 0.60
Bonds = 0.25
Gold = 0.15
[holdings]
Equity = 455
Bonds = 236
Gold = 263
Cash = 0
[vehicles]
Equity = "SPYY"
Bonds = "XGLE"
Gold = { symbol = "EWG2", primary_exchange = "SWB" }
"""


def test_collect_holdings_reads_vehicles_and_share_counts(tmp_path):
    cfg = tmp_path / ".pinvest"
    cfg.write_text(PINVEST)
    holdings, exchanges = collect_holdings(cfg)
    assert [(h.asset, h.ticker, h.shares) for h in holdings] == [
        ("Equity", "SPYY", 455.0),
        ("Bonds", "XGLE", 236.0),
        ("Gold", "EWG2", 263.0),
    ]
    assert exchanges == {"EWG2": "SWB"}
    assert holdings[0].meta.category == "Aktienfonds"
    assert holdings[2].meta.is_fund is False


def test_collect_holdings_does_not_prompt_when_disabled(tmp_path, capsys):
    cfg = tmp_path / ".pinvest"
    cfg.write_text('[vehicles]\nEquity = "SPYY"\n')
    holdings, _ = collect_holdings(cfg, prompt_missing=False)
    assert holdings[0].shares == 0.0
    assert capsys.readouterr().out == ""


def test_parse_pairs_uppercases_tickers_and_parses_floats():
    assert parse_pairs(["spyy=105.5", "XGLE=52.2"], "--nav") == {
        "SPYY": 105.5, "XGLE": 52.2}


def test_parse_pairs_rejects_missing_equals():
    with pytest.raises(argparse.ArgumentTypeError):
        parse_pairs(["SPYY"], "--nav")


def test_parse_pairs_rejects_non_numeric_value():
    with pytest.raises(argparse.ArgumentTypeError):
        parse_pairs(["SPYY=abc"], "--nav")


# ── TWS history: first / last NAV of the year ───────────────────────────

class _Bar:
    def __init__(self, date, close):
        self.date = date
        self.close = close


class _Contract:
    symbol = "SPYY"


class _FakeIB:
    def __init__(self, bars):
        self.bars = bars
        self.calls: list[dict] = []

    def reqHistoricalData(self, contract, **kwargs):
        self.calls.append(kwargs)
        return self.bars


YEAR = dt.date.today().year
BARS_YEAR = [
    _Bar(f"{YEAR - 1}-12-30", 240.0),
    _Bar(f"{YEAR - 1}-12-31", 241.0),
    _Bar(f"{YEAR}-01-02", 248.03),
    _Bar(f"{YEAR}-01-05", 250.18),
]


def test_year_bar_selects_first_and_last_close_of_year():
    ib = _FakeIB(BARS_YEAR)
    assert _year_bar(ib, _Contract(), YEAR, first=True) == pytest.approx(248.03)
    assert _year_bar(ib, _Contract(), YEAR, first=False) == pytest.approx(250.18)
    # One request anchored in January, one anchored at the year end / now.
    assert ib.calls[0]["durationStr"] == "15 D"
    assert len(ib.calls) == 2


def test_year_bar_raises_when_no_bars_in_year():
    ib = _FakeIB([_Bar(f"{YEAR - 1}-12-31", 241.0)])
    with pytest.raises(ValueError, match=f"no {YEAR} daily bars"):
        _year_bar(ib, _Contract(), YEAR, first=True)


def test_gather_navs_uses_history_for_both_prices(monkeypatch, capsys):
    holdings, exchanges = [PORTFOLIO[0]], {}
    monkeypatch.setattr(
        vs, "fetch_year_prices",
        lambda symbols, pe, year: {"SPYY": (248.03, 285.38)})
    starts, ends, notes = gather_navs(holdings, exchanges, 2026, live=True)
    assert starts == {"SPYY": 248.03}
    assert ends == {"SPYY": 285.38}
    assert any("TWS-Tageshistorie" in n for n in notes)
    assert "erster" in capsys.readouterr().out


def test_gather_navs_honours_overrides_over_history(monkeypatch):
    monkeypatch.setattr(
        vs, "fetch_year_prices",
        lambda symbols, pe, year: {"SPYY": (248.03, 285.38)})
    starts, ends, _ = gather_navs(
        [PORTFOLIO[0]], {}, 2026, live=True,
        start_overrides={"SPYY": 100.0}, end_overrides={"SPYY": 110.0})
    assert starts == {"SPYY": 100.0}
    assert ends == {"SPYY": 110.0}


def test_gather_navs_falls_back_to_prompts_when_history_fails(monkeypatch):
    def boom(symbols, pe, year):
        raise RuntimeError("TWS down")
    monkeypatch.setattr(vs, "fetch_year_prices", boom)
    monkeypatch.setattr(vs.pinvest, "get_float_input", lambda prompt: 100.0)
    starts, ends, notes = gather_navs(PORTFOLIO, {}, 2026, live=True)
    assert all(v == 100.0 for v in starts.values())
    assert all(v == 100.0 for v in ends.values())
    assert notes == []


# ── CLI smoke tests (no TWS, no prompts) ───────────────────────────────

def _cli_base(cfg) -> list[str]:
    return [
        "--config", str(cfg), "--year", "2026", "--no-live",
        "--sparbetrag", "0",
        "--nav", "SPYY=105.50", "--nav", "XGLE=52.20",
        "--nav", "EWG2=121.05",
        "--nav-ende", "SPYY=120.00", "--nav-ende", "XGLE=60.00",
        "--nav-ende", "EWG2=130.00",
    ]


def test_main_prints_report_without_live_or_prompts(tmp_path, capsys):
    cfg = tmp_path / ".pinvest"
    cfg.write_text(PINVEST)
    vs.main(_cli_base(cfg))
    out = capsys.readouterr().out
    assert "VORABSTEUER / VORABPAUSCHALE 2026" in out
    assert "SPYY" in out and "XGLE" in out and "EWG2" in out
    assert "Basiszins 3.20 %" in out
    assert "realer Gewinn" in out
    assert "Kappungsgrenze je Fonds" in out
    assert "Vorabsteuer nach Sparer-Pauschbetrag" in out
    assert "Keine Steuerberatung" in out


def test_main_rejects_unknown_year_without_basiszins(tmp_path):
    cfg = tmp_path / ".pinvest"
    cfg.write_text(PINVEST)
    with pytest.raises(SystemExit):
        vs.main(["--config", str(cfg), "--year", "1999", "--no-live"])


def test_main_reads_basiszins_from_custom_file(tmp_path, capsys):
    cfg = tmp_path / ".pinvest"
    cfg.write_text(PINVEST)
    rates = tmp_path / "basiszins.toml"
    rates.write_text("[basiszins]\n2026 = 1.00\n")
    vs.main(_cli_base(cfg) + ["--basiszins-file", str(rates)])
    assert "Basiszins 1.00 %" in capsys.readouterr().out


def test_main_basiszins_override_skips_the_file(tmp_path, capsys):
    """An explicit --basiszins must work even without a readable file."""
    cfg = tmp_path / ".pinvest"
    cfg.write_text(PINVEST)
    vs.main(_cli_base(cfg) + [
        "--basiszins-file", str(tmp_path / "missing.toml"),
        "--basiszins", "1.50",
    ])
    assert "Basiszins 1.50 %" in capsys.readouterr().out


def test_main_rejects_unreadable_basiszins_file(tmp_path):
    cfg = tmp_path / ".pinvest"
    cfg.write_text(PINVEST)
    bad = tmp_path / "basiszins.toml"
    bad.write_text("[other]\n2026 = 3.20\n")
    with pytest.raises(SystemExit):
        vs.main(_cli_base(cfg) + ["--basiszins-file", str(bad)])


def test_main_negative_basiszins_override_produces_no_tax(tmp_path, capsys):
    cfg = tmp_path / ".pinvest"
    cfg.write_text(PINVEST)
    vs.main(_cli_base(cfg) + ["--basiszins", "-0.45"])
    out = capsys.readouterr().out
    assert "Basiszins -0.45 %" in out
    assert "effektiv 0" in out
    assert "€0.00 |" in out  # no Vorabpauschale / Vorabsteuer


def test_main_honours_teilfreistellung_and_ausschuettung_overrides(
        tmp_path, capsys):
    cfg = tmp_path / ".pinvest"
    cfg.write_text(PINVEST)
    vs.main(_cli_base(cfg) + [
        "--teilfreistellung", "SPYY=0",
        "--ausschuettung", "XGLE=1.16928",
    ])
    out = capsys.readouterr().out
    assert "0%" in out
    assert "Ausschüttungen" in out


def test_main_loss_year_prints_zero_vorabsteuer(tmp_path, capsys):
    cfg = tmp_path / ".pinvest"
    cfg.write_text(PINVEST)
    vs.main(_cli_base(cfg) + ["--nav-ende", "XGLE=40.00"])
    out = capsys.readouterr().out
    assert "Keine Wertsteigerung im Kalenderjahr" in out


def test_main_kaufdatum_global_applies_7_12(tmp_path, capsys):
    cfg = tmp_path / ".pinvest"
    cfg.write_text(PINVEST)
    vs.main(_cli_base(cfg) + ["--kaufdatum", "2026-06-15"])
    out = capsys.readouterr().out
    assert " 7/12" in out
    assert "Erwerb am 15.06.2026 → 7/12" in out
    assert "Unterjähriger Erwerb: 7/12" in out
    # SPYY full-year Vorabpauschale is 1075.256; 7/12 of it is 627.23.
    assert "€627.23" in out


def test_main_kaufdatum_per_ticker_overrides_global(tmp_path, capsys):
    cfg = tmp_path / ".pinvest"
    cfg.write_text(PINVEST)
    vs.main(_cli_base(cfg) + [
        "--kaufdatum", "2026-06-15",
        "--kaufdatum", "SPYY=2026-01-01",
    ])
    out = capsys.readouterr().out
    assert "Erwerb am 15.06.2026 → 7/12" in out
    assert "Erwerb am 01.01.2026 → 12/12" in out
    # SPYY keeps the full year (12/12), XGLE/EWG2 get 7/12.
    assert "€1,075.26" in out


@pytest.mark.parametrize("extra", [
    ["--monate", "13"],
    ["--monate", "-1"],
    ["--teilfreistellung", "SPYY=150"],
    ["--teilfreistellung", "broken"],
    ["--nav", "SPYY"],
    ["--kaufdatum", "2026-13-01"],
])
def test_main_rejects_bad_cli_values(tmp_path, extra):
    cfg = tmp_path / ".pinvest"
    cfg.write_text(PINVEST)
    with pytest.raises(SystemExit):
        vs.main(_cli_base(cfg) + extra)
