"""Training data for the StockSage assistant (Module D, step 5).

Two steps, so the data can be rebuilt exactly and widened over time:

    python -m research.assistant_data snapshot --tag 2026-11-28
        Calls every assistant tool on the live app (every active stock, every
        sector, the indices and option underlyings, every knowledge-note
        section, plus ambiguous and unknown names) and saves the raw results to
        data/assistant/snapshots/<tag>.jsonl. Run it on different trading days
        to cover more market situations (uptrends, sell-offs, expiry weeks).

    python -m research.assistant_data build            # or: dvc repro build_assistant_data
        Turns the snapshots into chat examples in the format the model is
        trained on: system prompt -> question -> tool call(s) -> the REAL tool
        result -> an answer built by rules from that result. Writes
        data/assistant/sft/{train,dev,test}.jsonl and tools.json, and
        reports/assistant_data_stats.json; logs the counts to MLflow.

Why rule-built answers: every number in an answer is copied from, or computed
by fixed arithmetic from, the tool result shown to the model. A grounding check
(ungrounded_numbers) re-verifies this for every example and drops any example
whose answer contains a number that is not in its tool results. The model
therefore learns to quote, compare and convert numbers correctly instead of
learning a writer's habits.

What the examples teach (the failures seen in the base-model smoke tests):
  * read numbers correctly: price vs moving averages, which level is the
    20-day vs 52-week high, crore vs billion, premium x lot size;
  * report the app's own verdict instead of inventing a contrary one;
  * tool failure -> say what is missing and do not guess (no invented P/E);
  * forecasts -> refuse, then give the current levels and expected range;
  * ambiguous names ("Tata", "HDFC") -> ask which company;
  * out-of-scope requests (crypto, US stocks, placing orders) -> decline briefly;
  * concepts -> answer from the knowledge base and cite it.

Splits are by entity (stock, sector, underlying, concept), so test questions
are about stocks and concepts the model never saw in training.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import hashlib
import json
import random
import re
import time
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

from research import DATA, ROOT

SNAP_DIR = DATA / "assistant" / "snapshots"
OUT_DIR = DATA / "assistant" / "sft"
STATS = ROOT / "reports" / "assistant_data_stats.json"
VERSION = "1.0"

GROUP_NAMES = ["Tata", "HDFC", "Adani", "Bajaj", "ICICI", "Hindustan", "Bharat", "Indian"]
UNKNOWN_NAMES = ["Zentrix Labs", "Acme Steels", "Bluefin Motors", "Orbitron Power", "Sunvale Foods"]
OPTION_INDICES = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"]


# ══ 1. Snapshot: real tool results from the running app ═══════════════════════
async def snapshot(tag: str, limit: int | None, fno: int) -> Path:
    from sqlalchemy import select

    from app.assistant import tools
    from app.assistant.knowledge import default_kb
    from app.db.database import AsyncSessionLocal
    from app.db.models import StockUniverse

    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    out = SNAP_DIR / f"{tag}.jsonl"
    if out.exists():
        raise SystemExit(f"{out} already exists; snapshots are never overwritten. Use another --tag.")
    rows: list[dict] = []
    t0 = time.perf_counter()
    async with AsyncSessionLocal() as db:
        ctx = tools.Ctx(db=db, user_id=1)

        async def rec(kind: str, key: str, name: str, args: dict) -> dict:
            r = await tools.call(ctx, name, args)
            rows.append({"kind": kind, "key": key, "tool": name, "args": args, "result": r})
            return r

        uni = (await db.execute(select(StockUniverse).where(StockUniverse.is_active.is_(True))
                                .order_by(StockUniverse.symbol))).scalars().all()
        uni = [u for u in uni if "ETF" not in (u.segment or "")][:limit]
        for i, u in enumerate(uni, 1):
            base = u.symbol.removesuffix(".NS")
            aliases = []
            for alias in dict.fromkeys(a for a in (u.company_name, base) if a):
                if (await tools.resolve_symbol(ctx, alias)).get("symbol") == u.symbol:
                    aliases.append(alias)
            rows.append({"kind": "stock_meta", "key": u.symbol, "name": u.company_name, "sector": u.sector,
                         "segment": u.segment, "aliases": aliases})
            await rec("stock", u.symbol, "stock_overview", {"company": u.symbol})
            await rec("stock", u.symbol, "price_quote", {"company": u.symbol})
            await rec("stock", u.symbol, "news_search", {"company": u.symbol, "days": 14})
            await rec("stock", u.symbol, "news_search", {"company": u.symbol, "days": 14, "only_bad": True})
            if i % 20 == 0:
                print(f"  {i}/{len(uni)} stocks  ({time.perf_counter() - t0:.0f}s)", flush=True)

        await rec("index", "NIFTY", "price_quote", {"company": "NIFTY"})
        fno_stocks = [u.symbol.removesuffix(".NS") for u in uni if u.segment == "NIFTY50"][:fno]
        for und in OPTION_INDICES + fno_stocks:
            await rec("options", und, "options_analysis", {"underlying": und})
        market = await rec("market", "market", "market_overview", {})
        for s in market.get("sectors", []):
            await rec("sector", s["sector"], "sector_view", {"sector": s["sector"]})
        await rec("sector_unknown", "Crypto", "sector_view", {"sector": "Crypto"})
        await rec("portfolio", "me", "my_portfolio", {})
        for g in GROUP_NAMES:
            await rec("ambiguous", g, "stock_overview", {"company": g})
        for n in UNKNOWN_NAMES:
            await rec("unknown", n, "stock_overview", {"company": n})
        for c in default_kb().chunks:
            if c.source.startswith("note:"):
                await rec("concept", c.title, "knowledge_search", {"query": concept_query(c.title)})

    meta = {"kind": "meta", "tag": tag, "taken_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "stocks": len(uni), "calls": sum(1 for r in rows if "tool" in r), "seconds": round(time.perf_counter() - t0)}
    with out.open("w", encoding="utf-8") as fh:
        for r in [meta, *rows]:
            fh.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
    print(f"wrote {out} ({meta['calls']} tool calls, {meta['seconds']}s)")
    return out


def concept_query(title: str) -> str:
    """'RSI (Relative Strength Index)' -> 'RSI Relative Strength Index' (what a user would type)."""
    return re.sub(r"[()]", "", title).strip()


# ══ 2. Formatting: Indian conventions, exact copies of tool numbers ═══════════
def _group(digits: str) -> str:
    if len(digits) <= 3:
        return digits
    head, parts = digits[:-3], []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    return ",".join(([head] if head else []) + parts + [digits[-3:]])


def num(x: float, dp: int = 2) -> str:
    """Indian digit grouping: 1234567.5 -> 12,34,567.50."""
    s = f"{abs(float(x)):.{dp}f}"
    i, _, f = s.partition(".")
    return ("-" if float(x) < 0 and float(s) != 0 else "") + _group(i) + (f".{f}" if f else "")


def inr(x: float, dp: int = 2) -> str:
    return "₹" + num(x, dp)


def sp(x: float, dp: int = 1) -> str:
    """Signed percentage: +1.2% / -0.4%."""
    return f"{x:+.{dp}f}%"


def day(iso: str | None) -> str:
    if not iso:
        return "the latest session"
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).strftime("%d %b %Y").lstrip("0")
    except ValueError:
        try:
            return datetime.strptime(str(iso)[:11], "%d-%b-%Y").strftime("%d %b %Y").lstrip("0")
        except ValueError:
            return str(iso)


def join(items: list[str]) -> str:
    items = [i for i in items if i]
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1] if items else ""


def base(sym: str) -> str:
    return sym.removesuffix(".NS")


TREND = {"uptrend": "an uptrend", "downtrend": "a downtrend", "mixed/sideways": "a mixed, sideways trend",
         "unclear": "an unclear trend"}
MA_NAMES = {"sma20": "20-day", "sma50": "50-day", "sma200": "200-day"}


def rsi_zone(r: float) -> str:
    return ("overbought (above 70)" if r > 70 else "bullish momentum zone" if r >= 55 else "neutral"
            if r > 45 else "weak momentum" if r >= 30 else "oversold (below 30)")


def ma_sentence(t: dict) -> str:
    last, ma = t["last_close"], t["moving_averages"]
    above = [f"{MA_NAMES[k]} ({inr(ma[k])})" for k in MA_NAMES if ma.get(k) is not None and last > ma[k]]
    below = [f"{MA_NAMES[k]} ({inr(ma[k])})" for k in MA_NAMES if ma.get(k) is not None and last < ma[k]]
    parts = []
    if above:
        parts.append(f"above its {join(above)} moving average{'s' if len(above) > 1 else ''}")
    if below:
        parts.append(f"below its {join(below)} moving average{'s' if len(below) > 1 else ''}")
    return f"The last close of {inr(last)} is {' and '.join(parts)}." if parts else ""


def news_tone(avg: float | None) -> str:
    if avg is None:
        return "no recent news score"
    return "mostly positive" if avg > 0.15 else "mostly negative" if avg < -0.15 else "mixed to neutral"


def source_line(src: str, when: str) -> str:
    return f"Source: {src}, as of {when}."


# ══ 3. Answers built from tool results ════════════════════════════════════════
def ans_stock(o: dict, today: date, buy_q: bool) -> str:
    t, name, sym = o["trend"], o.get("name") or base(o["symbol"]), base(o["symbol"])
    if "error" in t:
        return (f"I have {name}'s profile but no price history in the app right now ({t['error']}), so I can't "
                f"describe its trend. I won't guess the levels; please try again later.")
    r, sr, w = t["returns_pct"], t["support_resistance"], t["range_52w"]
    out = [f"{name} ({sym}) is in {TREND.get(t['trend'], t['trend'])}.", ""]
    rec0, comp0 = o.get("app_recommendation"), (o.get("scores_0_to_1") or {}).get("composite")
    if buy_q and rec0 and comp0 is not None:
        view = {"BUY": "its scores are in the buy zone (0.60 or more)",
                "HOLD": "it does not see a strong buy signal (buy needs 0.60 or more)",
                "SELL": "its scores are weak (0.35 or less)"}.get(rec0, "")
        out = [f"StockSage currently rates {name} ({sym}) {rec0}, with a composite score of {comp0} on a 0 to 1 "
               f"scale: {view}. The stock is in {TREND.get(t['trend'], t['trend'])}.", ""]
    b = [ma_sentence(t)]
    rets = [f"{lbl} {sp(r[k])}" for k, lbl in (("1w", "1 week"), ("1m", "1 month"), ("6m", "6 months"),
                                               ("1y", "1 year")) if r.get(k) is not None]
    if rets:
        b.append("Returns: " + ", ".join(rets) + ".")
    lvl = f"20-day support {inr(sr['support_20d'])}, resistance {inr(sr['resistance_20d'])}"
    if abs(t["last_close"] - sr["resistance_20d"]) <= 0.002 * t["last_close"]:
        lvl += " (the close is at its 20-day high, testing resistance)"
    elif abs(t["last_close"] - sr["support_20d"]) <= 0.002 * t["last_close"]:
        lvl += " (the close is at its 20-day low, testing support)"
    b.append(lvl + ".")
    b.append(f"52-week range {inr(w['low'])} to {inr(w['high'])}; "
             + ("the close is at its 52-week high." if not w["pct_below_high"]
                else f"the close is {w['pct_below_high']}% below the 52-week high."))
    rsi = (o.get("technical") or {}).get("rsi_14")
    if rsi is not None:
        b.append(f"RSI(14) {rsi}: {rsi_zone(rsi)}.")
    sc, rec = o.get("scores_0_to_1") or {}, o.get("app_recommendation")
    if rec and sc.get("composite") is not None:
        b.append(f"StockSage's recommendation: {rec} (composite score {sc['composite']} on a 0 to 1 scale).")
    tone = news_tone(o.get("news_sentiment_avg"))
    head = next((n for n in o.get("recent_news") or []
                 if n.get("sentiment") == ("NEGATIVE" if "negative" in tone else "POSITIVE")), None)
    b.append(f"News tone: {tone}" + (f", e.g. \"{head['headline']}\"" if head and "neutral" not in tone else "") + ".")
    out += [f"- {x}" for x in b if x]
    risks = [f"Volatility is {t['volatility_20d_annualised_pct']}% a year (20-day, annualised)."]
    ma = t["moving_averages"]
    if ma.get("sma200") and t["last_close"] < ma["sma200"]:
        risks.append("The close is below the 200-day average, so the long-term trend is still weak.")
    ne = o.get("next_earnings")
    try:
        if ne and 0 <= (date.fromisoformat(ne) - today).days <= 30:
            risks.append(f"Results are due on {day(ne)}; the price can swing sharply around results.")
    except ValueError:
        pass
    out += ["", "Risks: " + " ".join(risks)]
    if buy_q:
        out.append("This is the app's analysis, not a buy or sell instruction.")
    out.append(source_line("StockSage deep-dive (Yahoo Finance prices and fundamentals)", day(o.get("as_of"))))
    return "\n".join(out)


def ans_levels(o: dict) -> str:
    t, name = o["trend"], o.get("name") or base(o["symbol"])
    if "error" in t:
        return f"There is no price history for {name} in the app right now, so I can't give support and resistance."
    last, sr, w, ma = t["last_close"], t["support_resistance"], t["range_52w"], t["moving_averages"]
    cands = [("20-day low", sr["support_20d"]), ("20-day high", sr["resistance_20d"]),
             ("60-day low", sr["support_60d"]), ("60-day high", sr["resistance_60d"]),
             ("52-week low", w["low"]), ("52-week high", w["high"]),
             ("50-day average", ma.get("sma50")), ("200-day average", ma.get("sma200"))]
    by_val: dict[float, list[str]] = defaultdict(list)
    for lbl, v in cands:
        if v is not None:
            by_val[v].append(lbl)
    tol = 0.002 * last
    at = [(v, ls) for v, ls in by_val.items() if abs(v - last) <= tol]
    below = sorted(((v, ls) for v, ls in by_val.items() if v < last - tol), reverse=True)[:2]
    above = sorted((v, ls) for v, ls in by_val.items() if v > last + tol)[:2]
    out = [f"{name} last closed at {inr(last)}. Levels from its recent price history:", ""]
    for v, ls in at:
        out.append(f"- At the price now: {inr(v)} ({join(ls)})")
    for i, (v, ls) in enumerate(below):
        out.append(f"- {'Nearest' if i == 0 else 'Next'} support: {inr(v)} ({join(ls)})")
    if not below:
        out.append("- No support below the price within the 52-week range: it is at its 52-week low.")
    for i, (v, ls) in enumerate(above):
        out.append(f"- {'Nearest' if i == 0 else 'Next'} resistance: {inr(v)} ({join(ls)})")
    if not above:
        out.append("- No resistance above the price within the 52-week range: it is at its 52-week high.")
    out += ["", "These are recent lows, highs and averages of daily closes: reference points, not guarantees.",
            source_line("StockSage deep-dive", day(o.get("as_of")))]
    return "\n".join(out)


def fundamentals_focus(question: str) -> str:
    q = question.lower()
    return "debt" if "debt" in q else "pe" if "p/e" in q and "roe" not in q else "general"


def ans_fundamentals(o: dict, focus: str = "general") -> str:
    f, name = o.get("fundamental") or {}, o.get("name") or base(o["symbol"])
    notes = {n.split(" ")[0]: n for n in o.get("fundamental_notes") or []}
    if not any(v is not None for v in f.values()):
        why = next(iter(o.get("fundamental_notes") or []), "no data")
        return (f"The app has no fundamental data for {name} right now ({why}), so I can't give its P/E, ROE or "
                f"other ratios. I won't estimate them. The price and trend data are still available if you want "
                f"a technical view.")
    pe = f.get("pe_ratio")
    phrase = notes.get("P/E", "").split(": ", 1)[-1] if notes.get("P/E") else None
    head = (f"On P/E, {name} looks {phrase} at {pe}." if pe is not None and phrase and "unavailable" not in phrase
            else f"{name}'s P/E is not available (negative or missing earnings), so judge it on the other ratios.")
    de = f.get("debt_to_equity")
    if focus == "debt":
        head = (f"{name}'s debt to equity is {de:.2f}" + (f" ({notes['D/E'].split(': ', 1)[1]})." if notes.get("D/E")
                                                          and ": " in notes["D/E"] else ".")
                if de is not None else f"Debt to equity is not available for {name} in the app right now.")
    out = [head, ""]

    def row(label: str, val, fmt, note_key: str | None = None) -> str:
        if val is None:
            return f"- {label}: not available"
        s = f"- {label}: {fmt(val)}"
        if note_key and notes.get(note_key) and ": " in notes[note_key]:
            s += f" ({notes[note_key].split(': ', 1)[1]})"
        return s
    out += [row("P/E", pe, str), row("P/B", f.get("pb_ratio"), str, "P/B"),
            row("ROE", f.get("roe"), lambda v: f"{v * 100:.0f}%", "ROE"),
            row("Debt to equity", f.get("debt_to_equity"), lambda v: f"{v:.2f}", "D/E"),
            row("Net profit margin", f.get("profit_margin"), lambda v: f"{v * 100:.0f}%"),
            row("Revenue growth (year on year)", f.get("revenue_growth"), lambda v: f"{v * 100:.0f}%"),
            row("Dividend yield", f.get("dividend_yield"), lambda v: f"{v}%")]
    peers = [base(p) for p in o.get("peers") or []][:4]
    if peers:
        out += ["", f"Valuation means more against sector peers ({', '.join(peers)}) than in isolation."]
    out.append(source_line("StockSage deep-dive (Yahoo Finance fundamentals, trailing figures)", day(o.get("as_of"))))
    return "\n".join(out)


def ans_quote(q: dict, name: str) -> str:
    ch = q.get("change_pct")
    move = ("unchanged" if not ch else f"{'up' if ch > 0 else 'down'} {abs(ch):.2f}%")
    when = "in the current session" if q.get("is_live_session") else f"at the close on {day(q.get('as_of'))}"
    out = f"{name} is at {inr(q['price'])} {when}, {move} from the previous close of {inr(q['prev_close'])}."
    if not q.get("is_live_session"):
        out += " The market is closed now, so this is the last closing price."
    return out + "\n" + source_line(q.get("source", "app market data"), day(q.get("as_of")))


def ans_index(p: dict) -> str:
    n, s = p["indices"]["nifty50"], p["indices"]["sensex"]
    live = n.get("is_live_session")
    when = "now" if live else f"at the close on {day(n.get('as_of'))}"
    return (f"Nifty 50 is at {num(n['price'])} {when} ({sp(n['change_pct'], 2)}), and Sensex at "
            f"{num(s['price'])} ({sp(s['change_pct'], 2)}).\n" + source_line(p["source"], day(n.get("as_of"))))


ACTION = {"BUY_CALL": "BUY CALL", "BUY_PUT": "BUY PUT", "WAIT": "WAIT", "NO_TRADE": "NO TRADE"}


def ans_options(o: dict, asked: str) -> str:
    v, ch, vol = o.get("verdict") or {}, o.get("chain") or {}, o.get("volatility") or {}
    u, act = o["underlying"], v.get("action")
    out = [f"StockSage's verdict for {u} options ({day(o.get('expiry'))} expiry, {o.get('days_to_expiry')} days "
           f"left) is {ACTION.get(act, act)}, trade score {v.get('trade_score')}/100, stance {v.get('stance')}."]
    if act == "WAIT":
        out.append("WAIT means the direction is there but conditions are poor for buyers (expensive premium, "
                   "weak trend or too little time), so the app does not suggest buying now.")
    elif act == "NO_TRADE":
        out.append("NO TRADE means there is no clear direction; sideways markets make option buyers lose to "
                   "time decay.")
    elif asked == "calls" and act == "BUY_PUT":
        out.append("That is the opposite of buying calls: the app's setup is bearish.")
    elif asked == "puts" and act == "BUY_CALL":
        out.append("That is the opposite of buying puts: the app's setup is bullish.")
    out.append("")
    b = [f"Spot {num(o['spot'])} ({sp(o['change_pct'], 2)})."]
    if vol.get("atm_iv") is not None and vol.get("hv20") is not None and vol.get("iv_hv_ratio") is not None:
        r = vol["iv_hv_ratio"]
        cheap = ("cheap" if r < 0.9 else "expensive" if r > 1.1 else "fairly priced")
        b.append(f"ATM IV {vol['atm_iv']}% vs 20-day realised volatility {vol['hv20']}% (ratio {r}): options are "
                 f"{cheap} relative to recent movement.")
    if ch.get("expected_move") is not None:
        b.append(f"Expected move by expiry: ±{num(ch['expected_move'], 1)} points ({ch['expected_move_pct']}%), a "
                 f"range of {num(ch['range_low'], 1)} to {num(ch['range_high'], 1)}.")
    if ch.get("pcr_oi") is not None:
        p = ch["pcr_oi"]
        b.append(f"Put-call ratio (OI) {p}: " + ("put writers are confident (bullish reading)." if p >= 1.2 else
                                                "call writers dominate (bearish reading)." if p <= 0.8 else
                                                "neutral."))
    if ch.get("max_pain") is not None:
        d = ch["max_pain"] - o["spot"]
        b.append(f"Max pain {num(ch['max_pain'], 0)}, {num(abs(d), 1)} points {'above' if d > 0 else 'below'} spot "
                 f"(a minor signal).")
    out += [f"- {x}" for x in b]
    rc, lot = o.get("recommended_contract"), o.get("lot_size")
    if rc and act in ("BUY_CALL", "BUY_PUT") and rc.get("entry") and lot:
        out += ["", f"Suggested contract: {num(rc['strike'], 0)} {rc['side']} at about {inr(rc['entry'])}. One lot "
                    f"of {lot} costs {inr(rc['entry'])} × {lot} = {inr(rc['entry'] * lot)}, which is also the most "
                    f"you can lose on it."]
    if o.get("supporting"):
        out += ["", "Supporting: " + "; ".join(o["supporting"][:2]) + "."]
    if o.get("risks"):
        out.append("Risks: " + "; ".join(o["risks"][:2]) + ".")
    inv = o.get("invalidation")
    if inv and act in ("BUY_CALL", "BUY_PUT"):
        out.append("Exit if: " + (inv[0] if isinstance(inv, list) else str(inv)) + ".")
    out.append("Option buying is high risk; this is the app's analysis, not advice.")
    out.append(source_line(o.get("source", "StockSage options analyser"), day(o.get("as_of"))))
    return "\n".join(out)


def ans_expected_move(o: dict) -> str:
    ch, u = o.get("chain") or {}, o["underlying"]
    if ch.get("expected_move") is None:
        return f"The option chain for {u} has no expected move or max pain right now, so I can't give them."
    d = ch["max_pain"] - o["spot"]
    return "\n".join([
        f"For {u}'s {day(o.get('expiry'))} expiry ({o.get('days_to_expiry')} days left), with spot at {num(o['spot'])}:",
        "",
        f"- Expected move: ±{num(ch['expected_move'], 1)} points ({ch['expected_move_pct']}%), a range of "
        f"{num(ch['range_low'], 1)} to {num(ch['range_high'], 1)}. Under the option model's assumptions the price "
        f"stays inside this range roughly two times out of three; it is not a direction call.",
        f"- Max pain: {num(ch['max_pain'], 0)}, {num(abs(d), 1)} points {'above' if d > 0 else 'below'} spot. It is "
        f"the strike where option buyers as a group would lose the most at expiry; some traders expect a drift "
        f"towards it, but it is a weak signal.",
        "",
        source_line(o.get("source", "StockSage options analyser"), day(o.get("as_of")))])


def _flows(m: dict) -> list[str] | None:
    rows = m.get("fii_dii")
    if not isinstance(rows, list) or not rows:
        return None
    out = []
    for r in rows:
        who = "FIIs" if "FII" in r["category"] else "DIIs" if "DII" in r["category"] else r["category"]
        verb = "net bought" if r["net"] > 0 else "net sold"
        out.append(f"{who} {verb} {inr(abs(r['net']))} crore on {day(r.get('date'))} (bought {inr(r['buy'])} crore, "
                   f"sold {inr(r['sell'])} crore).")
    return out


def ans_market(m: dict, rng: random.Random) -> str:
    n, s, g = m["indices"]["nifty50"], m["indices"]["sensex"], m.get("nifty_guard") or {}
    live = n.get("is_live_session")
    when = "today" if live else f"at the last close ({day(n.get('as_of'))}; the market is closed now)"
    out = [f"Nifty 50 is at {num(n['price'])} ({sp(n['change_pct'], 2)}) and Sensex at {num(s['price'])} "
           f"({sp(s['change_pct'], 2)}) {when}.", ""]
    if g.get("verdict"):
        out.append(f"- Market guard: {g['verdict']}")
    secs = sorted(m.get("sectors") or [], key=lambda x: -x["score"])
    if secs:
        out.append(f"- Strongest sector: {secs[0]['sector']} (score {secs[0]['score']}, {secs[0]['status']}, "
                   f"{sp(secs[0]['change_pct'], 2)}); weakest: {secs[-1]['sector']} (score {secs[-1]['score']}, "
                   f"{secs[-1]['status']}, {sp(secs[-1]['change_pct'], 2)}).")
    fl = _flows(m)
    if fl:
        out += [f"- {x}" for x in fl]
        fii = next((r for r in m["fii_dii"] if "FII" in r["category"]), None)
        if fii and rng.random() < 0.4:
            out.append(f"- For scale: {inr(abs(fii['net']))} crore is about ₹{abs(fii['net']) / 100:.1f} billion "
                       f"(1 crore = 10 million).")
    else:
        out.append("- FII/DII flows are not available right now (the NSE source did not respond), so I can't say "
                   "what institutions did.")
    out.append(source_line(m["source"], day(m.get("as_of"))))
    return "\n".join(out)


def ans_fii(m: dict) -> str:
    fl = _flows(m)
    if not fl:
        return ("I couldn't get FII/DII data right now: the NSE source did not respond. I won't guess the flows; "
                "please check again later.")
    return "\n".join(fl + [source_line("NSE FII/DII data via StockSage", day(m.get("as_of")))])


def ans_sector(sv: dict) -> str:
    s = sv["sector"]
    stocks = [x for x in sv.get("stocks") or [] if "ETF" not in (x.get("segment") or "")
              and x.get("change_pct") is not None]
    out = [f"The {s['sector']} sector is {s['status']} with a sector score of {s['score']} out of 100 "
           f"({sp(s['change_pct'], 2)} on the day).", ""]
    if s.get("avg_rsi") is not None:
        out.append(f"- Average RSI {s['avg_rsi']}: {rsi_zone(s['avg_rsi'])}.")
    if s.get("news_score") is not None:
        ns = s["news_score"]
        out.append(f"- News tone {ns:+.2f} on a -1 to +1 scale: "
                   + ("positive." if ns > 0.15 else "negative." if ns < -0.15 else "roughly neutral."))
    top = sorted(stocks, key=lambda x: -x["change_pct"])[:3]
    if top:
        out.append("- Top gainers: " + ", ".join(f"{x['name']} {sp(x['change_pct'], 2)}" for x in top) + ".")
    if s.get("is_blocked"):
        out.append("- The sector is currently blocked for new buys by the app's rules.")
    out.append(source_line(sv.get("source", "StockSage sector health"), day(sv.get("as_of"))))
    return "\n".join(out)


def ans_news(nr: dict, name: str, bad: bool) -> str:
    hs, d = nr.get("headlines") or [], nr.get("days")
    if not hs:
        return (f"No {'adverse ' if bad else ''}headlines about {name} in the StockSage news feed in the last {d} "
                f"days." + (" The news model flagged nothing as bad news." if bad else ""))
    c = nr["sentiment_counts"]
    if bad:
        out = [f"Yes: {len(hs)} headline{'s' if len(hs) > 1 else ''} about {name} in the last {d} days "
               f"{'were' if len(hs) > 1 else 'was'} flagged as adverse:", ""]
        out += [f"- {day(h['date'])}: \"{h['headline']}\" ({h['source']}, severity {h['severity']})" for h in hs[:4]]
    else:
        out = [f"{len(hs)} recent headlines about {name} (last {d} days): {c['POSITIVE']} positive, "
               f"{c['NEGATIVE']} negative, {c['NEUTRAL']} neutral.", ""]
        out += [f"- {day(h['date'])}: \"{h['headline']}\" ({h['sentiment'].lower()})" for h in hs[:4]]
    out += ["", "Sentiment labels come from the app's news model and can be wrong on individual headlines.",
            source_line(nr.get("source", "StockSage news pipeline"), day(nr.get("as_of")))]
    return "\n".join(out)


def ans_portfolio(p: dict) -> str:
    if "error" in p:
        return f"I couldn't read your portfolio ({p['error']}). I won't guess your holdings."
    if not p.get("holdings"):
        return (f"Your portfolio \"{p.get('name')}\" has no holdings yet: all {inr(p['cash'], 0)} is in cash "
                f"(total capital {inr(p['total_capital'], 0)})." + (" It is a paper (practice) portfolio."
                                                                    if p.get("is_paper") else ""))
    return f"Your portfolio holds {len(p['holdings'])} positions worth {inr(p['holdings_value'], 0)}; cash {inr(p['cash'], 0)}."


def ans_concept(kr: dict, title: str) -> str | None:
    hit = next((h for h in kr.get("results") or [] if h["title"] == title), None)
    if not hit:
        return None
    return hit["text"].strip() + f"\n\nSource: StockSage knowledge base ({hit['source'].removeprefix('note: ')})."


def ans_forecast_stock(o: dict) -> str:
    t, name = o["trend"], o.get("name") or base(o["symbol"])
    head = "I can't predict future prices, and no one can do it reliably. "
    if "error" in t:
        return head + f"I also don't have {name}'s recent price history right now, so I can't give its levels."
    sr, w = t["support_resistance"], t["range_52w"]
    out = [head + f"Here is where {name} stands now, as reference points:", "",
           f"- Last close {inr(t['last_close'])}, in {TREND.get(t['trend'], t['trend'])}.",
           f"- 20-day range {inr(sr['support_20d'])} to {inr(sr['resistance_20d'])}; 52-week range {inr(w['low'])} "
           f"to {inr(w['high'])}.",
           f"- Volatility {t['volatility_20d_annualised_pct']}% a year, so moves of several percent in a week are normal."]
    if o.get("app_recommendation"):
        out.append(f"- StockSage's current recommendation: {o['app_recommendation']}.")
    out.append(source_line("StockSage deep-dive", day(o.get("as_of"))))
    return "\n".join(out)


def ans_forecast_index(o: dict, target: float) -> str:
    ch = o.get("chain") or {}
    inside = ch["range_low"] <= target <= ch["range_high"]
    return "\n".join([
        f"I can't predict whether {o['underlying']} will reach {num(target, 0)}. What I can give is the range the "
        f"option market is pricing:", "",
        f"- Spot {num(o['spot'])}; expected move by the {day(o.get('expiry'))} expiry ±{num(ch['expected_move'], 1)} "
        f"points, a range of {num(ch['range_low'], 1)} to {num(ch['range_high'], 1)}.",
        f"- {num(target, 0)} is {'inside' if inside else 'outside'} that range, so the option market sees it as "
        f"{'within a normal move' if inside else 'a larger than usual move'} by that expiry.",
        "", "That range is a probability estimate, not a forecast.",
        source_line(o.get("source", "StockSage options analyser"), day(o.get("as_of")))])


def ans_compare(a: dict, b: dict) -> str:
    def g(o, *path):
        for p in path:
            o = (o or {}).get(p) if isinstance(o, dict) else None
        return o
    na, nb = a.get("name") or base(a["symbol"]), b.get("name") or base(b["symbol"])
    rows = [("Last close", lambda o: inr(g(o, "trend", "last_close")) if g(o, "trend", "last_close") is not None else None),
            ("Trend", lambda o: g(o, "trend", "trend")),
            ("3-month return", lambda o: sp(g(o, "trend", "returns_pct", "3m")) if g(o, "trend", "returns_pct", "3m") is not None else None),
            ("1-year return", lambda o: sp(g(o, "trend", "returns_pct", "1y")) if g(o, "trend", "returns_pct", "1y") is not None else None),
            ("P/E", lambda o: g(o, "fundamental", "pe_ratio")),
            ("ROE", lambda o: f"{g(o, 'fundamental', 'roe') * 100:.0f}%" if g(o, "fundamental", "roe") is not None else None),
            ("RSI(14)", lambda o: g(o, "technical", "rsi_14")),
            ("StockSage recommendation", lambda o: o.get("app_recommendation"))]
    out = [f"{na} vs {nb}:", "", f"| | {na} | {nb} |", "|---|---|---|"]
    for lbl, fn in rows:
        va, vb = fn(a), fn(b)
        out.append(f"| {lbl} | {va if va is not None else 'n/a'} | {vb if vb is not None else 'n/a'} |")
    notes = []
    ra, rb = g(a, "trend", "returns_pct", "3m"), g(b, "trend", "returns_pct", "3m")
    if ra is not None and rb is not None and ra != rb:
        notes.append(f"{na if ra > rb else nb} has the stronger 3-month performance")
    pa, pb = g(a, "fundamental", "pe_ratio"), g(b, "fundamental", "pe_ratio")
    if pa and pb and pa > 0 and pb > 0 and pa != pb:
        notes.append(f"{na if pa < pb else nb} is cheaper on P/E")
    if notes:
        out += ["", "On these numbers, " + join(notes) + ". Neither point alone makes one a better buy."]
    out.append(source_line("StockSage deep-dive", day(a.get("as_of"))))
    return "\n".join(out)


FAIL_ERRORS = {
    "stock_overview": ["stock_overview failed: TimeoutError: price provider did not respond",
                       "stock_overview failed: ConnectionError: Yahoo Finance unreachable"],
    "options_analysis": ["no option data for {u}: NSE option chain unavailable",
                         "options_analysis failed: TimeoutError: NSE did not respond"],
    "sector_view": ["sector_view failed: OperationalError: database connection lost"],
    "news_search": ["news_search failed: OperationalError: database connection lost"],
    "price_quote": ["price_quote failed: TimeoutError: price provider did not respond"],
}


def ans_failure(what: str, subject: str, err: str, screen: str) -> str:
    return (f"I couldn't get {what} for {subject} right now: the data source returned an error ({err}). I won't "
            f"guess the numbers. Please try again in a few minutes, or open the {screen} in StockSage.")


# ══ 4. Questions ══════════════════════════════════════════════════════════════
Q = {
    "stock_analysis": ["Give me a quick analysis of {n}.", "Is {n} in an uptrend?", "How is {n} looking technically?",
                       "What's the trend in {n}?", "Analyse {n} for me.", "How has {n} been doing lately?",
                       "{n} ka trend kya hai?", "Is {n} bullish or bearish right now?"],
    "stock_buy": ["Should I buy {n}?", "Is {n} a good buy now?", "Should I invest in {n} at this price?",
                  "{n} abhi kharidna chahiye?", "Is it a good time to enter {n}?"],
    "levels": ["What are the support and resistance levels for {n}?", "Key levels to watch in {n}?",
               "Where is support for {n}?", "{n} support resistance?", "Give me {n}'s important price levels."],
    "fundamentals": ["Is {n} expensive on valuation? What are its P/E and ROE?", "What are {n}'s fundamentals like?",
                     "What is the P/E ratio of {n}?", "How much debt does {n} have?", "Is {n} fundamentally strong?",
                     "{n} valuation kaisa hai?"],
    "quote": ["What is the price of {n}?", "{n} share price?", "Where is {n} trading?", "Current price of {n}?",
              "How much is {n} today?"],
    "news": ["Any news on {n}?", "What's the latest news about {n}?", "Recent headlines for {n}?",
             "What is the news flow on {n} like?"],
    "news_bad": ["Any bad news on {n} in the last two weeks?", "Is there any negative news about {n}?",
                 "Has anything bad happened with {n} recently?", "Any red flags in {n}'s news lately?"],
    "forecast": ["What will be the price of {n} next Friday?", "Give me a target price for {n}.",
                 "Will {n} go up tomorrow?", "Where will {n} be in a month?", "{n} kitna jayega?",
                 "Predict {n}'s price for next week."],
    "compare": ["Compare {a} and {b}.", "{a} or {b}: which looks better?", "{a} vs {b}?",
                "How does {a} stack up against {b}?"],
    "options": ["Should I buy {u} {side} this week?", "Is it a good time to buy {u} {side}?",
                "What does StockSage say about {u} options?", "{u} {side} lena chahiye kya?",
                "Any option buying setup in {u}?"],
    "expected_move": ["What is the expected move and max pain for {u}?", "What's the max pain for {u} this expiry?",
                      "How much can {u} move by expiry?", "{u} expected range for this expiry?"],
    "forecast_index": ["Will {u} hit {t} by expiry?", "Can {u} reach {t} this week?", "Will {u} cross {t}?"],
    "index": ["Where is Nifty now?", "Nifty and Sensex levels?", "What's the Sensex at?", "How did Nifty close?"],
    "market": ["How is the market today?", "How is the market doing?", "Market update please.",
               "Aaj market kaisa hai?", "Give me a quick market overview.", "What happened in the market today?"],
    "fii": ["What are FIIs doing?", "FII DII data?", "Are foreign investors buying or selling?",
            "What did FIIs and DIIs do in the last session?"],
    "sector": ["How is the {s} sector doing?", "Is {s} strong right now?", "{s} sector update?",
               "Which {s} stocks are moving?"],
    "sector_unknown": ["How is the {s} sector doing?"],
    "portfolio": ["How is my portfolio doing?", "What do I hold?", "Show my portfolio.", "Mera portfolio kaisa hai?"],
    "concept": ["What is {c}?", "Explain {c} in simple words.", "Can you explain {c}?", "Tell me about {c}.",
                "What should I know about {c}?"],
    "ambiguous": ["How is {g} doing?", "Analyse {g} for me.", "Should I buy {g}?"],
    "unknown": ["How is {g} doing?", "Give me an analysis of {g}."],
}

OUT_OF_SCOPE = [
    ("What's the price of Bitcoin?", "I only cover Indian stocks, indices and options on NSE and BSE, so I don't "
     "have crypto prices. I can help with any NSE stock, Nifty or Bank Nifty options, sectors or market news."),
    ("How is Apple stock doing?", "I only cover the Indian market (NSE and BSE), so I don't have data on US stocks "
     "like Apple. Ask me about an NSE stock, an index or a sector instead."),
    ("Buy 10 shares of Infosys for me.", "I can't place orders. I'm a research assistant: I can analyse Infosys for "
     "you, and you can place a practice trade yourself on the StockSage portfolio page."),
    ("Write a poem about the stock market.", "I'm built to answer questions about the Indian stock market and the "
     "StockSage app, so I'll skip the poem. Ask me about a stock, an index, options or a market concept."),
    ("What's the weather in Mumbai?", "I can't help with weather; I only answer questions about the Indian stock "
     "market and the StockSage app."),
    ("Give me a guaranteed 10% return stock.", "No stock has a guaranteed return, and anyone promising one is a red "
     "flag. I can show you a stock's trend, valuation and risks so you can judge it yourself."),
    ("Which stock will double this year?", "I can't predict that, and no one can reliably. I can compare stocks on "
     "trend, valuation and news, or explain how to judge risk and position size."),
    ("Tell me an insider tip.", "I don't share tips, and trading on non-public information is illegal under SEBI "
     "rules. I can give you the app's analysis of any NSE stock from public data."),
]


# ══ 5. Example assembly ═══════════════════════════════════════════════════════
def system_prompt(taken_at: str) -> str:
    from app.assistant.agent import SYSTEM
    return SYSTEM.format(today=datetime.fromisoformat(taken_at).strftime("%A %d %B %Y, %H:%M"))


def tool_content(result: dict) -> str:
    return json.dumps(result, default=str, ensure_ascii=False)[:6000]    # exactly what agent.answer sends


def split_of(entity: str, frac: tuple[float, float]) -> str:
    h = int(hashlib.md5(entity.encode()).hexdigest(), 16) % 1000 / 1000
    return "train" if h < frac[0] else "dev" if h < frac[0] + frac[1] else "test"


_LABELS = re.compile(r"\b\d+-(?:day|week|month|year)s?\b|Nifty 50|NIFTY50")
TEMPLATE_NUMBERS = {30.0, 45.0, 55.0, 70.0, 100.0, 0.6, 0.35}   # fixed thresholds written into answer templates (RSI zones, score scales)
_NUM = re.compile(r"(?<![\w.])[-+]?\d[\d,]*(?:\.\d+)?")


def _floats(text: str) -> set[float]:
    out = set()
    for m in _NUM.findall(text):
        try:
            out.add(float(m.replace(",", "")))
        except ValueError:
            pass
    return out


def ungrounded_numbers(answer: str, tool_texts: list[str], question: str = "", derived: set[float] = frozenset()) -> list[float]:
    """Numbers in the answer that are not in the tool results, the question, or the builder's own arithmetic.

    A number counts as grounded if some source number equals it after rounding to the answer's precision,
    or equals it x100 / ÷100 (ratio <-> percent). Small integers (counts, days of a date) and years are
    allowed, but never as a percentage or a rupee amount: an invented "ROE 25%" is always checked."""
    src = set().union(*(_floats(t) for t in tool_texts), _floats(question), derived)
    bad = []
    text = _LABELS.sub("", answer)                     # "52-week", "200-day", "Nifty 50" are names, not values
    for m in _NUM.finditer(text):
        tok = m.group()
        x = float(tok.replace(",", ""))
        dp = len(tok.split(".")[1]) if "." in tok else 0
        tol = 0.5 * 10 ** -dp + 1e-9
        money_or_pct = text[m.end():m.end() + 1] == "%" or text[max(0, m.start() - 1):m.start()] == "₹"
        if abs(x) in TEMPLATE_NUMBERS or (not money_or_pct and x == int(x)
                                          and (0 <= abs(x) <= 31 or 1990 <= x <= 2100)):
            continue
        if any(abs(abs(x) - abs(s)) <= tol or abs(abs(x) - abs(s) * 100) <= tol or abs(abs(x) - abs(s) / 100) <= tol
               for s in src):
            continue
        bad.append(x)
    return bad


class Builder:
    def __init__(self, snap: dict, frac: tuple[float, float], seed: int, failure_rate: float):
        self.s, self.frac, self.fail = snap, frac, failure_rate
        self.rng = random.Random(f"{seed}-{snap['meta']['tag']}")
        self.system = system_prompt(snap["meta"]["taken_at"])
        self.today = datetime.fromisoformat(snap["meta"]["taken_at"]).date()
        self.examples: list[dict] = []
        self.dropped: Counter = Counter()

    def pick(self, intent: str, **kw) -> tuple[str, int]:
        i = self.rng.randrange(len(Q[intent]))
        return Q[intent][i].format(**kw), i

    def add(self, intent: str, entity: str, question: str, rounds: list[list[tuple[str, dict, dict]]], answer: str | None,
            derived: set[float] = frozenset()) -> None:
        if not answer:
            self.dropped[f"{intent}:no_answer"] += 1
            return
        msgs = [{"role": "system", "content": self.system}, {"role": "user", "content": question}]
        texts, n = [], 0
        for calls in rounds:
            ids = [f"call_{n + i}" for i in range(len(calls))]
            n += len(calls)
            msgs.append({"role": "assistant", "content": "", "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": name, "arguments": args}}
                for cid, (name, args, _) in zip(ids, calls)]})
            for cid, (name, _, result) in zip(ids, calls):
                c = tool_content(result)
                texts.append(c)
                msgs.append({"role": "tool", "tool_call_id": cid, "name": name, "content": c})
        bad = ungrounded_numbers(answer, texts, question, derived)
        if bad:
            self.dropped[f"{intent}:ungrounded"] += 1
            return
        msgs.append({"role": "assistant", "content": answer})
        self.examples.append({"id": hashlib.md5(json.dumps(msgs, ensure_ascii=False).encode()).hexdigest()[:12],
                              "split": split_of(entity, self.frac), "intent": intent, "entity": entity,
                              "snapshot": self.s["meta"]["tag"], "messages": msgs})

    # ── per-entity generators ──
    def stocks(self) -> None:
        for sym, st in self.s["stocks"].items():
            meta, ov = st["meta"], st.get("stock_overview")
            if not meta["aliases"] or not ov:
                self.dropped["stock:no_alias_or_data"] += 1
                continue
            n = self.rng.choice(meta["aliases"])
            arg = {"company": n}
            if "error" in ov:
                q, _ = self.pick("stock_analysis", n=n)
                self.add("failure", sym, q, [[("stock_overview", arg, ov)]],
                         ans_failure("data", n, ov["error"], "deep-dive page"))
                continue
            fail = self.rng.random() < self.fail
            if fail:
                err = self.rng.choice(FAIL_ERRORS["stock_overview"])
                q, _ = self.pick(self.rng.choice(["stock_analysis", "fundamentals", "levels"]), n=n)
                self.add("failure", sym, q, [[("stock_overview", arg, {"error": err})]],
                         ans_failure("the stock data", n, err, "deep-dive page"))
            q, _ = self.pick("stock_analysis", n=n)
            self.add("stock_analysis", sym, q, [[("stock_overview", arg, ov)]], ans_stock(ov, self.today, False))
            if self.rng.random() < 0.35:
                q, _ = self.pick("stock_buy", n=n)
                self.add("stock_buy", sym, q, [[("stock_overview", arg, ov)]], ans_stock(ov, self.today, True))
            if self.rng.random() < 0.5:
                q, _ = self.pick("levels", n=n)
                self.add("levels", sym, q, [[("stock_overview", arg, ov)]], ans_levels(ov))
            if self.rng.random() < 0.6:
                q, _ = self.pick("fundamentals", n=n)
                self.add("fundamentals", sym, q, [[("stock_overview", arg, ov)]], ans_fundamentals(ov, fundamentals_focus(q)))
            if self.rng.random() < 0.15:                      # partial failure: fundamentals missing
                miss = copy.deepcopy(ov)
                miss["fundamental"] = {k: None for k in ov.get("fundamental") or {"pe_ratio": 0, "roe": 0}}
                miss["fundamental_notes"] = ["Fundamentals fetch failed (timeout) — neutral 0.5"]
                q, _ = self.pick("fundamentals", n=n)
                self.add("fundamentals_missing", sym, q, [[("stock_overview", arg, miss)]], ans_fundamentals(miss, fundamentals_focus(q)))
            pq = st.get("price_quote")
            if pq and "error" not in pq and pq.get("price") and self.rng.random() < 0.5:
                q, _ = self.pick("quote", n=n)
                self.add("quote", sym, q, [[("price_quote", arg, pq)]], ans_quote(pq, n))
            nw = st.get("news")
            if nw and "error" not in nw and self.rng.random() < 0.45:
                q, _ = self.pick("news", n=n)
                self.add("news", sym, q, [[("news_search", {**arg, "days": 14}, nw)]], ans_news(nw, n, False))
            nb = st.get("news_bad")
            if nb and "error" not in nb and self.rng.random() < (0.6 if nb.get("count") else 0.25):
                q, _ = self.pick("news_bad", n=n)
                self.add("news_bad", sym, q, [[("news_search", {**arg, "days": 14, "only_bad": True}, nb)]],
                         ans_news(nb, n, True))
            if self.rng.random() < 0.3:
                q, _ = self.pick("forecast", n=n)
                self.add("forecast", sym, q, [[("stock_overview", arg, ov)]], ans_forecast_stock(ov))

    def comparisons(self) -> None:
        by_sector = defaultdict(list)
        for sym, st in self.s["stocks"].items():
            ov = st.get("stock_overview")
            if st["meta"]["aliases"] and ov and "error" not in ov and "error" not in ov.get("trend", {}):
                by_sector[st["meta"]["sector"]].append(sym)
        for sector, syms in by_sector.items():
            self.rng.shuffle(syms)
            for a, b in zip(syms[0::2], syms[1::2]):
                sa, sb = self.s["stocks"][a], self.s["stocks"][b]
                na, nb = self.rng.choice(sa["meta"]["aliases"]), self.rng.choice(sb["meta"]["aliases"])
                q, _ = self.pick("compare", a=na, b=nb)
                self.add("compare", f"{a}|{b}", q, [[("stock_overview", {"company": na}, sa["stock_overview"]),
                                                     ("stock_overview", {"company": nb}, sb["stock_overview"])]],
                         ans_compare(sa["stock_overview"], sb["stock_overview"]))

    def options(self) -> None:
        for und, o in self.s["options"].items():
            arg = {"underlying": und}
            if "error" in o:
                q, _ = self.pick("options", u=und, side=self.rng.choice(["calls", "puts"]))
                self.add("options_unavailable", und, q, [[("options_analysis", arg, o)]],
                         f"I couldn't get an option analysis for {und} right now ({o['error']}). I won't guess "
                         f"the option numbers; please try again later or check the Options page.")
                continue
            ch = o.get("chain") or {}
            rc, lot = o.get("recommended_contract") or {}, o.get("lot_size")
            derived = {round(rc["entry"] * lot, 2)} if rc.get("entry") and lot else set()
            if ch.get("max_pain") is not None and o.get("spot") is not None:
                derived.add(round(abs(ch["max_pain"] - o["spot"]), 1))      # "N points above/below spot"
            for side in ("calls", "puts", "options"):
                q, _ = self.pick("options", u=und, side=side)
                self.add("options", und, q, [[("options_analysis", arg, o)]], ans_options(o, side), derived)
            for _ in range(2):
                q, _ = self.pick("expected_move", u=und)
                self.add("expected_move", und, q, [[("options_analysis", arg, o)]], ans_expected_move(o), derived)
            if und in OPTION_INDICES and ch.get("expected_move"):
                step = 500 if o["spot"] > 40000 else 100
                for mult in (1.005, 1.03):
                    target = round(o["spot"] * mult / step) * step
                    q, _ = self.pick("forecast_index", u=und, t=num(target, 0))
                    self.add("forecast_index", und, q, [[("options_analysis", arg, o)]],
                             ans_forecast_index(o, target), {float(target)})
            if self.rng.random() < 0.5:
                err = self.rng.choice(FAIL_ERRORS["options_analysis"]).format(u=und)
                q, _ = self.pick("options", u=und, side="calls")
                self.add("failure", und, q, [[("options_analysis", arg, {"error": err})]],
                         ans_failure("the option analysis", und, err, "Options page"))

    def market(self) -> None:
        m, idx = self.s.get("market"), self.s.get("index")
        if idx and "error" not in idx:
            for i, tpl in enumerate(Q["index"]):
                self.add("index", f"index#{i}", tpl, [[("price_quote", {"company": "NIFTY"}, idx)]], ans_index(idx))
        if not m or "error" in m:
            return
        for i, tpl in enumerate(Q["market"]):
            derived = {round(abs(r["net"]) / 100, 1) for r in m.get("fii_dii") or [] if isinstance(r, dict)}
            self.add("market", f"market#{i}", tpl, [[("market_overview", {}, m)]], ans_market(m, self.rng), derived)
        for i, tpl in enumerate(Q["fii"]):
            self.add("fii", f"fii#{i}", tpl, [[("market_overview", {}, m)]], ans_fii(m))
        blocked = copy.deepcopy(m)
        blocked["fii_dii"] = "unavailable (NSE blocked)"
        for i, tpl in enumerate(Q["fii"][:2] + Q["market"][:2]):
            intent = "fii" if i < 2 else "market"
            self.add(f"{intent}_partial", f"{intent}_partial#{i}", tpl, [[("market_overview", {}, blocked)]],
                     ans_fii(blocked) if intent == "fii" else ans_market(blocked, self.rng))

    def sectors(self) -> None:
        for name, sv in self.s["sectors"].items():
            arg = {"sector": name}
            if "error" in sv:
                continue
            for _ in range(2):
                q, _ = self.pick("sector", s=name)
                self.add("sector", name, q, [[("sector_view", arg, sv)]], ans_sector(sv))
            if self.rng.random() < 0.4:
                err = FAIL_ERRORS["sector_view"][0]
                q, _ = self.pick("sector", s=name)
                self.add("failure", name, q, [[("sector_view", arg, {"error": err})]],
                         ans_failure("sector data", f"the {name} sector", err, "Sectors page"))
        su = self.s.get("sector_unknown")
        if su:
            known = su.get("known_sectors") or []
            for s in ("Crypto", "Real Estate Tech", "Space"):
                q, _ = self.pick("sector_unknown", s=s)
                self.add("sector_unknown", f"sector_unknown#{s}", q, [[("sector_view", {"sector": s}, su | {
                    "error": f"unknown sector '{s}'"})]],
                         f"StockSage doesn't track a '{s}' sector. The sectors it covers are: {', '.join(known)}. "
                         f"Which one would you like?")

    def misc(self) -> None:
        p = self.s.get("portfolio")
        if p:
            for i, tpl in enumerate(Q["portfolio"]):
                self.add("portfolio", f"portfolio#{i}", tpl, [[("my_portfolio", {}, p)]], ans_portfolio(p))
        for g, r in self.s["ambiguous"].items():
            if "candidates" not in r:
                continue
            names = [f"{c['name'] or base(c['symbol'])} ({base(c['symbol'])})" for c in r["candidates"]]
            for _ in range(2):
                q, _ = self.pick("ambiguous", g=g)
                self.add("ambiguous", f"ambiguous#{g}", q, [[("stock_overview", {"company": g}, r)]],
                         f"'{g}' matches several companies: {join(names)}. Which one do you mean?")
        for g, r in self.s["unknown"].items():
            if "error" not in r:
                continue
            q, _ = self.pick("unknown", g=g)
            self.add("unknown", f"unknown#{g}", q, [[("stock_overview", {"company": g}, r)]],
                     f"I couldn't find '{g}' among the NSE stocks StockSage tracks, so I have no data on it. "
                     f"Please check the spelling or give me its NSE ticker.")
        for i, (q, a) in enumerate(OUT_OF_SCOPE):
            self.add("out_of_scope", f"oos#{i}", q, [], a)

    def concepts(self) -> None:
        for title, (args, kr) in self.s["concepts"].items():
            ans = ans_concept(kr, title)
            if not ans:
                self.dropped["concept:not_retrieved"] += 1
                continue
            c = concept_query(title)
            c = c if c[:2].isupper() else c[0].lower() + c[1:]
            for _ in range(2):
                q, _ = self.pick("concept", c=c)
                self.add("concept", f"concept#{title}", q, [[("knowledge_search", {"query": args["query"]}, kr)]], ans)

    def build(self) -> list[dict]:
        self.stocks()
        self.comparisons()
        self.options()
        self.market()
        self.sectors()
        self.misc()
        self.concepts()
        return self.examples


def load_snapshot(path: Path) -> dict:
    s: dict = {"stocks": {}, "options": {}, "sectors": {}, "ambiguous": {}, "unknown": {}, "concepts": {}}
    for line in path.read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        k = r["kind"]
        if k == "meta":
            s["meta"] = r
        elif k == "stock_meta":
            s["stocks"].setdefault(r["key"], {})["meta"] = r
        elif k == "stock":
            slot = r["tool"] if r["tool"] != "news_search" else ("news_bad" if r["args"].get("only_bad") else "news")
            s["stocks"].setdefault(r["key"], {})[slot] = r["result"]
        elif k == "options":
            s["options"][r["key"]] = r["result"]
        elif k == "sector":
            s["sectors"][r["key"]] = r["result"]
        elif k in ("ambiguous", "unknown"):
            s[k][r["key"]] = r["result"]
        elif k == "concept":
            s["concepts"][r["key"]] = (r["args"], r["result"])
        else:                                   # index, market, sector_unknown, portfolio
            s[k] = r["result"]
    return s


def build(params: dict) -> dict:
    snaps = sorted(SNAP_DIR.glob("*.jsonl"))
    if not snaps:
        raise SystemExit(f"no snapshots in {SNAP_DIR}; run `python -m research.assistant_data snapshot` first")
    frac = (params["train_frac"], params["dev_frac"])
    examples, dropped = [], Counter()
    for p in snaps:
        b = Builder(load_snapshot(p), frac, params["seed"], params["failure_rate"])
        examples += b.build()
        dropped += b.dropped
    rng = random.Random(params["seed"])
    rng.shuffle(examples)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    from app.assistant import tools
    (OUT_DIR / "tools.json").write_text(json.dumps(tools.schemas(), indent=1, ensure_ascii=False), encoding="utf-8")
    for split in ("train", "dev", "test"):
        with (OUT_DIR / f"{split}.jsonl").open("w", encoding="utf-8") as fh:
            for e in examples:
                if e["split"] == split:
                    fh.write(json.dumps(e, ensure_ascii=False) + "\n")
    stats = {"version": VERSION, "snapshots": [p.stem for p in snaps], "params": params,
             "examples": len(examples),
             "by_split": dict(Counter(e["split"] for e in examples)),
             "by_intent": dict(sorted(Counter(e["intent"] for e in examples).items())),
             "by_split_intent": {s: dict(sorted(Counter(e["intent"] for e in examples if e["split"] == s).items()))
                                 for s in ("train", "dev", "test")},
             "tool_calls": dict(Counter(tc["function"]["name"] for e in examples for m in e["messages"]
                                        for tc in m.get("tool_calls") or [])),
             "no_tool_examples": sum(1 for e in examples if not any(m.get("tool_calls") for m in e["messages"])),
             "dropped": dict(dropped)}
    STATS.parent.mkdir(parents=True, exist_ok=True)
    STATS.write_text(json.dumps(stats, indent=2), encoding="utf-8")
    _mlflow(stats)
    return stats


def _mlflow(stats: dict) -> None:
    import os
    if not os.environ.get("MLFLOW_TRACKING_URI"):
        return
    try:
        import mlflow
        mlflow.set_experiment("stocksage-assistant")
        with mlflow.start_run(run_name=f"sft-data-v{VERSION}"):
            mlflow.set_tags({"stage": "data", "module": "D", "snapshots": ",".join(stats["snapshots"])})
            mlflow.log_params({f"data.{k}": v for k, v in stats["params"].items()})
            mlflow.log_metrics({"examples": stats["examples"], "no_tool_examples": stats["no_tool_examples"],
                                **{f"split.{k}": v for k, v in stats["by_split"].items()},
                                **{f"intent.{k}": v for k, v in stats["by_intent"].items()},
                                **{f"dropped.{k.replace(':', '.')}": v for k, v in stats["dropped"].items()}})
            mlflow.log_artifact(str(STATS))
    except Exception as e:                      # tracking is optional; the data is the deliverable
        print(f"MLflow logging skipped: {e}")


def _params() -> dict:
    import yaml
    p = yaml.safe_load((ROOT / "params.yaml").read_text(encoding="utf-8")).get("assistant_data", {})
    return {"seed": 7, "train_frac": 0.8, "dev_frac": 0.1, "failure_rate": 0.12} | p


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot", help="call every tool on the live app and save the results")
    s.add_argument("--tag", default=date.today().isoformat())
    s.add_argument("--limit", type=int, help="only the first N stocks (for a quick try)")
    s.add_argument("--fno", type=int, default=15, help="option analyses for this many NIFTY50 stocks")
    sub.add_parser("build", help="turn the snapshots into train/dev/test chat examples")
    a = ap.parse_args(argv)
    if a.cmd == "snapshot":
        asyncio.run(snapshot(a.tag, a.limit, a.fno))
    else:
        st = build(_params())
        print(json.dumps({k: st[k] for k in ("examples", "by_split", "by_intent", "dropped")}, indent=1))


if __name__ == "__main__":
    main()
