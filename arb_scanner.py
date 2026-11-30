"""
arb_scanner.py — Kalshi <-> Polymarket "Lock"-Arbitrage-Scanner
================================================================
Sucht Kombinationen aus zwei Binär-Kontrakten, die zusammen IMMER mindestens
$1 auszahlen, aber weniger als $1 (inkl. Gebühren) kosten.

Grundidee (Teilmengen-Lock):
  Wenn Ereignis A logisch in Ereignis B enthalten ist (A => B), dann zahlt
  "B YES + A NO" in jedem Szenario >= $1:
      A tritt ein          -> B YES zahlt $1
      B ja, A nein         -> beide zahlen ($2)
      B nein (=> A nein)   -> A NO zahlt $1
  Kostet das Paar < $1, ist der Rest (fast) risikoloser Gewinn.

Woher kommen Teilmengen?
  1. Datums-Leitern innerhalb eines Marktes ("by Jan 31" => "by Feb 28").
  2. Venue-übergreifend, wenn ein Venue strenger formuliert ist. Beispiel
     Tesla/SpaceX: Kalshi verlangt eine *bindende* Vereinbarung, Polymarket
     nur eine *offizielle Ankündigung*  ->  Kalshi(d1) => Polymarket(d2), d1 <= d2.

Zusätzlich "weiche" Kombinationen (Polymarket-NO + Kalshi-YES): zahlen $1,
außer es kommt nur eine unverbindliche Ankündigung. Das ist eine Wette auf
dieses Restszenario und wird nur informativ gemeldet.

Usage:
  python arb_scanner.py                 # ein Scan, Alerts per E-Mail (falls SMTP gesetzt)
  python arb_scanner.py --digest        # kompletter Statusbericht (Cut-offs, Tiefe) per E-Mail
  python arb_scanner.py --dry-run       # nichts senden, nur ausgeben
  python arb_scanner.py --no-discover   # nur konfigurierte Paare, keine Leiter-Suche

Umgebungsvariablen (GitHub Secrets):
  SMTP_USER, SMTP_PASS   Gmail-Adresse + App-Passwort (nicht das normale Passwort)
  SMTP_HOST, SMTP_PORT   optional, Default smtp.gmail.com:465
  ALERT_EMAIL_TO         Empfänger (Default: SMTP_USER)
"""

import re, sys, json, math, time, argparse, os, smtplib, ssl
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

# ── endpoints ────────────────────────────────────────────────────────────────

KALSHI_API   = "https://api.elections.kalshi.com/trade-api/v2"
GAMMA_API    = "https://gamma-api.polymarket.com"
CLOB_API     = "https://clob.polymarket.com"

ET  = ZoneInfo("America/New_York")
UTC = timezone.utc

HERE        = Path(__file__).resolve().parent
CONFIG_FILE = HERE / "arb_config.json"
STATE_FILE  = HERE / "arb_state.json"
LOG_FILE    = HERE / "arb_opportunities.jsonl"

DEADLINE_TOLERANCE = timedelta(minutes=1)   # 23:59 ET vs. 00:00 ET gilt als gleich

# ── data model ───────────────────────────────────────────────────────────────


@dataclass
class Contract:
    venue: str                 # "kalshi" | "poly"
    group: str                 # Event-ID (gleiche group = gleiche Regeln)
    market_id: str
    label: str
    deadline: datetime | None  # exklusive Obergrenze in UTC
    yes_asks: list = field(default_factory=list)   # [(preis, menge)] aufsteigend
    no_asks: list = field(default_factory=list)
    fee_rate: float = 0.0      # fee/share = fee_rate * p * (1-p)
    rules: str = ""
    close_raw: str = ""
    url: str = ""
    deadline_note: str = ""


# ── http ─────────────────────────────────────────────────────────────────────

_session = requests.Session()
_session.headers["User-Agent"] = "arb-scanner/1.0"


def get_json(url, params=None, retries=3):
    for attempt in range(retries):
        try:
            r = _session.get(url, params=params, timeout=20)
            if r.status_code == 429:
                time.sleep(2 + 2 * attempt)
                continue
            r.raise_for_status()
            return r.json()
        except Exception as e:
            if attempt == retries - 1:
                print(f"  [http] {url} -> {e}", flush=True)
                return None
            time.sleep(1 + attempt)
    return None


# ── date parsing ─────────────────────────────────────────────────────────────

_MONTHS = ("jan feb mar apr may jun jul aug sep oct nov dec").split()
DATE_RE = re.compile(
    r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})",
    re.I)


def parse_date(text):
    """Erstes 'Month D, YYYY' im Text -> date oder None."""
    if not text:
        return None
    m = DATE_RE.search(text)
    if not m:
        return None
    mon = _MONTHS.index(m.group(1)[:3].lower()) + 1
    try:
        return datetime(int(m.group(3)), mon, int(m.group(2))).date()
    except ValueError:
        return None


def et_midnight(d):
    return datetime(d.year, d.month, d.day, tzinfo=ET).astimezone(UTC)


def kalshi_deadline(market):
    """'Before Feb 1, 2027' -> 1.2.2027 00:00 ET (exklusiv)."""
    for key in ("yes_sub_title", "subtitle", "title"):
        txt = market.get(key) or ""
        m = re.search(r"before\s+(.+)", txt, re.I)
        if m:
            d = parse_date(m.group(1))
            if d:
                return et_midnight(d), f"'{txt.strip()}' -> vor {d:%d.%m.%Y} 00:00 ET"
    return None, "kein 'Before <Datum>' im Titel"


def poly_deadline(market):
    """'December 31, 2026' -> 31.12.2026 23:59:59 ET, als exklusive Grenze 1.1. 00:00 ET."""
    txt = market.get("groupItemTitle") or market.get("question") or ""
    d = parse_date(txt)
    if not d:
        return None, "kein Datum im Titel"
    rules = market.get("description") or ""
    tm = re.search(r"(\d{1,2}:\d{2}\s*[AP]M\s*E[SD]?T)", rules, re.I)
    note = f"'{txt.strip()}' -> bis {d:%d.%m.%Y} {tm.group(1) if tm else '23:59 ET (angenommen)'}"
    return et_midnight(d + timedelta(days=1)), note


# ── orderbooks ───────────────────────────────────────────────────────────────


def _levels(arr, in_cents):
    out = []
    for lvl in arr or []:
        if isinstance(lvl, dict):
            p, q = lvl.get("price"), lvl.get("size") or lvl.get("quantity")
        else:
            p, q = lvl[0], lvl[1]
        p, q = float(p), float(q)
        if in_cents:
            p /= 100.0
        if q > 0 and 0 < p < 1:
            out.append((round(p, 4), q))
    return out


def parse_kalshi_orderbook(js):
    """Kalshi liefert nur Bids. YES-Ask = 1 - NO-Bid und umgekehrt."""
    js = js or {}
    yes_bids = no_bids = []
    for container in (js.get("orderbook_fp"), js.get("orderbook")):
        if not container:
            continue
        if container.get("yes_dollars") or container.get("no_dollars"):
            yes_bids = _levels(container.get("yes_dollars"), False)
            no_bids = _levels(container.get("no_dollars"), False)
            break
        if container.get("yes") or container.get("no"):
            yes_bids = _levels(container.get("yes"), True)
            no_bids = _levels(container.get("no"), True)
            break
    yes_asks = sorted((round(1 - p, 4), q) for p, q in no_bids)
    no_asks = sorted((round(1 - p, 4), q) for p, q in yes_bids)
    return yes_asks, no_asks


def parse_poly_book(js):
    return sorted(_levels((js or {}).get("asks"), False))


# ── fees ─────────────────────────────────────────────────────────────────────


def fee_per_share(rate, p):
    return rate * p * (1 - p)


def leg_fee_total(contract, fills):
    raw = sum(q * fee_per_share(contract.fee_rate, p) for p, q in fills)
    if contract.venue == "kalshi":
        return math.ceil(raw * 100 - 1e-9) / 100.0   # Kalshi rundet pro Order auf den Cent
    return raw


# ── lock math ────────────────────────────────────────────────────────────────


def walk_lock(buy_yes: Contract, buy_no: Contract, min_edge, max_cost=None):
    """Kauft buy_yes.YES + buy_no.NO Stück für Stück, solange der Netto-Edge pro
    Paar (1 - Preise - Gebühren) >= min_edge ist. Gibt Größe und P&L zurück."""
    A = [list(x) for x in buy_yes.yes_asks]
    B = [list(x) for x in buy_no.no_asks]
    top = None
    if A and B:
        pa, pb = A[0][0], B[0][0]
        top = 1 - pa - pb - fee_per_share(buy_yes.fee_rate, pa) - fee_per_share(buy_no.fee_rate, pb)
    fills_a, fills_b = [], []
    shares = cost = 0.0
    i = j = 0
    while i < len(A) and j < len(B):
        pa, qa = A[i]
        pb, qb = B[j]
        unit = pa + pb + fee_per_share(buy_yes.fee_rate, pa) + fee_per_share(buy_no.fee_rate, pb)
        if 1 - unit < min_edge:
            break
        n = min(qa, qb)
        if max_cost is not None:
            room = (max_cost - cost) / (pa + pb)
            if room <= 0:
                break
            n = min(n, math.floor(room))
            if n <= 0:
                break
        fills_a.append((pa, n)); fills_b.append((pb, n))
        shares += n
        cost += n * (pa + pb)
        A[i][1] -= n; B[j][1] -= n
        if A[i][1] <= 1e-9: i += 1
        if B[j][1] <= 1e-9: j += 1
    fees = leg_fee_total(buy_yes, fills_a) + leg_fee_total(buy_no, fills_b)
    profit = shares - cost - fees
    return {
        "top_edge": top,
        "top_prices": (A[0][0] if buy_yes.yes_asks else None,
                       B[0][0] if buy_no.no_asks else None) if top is not None else None,
        "shares": shares, "cost": cost, "fees": fees, "profit": profit,
        "ret": profit / (cost + fees) if shares else 0.0,
        "worst_fill": (fills_a[-1][0], fills_b[-1][0]) if fills_a else None,
    }


def implies(a: Contract, b: Contract, cross_relation):
    """True, wenn Ereignis a logisch Ereignis b impliziert."""
    if a.deadline is None or b.deadline is None:
        return False
    if a.deadline > b.deadline + DEADLINE_TOLERANCE:
        return False
    if a.group == b.group:
        return a.market_id != b.market_id
    if cross_relation == "kalshi_implies_poly":
        return a.venue == "kalshi" and b.venue == "poly"
    if cross_relation == "poly_implies_kalshi":
        return a.venue == "poly" and b.venue == "kalshi"
    if cross_relation == "equivalent":
        return True
    return False


def evaluate(contracts, cross_relation, cfg, pair_name):
    """Alle Lock- und weichen Kombinationen einer Kontraktgruppe bewerten."""
    th, costs = cfg["thresholds"], cfg["costs"]
    now = datetime.now(UTC)
    results = []
    for a in contracts:          # a => b : kaufe b.YES + a.NO
        for b in contracts:
            if a is b:
                continue
            kind = None
            if implies(a, b, cross_relation):
                kind = "lock"
            elif (a.venue != b.venue and cross_relation == "kalshi_implies_poly"
                  and a.venue == "poly" and b.venue == "kalshi"
                  and a.deadline and b.deadline and a.deadline <= b.deadline + DEADLINE_TOLERANCE):
                kind = "soft"   # zahlt $1 außer bei unverbindlicher Ankündigung
            if not kind:
                continue
            min_edge = th["min_edge_per_share"] if kind == "lock" else th["soft_min_edge"]
            w = walk_lock(b, a, min_edge, costs.get("max_position_usd"))
            end = max(a.deadline, b.deadline) + timedelta(days=costs["resolution_lag_days"])
            days = max((end - now).total_seconds() / 86400, 1)
            # FX/USDC-Onramp etc. als Prozent des eingesetzten Kapitals + Fixkosten
            funding = costs.get("funding_cost_pct", 0) * w["cost"]
            profit = w["profit"] - funding - (costs["fixed_costs_usd"] if w["shares"] else 0)
            ret = profit / (w["cost"] + w["fees"]) if w["shares"] else 0.0
            results.append({
                "pair": pair_name, "kind": kind,
                "key": f"{kind}|{b.venue}:{b.market_id}:YES|{a.venue}:{a.market_id}:NO",
                "yes_leg": b, "no_leg": a, "days": days,
                "shares": w["shares"], "cost": w["cost"], "fees": w["fees"],
                "profit": profit, "ret": ret, "ann": ret * 365 / days,
                "top_edge": w["top_edge"], "top_prices": w["top_prices"],
                "worst_fill": w["worst_fill"],
            })
    return results


def is_alert(r, th):
    if r["shares"] <= 0:
        return False
    if r["kind"] == "soft":
        return r["top_edge"] is not None and r["top_edge"] >= th["soft_min_edge"] and th.get("alert_soft", False)
    return (r["ret"] >= th["min_net_return"] and r["profit"] >= th["min_profit_usd"]
            and r["ann"] >= th["min_annualized"])


# ── Kalshi ───────────────────────────────────────────────────────────────────


def kalshi_event(event_ticker=None, series=None, keywords=()):
    ev = None
    if event_ticker:
        js = get_json(f"{KALSHI_API}/events/{event_ticker}", {"with_nested_markets": "true"})
        ev = (js or {}).get("event")
        if ev and js.get("markets") and not ev.get("markets"):
            ev["markets"] = js["markets"]
    if not ev and series:
        js = get_json(f"{KALSHI_API}/events", {"series_ticker": series, "status": "open",
                                               "with_nested_markets": "true", "limit": 200})
        for e in (js or {}).get("events", []):
            title = (e.get("title") or "").lower()
            if all(k.lower() in title for k in keywords):
                ev = e
                break
    return ev


def kalshi_contracts(ev, fee_rate, fetch_books=True):
    out = []
    now = datetime.now(UTC)
    for m in ev.get("markets") or []:
        if (m.get("status") or "").lower() not in ("active", "open", "initialized", ""):
            continue
        dl, note = kalshi_deadline(m)
        if dl is None or dl <= now:
            continue
        c = Contract(
            venue="kalshi", group=f"kalshi:{ev.get('event_ticker')}", market_id=m["ticker"],
            label=f"Kalshi {m.get('yes_sub_title') or m.get('title')}", deadline=dl,
            fee_rate=fee_rate, rules=(m.get("rules_primary") or "")[:600],
            close_raw=m.get("close_time") or m.get("expiration_time") or "",
            url=f"https://kalshi.com/markets/{(ev.get('series_ticker') or '').lower()}",
            deadline_note=note)
        if fetch_books:
            ob = get_json(f"{KALSHI_API}/markets/{m['ticker']}/orderbook", {"depth": 50})
            c.yes_asks, c.no_asks = parse_kalshi_orderbook(ob)
        else:
            c.yes_asks, c.no_asks = kalshi_top_of_book(m)
        out.append(c)
    return out


def _px(m, cents_key, dollars_key):
    if m.get(dollars_key) not in (None, ""):
        return float(m[dollars_key])
    if m.get(cents_key) not in (None, ""):
        return float(m[cents_key]) / 100.0
    return None


def kalshi_top_of_book(m):
    ya, na = _px(m, "yes_ask", "yes_ask_dollars"), _px(m, "no_ask", "no_ask_dollars")
    return ([(ya, 1)] if ya and 0 < ya < 1 else []), ([(na, 1)] if na and 0 < na < 1 else [])


# ── Polymarket ───────────────────────────────────────────────────────────────


def _jl(v):
    if isinstance(v, list):
        return v
    try:
        return json.loads(v or "[]")
    except Exception:
        return []


def poly_event(slug=None, keywords=()):
    if slug:
        js = get_json(f"{GAMMA_API}/events", {"slug": slug})
        if js:
            return js[0] if isinstance(js, list) else js
    if keywords:
        js = get_json(f"{GAMMA_API}/public-search", {"q": " ".join(keywords), "limit_per_type": 20})
        for e in (js or {}).get("events", []) or []:
            title = (e.get("title") or "").lower()
            if all(k.lower() in title for k in keywords) and not e.get("closed"):
                full = get_json(f"{GAMMA_API}/events", {"slug": e.get("slug")})
                return full[0] if full else e
    return None


def poly_contracts(ev, default_rate, fetch_books=True):
    out = []
    now = datetime.now(UTC)
    for m in ev.get("markets") or []:
        if m.get("closed") or m.get("active") is False:
            continue
        dl, note = poly_deadline(m)
        if dl is None or dl <= now:
            continue
        outcomes = [o.lower() for o in _jl(m.get("outcomes"))]
        tokens = _jl(m.get("clobTokenIds"))
        if len(tokens) != 2 or outcomes[:2] != ["yes", "no"]:
            continue
        rate = 0.0 if m.get("feesEnabled") is False else default_rate
        c = Contract(
            venue="poly", group=f"poly:{ev.get('slug')}", market_id=m.get("slug") or m.get("id"),
            label=f"Polymarket {m.get('groupItemTitle') or m.get('question')}", deadline=dl,
            fee_rate=rate, rules=(m.get("description") or "")[:600],
            close_raw=m.get("endDate") or "", url=f"https://polymarket.com/event/{ev.get('slug')}",
            deadline_note=note)
        if fetch_books:
            c.yes_asks = parse_poly_book(get_json(f"{CLOB_API}/book", {"token_id": tokens[0]}))
            c.no_asks = parse_poly_book(get_json(f"{CLOB_API}/book", {"token_id": tokens[1]}))
        else:
            ya = float(m["bestAsk"]) if m.get("bestAsk") else None
            yb = float(m["bestBid"]) if m.get("bestBid") else None
            c.yes_asks = [(ya, 1)] if ya and 0 < ya < 1 else []
            c.no_asks = [(round(1 - yb, 4), 1)] if yb and 0 < yb < 1 else []
        out.append(c)
    return out


# ── discovery: Datums-Leitern ohne Konfiguration ─────────────────────────────


def _prescreen(contracts, min_edge):
    """Grober Check mit Top-of-Book: gibt es überhaupt ein früheres NO + späteres YES < 1?"""
    for a in contracts:
        for b in contracts:
            if a is not b and implies(a, b, None) and a.no_asks and b.yes_asks:
                if 1 - a.no_asks[0][0] - b.yes_asks[0][0] >= min_edge:
                    return True
    return False


def discover_poly_ladders(cfg, skip_slugs):
    res = []
    rate = cfg["fees"]["poly_default_rate"]
    edge = cfg["thresholds"]["min_edge_per_share"]
    limit, offset = 100, 0
    while offset < cfg["discover"]["max_poly_events"]:
        evs = get_json(f"{GAMMA_API}/events", {"active": "true", "closed": "false", "limit": limit,
                                               "offset": offset, "order": "volume24hr",
                                               "ascending": "false"})
        if not evs:
            break
        for ev in evs:
            if ev.get("slug") in skip_slugs or ev.get("negRisk") or len(ev.get("markets") or []) < 2:
                continue
            if not any(" by " in (m.get("question") or "").lower() for m in ev["markets"]):
                continue
            cs = poly_contracts(ev, rate, fetch_books=False)
            if len(cs) >= 2 and _prescreen(cs, edge):
                cs = poly_contracts(ev, rate, fetch_books=True)
                res += evaluate(cs, None, cfg, f"[Leiter] {ev.get('title')}")
        offset += limit
    return res


def discover_kalshi_ladders(cfg, skip_events):
    res = []
    rate = cfg["fees"]["kalshi_taker"]
    edge = cfg["thresholds"]["min_edge_per_share"]
    cursor, seen = None, 0
    while seen < cfg["discover"]["max_kalshi_events"]:
        params = {"status": "open", "with_nested_markets": "true", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        js = get_json(f"{KALSHI_API}/events", params)
        if not js:
            break
        for ev in js.get("events", []):
            seen += 1
            if ev.get("event_ticker") in skip_events or ev.get("mutually_exclusive"):
                continue
            ms = ev.get("markets") or []
            if len(ms) < 2 or not any(re.search(r"before", (m.get("yes_sub_title") or m.get("title") or ""), re.I) for m in ms):
                continue
            cs = kalshi_contracts(ev, rate, fetch_books=False)
            if len(cs) >= 2 and _prescreen(cs, edge):
                cs = kalshi_contracts(ev, rate, fetch_books=True)
                res += evaluate(cs, None, cfg, f"[Leiter] {ev.get('title')}")
        cursor = js.get("cursor")
        if not cursor:
            break
    return res


# ── reporting ────────────────────────────────────────────────────────────────


def fmt_dt(dt):
    return dt.astimezone(ET).strftime("%d.%m.%Y %H:%M ET") if dt else "?"


def fmt_result(r):
    y, n = r["yes_leg"], r["no_leg"]
    tp = r["top_prices"]
    head = ("LOCK (zahlt immer >= $1)" if r["kind"] == "lock"
            else "WEICH (zahlt $1, außer bei nur unverbindlicher Ankündigung)")
    lines = [
        f"{r['pair']} — {head}",
        f"  Kaufe YES: {y.label}  (Cut-off {fmt_dt(y.deadline)}; {y.deadline_note})",
        f"  Kaufe NO:  {n.label}  (Cut-off {fmt_dt(n.deadline)}; {n.deadline_note})",
    ]
    if tp:
        lines.append(f"  Top-of-Book: {tp[0]*100:.1f}¢ + {tp[1]*100:.1f}¢ = {(tp[0]+tp[1])*100:.1f}¢, "
                     f"Netto-Edge nach Gebühren {r['top_edge']*100:+.2f}¢/Paar")
    else:
        lines.append("  Top-of-Book: kein Angebot auf mindestens einer Seite")
    if r["shares"]:
        lines.append(f"  Ausführbar bis Edge-Grenze: {r['shares']:,.0f} Paare, Kosten ${r['cost']:,.2f} "
                     f"+ Gebühren ${r['fees']:,.2f} -> Gewinn ${r['profit']:,.2f} "
                     f"({r['ret']*100:.2f} %, ~{r['ann']*100:.1f} % p.a., {r['days']:.0f} Tage gebunden)")
        if r["worst_fill"]:
            lines.append(f"  Schlechtester Fill: {r['worst_fill'][0]*100:.1f}¢ / {r['worst_fill'][1]*100:.1f}¢")
    else:
        lines.append("  Keine Menge mit ausreichendem Edge im Orderbuch.")
    return "\n".join(lines)


def describe_contract(c):
    ya = f"{c.yes_asks[0][0]*100:.1f}¢ x {sum(q for _, q in c.yes_asks):,.0f}" if c.yes_asks else "—"
    na = f"{c.no_asks[0][0]*100:.1f}¢ x {sum(q for _, q in c.no_asks):,.0f}" if c.no_asks else "—"
    return (f"  {c.label:<38} Cut-off {fmt_dt(c.deadline)} | YES-Ask {ya} | NO-Ask {na} "
            f"| Gebühr {c.fee_rate:.2f}·p(1-p)\n      Deadline-Regel: {c.deadline_note}; close_time/endDate: {c.close_raw}")


def send_email(subject, body, to_addr):
    user, pw = os.environ.get("SMTP_USER"), os.environ.get("SMTP_PASS")
    if not (user and pw):
        print("  [mail] SMTP_USER/SMTP_PASS nicht gesetzt — keine E-Mail gesendet.", flush=True)
        return False
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, to_addr
    msg.set_content(body)
    host = os.environ.get("SMTP_HOST", "smtp.gmail.com")
    port = int(os.environ.get("SMTP_PORT", "465"))
    with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context()) as s:
        s.login(user, pw)
        s.send_message(msg)
    print(f"  [mail] gesendet an {to_addr}: {subject}", flush=True)
    return True


def write_step_summary(text):
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a") as f:
            f.write("```\n" + text + "\n```\n")


# ── state ────────────────────────────────────────────────────────────────────


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def should_notify(r, state, th):
    prev = state.get(r["key"])
    if not prev:
        return True
    age_h = (time.time() - prev.get("last_alert_ts", 0)) / 3600
    improved = (r["ret"] - prev.get("ret", 0)) * 100 >= th["improve_pp"]
    return improved or age_h >= th["realert_hours"]


# ── main ─────────────────────────────────────────────────────────────────────


def scan(cfg, discover=True):
    all_results, overview = [], []
    skip_slugs, skip_events = set(), set()
    for pair in cfg["pairs"]:
        k = pair.get("kalshi", {})
        p = pair.get("polymarket", {})
        kev = kalshi_event(k.get("event_ticker"), k.get("series"), k.get("keywords", ()))
        pev = poly_event(p.get("slug"), p.get("keywords", ()))
        cs = []
        if kev:
            skip_events.add(kev.get("event_ticker"))
            cs += kalshi_contracts(kev, cfg["fees"]["kalshi_taker"])
        else:
            overview.append(f"  ! Kalshi-Event für '{pair['name']}' nicht gefunden")
        if pev:
            skip_slugs.add(pev.get("slug"))
            cs += poly_contracts(pev, cfg["fees"]["poly_default_rate"])
        else:
            overview.append(f"  ! Polymarket-Event für '{pair['name']}' nicht gefunden")
        overview.append(f"{pair['name']}  (Kalshi: {kev.get('event_ticker') if kev else '—'}, "
                        f"Polymarket: {pev.get('slug') if pev else '—'})")
        for c in sorted(cs, key=lambda c: (c.deadline, c.venue)):
            overview.append(describe_contract(c))
        all_results += evaluate(cs, pair.get("relation"), cfg, pair["name"])
    if discover:
        if cfg["discover"].get("polymarket_ladders"):
            all_results += discover_poly_ladders(cfg, skip_slugs)
        if cfg["discover"].get("kalshi_ladders"):
            all_results += discover_kalshi_ladders(cfg, skip_events)
    return all_results, overview


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--digest", action="store_true", help="vollständigen Statusbericht senden")
    ap.add_argument("--dry-run", action="store_true", help="keine E-Mails, kein State-Update")
    ap.add_argument("--no-discover", action="store_true", help="keine automatische Leiter-Suche")
    args = ap.parse_args()

    cfg = load_json(CONFIG_FILE, None)
    if not cfg:
        sys.exit(f"Config fehlt: {CONFIG_FILE}")
    th = cfg["thresholds"]
    # Empfänger bewusst NICHT im (öffentlichen) Repo: Secret ALERT_EMAIL_TO, sonst an SMTP_USER selbst
    to_addr = (os.environ.get("ALERT_EMAIL_TO") or cfg.get("alert_email_to")
               or os.environ.get("SMTP_USER") or "")
    state = load_json(STATE_FILE, {})

    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    print(f"=== arb_scanner {stamp} ===", flush=True)
    results, overview = scan(cfg, discover=not args.no_discover)

    alerts = [r for r in results if is_alert(r, th)]
    alerts.sort(key=lambda r: -r["profit"])
    new_alerts = [r for r in alerts if should_notify(r, state, th)]

    best = sorted([r for r in results if r["top_edge"] is not None],
                  key=lambda r: -r["top_edge"])[:8]
    report = "\n".join(
        [f"Scan {stamp}", "", "== Konfigurierte Märkte (Cut-offs & Tiefe) =="] + overview +
        ["", f"== Ausführbare Locks über Schwelle: {len(alerts)} =="] +
        [fmt_result(r) + "\n" for r in alerts] +
        ["== Beste Kombinationen (auch unter Schwelle) =="] +
        [fmt_result(r) + "\n" for r in best])
    print(report, flush=True)
    write_step_summary(report)

    if args.dry_run:
        return

    footer = ("\n\n—\nHinweise: Gebühren = Taker-Gebühren laut Kalshi/Polymarket-Formel, ohne FX/USDC-Onramp "
              "(siehe costs.fixed_costs_usd). Prüfe vor jeder Ausführung die Regeln beider Märkte "
              "und die Compliance-Freigabe. Automatischer Scan, keine Anlageberatung.")
    if new_alerts:
        top = new_alerts[0]
        subj = (f"[Arb] {top['pair']}: {top['ret']*100:.1f} % netto, "
                f"${top['profit']:,.0f} Gewinn bei ${top['cost']:,.0f}")
        body = "\n\n".join(fmt_result(r) for r in new_alerts) + "\n\n" + "\n".join(overview) + footer
        try:
            send_email(subj, body, to_addr)
        except Exception as e:
            print(f"  [mail] Fehler: {e}", flush=True)
        for r in new_alerts:
            state[r["key"]] = {"last_alert_ts": time.time(), "ret": r["ret"], "profit": r["profit"]}
            with open(LOG_FILE, "a") as f:
                f.write(json.dumps({"ts": stamp, "pair": r["pair"], "kind": r["kind"],
                                    "yes": r["yes_leg"].market_id, "no": r["no_leg"].market_id,
                                    "shares": r["shares"], "cost": r["cost"], "fees": r["fees"],
                                    "profit": r["profit"], "ret": r["ret"]}) + "\n")
    if args.digest:
        try:
            send_email(f"[Arb] Tagesbericht {stamp} — {len(alerts)} Locks über Schwelle",
                       report + footer, to_addr)
        except Exception as e:
            print(f"  [mail] Fehler: {e}", flush=True)

    # abgelaufene Einträge aufräumen
    live = {r["key"] for r in alerts}
    state = {k: v for k, v in state.items()
             if k in live or time.time() - v.get("last_alert_ts", 0) < 7 * 86400}
    STATE_FILE.write_text(json.dumps(state, indent=2))


if __name__ == "__main__":
    main()
