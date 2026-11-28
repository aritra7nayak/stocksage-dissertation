"""Debt-to-equity arrives from Yahoo as a percentage and must be scored as a ratio."""
from app.market_data import fundamentals as fm


def test_de_ratio_converts_percent():
    assert fm.de_ratio(None) is None
    assert fm.de_ratio(8.57) == 0.0857      # Infosys: nearly debt-free
    assert fm.de_ratio(715.06) == 7.1506    # IRFC: a lender, genuinely high


def test_debt_light_companies_are_not_called_indebted(monkeypatch):
    raw = {"trailingPE": 25.0, "debtToEquity": 3.02}   # HUL-like
    monkeypatch.setattr(fm, "get_fundamentals_raw", lambda s: raw)
    snap = fm.score_fundamentals("HINDUNILVR.NS")
    assert snap.debt_to_equity == 0.0302
    assert any("nearly debt-free" in r for r in snap.reasons)


def test_heavy_debt_still_flagged():
    assert "dangerous" in fm._score_de(fm.de_ratio(250.0))[1]


def test_dividend_yield_is_already_a_percentage():
    assert "0.3%: token payout" in fm._score_dividend(0.31)[1]        # Titan, not 31%
    assert "meaningful income" in fm._score_dividend(5.64)[1]          # ITC
