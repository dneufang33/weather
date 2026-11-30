"""Offline-Tests für arb_scanner.py mit den Preisen aus den Screenshots vom 30.11.2026.
Run: python -m pytest tests/ -q
"""
import json, sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import arb_scanner as A

UTC = timezone.utc


# ── Mock-API: Kalshi-Bids so gesetzt, dass die Asks den Screenshot treffen ──

def k_market(ticker, sub, yes_ask, no_ask):
    return {"ticker": ticker, "yes_sub_title": sub, "status": "active",
            "close_time": "2027-02-01T05:00:00Z",
            "rules_primary": "Resolves Yes if Tesla or SpaceX officially announces a definitive, binding agreement ...",
            "_book": {"orderbook": {
                # Kalshi liefert Bids in Cent; YES-Ask = 100 - NO-Bid
                "yes": [[100 - no_ask - 3, 2000], [100 - no_ask, 400]],
                "no":  [[100 - yes_ask - 2, 3000], [100 - yes_ask, 600]],
            }}}


KALSHI_EVENT = {"event_ticker": "KXCOMPANYACTIONMERGER-27", "series_ticker": "KXCOMPANYACTIONMERGER",
                "title": "When will Tesla and SpaceX merge?", "mutually_exclusive": False,
                "markets": [
                    k_market("KXCAM-27JAN01", "Before Jan 1, 2027", 38, 64),
                    k_market("KXCAM-27JAN16", "Before Jan 16, 2027", 58, 53),
                    k_market("KXCAM-27FEB01", "Before Feb 1, 2027", 80, 23),
                ]}


def p_market(slug, title, yes_ask, no_ask):
    return {"slug": slug, "groupItemTitle": title, "question": f"Tesla and SpaceX merger officially announced by {title}?",
            "outcomes": '["Yes", "No"]', "clobTokenIds": json.dumps([slug + "-Y", slug + "-N"]),
            "active": True, "closed": False, "endDate": "2026-12-31T12:00:00Z",
            "description": "This market will resolve to Yes if ... by December 31, 2026, 11:59 PM ET.",
            "_books": {slug + "-Y": {"asks": [{"price": str(yes_ask / 100 + 0.02), "size": "5000"},
                                              {"price": str(yes_ask / 100), "size": "800"}]},
                       slug + "-N": {"asks": [{"price": str(no_ask / 100 + 0.02), "size": "5000"},
                                              {"price": str(no_ask / 100), "size": "800"}]}}}


POLY_EVENT = {"slug": "tesla-and-spacex-merger-officially-announced-by", "title": "Tesla and SpaceX merger officially announced by...?",
              "negRisk": False, "markets": [
                  p_market("dec31", "December 31, 2026", 49, 55),
                  p_market("jan31", "January 31, 2027", 74, 30),
                  p_market("feb28", "February 28, 2027", 83, 20),
                  p_market("jun30", "June 30, 2027", 92, 11),
                  p_market("dec31-27", "December 31, 2027", 94, 9),
              ]}


def fake_get_json(url, params=None, retries=3):
    params = params or {}
    if url.endswith("/events/KXCOMPANYACTIONMERGER-27"):
        return {"event": KALSHI_EVENT}
    if "/markets/" in url and url.endswith("/orderbook"):
        t = url.split("/markets/")[1].split("/")[0]
        return next(m["_book"] for m in KALSHI_EVENT["markets"] if m["ticker"] == t)
    if url.endswith("/events") and params.get("slug") == POLY_EVENT["slug"]:
        return [POLY_EVENT]
    if url.endswith("/book"):
        tok = params["token_id"]
        for m in POLY_EVENT["markets"]:
            if tok in m["_books"]:
                return m["_books"][tok]
    return None


def cfg():
    return json.loads((Path(A.__file__).parent / "arb_config.json").read_text())


# ── Tests ───────────────────────────────────────────────────────────────────

def test_deadlines_align():
    dk, _ = A.kalshi_deadline({"yes_sub_title": "Before Feb 1, 2027"})
    dp, _ = A.poly_deadline({"groupItemTitle": "January 31, 2027"})
    assert dk == dp == datetime(2027, 2, 1, 5, 0, tzinfo=UTC)   # 00:00 ET = 05:00 UTC


def test_kalshi_book_conversion():
    ya, na = A.parse_kalshi_orderbook(KALSHI_EVENT["markets"][2]["_book"])
    assert ya[0][0] == 0.80 and na[0][0] == 0.23


def test_full_scan_finds_january_lock(monkeypatch):
    monkeypatch.setattr(A, "get_json", fake_get_json)
    c = cfg()
    results, overview = A.scan(c, discover=False)
    locks = [r for r in results if r["kind"] == "lock" and r["shares"] > 0]
    assert len(locks) == 1, [A.fmt_result(r) for r in locks]
    r = locks[0]
    assert r["yes_leg"].market_id == "jan31" and r["no_leg"].market_id == "KXCAM-27FEB01"
    # 74 + 23 = 97¢; Gebühren 0.04*.74*.26 + 0.07*.23*.77 ≈ 2.0¢ -> ~1¢ Edge vor Funding
    assert abs(r["top_edge"] - (1 - 0.97 - 0.04 * .74 * .26 - 0.07 * .23 * .77)) < 1e-9
    # nur das Top-Level (400 Kalshi-NO) ist ausreichend profitabel; Level 2 hat <0.5¢ Edge
    assert r["shares"] == 400
    print("\n" + A.fmt_result(r))


def test_soft_combo_reported_not_alerted(monkeypatch):
    monkeypatch.setattr(A, "get_json", fake_get_json)
    c = cfg()
    results, _ = A.scan(c, discover=False)
    soft = [r for r in results if r["kind"] == "soft" and r["yes_leg"].market_id == "KXCAM-27JAN01"
            and r["no_leg"].market_id == "dec31"]
    assert soft and soft[0]["top_edge"] > 0.04
    assert not A.is_alert(soft[0], c["thresholds"])


def test_no_false_lock_when_kalshi_deadline_later():
    k = A.Contract("kalshi", "k", "K", "K", A.et_midnight(datetime(2027, 1, 16).date()))
    p = A.Contract("poly", "p", "P", "P", A.et_midnight(datetime(2027, 1, 1).date()))
    assert not A.implies(k, p, "kalshi_implies_poly")


def test_ladder_lock_within_venue():
    early = A.Contract("poly", "g", "a", "a", A.et_midnight(datetime(2027, 1, 1).date()),
                       yes_asks=[(0.30, 100)], no_asks=[(0.60, 100)], fee_rate=0.0)
    late = A.Contract("poly", "g", "b", "b", A.et_midnight(datetime(2027, 3, 1).date()),
                      yes_asks=[(0.35, 100)], no_asks=[(0.70, 100)], fee_rate=0.0)
    res = A.evaluate([early, late], None, cfg(), "test")
    lock = [r for r in res if r["shares"]]
    assert len(lock) == 1 and lock[0]["yes_leg"] is late and abs(lock[0]["top_edge"] - 0.05) < 1e-9
