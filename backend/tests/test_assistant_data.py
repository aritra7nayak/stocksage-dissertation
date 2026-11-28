"""Training-data generator: answers copy tool numbers exactly, compare them correctly,
and the grounding check rejects any number that is not in the tool results."""
import json

from research import assistant_data as ad

TREND = {"last_close": 1151.3, "trend": "mixed/sideways",
         "returns_pct": {"1w": 5.4, "1m": 1.3, "3m": 2.0, "6m": 4.0, "1y": -23.2},
         "moving_averages": {"sma20": 1139.0, "sma50": 1080.0, "sma200": 1135.0},
         "support_resistance": {"support_20d": 1092.0, "resistance_20d": 1183.0,
                                "support_60d": 969.78, "resistance_60d": 1183.0},
         "range_52w": {"low": 963.23, "high": 1616.97, "pct_below_high": 28.8},
         "volatility_20d_annualised_pct": 33.7, "max_drawdown_pct": -40.4}
OV = {"symbol": "INFY.NS", "name": "Infosys", "trend": TREND, "technical": {"rsi_14": 55.62},
      "fundamental": {"pe_ratio": 15.33, "pb_ratio": 4.1, "roe": 0.3, "debt_to_equity": 0.0857,
                      "revenue_growth": 0.05, "profit_margin": 0.17, "dividend_yield": 4.4},
      "fundamental_notes": ["P/E 15.3: fairly valued", "P/B 4.1: rich", "ROE 30%: excellent capital efficiency",
                            "D/E 0.09: nearly debt-free"],
      "scores_0_to_1": {"composite": 0.559}, "app_recommendation": "HOLD", "news_sentiment_avg": 0.0,
      "recent_news": [], "peers": ["TCS.NS"], "as_of": "2026-11-28T08:00:00+05:30"}


def test_indian_number_format():
    assert ad.num(1234567.5) == "12,34,567.50"
    assert ad.inr(1000000, 0) == "₹10,00,000"
    assert ad.num(25607.2, 1) == "25,607.2"
    assert ad.sp(-1.071, 2) == "-1.07%"


def test_price_vs_moving_averages_is_compared_not_copied():
    # the 4B base model said 1,151.30 was *below* the 200-day 1,135: the rule gets it right
    s = ad.ma_sentence(TREND)
    assert "above its 20-day (₹1,139.00), 50-day (₹1,080.00) and 200-day (₹1,135.00)" in s
    assert "below" not in s


def test_levels_label_52_week_and_20_day_correctly():
    a = ad.ans_levels(OV)
    assert "Nearest resistance: ₹1,183.00 (20-day high and 60-day high)" in a
    assert "52-week high" in a and "₹1,616.97" in a


def test_grounding_check_catches_invented_numbers():
    tool = [json.dumps(OV)]
    good = ad.ans_fundamentals(OV)
    assert ad.ungrounded_numbers(good, tool) == []                     # ROE 30% from 0.3 is allowed
    assert ad.ungrounded_numbers("Infosys P/E is 27.4 and ROE 31%.", tool) == [27.4, 31.0]
    assert ad.ungrounded_numbers("Its 52-week high and 200-day average.", tool) == []


def test_missing_fundamentals_answer_has_no_numbers():
    miss = OV | {"fundamental": {k: None for k in OV["fundamental"]},
                 "fundamental_notes": ["Fundamentals fetch failed (timeout) — neutral 0.5"]}
    a = ad.ans_fundamentals(miss)
    assert "won't estimate" in a and "15.33" not in a


def test_debt_question_leads_with_debt():
    a = ad.ans_fundamentals(OV, ad.fundamentals_focus("How much debt does Infosys have?"))
    assert a.startswith("Infosys's debt to equity is 0.09 (nearly debt-free)")


def test_split_is_by_entity_and_stable():
    assert ad.split_of("INFY.NS", (0.8, 0.1)) == ad.split_of("INFY.NS", (0.8, 0.1))
    splits = {ad.split_of(f"S{i}", (0.8, 0.1)) for i in range(200)}
    assert splits == {"train", "dev", "test"}
