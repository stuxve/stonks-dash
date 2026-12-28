"""stonks-dash API + static frontend."""
from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import threading
import re
import time
import datetime as dt
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .db import DB
from . import alerts, crosses, dividends, exposure, implied, ideas, ledger, levels, risk, sec, seeds, tax, valuation
from . import worker as wk
from . import stream as streammod
from . import trlive
from . import auth as authmod
from . import bonds as bondsmod
from . import projection as projmod
from . import autoexit
from .market import ISIN_RE, ISIN_SYMBOL, PERIODS, MockProvider, QuoteEngine, YahooProvider, normalize_currency
from .sessions import CATALOG, DEFAULT_EXCHANGES, SessionService

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("stonks")
SYMBOL_RE = re.compile(r"^[A-Z0-9^][A-Z0-9.\-=^]{0,19}$")

DATA_DIR = os.getenv("STONKS_DATA_DIR", "/data")
PROVIDER = os.getenv("STONKS_PROVIDER", "yahoo").lower()
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
REQUIRE_PIN = os.getenv("STONKS_REQUIRE_PIN", "1") != "0"   # dashboard PIN lock (app/auth.py); 0 only for tests
BASES = ("EUR", "USD")
DEFAULT_BENCHMARK = "IWDA.AS"   # iShares Core MSCI World (EUR, accumulating)


class BoardIn(BaseModel):
    name: str | None = None
    position: int | None = None
    config: dict | None = None


class ItemIn(BaseModel):
    symbol: str | None = None
    label: str | None = None
    group_name: str | None = None
    weight: float | None = Field(default=None, ge=0)
    position: int | None = None


class PositionIn(BaseModel):
    symbol: str | None = None
    name: str | None = None
    quantity: float | None = Field(default=None, gt=0)
    avg_cost: float | None = Field(default=None, ge=0)
    currency: str | None = None
    account: str | None = None
    group_name: str | None = None
    manual_price: float | None = Field(default=None, ge=0)
    notes: str | None = None
    bought_at: date | None = None   # purchase date (YYYY-MM-DD)
    fees: float | None = Field(default=None, ge=0)
    # sell objectives for this buy, in the quote currency
    target_price: float | None = Field(default=None, gt=0)
    stop_price: float | None = Field(default=None, gt=0)
    trail_pct: float | None = Field(default=None, gt=0, lt=100)
    atr_k: float | None = Field(default=None, gt=0, le=20)   # chandelier stop: peak − k × typical daily move


class TxIn(BaseModel):
    type: str | None = None                 # SELL | DIVIDEND
    symbol: str | None = None
    account: str | None = None
    date: dt.date | None = None
    quantity: float | None = Field(default=None, gt=0)
    price: float | None = Field(default=None, ge=0)
    amount: float | None = Field(default=None, gt=0)
    withholding: float | None = Field(default=None, ge=0)          # tax withheld abroad (source country)
    withholding_es: float | None = Field(default=None, ge=0)       # Spanish withholding (pago a cuenta)
    country: str | None = Field(default=None, pattern=r"^[A-Za-z]{2}$")   # source country; empty = automatic
    currency: str | None = None
    fees: float | None = Field(default=None, ge=0)
    notes: str | None = None


class MixIn(BaseModel):
    weights: dict[str, float]
    base: str | None = None
    years: int = Field(default=3, ge=1, le=10)


class AutoExitIn(BaseModel):
    all: bool | None = None                  # every buy (a buy's own switch still wins)
    ids: list[int] | None = None             # these buys…
    on: bool | None = None                   # …on, off, or None = follow "all" again


class AlertCfgIn(BaseModel):
    enabled: bool | None = None
    events: dict[str, bool] | None = None
    interval_min: int | None = Field(default=None, ge=5, le=1440)
    near_pct: float | None = Field(default=None, gt=0, le=50)
    earn_days: int | None = Field(default=None, ge=0, le=30)
    summary_time: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$|^$")
    cooldown_h: float | None = Field(default=None, ge=0, le=168)
    cross_scope: str | None = Field(default=None, pattern=r"^(all|holdings)$")
    app_url: str | None = Field(default=None, max_length=200)


class TokenIn(BaseModel):
    token: str | None = Field(default=None, max_length=100)


class PinIn(BaseModel):
    pin: str = Field(pattern=r"^\d{4,8}$")


class PinSetIn(BaseModel):
    new_pin: str = Field(pattern=r"^\d{4,8}$")


class PinChangeIn(BaseModel):
    pin: str = Field(pattern=r"^\d{4,8}$")                              # current dashboard PIN
    new_pin: str = Field(pattern=r"^\d{4,8}$")


class AuthConfigIn(BaseModel):
    idle_minutes: float = Field(ge=1, le=240)


class TRLoginIn(BaseModel):
    phone: str = Field(pattern=r"^\+\d{6,15}$")                        # international format, e.g. +34600…
    tr_pin: str = Field(pattern=r"^\d{4}$")                             # your Trade Republic PIN: used once, not kept


class TRCodeIn(BaseModel):
    code: str = Field(pattern=r"^\d{4,8}$")


class TRConfigIn(BaseModel):
    map: dict[str, str | None] | None = None        # your TR holdings: ISIN -> ticker | "auto" | "none"
    isin: dict[str, str | None] | None = None       # any other ticker -> ISIN | "auto" | "none"


class ProjectionIn(BaseModel):
    years: int = Field(15, ge=1, le=40)
    monthly: float = Field(0, ge=0, le=1_000_000)          # contribution a month, in the base currency
    growth: float = Field(0, ge=-10, le=25)                # % a year the contribution grows
    target: float | None = Field(None, ge=0)
    inflation: float = Field(2.0, ge=0, le=15)
    real: bool = True                                       # amounts in today's money
    start: float | None = Field(None, ge=0)                 # starting value (default: today's market value)
    mix: dict[str, float] | None = None                     # class -> weight %, default: today's mix
    mu: dict[str, float] | None = None                      # class -> expected % a year


class FillIn(BaseModel):
    account: str | None = None
    overwrite: bool = False


def _seed_mock_portfolio(db: DB, engine: QuoteEngine) -> None:
    """Demo positions whose cost basis is plausible relative to the synthetic prices."""
    from .seeds import DEMO_POSITIONS
    syms = [p[0] for p in DEMO_POSITIONS]
    quotes = engine.quotes(syms)
    held_days = [812, 540, 400, 365, 210, 95, 61, 23, 4]
    hist = engine.history(syms, date.today() - timedelta(days=max(held_days) + 10))
    for (sym, qty, _cost, _ccy, acct, grp), days in zip(DEMO_POSITIONS, held_days):
        q, h = quotes[sym], hist.get(sym)
        bought = date.today() - timedelta(days=days)
        if q.ok and h is not None:
            pos = h.index.searchsorted(pd.Timestamp(bought), side="right") - 1
            db.create_position({"symbol": sym, "quantity": qty, "avg_cost": round(float(h.iloc[max(pos, 0)]), 4),
                                "currency": q.currency, "account": acct, "group_name": grp,
                                "bought_at": bought.isoformat(), "fees": 1.0})


def build_app(db_path: str | None = None, provider: str | None = None, require_pin: bool | None = None) -> FastAPI:
    provider = (provider or PROVIDER).lower()
    db = DB(db_path or os.path.join(DATA_DIR, "stonks.db"))
    prov = MockProvider() if provider == "mock" else YahooProvider()
    engine = QuoteEngine(prov, db,
                         recent_ttl=float(os.getenv("STONKS_QUOTE_TTL", "60")),
                         history_ttl=float(os.getenv("STONKS_HISTORY_TTL", str(6 * 3600))))
    db.seed_if_empty(demo_portfolio=(provider != "mock" and os.getenv("STONKS_DEMO_PORTFOLIO") == "1"))
    if provider == "mock" and not db.list_positions():
        _seed_mock_portfolio(db, engine)

    app = FastAPI(title="stonks-dash", version="1.0.0")
    sessions = SessionService()
    app.state.db, app.state.engine, app.state.provider, app.state.sessions = db, engine, prov, sessions
    # shared results: filled by the background worker, served to the page while fresh, and announced to open
    # pages over Server-Sent Events as soon as they change (app/worker.py)
    bus = wk.EventBus()
    _fps: dict[str, str] = {}

    def _on_put(key, value):
        fp = wk.fingerprint(key, value)
        changed = _fps.get(key) != fp
        _fps[key] = fp
        bus.publish("update", {"key": key, "at": time.time(), "changed": changed})

    _rewarm = {"t": None}

    def _on_clear():
        _fps.clear()
        bus.publish("clear", {"at": time.time()})
        # an edit dropped every cached result: recompute the slow ones in the background a few seconds later
        # (debounced, so a burst of edits costs one pass) instead of on the next click
        w = getattr(app.state, "worker", None)
        if w is None or os.getenv("STONKS_NO_WARMUP") == "1":
            return
        if _rewarm["t"]:
            _rewarm["t"].cancel()
        t = threading.Timer(5.0, lambda: [w.run_now(n) for n in ("portfolio", "levels", "moves", "warm")])
        t.daemon = True
        t.start()
        _rewarm["t"] = t

    snap = wk.Snapshots(on_put=_on_put, on_clear=_on_clear)
    app.state.snap, app.state.bus = snap, bus
    QUOTE_TTL = max(30.0, engine.recent_ttl)
    SETTINGS_AFFECTING_DATA = {"base_currency", "benchmark", "price_sources", "account_fees", "ranges", "alerts",
                               "sell_targets", "worker", "risk_proxies", "fund_profiles", "fund_ter", "tax_brackets",
                               "tax_prior_losses", "tax_treaty_rates"}
    BASE_QUOTE_TTL = engine.recent_ttl

    def _live_raw() -> int:
        try:
            return int(db.get_settings().get("live_seconds", 15))
        except (TypeError, ValueError):
            return 15

    def realtime() -> bool:
        """Settings → Live prices → Real-time (stored as live_seconds = 1): stream Yahoo's ticks to open pages."""
        return _live_raw() == 1

    def live_seconds() -> int:
        """How often whole results refresh while a page is open (settings.live_seconds; 0 = only the background
        rate). In real-time mode prices stream in between and the full refresh runs every 15 s."""
        v = _live_raw()
        return 0 if v <= 0 else 15 if v == 1 else max(10, min(v, 300))

    class _ClearOnWrite:
        """Pure ASGI middleware (keeps streaming responses like /api/events untouched): after a successful
        non-GET API call — a buy, a sale, a setting — drop the shared results so the next read recomputes."""

        def __init__(self, inner):
            self.inner = inner

        async def __call__(self, scope, receive, send):
            if (scope["type"] != "http" or scope["method"] == "GET" or not scope["path"].startswith("/api/")
                    or scope["path"] == "/api/settings"                   # settings: put_settings decides
                    or scope["path"].startswith(("/api/auth", "/api/tr/", "/api/projection"))):   # no data changed
                return await self.inner(scope, receive, send)
            status = {}

            async def send2(msg):
                if msg["type"] == "http.response.start":
                    status["code"] = msg["status"]
                await send(msg)
            await self.inner(scope, receive, send2)
            if status.get("code", 500) < 400:
                snap.clear()

    app.add_middleware(_ClearOnWrite)

    if os.getenv("STONKS_NO_WARMUP") != "1":
        # building ~20 holiday calendars takes a few seconds; do it before the first page view
        import threading
        threading.Thread(target=lambda: sessions.build(
            db.get_settings().get("sessions_exchanges") or DEFAULT_EXCHANGES), daemon=True).start()

    def base_or_default(base: str | None) -> str:
        b = (base or db.get_settings().get("base_currency") or "EUR").upper()
        if b not in BASES:
            raise HTTPException(400, f"base must be one of {BASES}")
        return b

    # ------------------------------------------------------------------ meta
    @app.get("/api/health")
    def health():
        return {"ok": True, "provider": prov.name, "last_update": engine.last_update}

    @app.get("/api/settings")
    def get_settings():
        return db.get_settings()

    @app.put("/api/settings")
    def put_settings(data: dict):
        if "base_currency" in data and str(data["base_currency"]).upper() not in BASES:
            raise HTTPException(400, f"base_currency must be one of {BASES}")
        db.update_settings(data)
        if set(data) & SETTINGS_AFFECTING_DATA:
            snap.clear()        # e.g. the benchmark changed; view preferences (sort, colours…) don't need it
        return db.get_settings()

    # ---- finding a listing that has prices
    _GENERIC = {"ucits", "etf", "fund", "the", "acc", "dist", "inc", "1c", "1d", "c", "d", "a", "plc", "usd", "eur", "gbp", "chf", "shares", "class"}

    def _name_words(name: str | None) -> set:
        return {w for w in re.findall(r"[a-z0-9]+", (name or "").lower()) if w not in _GENERIC}

    def _same_fund(a: str | None, b: str | None) -> bool:
        """Two Yahoo names of the same fund (they're often cut short at different lengths)."""
        A, B = _name_words(a), _name_words(b)
        return len(A) >= 2 and len(B) >= 2 and len(A & B) / min(len(A), len(B)) >= 0.8

    def _listings_by_name(name: str, exclude: set) -> list[dict]:
        try:
            res = prov.search(name, limit=15)
        except Exception:  # noqa: BLE001
            return []
        return [r for r in res if r["symbol"].upper() not in exclude and not ISIN_SYMBOL.match(r["symbol"].upper())
                and _same_fund(r.get("name"), name)]

    EXCH_ORDER = (".DE", ".AS", ".PA", ".MI", ".MC", ".SW", ".L", ".F", ".SG", ".MU", ".BE", ".DU")

    @app.get("/api/resolve")
    def resolve_listing(symbol: str):
        """A ticker with prices for what you picked. Yahoo lists many European funds under their ISIN on Stuttgart
        ("IE00BNRQM384.SG") with no price data at all; the same fund trades under real tickers on Xetra, Euronext,
        Milan or London. This finds those (same ISIN on Yahoo's search, or the same fund name) and returns the one
        with prices, Xetra first. {symbol, resolved, from, name, reason}."""
        S = symbol.strip().upper()
        if not S or len(S) > 24:
            raise HTTPException(400, "Invalid ticker")
        q = engine.quotes([S]).get(S)
        if q and q.ok:
            return {"symbol": S, "resolved": False, "name": q.name}
        key = f"resolve:{S}"
        hit = db.get_meta([key], 7 * 86400).get(key)
        if hit and hit.get("symbol"):
            return hit
        isin = S.split(".")[0] if ISIN_SYMBOL.match(S) else None
        cands, name = [], None
        try:
            res = prov.search(isin or S.split(".")[0], limit=15)
        except Exception:  # noqa: BLE001
            res = []
        for r in res:
            if r["symbol"].upper() == S and r.get("name") and r["name"].upper() != S:
                name = r["name"]
        name = name or next((r.get("name") for r in res if r.get("name") and not ISIN_SYMBOL.match(r.get("name", "").upper())), None) \
            or (engine.meta([S]).get(S) or {}).get("long_name") or (engine.meta([S]).get(S) or {}).get("name")
        root = S.split(".")[0]
        cands += [r["symbol"].upper() for r in res if not ISIN_SYMBOL.match(r["symbol"].upper())
                  and (isin or r["symbol"].upper().split(".")[0] == root)]
        if name:
            cands += [r["symbol"].upper() for r in _listings_by_name(name, {S})]
        cands = [c for c in dict.fromkeys(cands) if c != S]
        out = {"symbol": None, "resolved": False, "from": S, "name": name,
               "reason": f"No price data for {S} on Yahoo and no other listing of the same fund was found."}
        if cands:
            qs = engine.quotes(cands)
            ok = [c for c in cands if qs.get(c) and qs[c].ok]
            if ok:
                rank = lambda c: (next((i for i, x in enumerate(EXCH_ORDER) if c.endswith(x)), len(EXCH_ORDER)), c)  # noqa: E731
                best = min(ok, key=rank)
                ex = {".DE": "Xetra", ".AS": "Euronext Amsterdam", ".PA": "Euronext Paris", ".MI": "Borsa Italiana",
                      ".MC": "Madrid", ".SW": "SIX Swiss", ".L": "London"}.get("." + best.split(".")[-1] if "." in best else "", "another exchange")
                out = {"symbol": best, "resolved": True, "from": S, "name": name or qs[best].name,
                       "reason": f"{S} has no prices on Yahoo — using {best}, the same fund on {ex}."}
        if out["symbol"]:
            db.put_meta(key, out)
        return out

    @app.get("/api/search")
    def search(q: str = Query(..., min_length=1), limit: int = 10):
        res = prov.search(q, limit=limit)
        qq = q.strip().upper()
        # an ISIN often returns only Yahoo's price-less "ISIN.SG" line: add the fund's real listings by name
        if ISIN_RE.match(qq) and res and all(ISIN_SYMBOL.match(r["symbol"].upper()) for r in res):
            name = next((r.get("name") for r in res if r.get("name") and r["name"].upper() != r["symbol"].upper()), None)
            if name:
                extra = _listings_by_name(name, {r["symbol"].upper() for r in res})
                for r in res:
                    r["no_prices"] = True
                res = extra[:limit] + res
        return res[:limit]

    # ---- index (mutual) funds: a catalog of popular ones, and the Yahoo id (0P….F) behind an ISIN
    @app.get("/api/funds/popular")
    def funds_popular():
        return [{"isin": i, "name": n, "index": ix, "region": rg} for i, n, ix, rg in seeds.POPULAR_INDEX_FUNDS]

    @app.get("/api/funds/lookup")
    def funds_lookup(isin: str = Query(..., min_length=12, max_length=12)):
        """The Yahoo listing of a fund given its ISIN, with its last price (NAV). Mutual funds show up under a
        Morningstar id like 0P00000WLG.F; ETFs under their exchange tickers (Xetra first)."""
        I = isin.strip().upper()
        if not ISIN_RE.match(I):
            raise HTTPException(400, "Not an ISIN")
        key = f"fundlookup:{I}"
        hit = db.get_meta([key], 7 * 86400).get(key)
        if hit and hit.get("symbol"):
            return hit
        try:
            res = search(I, limit=10)
        except Exception as e:  # noqa: BLE001
            log.info("fund lookup %s failed: %s", I, e)
            res = []
        cands = [r for r in res if not ISIN_SYMBOL.match(r["symbol"].upper()) and not r.get("no_prices")]
        cands.sort(key=lambda r: (0 if (r.get("type") or "").upper() in ("FUND", "MUTUALFUND") else 1,
                                  next((i for i, x in enumerate(EXCH_ORDER) if r["symbol"].upper().endswith(x)), 99)))
        for r in cands[:5]:
            q = engine.quotes([r["symbol"].upper()]).get(r["symbol"].upper())
            if q and q.ok:
                out = {"isin": I, "symbol": r["symbol"].upper(), "name": q.name or r.get("name"), "type": q.quote_type,
                       "price": q.price, "currency": q.currency, "last_date": q.last_date}
                db.put_meta(key, out)
                return out
        return {"isin": I, "symbol": None,
                "reason": "Yahoo has no prices for this fund: add it with a manual price (its NAV) and update it now and then."}

    @app.get("/api/quote/{symbol}")
    def quote(symbol: str):
        q = engine.quotes([symbol.upper()])[symbol.upper()]
        return q.to_dict()

    @app.get("/api/quotes")
    def quotes(symbols: str = Query(..., description="comma-separated")):
        syms = [x.strip().upper() for x in symbols.split(",") if x.strip()][:200]
        qs = engine.quotes(syms)
        return {s: {k: v for k, v in qs[s].to_dict().items() if k != "spark"} for s in syms}

    # ------------------------------------------------------------------ market hours
    @app.get("/api/sessions")
    def get_sessions(codes: str | None = None):
        selected = ([c.strip().upper() for c in codes.split(",") if c.strip()] if codes
                    else db.get_settings().get("sessions_exchanges") or DEFAULT_EXCHANGES)
        return {
            "now": int(time.time() * 1000),
            "selected": selected,
            "exchanges": sessions.build(selected),
            "catalog": [{"code": c, "name": n, "city": city, "region": r, "index": i}
                        for c, n, city, r, i in CATALOG],
        }

    # ------------------------------------------------------------------ boards


    @app.get("/api/boards")
    def list_boards():
        return db.list_boards()

    @app.post("/api/boards", status_code=201)
    def create_board(b: BoardIn):
        if not b.name:
            raise HTTPException(400, "name required")
        bid = db.create_board(b.name, b.config or {"size_mode": "cap", "group_mode": "sector"})
        return db.get_board(bid)

    @app.patch("/api/boards/{board_id}")
    def update_board(board_id: int, b: BoardIn):
        if not db.get_board(board_id):
            raise HTTPException(404, "board not found")
        db.update_board(board_id, b.model_dump(exclude_unset=True))
        return db.get_board(board_id)

    @app.delete("/api/boards/{board_id}", status_code=204)
    def delete_board(board_id: int):
        db.delete_board(board_id)

    @app.post("/api/boards/{board_id}/items", status_code=201)
    def add_item(board_id: int, it: ItemIn):
        if not db.get_board(board_id):
            raise HTTPException(404, "board not found")
        if not it.symbol:
            raise HTTPException(400, "symbol required")
        iid = db.add_item(board_id, it.model_dump())
        return {"id": iid}

    @app.patch("/api/items/{item_id}")
    def update_item(item_id: int, it: ItemIn):
        db.update_item(item_id, it.model_dump(exclude_unset=True))
        return {"ok": True}

    @app.delete("/api/items/{item_id}", status_code=204)
    def delete_item(item_id: int):
        db.delete_item(item_id)

    @app.get("/api/boards/{board_id}/heatmap")
    def heatmap(board_id: int, base: str | None = None):
        b = base_or_default(base)
        return snap.get_or(f"heat:{board_id}:{b}", QUOTE_TTL, lambda: _heatmap(board_id, b))

    def _heatmap(board_id: int, base: str):
        board = db.get_board(board_id)
        if not board:
            raise HTTPException(404, "board not found")
        syms = [it["symbol"] for it in board["items"]]
        quotes = engine.quotes(syms)
        fx = engine.fx_rates({q.currency for q in quotes.values()}, base)
        tiles = []
        for it in board["items"]:
            q = quotes[it["symbol"]]
            rate = fx.get(q.currency)
            tiles.append({
                **q.to_dict(),
                "item_id": it["id"],
                "label": it["label"],
                "group_name": it["group_name"],
                "weight": it["weight"],
                "market_cap_base": q.market_cap * rate if (q.market_cap and rate) else None,
                "fx": rate,
            })
        return {"board": {k: board[k] for k in ("id", "name", "config")}, "base": base,
                "periods": PERIODS, "tiles": tiles, "fx": fx, "provider": prov.name,
                "as_of": time.time()}

    # ------------------------------------------------------------------ portfolio
    def _validate_position(p: dict, partial: bool):
        if not partial:
            if p.get("quantity") is None or p.get("avg_cost") is None:
                raise HTTPException(400, "quantity and avg_cost are required")
            if not p.get("symbol") and p.get("manual_price") is None:
                raise HTTPException(400, "symbol or manual_price is required")
        if p.get("currency") and len(p["currency"]) != 3:
            raise HTTPException(400, "currency must be a 3-letter ISO code")
        if p.get("bought_at") and p["bought_at"] > date.today() + timedelta(days=1):
            raise HTTPException(400, "purchase date is in the future")

    def _check_exits(cur: dict, d: dict):
        tp = d["target_price"] if "target_price" in d else cur.get("target_price")
        sl = d["stop_price"] if "stop_price" in d else cur.get("stop_price")
        if tp is not None and sl is not None and sl >= tp:
            raise HTTPException(400, "The stop loss must be below the target price.")

    def _check_fifo(lots: list[dict], sells: list[dict], editing_buy: bool = False):
        """Refuse any change that leaves a sale selling more than was held at its date."""
        short = ledger.fifo(lots, sells).shortfalls
        if short:
            x = short[0]
            where = f" in {x['account']}" if x["account"] else ""
            sold = x["missing"] + x["held"]
            if editing_buy:
                raise HTTPException(400, f"Your sale of {sold:g} {x['symbol']}{where} on {x['date']} needs this buy "
                                         f"(only {x['held']:g} would be left to sell). Adjust or delete that sale first.")
            raise HTTPException(400, f"On {x['date']} you held only {x['held']:g} {x['symbol']}{where} "
                                     f"(buys dated on or before the sale), so you can't sell {sold:g}.")

    def _sells():
        return [t for t in db.list_transactions() if t["type"] == "SELL"]

    @app.get("/api/positions")
    def list_positions():
        return db.list_positions()

    @app.post("/api/positions", status_code=201)
    def create_position(p: PositionIn):
        d = p.model_dump()
        _validate_position(d, partial=False)
        _check_exits({}, d)
        return {"id": db.create_position(d)}

    @app.patch("/api/positions/{pos_id}")
    def update_position(pos_id: int, p: PositionIn):
        d = p.model_dump(exclude_unset=True)
        _validate_position(d, partial=True)
        cur = next((x for x in db.list_positions() if x["id"] == pos_id), None)
        if cur is None:
            raise HTTPException(404, "position not found")
        _check_exits(cur, d)
        lots = [({**x, **{k: (str(v) if k == "bought_at" and v else v) for k, v in d.items()}} if x["id"] == pos_id else x)
                for x in db.list_positions()]
        _check_fifo(lots, _sells(), editing_buy=True)
        db.update_position(pos_id, d)
        return {"ok": True}

    @app.post("/api/positions/{pos_id}/trim")
    def trim_position(pos_id: int):
        """Drop the part of a buy that's still held, keeping the part your sales already used. For leftovers your
        broker doesn't show (the units you typed were rounded up): the sales and their P&L stay exactly as they are."""
        lots = db.list_positions()
        cur = next((x for x in lots if x["id"] == pos_id), None)
        if cur is None:
            raise HTTPException(404, "position not found")
        rem = ledger.fifo(lots, _sells()).remaining.get(pos_id, cur["quantity"])
        used = round(float(cur["quantity"]) - rem, 10)
        if used <= ledger.EPS:
            raise HTTPException(400, "Nothing of this buy was sold yet: delete it instead.")
        if rem <= ledger.EPS:
            return {"ok": True, "quantity": cur["quantity"], "removed": 0.0}
        _check_fifo([{**x, "quantity": used} if x["id"] == pos_id else x for x in lots], _sells(), editing_buy=True)
        db.update_position(pos_id, {"quantity": used})
        return {"ok": True, "quantity": used, "removed": rem}

    @app.delete("/api/positions/{pos_id}", status_code=204)
    def delete_position(pos_id: int):
        _check_fifo([x for x in db.list_positions() if x["id"] != pos_id], _sells(), editing_buy=True)
        db.delete_position(pos_id)

    # ---- transactions: sells & dividends
    def _validate_tx(t: dict):
        typ = t.get("type")
        if typ not in ("SELL", "DIVIDEND"):
            raise HTTPException(400, "type must be SELL or DIVIDEND")
        if not t.get("symbol") or not t.get("date") or not t.get("currency"):
            raise HTTPException(400, "symbol, date and currency are required")
        if len(t["currency"]) != 3:
            raise HTTPException(400, "currency must be a 3-letter ISO code")
        if date.fromisoformat(str(t["date"])[:10]) > date.today() + timedelta(days=1):
            raise HTTPException(400, "date is in the future")
        if typ == "SELL" and (not t.get("quantity") or t.get("price") is None):
            raise HTTPException(400, "a sale needs quantity and price")
        if typ == "DIVIDEND":
            if not t.get("amount"):
                raise HTTPException(400, "a dividend needs an amount")
            if (t.get("withholding") or 0) + (t.get("withholding_es") or 0) > t["amount"] + 1e-9:
                raise HTTPException(400, "withholding can't exceed the gross amount")

    @app.get("/api/transactions")
    def list_transactions():
        return db.list_transactions()

    @app.post("/api/transactions", status_code=201)
    def create_transaction(t: TxIn):
        d = t.model_dump()
        d["symbol"] = (d.get("symbol") or "").strip().upper()
        d["type"] = (d.get("type") or "").upper()
        d["currency"] = (d.get("currency") or "").upper()
        _validate_tx(d)
        if d["type"] == "SELL":
            _check_fifo(db.list_positions(), _sells() + [{**d, "id": None, "date": str(d["date"])}])
        return {"id": db.create_transaction(d)}

    @app.patch("/api/transactions/{tx_id}")
    def update_transaction(tx_id: int, t: TxIn):
        cur = db.get_transaction(tx_id)
        if not cur:
            raise HTTPException(404, "transaction not found")
        d = t.model_dump(exclude_unset=True)
        d.pop("type", None)
        merged = {**cur, **{k: (str(v) if k == "date" else v) for k, v in d.items()}}
        merged["symbol"] = (merged.get("symbol") or "").upper()
        merged["currency"] = (merged.get("currency") or "").upper()
        _validate_tx(merged)
        if merged["type"] == "SELL":
            _check_fifo(db.list_positions(), [merged if x["id"] == tx_id else x for x in _sells()])
        db.update_transaction(tx_id, d)
        return {"ok": True}

    @app.delete("/api/transactions/{tx_id}", status_code=204)
    def delete_transaction(tx_id: int):
        db.delete_transaction(tx_id)

    # ---- shared computations
    def _fxbook(base: str, currencies: set, start: date) -> ledger.FxBook:
        currencies = {c.upper() for c in currencies if c}
        spot = engine.fx_rates(currencies, base)
        pairs = {c: f"{c}{base}=X" for c in currencies if c != base}
        hist = engine.history(list(pairs.values()), start) if pairs else {}
        return ledger.FxBook(base, spot, {c: hist.get(pair) for c, pair in pairs.items()})

    def _benchmark(base: str, start: date, sym: str | None = None):
        """(symbol, name, series in base currency, native series, currency) — or Nones when unavailable."""
        sym = (sym or db.get_settings().get("benchmark") or DEFAULT_BENCHMARK).upper()
        try:
            hist = engine.history([sym], start).get(sym)
            meta = engine.meta([sym]).get(sym) or {}
        except Exception as e:  # noqa: BLE001
            log.info("benchmark %s unavailable: %s", sym, e)
            hist, meta = None, {}
        if hist is None or hist.empty:
            return sym, meta.get("name") or sym, None, None, None
        ccy, _ = normalize_currency(meta.get("currency"))
        fx = _fxbook(base, {ccy}, start)
        idx = hist.index
        return sym, meta.get("name") or sym, hist * fx.on_index(ccy, idx), hist, ccy

    _src_auto: dict[str, str] = {}
    _src_checked: dict[str, float] = {}

    def _sync_sources(syms) -> None:
        """Price some listings from another listing of the same fund. Yahoo's data for secondary listings (Munich,
        Stuttgart…) is often only a few weeks long, stale or without intraday highs/lows, while the main listing
        (Xetra) has years of clean data. Auto: an ETF/fund whose own history is short or stale gets the listing
        `_alt_listing` finds (same ticker root, same currency, Xetra first). Manual: settings.price_sources
        {"IBCF.MU": "IBCF.DE"}; an empty value keeps the symbol's own prices."""
        manual = {k.upper(): (v or "").strip().upper() for k, v in (db.get_settings().get("price_sources") or {}).items()}
        now = time.time()
        todo = [s_ for s_ in dict.fromkeys(syms) if s_ and s_.upper() not in manual and s_ not in _src_auto
                and now - _src_checked.get(s_, 0) > 6 * 3600]
        if todo:
            meta = engine.meta(todo)
            for s_ in todo:
                _src_checked[s_] = now
                if (meta.get(s_) or {}).get("quote_type") not in ("ETF", "MUTUALFUND"):
                    continue
                h = engine.history([s_], date.today() - timedelta(days=400)).get(s_)
                if (h is not None and len(h) >= 200 and h.index[0] <= pd.Timestamp(date.today() - timedelta(days=330))
                        and h.index[-1] >= pd.Timestamp(date.today() - timedelta(days=7))):
                    continue
                try:
                    alt = _alt_listing(s_)
                except Exception as e:  # noqa: BLE001
                    log.warning("price source lookup for %s failed: %s", s_, e)
                    alt = None
                if alt:
                    log.info("pricing %s from %s (own Yahoo history is short or stale)", s_, alt)
                    _src_auto[s_] = alt
        final = {k: v for k, v in _src_auto.items() if k.upper() not in manual}
        final.update({k: v for k, v in manual.items() if v})
        if final != engine.sources:
            engine.set_sources(final)

    def _context(base: str):
        lots = db.list_positions()
        _sync_sources([x["symbol"] for x in lots if x["symbol"] and x["manual_price"] is None])
        txs = db.list_transactions()
        sells = [t for t in txs if t["type"] == "SELL"]
        divs = [t for t in txs if t["type"] == "DIVIDEND"]
        fr = ledger.fifo(lots, sells)
        return lots, sells, divs, fr

    def _realized(base, lots, sells, divs, fr):
        if not sells and not divs and not any(x.get("fees") for x in lots):
            return {"per_sell": {}, "per_div": {}, "years": {}, "total_gain": 0.0, "total_div_net": 0.0,
                    "total_fees": 0.0}, None
        dates = [ledger.lot_date(x) for x in lots] + [ledger.tx_date(t) for t in sells + divs]
        ccys = {x["currency"] for x in lots} | {t["currency"] for t in sells + divs}
        fx = _fxbook(base, ccys, min(dates))
        return ledger.realized(lots, sells, divs, fr, fx), fx

    def _open_rows(base, lots, fr):
        """Open lots (FIFO remainder) valued at live prices. Cost uses today's FX, as before."""
        open_lots = [x for x in lots if fr.remaining.get(x["id"], 0) > ledger.EPS]
        syms = [x["symbol"] for x in open_lots if x["symbol"] and x["manual_price"] is None]
        quotes = engine.quotes(syms) if syms else {}
        ccys = {x["currency"] for x in open_lots} | {q.currency for q in quotes.values()} | {"EUR"}
        fx = engine.fx_rates(ccys, base)
        rows = []
        tot = {"value": 0.0, "cost": 0.0, "day_pnl": 0.0}
        for p in open_lots:
            qty = fr.remaining[p["id"]]
            q = quotes.get(p["symbol"]) if p["manual_price"] is None else None
            r = {**p, "orig_quantity": p["quantity"], "quantity": qty, "ok": False, "price": None,
                 "price_currency": p["currency"], "changes": {}, "value": None, "cost": None, "pnl": None,
                 "pnl_pct": None, "day_pnl": None, "quote_type": None, "sector": None, "industry": None,
                 "spark": [], "display_name": p["name"] or p["symbol"],
                 "price_source": engine.sources.get(p["symbol"]) if p["manual_price"] is None else None,
                 "live_src": "TR" if p["manual_price"] is None and p["symbol"] and engine.live_fresh(p["symbol"]) else None}
            fx_cost = fx.get(p["currency"])
            if p["manual_price"] is not None:
                price, pccy, prev = p["manual_price"], p["currency"], None
                r["quote_type"] = "MANUAL"
            elif q and q.ok:
                price, pccy, prev = q.price, q.currency, q.prev_close
                r.update(changes=q.changes, quote_type=q.quote_type, sector=q.sector,
                         industry=q.industry, spark=q.spark, last_date=q.last_date,
                         display_name=p["name"] or q.name or p["symbol"])
            else:
                price = None
            fx_price = fx.get(pccy) if price is not None else None
            # priced by Trade Republic: value it with TR's own euro price (as the app does), not via the listing's
            # currency, so it matches the app exactly; the listing-currency price stays for charts and targets
            tre = _tr["eur"].get(p["symbol"]) if r["live_src"] == "TR" and fx.get("EUR") else None
            if tre and price is not None:
                price_eur, pre_eur = tre
                r["price_eur"] = price_eur
            if price is not None and fx_price and fx_cost:
                value = qty * price * fx_price
                if tre:
                    value = qty * price_eur * fx["EUR"]
                cost = ledger.lot_cost_native(p, qty) * fx_cost
                r.update(ok=True, price=price, price_currency=pccy, value=value, cost=cost,
                         pnl=value - cost, pnl_pct=((value / cost - 1) * 100) if cost else None)
                if tre and pre_eur:
                    r["day_pnl"] = qty * (price_eur - pre_eur) * fx["EUR"]
                    tot["day_pnl"] += r["day_pnl"]
                elif prev:
                    r["day_pnl"] = qty * (price - prev) * fx_price
                    tot["day_pnl"] += r["day_pnl"]
                tot["value"] += value
                tot["cost"] += cost
            rows.append(r)
        return rows, tot, fx

    @app.get("/api/portfolio")
    def portfolio(base: str | None = None):
        """Same result for the page and the Telegram alerts: the worker refreshes it every minute while markets
        are busy, so a request usually gets that copy instead of recomputing."""
        b = base_or_default(base)
        return snap.get_or(f"port:{b}", QUOTE_TTL, lambda: _portfolio(b))

    def _portfolio(base: str):
        lots, sells, divs, fr = _context(base)
        rows, tot, fx = _open_rows(base, lots, fr)
        rz, _ = _realized(base, lots, sells, divs, fr)
        tot["pnl"] = tot["value"] - tot["cost"]
        tot["pnl_pct"] = (tot["pnl"] / tot["cost"] * 100) if tot["cost"] else None
        prev_val = tot["value"] - tot["day_pnl"]
        tot["day_pct"] = (tot["day_pnl"] / prev_val * 100) if prev_val else None
        tot["count"] = len(rows)
        tot["missing"] = sum(1 for r in rows if not r["ok"])
        tot["realized"] = rz["total_gain"]
        tot["dividends"] = rz["total_div_net"]
        tot["fees"] = rz["total_fees"]
        tot["total_return"] = tot["pnl"] + rz["total_gain"] + rz["total_div_net"]

        # benchmark over the same holding period as each open lot
        bench = {"symbol": (db.get_settings().get("benchmark") or DEFAULT_BENCHMARK).upper(), "ok": False}
        dated = [r for r in rows if r["ok"] and r.get("bought_at")]   # undated buys: no fair comparison
        if dated:
            sym, name, b_base, _, _ = _benchmark(base, min(ledger.lot_date(r) for r in dated))
            bench.update(symbol=sym, name=name)
            if b_base is not None:
                bench["ok"] = True
                bv = bc = vv = 0.0
                for r in dated:
                    br = ledger.bench_return(b_base, ledger.lot_date(r))
                    if br is None:
                        continue
                    r["bench_ret"] = br * 100
                    r["bench_value"] = r["cost"] * (1 + br)
                    r["vs_bench"] = (r["value"] - r["bench_value"]) / r["cost"] * 100 if r["cost"] else None
                    bv += r["bench_value"]
                    bc += r["cost"]
                    vv += r["value"]
                tot["bench_value"] = bv
                tot["vs_bench"] = (vv - bv) / bc * 100 if bc else None
        return {"base": base, "positions": rows, "totals": tot, "fx": fx, "periods": PERIODS,
                "benchmark": bench, "provider": prov.name, "as_of": time.time()}

    @app.get("/api/ledger")
    def ledger_view(base: str | None = None):
        base = base_or_default(base)
        lots, sells, divs, fr = _context(base)
        rz, fxb = _realized(base, lots, sells, divs, fr)
        if fxb is None and lots:
            fxb = _fxbook(base, {x["currency"] for x in lots}, min(ledger.lot_date(x) for x in lots))
        events = []
        for x in lots:
            d = ledger.lot_date(x)
            events.append({"kind": "BUY", "id": x["id"], "date": d.isoformat(), "date_known": bool(x.get("bought_at")),
                           "symbol": x["symbol"], "name": x["name"], "account": x["account"],
                           "quantity": x["quantity"], "remaining": fr.remaining.get(x["id"]),
                           "price": x["avg_cost"], "currency": x["currency"], "fees": x.get("fees"),
                           "amount": ledger.lot_cost_native(x) * fxb.at(x["currency"], d) if fxb else None})
        for t in sells:
            r = rz["per_sell"].get(t["id"]) or {}
            events.append({"kind": "SELL", "id": t["id"], "date": t["date"], "symbol": t["symbol"],
                           "account": t["account"], "quantity": t["quantity"], "price": t["price"],
                           "currency": t["currency"], "fees": t["fees"], "notes": t["notes"],
                           "amount": r.get("proceeds"), "cost": r.get("cost"), "gain": r.get("gain"),
                           "lots": r.get("lots", [])})
        for t in divs:
            r = rz["per_div"].get(t["id"]) or {}
            events.append({"kind": "DIVIDEND", "id": t["id"], "date": t["date"], "symbol": t["symbol"],
                           "account": t["account"], "gross_native": t["amount"], "withholding_native": t["withholding"],
                           "withholding_es_native": t.get("withholding_es"), "country": t.get("country"),
                           "currency": t["currency"], "notes": t["notes"], "amount": r.get("net"),
                           "gross": r.get("gross"), "withholding": r.get("withholding")})
        events.sort(key=lambda e: (e["date"], e["kind"] != "BUY"), reverse=True)
        return {"base": base, "events": events, "years": rz["years"], "total_gain": rz["total_gain"],
                "total_dividends": rz["total_div_net"], "total_fees": rz["total_fees"],
                "fx_approx": sorted(fxb.approx) if fxb else []}

    @app.get("/api/performance")
    def performance(base: str | None = None):
        b = base_or_default(base)
        return snap.get_or(f"perf:{b}", 300, lambda: _performance(b))

    def _performance(base: str):
        lots, sells, divs, fr = _context(base)
        if not lots:
            return {"base": base, "dates": [], "summary": None}
        start = min([ledger.lot_date(x) for x in lots] + [ledger.tx_date(t) for t in sells + divs])
        rows, tot, _ = _open_rows(base, lots, fr)
        priced = sorted({x["symbol"] for x in lots if x["symbol"] and x["manual_price"] is None})
        prices = engine.history(priced, start) if priced else {}
        meta = engine.meta(priced) if priced else {}
        price_ccy = {s: normalize_currency((meta.get(s) or {}).get("currency"))[0] for s in priced}
        sym, name, _, b_native, b_ccy = _benchmark(base, start)
        ccys = ({x["currency"] for x in lots} | {t["currency"] for t in sells + divs} | set(price_ccy.values())
                | ({b_ccy} if b_ccy else set()))
        fx = _fxbook(base, ccys, start)
        rz = ledger.realized(lots, sells, divs, fr, fx)
        perf = ledger.performance(lots, sells, divs, fr, rz, fx, prices, price_ccy, b_native, b_ccy,
                                  value_now=tot["value"] + sum(r["cost"] or 0 for r in rows if not r["ok"]),
                                  cost_now=tot["cost"] + sum(r["cost"] or 0 for r in rows if not r["ok"]))
        missing = [s for s in priced if s not in prices]
        return {"base": base, **perf, "benchmark": {"symbol": sym, "name": name, "ok": b_native is not None},
                "missing_history": missing, "fx_approx": sorted(fx.approx), "as_of": time.time()}

    # ------------------------------------------------------------------ taxes (Spain)
    @app.get("/api/tax")
    def tax_view(year: int | None = None):
        year = year or date.today().year
        return snap.get_or(f"tax:{year}", 10 * 60, lambda: _tax_view(year))

    def _div_countries(divs: list[dict]) -> dict:
        """Source country of each dividend: the one you picked, else the company's (Yahoo), else the listing."""
        syms = sorted({t["symbol"] for t in divs if t.get("symbol") and not t.get("country")})
        try:
            meta = engine.meta(syms) if syms else {}
        except Exception as e:  # noqa: BLE001 — fall back to the listing's suffix
            log.info("dividend countries: meta failed: %s", e)
            meta = {}
        return {t["id"]: tax.dividend_country(t["symbol"], (meta.get(t["symbol"]) or {}).get("country"), t.get("country"))
                for t in divs}

    def _tax_view(year: int):
        cur_base = "EUR"   # Spanish IRPF is always computed in euros
        today = date.today()
        st = db.get_settings()
        brackets = st.get("tax_brackets") or tax.DEFAULT_BRACKETS
        prior = st.get("tax_prior_losses") or {}
        lots, sells, divs, fr = _context(cur_base)
        dates = [ledger.lot_date(x) for x in lots] + [ledger.tx_date(t) for t in sells + divs]
        ccys = {x["currency"] for x in lots} | {t["currency"] for t in sells + divs}
        fx = _fxbook(cur_base, ccys, min(dates) if dates else today)
        rz = ledger.realized(lots, sells, divs, fr, fx)
        treaty = st.get("tax_treaty_rates") or {}
        countries = _div_countries(divs)
        comp = tax.compute_years(lots, sells, divs, fr, rz, prior, brackets, through=max(year, today.year),
                                 countries=countries, treaty=treaty)
        years = comp["years"]
        ws = comp["wash"]
        lots_by_id = {x["id"]: x for x in lots}
        two_m = lambda d: (pd.Timestamp(d) + pd.DateOffset(months=2)).date().isoformat()  # noqa: E731

        sales = []
        for t in sells:
            if ledger.tx_date(t).year != year or t["id"] not in rz["per_sell"]:
                continue
            r = rz["per_sell"][t["id"]]
            b = ws["blocked"].get(t["id"], 0.0)
            sales.append({"id": t["id"], "date": t["date"], "symbol": t["symbol"], "account": t["account"],
                          "quantity": t["quantity"], "proceeds": r["proceeds"], "cost": r["cost"], "gain": r["gain"],
                          "blocked": b, "computable": r["gain"] - b,
                          "replacements": [{**x, "bought_at": ledger.lot_date(lots_by_id[x["lot_id"]]).isoformat()}
                                           for x in ws["replacements"].get(t["id"], [])],
                          "rebuy_until": two_m(ledger.tx_date(t)) if r["gain"] < 0 else None})
        released = [{"date": d.isoformat(), "amount": a, "symbol": lots_by_id[lid]["symbol"]}
                    for d, a, _sid, lid in ws["released"] if d.year == year]
        dividends = [{"date": t["date"], "symbol": t["symbol"], "country": countries.get(t["id"]),
                      "country_auto": not t.get("country"), **rz["per_div"][t["id"]]}
                     for t in divs if ledger.tx_date(t).year == year]

        # what-if for the current year: selling each open position today
        cy = years[today.year]
        carry_in = cy.get("_carry_in_raw", [])
        rows, _, spot = _open_rows(cur_base, lots, fr)
        by_sym: dict = {}
        cutoff = today - timedelta(days=61)
        for r in rows:
            if not r["ok"]:
                continue
            key = (r["symbol"] or r["display_name"] or str(r["id"])).upper()
            cost_tax = ledger.lot_cost_native(r, r["quantity"]) * fx.at(r["currency"], ledger.lot_date(r))
            a = by_sym.setdefault(key, {"symbol": r["symbol"], "name": r["display_name"], "quantity": 0.0,
                                        "value": 0.0, "cost": 0.0, "recent_qty": 0.0, "accounts": set()})
            a["quantity"] += r["quantity"]
            a["value"] += r["value"]
            a["cost"] += cost_tax
            a["accounts"].add(r["account"] or "")
            if ledger.lot_date(r) >= cutoff:
                a["recent_qty"] += r["quantity"]
        sim = []
        for a in by_sym.values():
            gain = a["value"] - a["cost"]
            sim.append({**a, "accounts": sorted(a["accounts"]), "gain": gain,
                        "tax": tax.marginal(cy, carry_in, gain, brackets, treaty)})
        sim.sort(key=lambda x: x["gain"])
        total_gain = sum(x["gain"] for x in sim)
        harvest = [{**x, "saving": -x["tax"], "rebuy_until": two_m(today)} for x in sim if x["gain"] < -0.005]
        warnings = []
        for t in sells:
            r = rz["per_sell"].get(t["id"])
            d = ledger.tx_date(t)
            if r and r["gain"] < 0 and (today - d).days <= 62:
                warnings.append({"kind": "rebuy", "symbol": t["symbol"], "until": two_m(d), "loss": r["gain"],
                                 "sale_date": t["date"]})
        for p in ws["pending"]:
            warnings.append({"kind": "deferred", "symbol": p["symbol"], "amount": p["amount"]})
        for y in years.values():
            y.pop("_carry_in_raw", None)
            y.pop("_div", None)
        return {
            "year": year, "today": today.isoformat(), "currency": "EUR", "brackets": brackets,
            "prior_losses": prior,
            "years": [years[y] for y in sorted(years, reverse=True)],
            "selected": years[year], "sales": sales, "released": released, "dividends": dividends,
            "simulation": {"positions": sim, "sell_all_gain": total_gain,
                           "sell_all_tax": tax.marginal(cy, carry_in, total_gain, brackets, treaty) if sim else 0.0,
                           "year_now": cy},
            "harvest": harvest, "warnings": warnings, "fx_approx": sorted(fx.approx),
            "treaty_rates": {**tax.TREATY_RATES, **{k.upper(): v for k, v in treaty.items()}},
        }

    # ------------------------------------------------------------------ sell targets
    def _levels():
        """Suggested levels, volatility, breakouts and analyst consensus per symbol; peak since each buy."""
        lots, _sells, _divs, fr = _context("EUR")
        open_lots = [x for x in lots if fr.remaining.get(x["id"], 0) > ledger.EPS
                     and x["symbol"] and x["manual_price"] is None]
        if not open_lots:
            return {"symbols": {}, "lots": {}}
        syms = sorted({x["symbol"] for x in open_lots})
        start = min([date.today() - timedelta(days=levels.LOOKBACK_DAYS)]
                    + [ledger.lot_date(x) for x in open_lots if x.get("bought_at")])
        hist = engine.history(syms, start)
        quotes = engine.quotes(syms)
        meta = engine.meta(syms)
        eq = [s_ for s_ in syms if (meta.get(s_) or {}).get("quote_type") == "EQUITY"
              or (quotes.get(s_) and quotes[s_].quote_type == "EQUITY")]
        try:
            cons = engine.analyst(eq) if eq else {}
        except Exception as e:  # noqa: BLE001 — consensus is optional
            log.info("analyst consensus failed: %s", e)
            cons = {}
        funds_syms = [s_ for s_ in syms if ((meta.get(s_) or {}).get("quote_type") in ("ETF", "MUTUALFUND"))
                      or (quotes.get(s_) and quotes[s_].quote_type in ("ETF", "MUTUALFUND"))]
        try:
            implied = _implied_upside(funds_syms, open_lots, meta) if funds_syms else {}
        except Exception as e:  # noqa: BLE001 — optional
            log.info("implied fund targets failed: %s", e)
            implied = {}
        out, series = {}, {}
        for s_ in syms:
            ser = hist.get(s_)
            q = quotes.get(s_)
            if ser is None or ser.empty:
                continue
            a = levels.analyze(ser, q.price if q and q.ok else None)
            if not a:
                continue
            series[s_] = a.pop("series")
            c = dict(cons[s_]) if s_ in cons else None
            if c and not (0.2 < c["mean"] / a["price"] < 5):     # different currency unit — don't trust it
                c = None
            if c is None and s_ in implied:                       # ETF: weighted consensus of its holdings
                im = implied[s_]
                c = {**im, "implied": True, "mean": a["price"] * (1 + im["upside"] / 100)}
            if c:
                c["upside"] = (c["mean"] / a["price"] - 1) * 100
                for z in a["resistance"] + a["support"]:
                    z["confluence"] = abs(z["level"] / c["mean"] - 1) <= 0.03
                if a["resistance"]:
                    near = a["resistance"][0]
                    c["vs_resistance"] = (c["mean"] / near["level"] - 1) * 100
                    c["likely_break"] = c["mean"] > near["hi"] * 1.05
            a["analyst"] = c
            out[s_] = a
        lot_out = {}
        for x in open_lots:
            ser = series.get(x["symbol"])
            if ser is None or not x.get("bought_at"):
                continue
            ser = ser[ser.index >= pd.Timestamp(ledger.lot_date(x))]
            if ser.empty:
                continue
            hi, lo = ser.idxmax(), ser.idxmin()
            lot_out[str(x["id"])] = {"peak": float(ser.loc[hi]), "peak_date": hi.date().isoformat(),
                                     "low": float(ser.loc[lo]), "low_date": lo.date().isoformat()}
        return {"symbols": out, "lots": lot_out}

    def _implied_upside(fund_syms: list[str], open_lots: list[dict], meta: dict) -> dict:
        """ETF implied upside: analyst consensus upside of each top holding, weighted by its share of the fund.

        Funds Yahoo has no holdings for borrow them from the proxy ETF of their index (as in Exposure). The part of
        the fund not covered is assumed to have the same average upside; `coverage` says how much was covered."""
        fd = engine.funds(fund_syms)
        overrides = db.get_settings().get("fund_profiles") or {}
        src = {}
        for f in fund_syms:
            fund = fd.get(f)
            if fund and fund.get("holdings"):
                src[f] = (fund["holdings"], None)
                continue
            row = next((x for x in open_lots if x["symbol"] == f), {})
            _, prof = exposure.fund_profile(f, row, meta.get(f) or {}, fund or {}, overrides)
            px = exposure.PROFILES.get(prof, {}).get("proxy")
            if px:
                src[f] = (None, px)
        pxs = sorted({px for _, px in src.values() if px})
        pfd = engine.funds(pxs) if pxs else {}
        hold = {}
        for f, (h, px) in src.items():
            h = h if h is not None else (pfd.get(px) or {}).get("holdings") or []
            h = [x for x in h if x.get("symbol") and (x.get("weight") or 0) > 0]
            if h:
                hold[f] = (h, px)
        all_h = sorted({x["symbol"] for h, _ in hold.values() for x in h})
        if not all_h:
            return {}
        cons = engine.analyst(all_h)
        qts = engine.quotes(all_h)
        out = {}
        for f, (h, px) in hold.items():
            used = []
            for x in h:
                c, q = cons.get(x["symbol"]), qts.get(x["symbol"])
                if not (c and q and q.ok and q.price and c.get("mean")):
                    continue
                r = c["mean"] / q.price
                if not 0.2 < r < 5:
                    continue
                used.append({"symbol": x["symbol"], "name": x.get("name") or x["symbol"], "weight": x["weight"] * 100,
                             "upside": (r - 1) * 100, "n": c.get("n")})
            cov = sum(u["weight"] for u in used)
            if cov <= 0:
                continue
            out[f] = {"upside": sum(u["weight"] * u["upside"] for u in used) / cov, "coverage": cov,
                      "n_holdings": len(used), "n_top": len(h), "proxy": px,
                      "n": sum(u["n"] or 0 for u in used) or None,
                      "top": sorted(used, key=lambda u: -u["weight"])[:10]}
        return out

    def _levels_snap(max_age: float = 300):
        return snap.get_or("levels", max_age, _levels)

    autox = autoexit.AutoExits(db)

    def _auto_levels(lv: dict | None = None, port: dict | None = None) -> dict:
        """Automatic stop / target of the buys that use them (app/autoexit.py), updated against today's prices."""
        cfg = db.get_settings().get("auto_exits") or {}
        if not cfg.get("all") and not any((cfg.get("lots") or {}).values()):
            return {}
        if port is None:
            b = base_or_default(None)
            port = snap.get_or(f"port:{b}", QUOTE_TTL, lambda: _portfolio(b))
        lv = lv if lv is not None else _levels_snap(900)
        return autox.update(port["positions"], port["fx"], lv, cfg)

    @app.get("/api/targets/levels")
    def target_levels():
        d = _levels_snap()
        try:
            auto = _auto_levels(d)
        except Exception as e:  # noqa: BLE001 — the manual exits still work
            log.warning("automatic exits failed: %s", e)
            auto = {}
        return {**d, "auto": auto}

    @app.post("/api/targets/auto")
    def target_auto(body: AutoExitIn):
        """Switch automatic exits on or off, for every buy or for some. Switching resets their levels."""
        cfg = dict(db.get_settings().get("auto_exits") or {})
        own = dict(cfg.get("lots") or {})
        if body.all is not None:
            cfg["all"] = body.all
            if body.ids is None:
                own = {}                     # "all" means all: drop the per-buy exceptions
        for i in body.ids or []:
            if body.on is None:
                own.pop(str(i), None)
            else:
                own[str(i)] = body.on
        cfg["lots"] = own
        db.update_settings({"auto_exits": cfg})
        autox.reset(body.ids if body.ids is not None else [k for k in autox.state().get("lots", {})])
        return {"auto_exits": cfg, "auto": _auto_levels()}

    @app.get("/api/targets/peaks")
    def target_peaks():
        """Highest close since each open, dated buy (quote currency, bad ticks removed)."""
        return {"peaks": _levels_snap()["lots"]}

    # ------------------------------------------------------------------ risk
    def _base_prices(base: str, syms: list[str], start: date) -> tuple[dict, dict]:
        """Daily closes converted to the base currency, plus each symbol's meta."""
        hist = engine.history(syms, start) if syms else {}
        meta = engine.meta(syms) if syms else {}
        ccy = {s_: normalize_currency((meta.get(s_) or {}).get("currency"))[0] for s_ in syms}
        fx = _fxbook(base, {c for c in ccy.values() if c}, start)
        out = {}
        for s_, ser in hist.items():
            if ser is not None and not ser.empty:
                out[s_] = (ser * fx.on_index(ccy.get(s_), ser.index)).dropna()
        return out, meta

    def _asset_class(sym: str, row: dict, m: dict, overrides: dict) -> str:
        qt = row.get("quote_type") or m.get("quote_type")
        if row.get("manual_price") is not None or not sym:
            return "other"
        if qt == "CRYPTOCURRENCY":
            return "crypto"
        if qt in ("ETF", "MUTUALFUND"):
            _, prof = exposure.fund_profile(sym, row, m, {}, overrides)
            asset = exposure.PROFILES.get(prof, {}).get("asset")
            return {"Bonds": "bond", "Commodities": "gold"}.get(asset, "equity")
        return "equity"

    def _fx_share(sym: str, row: dict, m: dict, cls_: str, base: str, overrides: dict) -> float:
        """Part of the holding exposed to currencies other than the base (for the FX stress)."""
        if cls_ == "other":
            return 0.0
        if cls_ == "crypto":
            return 0.0 if base == "USD" else 1.0
        name = " ".join(filter(None, [m.get("long_name"), m.get("name"), row.get("display_name")]))
        if exposure.hedge_currency(name, base) == base:
            return 0.0
        if row.get("quote_type") in ("ETF", "MUTUALFUND") or m.get("quote_type") in ("ETF", "MUTUALFUND"):
            _, prof = exposure.fund_profile(sym, row, m, {}, overrides)
            pr = exposure.PROFILES.get(prof)
            if not pr:
                return 0.0 if (row.get("price_currency") == base) else 1.0
            tot = sum(pr["countries"].values()) or 1
            if pr.get("currency"):
                return 0.0 if pr["currency"] == base else 1.0
            return sum(w for c, w in pr["countries"].items()
                       if exposure.COUNTRY_CCY.get(c, "Other") != base) / tot
        ccy = exposure.COUNTRY_CCY.get(exposure.country_of(sym, m)) or row.get("price_currency")
        return 0.0 if ccy == base else 1.0

    RISK_BENCHMARKS = ["IWDA.AS", "VWCE.DE", "SXR8.DE", "EQQQ.DE", "IS3N.DE", "MEUD.PA"]

    def _alt_listing(sym: str) -> str | None:
        """Another listing of the same fund with a longer history: same root ticker, same currency, same price (±3%)."""
        key = f"alt2:{sym}"   # v2: Xetra first, works when our own quote is missing
        hit = db.get_meta([key], 7 * 86400).get(key)
        if hit is not None:
            return hit.get("symbol")
        root = sym.split(".")[0].upper()
        try:
            cands = [r["symbol"] for r in prov.search(root, limit=15)
                     if r["symbol"].split(".")[0].upper() == root and r["symbol"].upper() != sym.upper()]
        except Exception:  # noqa: BLE001
            cands = []
        best = None
        if cands:
            q = engine.quotes([sym] + cands)
            own = q.get(sym)
            own_ccy = (own.currency if own else None) or normalize_currency((engine.meta([sym]).get(sym) or {}).get("currency"))[0]
            hist = engine.history(cands, date.today() - timedelta(days=3 * 365))
            for c in cands:
                qc, h = q.get(c), hist.get(c)
                if not (qc and qc.ok and qc.currency == own_ccy) or h is None or len(h) < 250:
                    continue
                # same price when ours has one (Yahoo often has none, or a stale one, for Munich listings)
                if own and own.ok and abs(qc.price / own.price - 1) >= 0.03:
                    continue
                rank = (not c.upper().endswith(".DE"), h.index[0])     # Xetra first: the main, most liquid venue
                if best is None or rank < best[1]:
                    best = (c, rank)
        db.put_meta(key, {"symbol": best[0] if best else None})
        return best[0] if best else None

    def _splice_proxies(base: str, px: dict, keys: list[str], meta: dict, info: dict, since: date) -> dict:
        """For holdings whose own price history starts well after `since`, prepend a proxy with a long history:
        your manual choice (Risk tab), another listing of the same fund, or an ETF on the same index (in its local
        currency when your fund is hedged to your base currency). Returns {key: proxy info}; `px` is updated."""
        cfg = {k.upper(): v.upper() for k, v in (db.get_settings().get("risk_proxies") or {}).items() if v}
        overrides = db.get_settings().get("fund_profiles") or {}
        used = {}
        for k in keys:
            own = px.get(k)
            if own is not None and len(own) and own.index[0] <= pd.Timestamp(since) + pd.Timedelta(days=30):
                continue
            m = meta.get(k) or {}
            row = info.get(k) or {}
            qt = row.get("quote_type") or m.get("quote_type")
            cand, kind = cfg.get(k.upper()), "manual"
            if not cand and qt in ("ETF", "MUTUALFUND"):
                alt = _alt_listing(k)
                if alt:
                    cand, kind = alt, "listing"
                else:
                    _, prof = exposure.fund_profile(k, row, m, {}, overrides)
                    cand, kind = exposure.PROFILES.get(prof, {}).get("proxy"), "index"
            if not cand:
                continue
            name = " ".join(filter(None, [m.get("long_name"), m.get("name"), row.get("display_name")]))
            hedged = kind == "index" and exposure.hedge_currency(name, base) == base
            if hedged:     # a hedged fund moves like the index in its own currency, without the FX swings
                pser = engine.history([cand], since - timedelta(days=10)).get(cand)
            else:
                pser = _base_prices(base, [cand], since - timedelta(days=10))[0].get(cand)
            if pser is None or pser.empty:
                continue
            pser = pser.dropna()
            if own is not None and len(own):
                t0 = own.index[0]
                before = pser[pser.index < t0]
                at = pser[pser.index <= t0]
                if before.empty or at.empty or not at.iloc[-1]:
                    continue
                synth = pd.concat([before * (float(own.iloc[0]) / float(at.iloc[-1])), own])
            else:
                t0, synth = None, pser
            px[k] = synth[~synth.index.duplicated(keep="last")].sort_index()
            used[k] = {"symbol": cand, "kind": kind, "hedged": hedged,
                       "until": t0.date().isoformat() if t0 is not None else None}
        return used

    def _diversified_since(lots: list[dict], sells: list[dict], fr) -> tuple[date | None, dict]:
        """First day the open positions (at cost) look like a portfolio: ≥ 3 effective holdings and none above 50%."""
        sell_date = {t["id"]: ledger.tx_date(t) for t in sells}
        sold = {}
        for mt in fr.matches:
            sold.setdefault(mt.lot_id, []).append((sell_date.get(mt.sell_id), mt.qty))
        fxr = engine.fx_rates({x["currency"] for x in lots}, "EUR")
        days = sorted({ledger.lot_date(x) for x in lots} | set(sell_date.values()))
        first = None
        for d in days:
            w = {}
            for x in lots:
                if ledger.lot_date(x) > d:
                    continue
                q = float(x["quantity"]) - sum(qq for dd, qq in sold.get(x["id"], []) if dd and dd <= d)
                if q <= ledger.EPS:
                    continue
                key = x["symbol"] or f"m{x['id']}"
                w[key] = w.get(key, 0.0) + ledger.lot_cost_native(x, q) * (fxr.get(x["currency"]) or 1.0)
            tot = sum(w.values())
            if not tot:
                continue
            sh = sorted((v / tot for v in w.values()), reverse=True)
            if first is None:
                first = {"date": d.isoformat(), "top": max(w, key=w.get), "top_share": sh[0] * 100, "n": len(w)}
            if 1 / sum(v * v for v in sh) >= 3 and sh[0] <= 0.5:
                return d, first
        return None, first or {}

    # ------------------------------------------------------------------ Monte Carlo projection (app/projection.py)
    PJ_PROXY = {"Equity": "^GSPC", "Bonds": "AGG", "Commodities": "GSG", "Crypto": "BTC-USD"}
    PJ_CLASS = {"equity": "Equity", "bond": "Bonds", "gold": "Commodities", "crypto": "Crypto", "other": "Equity"}
    _pj_cache: dict = {}

    def _pj_inputs(base: str) -> dict:
        """Today's mix by asset class and each class's monthly returns (your holdings, gaps filled with a long
        index), cached an hour."""
        hit = _pj_cache.get(base)
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        lots, _sells, _divs, fr = _context(base)
        rows, tot, _ = _open_rows(base, lots, fr)
        overrides = db.get_settings().get("fund_profiles") or {}
        syms = sorted({r["symbol"] for r in rows if r["symbol"] and r["manual_price"] is None})
        meta = engine.meta(syms) if syms else {}
        hold: dict[str, dict] = {}
        cls_value = {c: 0.0 for c in projmod.CLASSES}
        for r in rows:
            if not r["ok"]:
                continue
            sym = r["symbol"] if r["manual_price"] is None else None
            m = meta.get(sym) or {} if sym else {}
            c = PJ_CLASS[_asset_class(sym or "", r, m, overrides)]
            name = " ".join(filter(None, [m.get("long_name"), m.get("name"), r.get("display_name")]))
            if c == "Equity" and re.search(r"commodit|\bgold\b|\bsilver\b|\boro\b|rohstoff", name, re.I):
                c = "Commodities"
            cls_value[c] += r["value"]
            if sym:
                h = hold.setdefault(sym, {"cls": c, "value": 0.0, "name": r.get("display_name") or sym})
                h["value"] += r["value"]
        since = date.today() - timedelta(days=int(25 * 365.25))
        px, pmeta = _base_prices(base, list(hold), since)
        _splice_proxies(base, px, list(hold), pmeta, {k: {"quote_type": (meta.get(k) or {}).get("quote_type"),
                                                          "display_name": v["name"]} for k, v in hold.items()}, since)
        prox, _ = _base_prices(base, list(PJ_PROXY.values()), since)
        R = {}
        for c in projmod.CLASSES:
            mine = {k: projmod.monthly(px[k]) for k, v in hold.items() if v["cls"] == c and k in px}
            w = {k: hold[k]["value"] for k in mine}
            pser = prox.get(PJ_PROXY[c])
            R[c] = projmod.class_returns(mine, w, projmod.monthly(pser) if pser is not None else None)
        R = pd.DataFrame(R).iloc[:-1] if R else pd.DataFrame()   # the current month isn't finished
        total = sum(cls_value.values())
        # what you've put in a month over the last 12 months (buys minus sales), as a default contribution
        cutoff = date.today() - timedelta(days=365)
        bought = sum(ledger.lot_cost_native(x, float(x["quantity"] or 0)) * (engine.fx_rates({x["currency"]}, base).get(x["currency"]) or 1)
                     for x in lots if x.get("bought_at") and str(x["bought_at"]) >= cutoff.isoformat())
        out = {"value": total, "mix": {c: round(v / total * 100, 2) if total else 0 for c, v in cls_value.items()},
               "holdings": {c: sorted([k for k, v in hold.items() if v["cls"] == c], key=lambda k: -hold[k]["value"])
                            for c in projmod.CLASSES},
               "R": R, "monthly_guess": round(bought / 12, -1) if bought else 0,
               "vol": {c: (round(float(R[c].dropna().std() * np.sqrt(12) * 100), 1) if c in R and R[c].notna().sum() > 12 else None)
                       for c in projmod.CLASSES},
               "since": {c: (R[c].dropna().index[0].strftime("%Y-%m") if c in R and R[c].notna().any() else None)
                         for c in projmod.CLASSES}}
        _pj_cache[base] = (time.time(), out)
        return out

    @app.get("/api/projection/defaults")
    def projection_defaults(base: str | None = None):
        """Today's value and mix by asset class, the default assumptions, and how much history each class has."""
        b = base_or_default(base)
        d = _pj_inputs(b)
        saved = db.get_settings().get("projection") or {}
        return {"base": b, "value": round(d["value"], 2), "mix": d["mix"], "holdings": d["holdings"],
                "mu": projmod.DEFAULT_MU, "vol": d["vol"], "since": d["since"],
                "monthly_guess": d["monthly_guess"], "saved": saved}

    @app.post("/api/projection")
    def projection_run(body: ProjectionIn, base: str | None = None):
        """10 000 scenarios of the portfolio's value (app/projection.py). Same inputs, same answer."""
        b = base_or_default(base)
        d = _pj_inputs(b)
        mix = {c: float(v) for c, v in (body.mix or d["mix"]).items() if c in projmod.CLASSES and v and v > 0}
        mu = {**projmod.DEFAULT_MU, **{c: float(v) for c, v in (body.mu or {}).items() if c in projmod.CLASSES}}
        if any(not -20 <= v <= 40 for v in mu.values()):
            raise HTTPException(400, "Expected returns must be between −20 % and 40 % a year.")
        start = d["value"] if body.start is None else body.start
        R = d["R"][[c for c in mix if c in d["R"]]] if len(d["R"]) else d["R"]
        try:
            res = projmod.simulate(R, mix, mu, start, body.monthly, body.growth, body.years, body.target,
                                   body.inflation, body.real)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        db.update_settings({"projection": body.model_dump()})
        return {"base": b, "start": start, "mu": mu, "inputs": body.model_dump(), **res}

    @app.get("/api/risk")
    def risk_view(base: str | None = None, years: int = Query(3, ge=1, le=10), bench: str | None = None):
        base = base_or_default(base)
        bench = (bench or "").upper() or None
        # cached like the portfolio (any edit clears it); the worker keeps the default view warm
        return snap.get_or(f"risk:{base}:{years}:{bench or ''}", 15 * 60, lambda: _risk_view(base, years, bench))

    def _risk_view(base: str, years: int, bench: str | None):
        lots, _sells, _divs, fr = _context(base)
        rows, tot, _ = _open_rows(base, lots, fr)
        settings = db.get_settings()
        overrides = settings.get("fund_profiles") or {}
        hold: dict[str, dict] = {}
        for r in rows:
            key = r["symbol"] if r["symbol"] and r["manual_price"] is None else f"manual:{r['id']}"
            h = hold.setdefault(key, {"key": key, "symbol": r["symbol"], "name": r["display_name"], "value": 0.0,
                                      "quote_type": r["quote_type"], "price_currency": r["price_currency"],
                                      "manual_price": r["manual_price"], "display_name": r["display_name"],
                                      "priced": True})
            if r["ok"]:
                h["value"] += r["value"]
            else:
                h["priced"] = False
        total = sum(h["value"] for h in hold.values())
        if total <= 0:
            return {"base": base, "empty": True}
        today = date.today()
        start = today - timedelta(days=int(years * 365.25))
        hist_start = min(start, date(2020, 1, 1)) - timedelta(days=10)      # the stress scenarios go back to 2020
        syms = [k for k in hold if not k.startswith("manual:")]
        has_crypto = any(h["quote_type"] == "CRYPTOCURRENCY" for h in hold.values())
        px, meta = _base_prices(base, syms + (["BTC-USD"] if has_crypto and "BTC-USD" not in syms else []), hist_start)
        proxies = _splice_proxies(base, px, syms, meta, hold, hist_start)
        bench = (bench or (settings.get("risk") or {}).get("benchmark") or DEFAULT_BENCHMARK).upper()
        b_sym, b_name, b_base, _, _ = _benchmark(base, hist_start, bench)
        allp = {**{s_: px[s_] for s_ in syms if s_ in px}, **({"__bench__": b_base} if b_base is not None else {})}
        R_all = risk.business_returns(allp)
        R = R_all[R_all.index >= pd.Timestamp(start)] if not R_all.empty else R_all
        m_r = R["__bench__"] if "__bench__" in R else None
        cols = [s_ for s_ in syms if s_ in R.columns]
        Rh = R[cols].copy() if cols else pd.DataFrame(index=R.index)
        for k, h in hold.items():                     # manual / unpriced holdings: carried flat (0% moves)
            if k not in Rh.columns:
                Rh[k] = 0.0
        w = pd.Series({k: hold[k]["value"] / total for k in Rh.columns})
        rp = risk.portfolio_returns(Rh, w) if len(Rh) else pd.Series(dtype=float)

        def stats(r):
            if r is None or r.dropna().empty:
                return None
            dd = risk.drawdown(r)
            out = {"vol": risk.ann_vol(r), "ret": risk.ann_return(r), "dd": dd,
                   "worst_day": risk.worst_window(r, 1), "worst_month": risk.worst_window(r, 21)}
            if m_r is not None and r is not m_r:
                out["beta"], out["corr"] = risk.beta_corr(r, m_r)
            return out

        mix = stats(rp)
        bench_stats = stats(m_r) if m_r is not None else None
        fit = []
        try:
            cands = list(dict.fromkeys(RISK_BENCHMARKS + [b_sym, (settings.get("benchmark") or DEFAULT_BENCHMARK).upper()]))
            cpx, _ = _base_prices(base, cands, start - timedelta(days=10))
            CR = risk.business_returns(cpx, start)
            for c in cands:
                if c in CR and len(rp):
                    be, co = risk.beta_corr(rp, CR[c])
                    if co is not None:
                        fit.append({"symbol": c, "corr": co, "beta": be})
            fit.sort(key=lambda f: -f["corr"])
        except Exception as e:  # noqa: BLE001
            log.info("benchmark fit failed: %s", e)
        # actual portfolio, time-weighted (contributions removed), from the performance series
        actual = None
        try:
            perf = performance(base)
            if perf.get("dates"):
                v = pd.Series(perf["value"], index=pd.to_datetime(perf["dates"]), dtype=float)
                inv = pd.Series(perf["invested"], index=v.index, dtype=float)
                prev = v.shift(1)
                r_act = ((v - inv.diff().fillna(0)) / prev - 1)[prev > 0].replace([np.inf, -np.inf], np.nan).dropna()
                div_d, first = _diversified_since(lots, _sells, fr)
                full = risk.drawdown(r_act) if len(r_act) > 5 else None
                if div_d is not None:
                    r_div = r_act[r_act.index > pd.Timestamp(div_d)]
                    actual = {"dd": risk.drawdown(r_div) if len(r_div) > 5 else None, "since": div_d.isoformat(),
                              "diversified": True, "start": perf["dates"][0], "first": first, "full": full}
                elif full:
                    actual = {"dd": full, "since": perf["dates"][0], "diversified": False, "first": first}
        except Exception as e:  # noqa: BLE001
            log.info("actual drawdown failed: %s", e)

        rc = risk.risk_contributions(Rh, w) if len(Rh) else {}
        holdings = []
        for k in sorted(Rh.columns, key=lambda c: -w[c]):
            h = hold[k]
            m = meta.get(h["symbol"] or "", {}) or {}
            cls_ = _asset_class(h["symbol"], h, m, overrides)
            r = Rh[k]
            flat = k.startswith("manual:") or k not in cols
            beta = corr = corr_rest = None
            if not flat:
                if m_r is not None:
                    beta, corr = risk.beta_corr(r, m_r)
                others = [c for c in Rh.columns if c != k]
                if others and w[others].sum() > 0:
                    _, corr_rest = risk.beta_corr(r, risk.portfolio_returns(Rh[others], w[others]))
            dd = risk.drawdown(r) if not flat else None
            holdings.append({
                "key": k, "symbol": h["symbol"], "name": h["name"], "value": h["value"], "weight": w[k] * 100,
                "class": cls_, "flat": flat, "priced": h["priced"],
                "vol": risk.ann_vol(r) if not flat else None, "beta": beta, "corr_index": corr, "corr_rest": corr_rest,
                "risk_share": rc.get(k, 0.0) * 100,
                "max_dd": dd["max"] if dd else None, "dd_now": dd["current"] if dd else None,
                "fx_share": _fx_share(h["symbol"] or "", h, m, cls_, base, overrides),
                "history_from": (proxies[k]["until"] if k in proxies else
                                 (px[k].index[0].date().isoformat() if k in px else None)),
                "proxy": proxies.get(k),
            })
        top = [hh["key"] for hh in holdings if not hh["flat"]][:14]
        cm = Rh[top].corr(min_periods=40) if len(top) > 1 else None
        corr_matrix = ({"keys": top, "m": [[None if pd.isna(x) else round(float(x), 3) for x in row] for row in cm.to_numpy()]}
                       if cm is not None else None)

        conc = risk.concentration({hh["key"]: hh["value"] for hh in holdings})
        look = None
        try:
            ex = exposure_view(base)
            comp = [c for c in ex.get("companies", []) if not c.get("rest") and c.get("pct")]
            look = {"top5": sum(c["pct"] for c in comp[:5]),
                    "top": [{"name": c["name"], "symbol": c["symbol"], "pct": c["pct"],
                             "via": [v_["fund"] for v_ in c.get("via", [])][:3], "direct": c["direct"] > 0} for c in comp[:8]]}
        except Exception as e:  # noqa: BLE001
            log.info("look-through concentration failed: %s", e)

        # historical scenarios on today's mix (missing history → estimated from beta × index, or BTC for crypto)
        b_full = b_base
        btc = px.get("BTC-USD")
        scen = []
        for sc in risk.SCENARIOS:
            b_ret = risk.window_return(b_full, sc["start"], sc["end"])
            per, port, est_w = [], 0.0, 0.0
            for hh in holdings:
                k = hh["key"]
                r_ = None if hh["flat"] else risk.window_return(px.get(k), sc["start"], sc["end"])
                est = bool(r_ is not None and k in proxies and proxies[k]["until"]
                           and sc["start"] < proxies[k]["until"])
                if r_ is None and not hh["flat"]:
                    if hh["class"] == "crypto":
                        r_ = risk.window_return(btc, sc["start"], sc["end"])
                    elif hh["class"] == "equity" and b_ret is not None:
                        r_ = (hh["beta"] if hh["beta"] is not None else 1.0) * b_ret
                    est = r_ is not None
                if hh["flat"]:
                    r_ = 0.0
                if r_ is not None:
                    port += hh["weight"] / 100 * r_
                    if est:
                        est_w += hh["weight"]
                per.append({"key": k, "ret": r_, "est": est})
            known = [x for x in per if x["ret"] is not None]
            worst = min(known, key=lambda x: x["ret"]) if known else None
            scen.append({**sc, "portfolio": port, "loss": port * total, "bench": b_ret,
                         "estimated_weight": est_w, "missing": [x["key"] for x in per if x["ret"] is None],
                         "worst": worst, "per": per})
        return {
            "base": base, "years": years, "start": start.isoformat(), "total": total,
            "benchmark": {"symbol": b_sym, "name": b_name, "ok": b_base is not None},
            "mix": mix, "bench": bench_stats, "actual": actual, "fit": fit,
            "global_benchmark": (settings.get("benchmark") or DEFAULT_BENCHMARK).upper(), "holdings": holdings, "corr": corr_matrix,
            "concentration": conc, "lookthrough": look, "scenarios": scen,
            "proxies": proxies,
            "as_of": time.time(),
        }

    @app.post("/api/risk/mix")
    def risk_mix(body: MixIn):
        """Volatility of a weighted mix of tickers (base currency) — feeds the Monte Carlo projection."""
        base = base_or_default(body.base)
        wts = {k.upper(): float(v) for k, v in body.weights.items() if v and v > 0}
        if not wts:
            raise HTTPException(400, "weights required")
        start = date.today() - timedelta(days=int(body.years * 365.25))
        px, meta = _base_prices(base, sorted(wts), start - timedelta(days=10))
        _splice_proxies(base, px, sorted(wts), meta, {}, start)
        R = risk.business_returns({k: v for k, v in px.items() if k in wts}, start)
        used = [k for k in wts if k in R.columns and R[k].notna().sum() > 60]
        if not used:
            return {"vol": None, "used": [], "missing": sorted(wts)}
        w = pd.Series({k: wts[k] for k in used})
        w = w / w.sum()
        rp = risk.portfolio_returns(R[used], w)
        return {"vol": risk.ann_vol(rp), "ret": risk.ann_return(rp), "used": used,
                "missing": [k for k in wts if k not in used], "coverage": float(sum(wts[k] for k in used) / sum(wts.values())),
                "per": {k: risk.ann_vol(R[k]) for k in used}}

    # ------------------------------------------------------------------ ideas (screener)
    def _mix_returns(base: str, start: date):
        """Daily returns of today's holdings (base currency, proxies for short histories)."""
        lots, _sells, _divs, fr = _context(base)
        rows, _, _ = _open_rows(base, lots, fr)
        vals, info = {}, {}
        for r in rows:
            if r["ok"] and r["symbol"] and r["manual_price"] is None:
                vals[r["symbol"]] = vals.get(r["symbol"], 0.0) + r["value"]
                info[r["symbol"]] = r
        if not vals:
            return None
        px, meta = _base_prices(base, list(vals), start - timedelta(days=10))
        _splice_proxies(base, px, list(vals), meta, info, start)
        R = risk.business_returns({k: px[k] for k in vals if k in px}, start)
        if R.empty:
            return None
        w = pd.Series({k: vals[k] for k in R.columns})
        return risk.portfolio_returns(R, w / w.sum())

    _ideas_cache: dict = {}

    def _ideas_commodities(base: str) -> dict:
        st = db.get_settings()
        custom = list(dict.fromkeys(x.strip().upper() for x in
                                    (((st.get("ideas") or {}).get("custom") or {}).get("commodities") or []) if x.strip()))
        ck = ("commodities", base, tuple(custom))
        hit = _ideas_cache.get(ck)
        if hit and time.time() - hit[0] < 300:
            return hit[1]
        items = [dict(c) for c in ideas.COMMODITIES]
        known = {c["symbol"] for c in items}
        for x in custom:
            if x not in known:
                items.append({"symbol": x, "name": x, "group": "Your extras", "unit": "", "physical": True, "etc": [], "custom": True})
        syms = [c["symbol"] for c in items]
        today = date.today()
        hist_start = date(2019, 12, 1)                 # the crisis windows start in 2020
        raw = engine.history(syms, hist_start)
        meta = engine.meta(syms)
        bpx, _m = _base_prices(base, syms, hist_start)
        start = today - timedelta(days=365)
        CR = risk.business_returns(bpx, start) if bpx else pd.DataFrame()
        try:
            rp = _mix_returns(base, start)
        except Exception as e:  # noqa: BLE001
            log.info("portfolio returns for commodities failed: %s", e)
            rp = None
        b_sym, _bn, b_base, _bn2, _bc = _benchmark(base, start - timedelta(days=10), "IWDA.AS")
        bR = risk.business_returns({"b": b_base}, start)["b"] if b_base is not None else None
        scen = {sc["key"]: sc for sc in risk.SCENARIOS}
        cands = []
        for c in items:
            x = c["symbol"]
            h = raw.get(x)
            m = meta.get(x) or {}
            if c.get("custom"):
                c["name"] = m.get("name") or x
            c["currency"] = normalize_currency(m.get("currency"))[0] or "USD"
            if h is None or len(h.dropna()) < 60:
                c["missing"] = True
                cands.append(c)
                continue
            h = levels.clean(h)
            last = h.index[-1]

            def ret(days):
                b_ = h[h.index <= last - pd.Timedelta(days=days)]
                return float(h.iloc[-1] / b_.iloc[-1] - 1) if len(b_) else None
            ma200 = h.iloc[-200:].mean() if len(h) >= 200 else None
            ma50 = h.iloc[-50:].mean() if len(h) >= 50 else None
            y1 = h[h.index > last - pd.Timedelta(days=365)]
            p_1m = h[h.index <= last - pd.Timedelta(days=30)]
            p_13 = h[h.index <= last - pd.Timedelta(days=365)]
            c.update(price=float(h.iloc[-1]), ret_1d=float(h.iloc[-1] / h.iloc[-2] - 1), ret_1w=ret(7), ret_1m=ret(30),
                     ret_1y=ret(365), trend=(float(h.iloc[-1] / ma200 - 1) if ma200 else None),
                     golden=(bool(ma50 > ma200) if ma50 and ma200 else None),
                     mom=(float(p_1m.iloc[-1] / p_13.iloc[-1] - 1) if len(p_1m) and len(p_13) else None),
                     from_high=float(h.iloc[-1] / y1.max() - 1), vol=risk.ann_vol(y1.pct_change()))
            if rp is not None and x in CR:
                c["corr"] = risk.beta_corr(CR[x], rp)[1]
            if bR is not None and x in CR:
                c["corr_stocks"] = risk.beta_corr(CR[x], bR)[1]
            cr = {}
            for k_ in ideas.CRISES:
                sc = scen.get(k_)
                v = risk.window_return(bpx.get(x), sc["start"], sc["end"]) if sc else None
                if v is not None:
                    cr[sc["label"]] = v
            c["crises"] = cr
            c["crisis"] = (sum(cr.values()) / len(cr)) if cr else None
            c["crisis_n"] = len(cr)
            cands.append(c)
        rows_ = ideas.score_commodities([c for c in cands if not c.get("missing")])
        missing = [c["symbol"] for c in cands if c.get("missing")]
        # your asset mix (look-through): how much is already in commodities
        mix = {}
        try:
            ex = exposure_view(base)
            for r_ in ex.get("sectors", []):
                k_ = r_["key"]
                grp = ("Commodities" if k_ in ("Commodities", "Gold") else "Crypto" if k_ == "Crypto" else
                       "Bonds" if k_ == "Bonds" else "Cash & other" if k_ in ("Cash", "Other", "Unclassified", "Unknown", "Unknown (fund)")
                       else "Stocks")
                mix[grp] = mix.get(grp, 0.0) + r_["pct"]
        except Exception as e:  # noqa: BLE001
            log.info("asset mix failed: %s", e)
        held = {}
        for r_ in _open_rows(base, *(_context(base)[i] for i in (0, 3)))[0]:
            if r_.get("symbol") in syms and r_.get("value"):
                held[r_["symbol"]] = held.get(r_["symbol"], 0.0) + r_["value"]
        out = {"universe": "commodities", "base": base, "rows": rows_, "missing": missing,
               "broad": ideas.BROAD_COMMODITY_ETFS, "asset_mix": mix, "held": held,
               "has_portfolio": rp is not None, "progress": {"have": len(rows_), "total": len(items), "pending": 0},
               "custom": [{"symbol": x, "status": "added" if x not in missing else "not_found"} for x in custom],
               "as_of": time.time()}
        _ideas_cache[ck] = (time.time(), out)
        return out

    @app.get("/api/ideas")
    def ideas_view(universe: str = Query("spain", pattern="^(spain|world|commodities)$"), base: str | None = None):
        base = base_or_default(base)
        if universe == "commodities":
            return _ideas_commodities(base)
        st = db.get_settings()
        custom = list(dict.fromkeys(x.strip().upper() for x in
                                    (((st.get("ideas") or {}).get("custom") or {}).get(universe) or []) if x.strip()))
        ck = (universe, base, tuple(custom))          # a new extra ticker must not be answered from the cache
        hit = _ideas_cache.get(ck)
        if hit and time.time() - hit[0] < 300 and not hit[1]["progress"]["pending"]:
            return hit[1]
        if universe == "spain":
            base_list = list(seeds.IBEX35)
        else:
            base_list = [x for x in seeds.US_MEGACAPS + seeds.EUROPE_LEADERS if not x.endswith(".MC")] + ideas.WORLD_EXTRA
        base_list = [x.upper() for x in base_list]
        syms = list(dict.fromkeys(base_list + custom))
        fund, prog = engine.fundamentals(syms)
        today = date.today()
        hist = engine.history(syms, today - timedelta(days=400))
        # base-currency returns for the correlation with your portfolio
        ccy = {x: normalize_currency((fund.get(x) or {}).get("currency"))[0] for x in syms if fund.get(x)}
        fx = _fxbook(base, {c for c in ccy.values() if c}, today - timedelta(days=400))
        start = today - timedelta(days=365)
        bpx = {x: hist[x] * fx.on_index(ccy[x], hist[x].index) for x in syms if x in hist and x in ccy}
        CR = risk.business_returns(bpx, start) if bpx else pd.DataFrame()
        try:
            rp = _mix_returns(base, start)
        except Exception as e:  # noqa: BLE001
            log.info("portfolio returns for ideas failed: %s", e)
            rp = None
        # your look-through exposure: sectors, regions, and what you already own of each company
        my_sec, my_reg, held_sym, held_name = {}, {}, {}, {}
        try:
            ex = exposure_view(base)
            for r_ in ex.get("sectors", []):
                my_sec[r_["key"]] = r_["pct"]
            for r_ in ex.get("countries", []):
                if r_["key"] in ("Crypto (no country)", "Commodity (no country)", "Unclassified", "Unknown", "Other"):
                    continue
                reg = ideas.region_of(r_["key"])
                my_reg[reg] = my_reg.get(reg, 0.0) + r_["pct"]
            for c in ex.get("companies", []):
                if c.get("rest"):
                    continue
                if c.get("symbol"):
                    k_ = c["symbol"].upper()
                    held_sym[k_] = held_sym.get(k_, 0.0) + c["pct"]
                held_name[c["key"]] = held_name.get(c["key"], 0.0) + c["pct"]
        except Exception as e:  # noqa: BLE001
            log.info("exposure for ideas failed: %s", e)
        cands = []
        for x in syms:
            f = fund.get(x)
            if not f or (f.get("quote_type") and f["quote_type"] != "EQUITY"):
                continue
            h = hist.get(x)
            mom = from_high = vol = corr = None
            if h is not None and len(h) > 200:
                h = h.dropna()
                p_now, p_1m = float(h.iloc[-1]), float(h.iloc[-22])
                p_12m = h[h.index <= h.index[-1] - pd.Timedelta(days=365)]
                if len(p_12m):
                    mom = p_1m / float(p_12m.iloc[-1]) - 1
                hi = float(h[h.index >= h.index[-1] - pd.Timedelta(days=365)].max())
                from_high = p_now / hi - 1 if hi else None
                vol = risk.ann_vol(h.pct_change().iloc[-252:])
            if rp is not None and x in CR:
                _, corr = risk.beta_corr(CR[x], rp)
            meta_c = {"country": f.get("country")}
            country = exposure.country_of(x, meta_c)
            held = max(held_sym.get(x, 0.0), held_sym.get(x.split(".")[0], 0.0),
                       held_name.get(exposure.norm_name(f.get("name")), 0.0))
            cands.append({**f, "symbol": x, "country": country, "mom": mom, "from_high": from_high, "vol": vol,
                          "corr": corr, "held_pct": held})
        rows_ = ideas.score(cands, my_sec, my_reg, world=universe == "world")
        eq_tot = sum(v for k_, v in my_sec.items() if k_ in ideas.EQUITY_SECTORS)
        rg_tot = sum(my_reg.values())
        wsum = sum(ideas.WORLD_SECTORS.values())
        out = {"universe": universe, "base": base, "rows": rows_, "progress": prog,
               "my_sectors": {k_: my_sec.get(k_, 0.0) / eq_tot * 100 if eq_tot else 0.0 for k_ in ideas.WORLD_SECTORS},
               "ref_sectors": {k_: v / wsum * 100 for k_, v in ideas.WORLD_SECTORS.items()},
               "my_regions": {k_: my_reg.get(k_, 0.0) / rg_tot * 100 if rg_tot else 0.0 for k_ in ideas.WORLD_REGIONS},
               "ref_regions": ideas.WORLD_REGIONS, "has_portfolio": rp is not None, "as_of": time.time()}
        # what happened to each extra ticker, so the page can say so
        pend = set(getattr(engine, "_fund_job", set()) or set())
        scored = {r_["symbol"] for r_ in rows_}
        status = []
        for x in custom:
            f = fund.get(x)
            if x in base_list:
                st_ = "in_list"
            elif x in scored:
                st_ = "added"
            elif f and f.get("quote_type") and f["quote_type"] != "EQUITY":
                st_ = "not_stock"
            elif not f and x in pend:
                st_ = "loading"
            elif not f:
                st_ = "not_found"
            else:
                st_ = "no_data"
            status.append({"symbol": x, "status": st_, "name": (f or {}).get("name"),
                           "quote_type": (f or {}).get("quote_type")})
        out["custom"] = status
        _ideas_cache[ck] = (time.time(), out)
        return out

    # ------------------------------------------------------------------ Telegram alerts
    def _watch_extra() -> list[str]:
        return [str(x).upper() for x in ((db.get_settings().get("ranges") or {}).get("extra") or []) if x]

    def _crosses() -> list[dict]:
        """50/200-day state of every held ticker (and the Highs & lows watch list unless scope is "holdings")."""
        lots, _sells, _divs, fr = _context("EUR")
        held = sorted({x["symbol"] for x in lots if fr.remaining.get(x["id"], 0) > ledger.EPS
                       and x["symbol"] and x["manual_price"] is None})
        scope = monitor.config().get("cross_scope") or "all"
        syms = list(dict.fromkeys(held + ([s_ for s_ in _watch_extra() if SYMBOL_RE.match(s_)] if scope == "all" else [])))
        if not syms:
            return []
        hist = engine.history(syms, date.today() - timedelta(days=420))
        meta = engine.meta(syms)
        now = wk.local_now()
        out = []
        for s_ in syms:
            h = hist.get(s_)
            if h is None or h.empty:
                continue
            info = crosses.sma_cross(crosses.completed(h, now))
            if info:
                m = meta.get(s_) or {}
                out.append({"symbol": s_, "name": m.get("name"), "ccy": normalize_currency(m.get("currency"))[0],
                            "held": s_ in held, "info": info})
        return out

    def _alert_snapshot():
        """What the alerts check: the same portfolio and levels the page shows (shared snapshots)."""
        base = base_or_default(None)
        port = snap.get_or(f"port:{base}", QUOTE_TTL, lambda: _portfolio(base))
        rows, fx = port["positions"], port["fx"]
        try:
            lv = _levels_snap(900)
        except Exception as e:  # noqa: BLE001
            log.info("levels for alerts failed: %s", e)
            lv = {}
        st = db.get_settings()
        near = (st.get("alerts") or {}).get("near_pct") or (st.get("sell_targets") or {}).get("near") or 5
        try:
            auto = _auto_levels(lv, port)
        except Exception as e:  # noqa: BLE001
            log.warning("automatic exits for alerts failed: %s", e)
            auto = {}
        ev = alerts.evaluate(autoexit.apply(rows, auto), fx, lv, float(near), st.get("account_fees") or {})
        try:
            earn = earnings_view().get("items", [])
        except Exception as e:  # noqa: BLE001
            log.info("earnings for alerts failed: %s", e)
            earn = []
        try:
            cx = snap.get_or("crosses", 1800, _crosses)
        except Exception as e:  # noqa: BLE001
            log.info("crosses for alerts failed: %s", e)
            cx = []
        dist = {}
        for r in ev:
            if r["stop"] and r["price"]:
                d = (r["stop"] / r["price"] - 1) * 100
                if r["symbol"] not in dist or d > dist[r["symbol"]]:
                    dist[r["symbol"]] = d
        try:
            dvs = snap.get_or(f"divs:{base}", 3 * 3600, lambda: _dividends(base))["items"]
        except Exception as e:  # noqa: BLE001
            log.info("dividends for alerts failed: %s", e)
            dvs = []
        return {"base": base, "lots": ev, "earnings": earn, "stop_dist": dist, "crosses": cx, "port": port, "dividends": dvs,
                "auto_events": autox.state().get("events") or []}

    def _alert_summary() -> str:
        sn = _alert_snapshot()
        base, t = sn["base"], sn["port"]["totals"]
        unmon = monitor.config()["events"].get("unmonitored")
        act = [r for r in sn["lots"] if r["status"] in alerts.TITLE and (r["has"] or unmon)]
        soon = [x for x in sn["earnings"] if x.get("days") is not None and 0 <= x["days"] <= 7]
        asof = dt.datetime.fromtimestamp(sn["port"].get("as_of") or time.time(), wk.TZ)
        lines = [f"📊 <b>Portfolio</b> {alerts.fmt_money(t['value'], base)} <i>· as of {asof:%H:%M}</i>",
                 f"Today {alerts.fmt_signed(t.get('day_pnl'), base)} ({alerts.fmt_pct(t.get('day_pct'), 2)})",
                 f"Unrealized P&amp;L {alerts.fmt_signed(t.get('pnl'), base)} ({alerts.fmt_pct(t.get('pnl_pct'))})"
                 + (f" · incl. realized and dividends {alerts.fmt_signed(t.get('total_return'), base)}"
                    if abs((t.get('total_return') or 0) - (t.get('pnl') or 0)) > 0.005 else "")]
        if act:
            lines.append("")
            lines += [f"{alerts.EMO[r['status']]} {alerts.html.escape(r['symbol'] or '')} {alerts.title_of(r).lower()}{(' ' + alerts.direction_of(r)) if alerts.direction_of(r) else ''} · "
                      f"{alerts.fmt_money(r['price'], r['ccy'])}" for r in act]
        if soon:
            lines.append("")
            lines += [f"📅 {x['symbol']} earnings {x['next']}" for x in soon]
        recent = [x for x in sn["crosses"] if (x["info"].get("last") or {}).get("bars_ago", 99) <= 5]
        if recent:
            lines.append("")
            lines += [f"{alerts.EMO[x['info']['state']]} {alerts.html.escape(x['symbol'])} {x['info']['state']} cross on {x['info']['last']['date']}"
                      for x in recent]
        return "\n".join(lines)

    monitor = alerts.Monitor(db, _alert_snapshot, _alert_summary)
    app.state.alerts = monitor

    # ------------------------------------------------------------------ background worker
    def _held_crypto() -> bool:
        p = snap.get(f"port:{base_or_default(None)}", 86400)
        return bool(p and any(r.get("quote_type") == "CRYPTOCURRENCY" for r in p["positions"]))

    def _job_portfolio():
        b = base_or_default(None)
        snap.refresh(f"port:{b}", lambda: _portfolio(b))

    def _job_boards():
        b = base_or_default(None)
        for bd in db.list_boards():
            try:
                snap.refresh(f"heat:{bd['id']}:{b}", lambda: _heatmap(bd["id"], b))
            except Exception as e:  # noqa: BLE001
                log.info("board %s refresh failed: %s", bd.get("name"), e)

    def _job_moves():
        ex = ",".join(_watch_extra())
        snap.refresh(f"moves:{ex}", lambda: _moves(ex))

    def _job_performance():
        b = base_or_default(None)
        snap.refresh(f"perf:{b}", lambda: _performance(b))

    def _job_warm():
        """Keep the slower Portfolio sub-tabs ready (Risk, Exposure, Taxes), so they open at once."""
        b = base_or_default(None)
        rs = db.get_settings().get("risk") or {}
        years = int(rs.get("years") or 3)
        bench = str(rs.get("benchmark") or "IWDA.AS").upper()
        for key, fn in ((f"risk:{b}:{years}:{bench}", lambda: _risk_view(b, years, bench)),
                        (f"expo:{b}", lambda: _exposure_view(b)),
                        (f"tax:{date.today().year}", lambda: _tax_view(date.today().year))):
            try:
                snap.refresh(key, fn)
            except Exception as e:  # noqa: BLE001
                log.info("warming %s failed: %s", key, e)

    def _alert_iv() -> float:
        return max(5, int(monitor.config().get("interval_min") or 15)) * 60

    def _job_alerts():
        snap.refresh("crosses", _crosses)
        monitor.check()

    _watch_re = re.compile(r"^(port:[A-Z]{3}|heat:\d{1,9}:[A-Z]{3}|divs:[A-Z]{3}|pre:[A-Z]{3}|sym:[A-Z0-9^][A-Z0-9.\-=^]{0,19})$")

    def _refresh_key(key: str):
        kind, *rest = key.split(":")
        if kind == "port":
            snap.refresh(key, lambda: _portfolio(rest[0]))
        elif kind == "heat":
            snap.refresh(key, lambda: _heatmap(int(rest[0]), rest[1]))
        elif kind == "divs":
            snap.refresh(key, lambda: _dividends(rest[0]))
        elif kind == "pre":
            snap.refresh(key, lambda: _premarket(rest[0]))

    _live_last = [None]          # when the live job last refreshed something a page shows

    # ---- real-time ticks (app/stream.py): which tickers the open pages show, and the feed itself
    _stream_map: dict[str, list[str]] = {}       # feed symbol (IBCF.DE) -> our symbols (IBCF.MU)
    _stream_div: dict[str, float] = {}           # feed symbol -> divisor to major units (GBp → GBP)

    def _price_raw(sym: str):
        q = engine.quotes([sym]).get(sym)
        _, div = normalize_currency((engine.meta([sym]).get(sym) or {}).get("currency"))
        return q.price * div if q and q.ok else None

    def _make_feed():
        if provider == "mock":
            return streammod.MockFeed(_price_raw)
        import yfinance as yf
        return yf.WebSocket(verbose=False)

    def _on_ticks(batch: list[dict]):
        out = []
        for t in batch:
            div = _stream_div.get(t["s"])
            if div is None:
                div = _stream_div[t["s"]] = normalize_currency((engine.meta([t["s"]]).get(t["s"]) or {}).get("currency"))[1]
            for ours in _stream_map.get(t["s"], [t["s"]]):
                out.append({**t, "s": ours, "p": t["p"] / div})
        if out:
            _live_last[0] = time.time()
            bus.publish("ticks", {"ticks": out})

    streamer = streammod.Streamer(_make_feed, _on_ticks)

    # ---- Trade Republic: live prices for your TR holdings, mostly from Lang & Schwarz (app/trlive.py)
    _tr_fx: dict = {"at": 0.0, "rates": {}}
    # map: your TR holdings' ISIN -> [our symbols]; extra: other tickers on screen, ISIN -> [our symbols]
    # (both swapped whole, never edited in place, so readers on other threads see a consistent dict)
    # eur: our symbol -> (TR's euro price, TR's euro previous close), what Holdings values TR-priced rows with
    _tr = {"map": {}, "mapped": None, "extra": {}, "pending": [], "hist": {}, "eur": {}}
    LIVE_FRESH = 120.0

    def _tr_rate(ccy: str) -> float | None:
        """Multiplier from `ccy` into EUR (TR quotes in EUR), refreshed every minute."""
        if ccy == "EUR":
            return 1.0
        if time.time() - _tr_fx["at"] > 60:
            _tr_fx["rates"], _tr_fx["at"] = {}, time.time()
        if ccy not in _tr_fx["rates"]:
            _tr_fx["rates"][ccy] = engine.fx_rates({ccy}, "EUR").get(ccy)
        return _tr_fx["rates"][ccy]

    def _tr_all() -> dict[str, list[str]]:
        """ISIN -> our symbols: your TR holdings first, then the other tickers pages show (resolved by _tr_isin)."""
        out = {k: list(v) for k, v in _tr["extra"].items()}
        for k, v in _tr["map"].items():
            out[k] = list(dict.fromkeys(v + out.get(k, [])))
        return out

    def _tr_covered() -> set[str]:
        """Our tickers TR priced in the last 2 minutes (only those leave Yahoo's stream)."""
        now, mapped = time.time(), {s_ for v in _tr_all().values() for s_ in v}
        return {s_ for s_, (_, at, *_) in list(engine.live_px.items()) if s_ in mapped and now - at < LIVE_FRESH}

    def _on_tr_ticks(batch: list[dict]):
        """Runs on TRLive's flush thread (not the feed's event loop), so the network calls here can't stall it."""
        if tr.portfolio_at != _tr["mapped"]:     # new / refreshed holdings: (re)build the map once
            _tr["mapped"] = tr.portfolio_at
            try:
                _tr_mapping()
            except Exception as e:  # noqa: BLE001
                log.info("TR mapping failed: %s", e)
        out, m = [], _tr_all()
        for t in batch:
            for sym in m.get(t["isin"], []):
                q = engine.quotes([sym]).get(sym)
                ccy = (q.currency if q else None) or "EUR"
                r = _tr_rate(ccy)
                if not r:
                    continue
                conv = lambda v: v / r if v else None  # noqa: E731 — EUR → the listing's currency
                pre = t.get("pre")
                if pre and not 0.5 < t["p"] / pre < 2:      # not the same instrument / units: don't trust it
                    pre = None
                engine.set_live(sym, conv(t["p"]), t["t"] / 1000, conv(pre))   # the Pi's own totals use it too
                _tr["eur"][sym] = (t["p"], pre)
                out.append({"s": sym, "p": conv(t["p"]), "bid": conv(t["bid"]), "ask": conv(t["ask"]), "t": t["t"],
                            "pre": conv(pre), "src": "TR", "eur": t["p"], "eur_pre": pre, "venue": t.get("venue")})
        if out:
            _live_last[0] = time.time()
            bus.publish("ticks", {"ticks": out})

    def _tr_mapping() -> dict[str, dict]:
        """ISIN of each TR holding -> our symbol: your choice (settings.tr_map), else Yahoo's search for the ISIN
        (and the instrument's name) matched against the tickers you hold, preferring a 'Trade Republic' account.
        A failed match is retried when the tickers you hold change."""
        overrides = db.get_settings().get("tr_map") or {}
        lots = [x for x in db.list_positions() if x.get("symbol") and x.get("manual_price") is None]
        held = {x["symbol"].upper() for x in lots}
        held_sig = hashlib.sha1(",".join(sorted(held)).encode()).hexdigest()[:12]
        tr_acct = {x["symbol"].upper() for x in lots if re.search(r"trade\s*republic", x.get("account") or "", re.I)}
        out = {}
        for pos in tr.portfolio:
            isin = pos["isin"]
            if isin in overrides:
                out[isin] = {"symbol": overrides[isin] or None, "how": "yours"}
                continue
            name = (tr.instruments.get(isin) or {}).get("name")
            key = f"trmap:{isin}"
            hit = db.get_meta([key], 86400).get(key)
            stale = hit is None or (hit.get("symbol") and hit["symbol"] not in held) \
                or (not hit.get("symbol") and (hit.get("held") != held_sig or (name and not hit.get("named"))))
            if stale:
                cands = []
                try:
                    cands = [r["symbol"].upper() for r in prov.search(isin, limit=15)]
                    if name:
                        cands += [r["symbol"].upper() for r in _listings_by_name(name, set())]
                except Exception:  # noqa: BLE001
                    pass
                pick = next((c for c in cands if c in tr_acct), None) or next((c for c in cands if c in held), None)
                hit = {"symbol": pick, "held": held_sig, "named": bool(name)}
                db.put_meta(key, hit)
            out[isin] = {"symbol": hit.get("symbol"), "how": "auto" if hit.get("symbol") else None}
        new: dict[str, list[str]] = {}
        for isin, mm in out.items():
            if mm["symbol"]:
                new.setdefault(isin, []).append(mm["symbol"])
        _tr["map"] = new
        return out

    # ---- any ticker on screen -> its Trade Republic instrument (ISIN), so TR can price it too
    TR_TYPES = {"EQUITY": "stock", "ETF": "fund", "MUTUALFUND": "fund", "CRYPTOCURRENCY": "crypto"}

    def _tr_isin_known(sym: str) -> dict | None:
        """What's decided for `sym` without asking TR: your choice, a TR holding, an ISIN ticker, or the cache.
        None = not looked up yet."""
        sym = sym.upper()
        mine = db.get_settings().get("tr_isin") or {}
        if sym in mine:
            return {"isin": mine[sym] or None, "how": "yours"}
        for isin, syms in _tr["map"].items():
            if sym in syms:
                return {"isin": isin, "how": "holding"}
        root = sym.split(".")[0]
        if ISIN_RE.match(root):
            return {"isin": root, "how": "isin"}
        key = f"trisin:{sym}"
        hit = db.get_meta([key], 7 * 86400).get(key)
        if hit and (hit.get("isin") or time.time() - hit.get("at", 0) < 86400):   # a miss is retried after a day
            return hit
        return None

    def _tr_eur_price(sym: str) -> float | None:
        """Our own (Yahoo) price in EUR, ignoring TR's, to check a TR instrument against."""
        q = engine.quotes([sym], live=False).get(sym)
        if not (q and q.ok and q.price):
            return None
        r = _tr_rate(q.currency or "EUR")
        return q.price * r if r else None

    def _tr_isin_lookup(sym: str) -> dict:
        """Ask TR: search by ticker and name, keep the instrument whose ticker matches (or, failing that, whose
        price is within 2.5% of ours). Cached a week; a miss for a day."""
        sym = sym.upper()
        meta = engine.meta([sym]).get(sym) or {}
        qt = (meta.get("quote_type") or "").upper()
        key = f"trisin:{sym}"
        if sym.startswith("^") or "=" in sym or qt not in TR_TYPES:
            hit = {"isin": None, "how": "not on TR", "at": time.time()}
            db.put_meta(key, hit)
            return hit
        typ = TR_TYPES[qt]
        root = re.split(r"[.\-]", sym)[0]
        queries = list(dict.fromkeys(q_ for q_ in (root, meta.get("name")) if q_))
        cands: list[str] = []
        for q_ in queries:
            res = tr.ask("search", q_, typ)
            for r in (res.get("results") or res.get("items") or []):
                i = r.get("isin") or r.get("instrumentId")
                if i and i not in cands:
                    cands.append(i)
        cands = cands[:6]
        ours = _tr_eur_price(sym)
        pick, how = None, None
        for isin in cands:
            d = tr.details(isin)
            names = {d.get("intl"), d.get("home"), *(d.get("symbols") or [])} - {None, ""}
            if root in names or (typ == "crypto" and isin.startswith(f"XF000{root}")):
                pick, how = isin, "ticker"
                break
        if pick is None and ours:
            for isin in cands[:3]:
                d = tr.details(isin)
                if not d.get("venue"):
                    continue
                try:
                    p = trlive.tick_price(tr.ask("ticker", isin, d["venue"], timeout=6))[0]
                except Exception:  # noqa: BLE001
                    p = None
                if p and abs(p / ours - 1) < 0.025:
                    pick, how = isin, "price"
                    break
        hit = {"isin": pick, "how": how or "no match", "at": time.time(),
               "name": (tr.instruments.get(pick) or {}).get("name") if pick else None}
        db.put_meta(key, hit)
        return hit

    def _tr_resolver():
        """Background: look up the tickers pages show that aren't decided yet, a few at a time."""
        while True:
            time.sleep(2)
            if not tr.connected:
                continue
            for sym in list(_tr["pending"])[:3]:
                try:
                    if _tr_isin_known(sym) is None:
                        _tr_isin_lookup(sym)
                except Exception as e:  # noqa: BLE001
                    log.info("TR lookup for %s failed: %s", sym, e)
                    db.put_meta(f"trisin:{sym}", {"isin": None, "how": "lookup failed", "at": time.time()})
                _tr["pending"] = [x for x in _tr["pending"] if x != sym]

    def _tr_sync_wanted(syms) -> None:
        """Price these tickers from TR (besides your TR holdings): decided ones are subscribed, others queued."""
        extra: dict[str, list[str]] = {}
        pending = []
        held = {x for v in _tr["map"].values() for x in v}
        for s_ in dict.fromkeys(x.upper() for x in syms if x):
            if s_ in held:
                continue
            k = _tr_isin_known(s_)
            if k is None:
                pending.append(s_)
            elif k.get("isin"):
                extra.setdefault(k["isin"], []).append(s_)
        _tr["extra"], _tr["pending"] = extra, pending
        now = time.time()
        _bonds["want"] = {i: u for i, u in list(_bonds["want"].items()) if u > now}
        bond_isins = list(_bonds["want"])[:80]                                            # the Bonds tab
        tr.want(set(extra) | set(bond_isins))

    # ---- Bonds tab: bonds Trade Republic sells (app/bonds.py)
    _bonds: dict = {"search": {}, "todo": [], "want": {}, "rows": {}, "raw": {}}
    BOND_PAGE = 50

    def _bond_facts(isin: str) -> dict | None:
        key = f"trbond:{isin}"
        return db.get_meta([key], 2 * 86400).get(key)

    def _bond_worker():
        """Background: TR's details for each listed bond, once (cached two days), a few a second."""
        while True:
            time.sleep(0.25)
            if not tr.connected or not _bonds["todo"]:
                time.sleep(1)
                continue
            isin = _bonds["todo"].pop(0)
            if _bond_facts(isin):
                continue
            try:
                det = tr.ask("instrument_details", isin)
            except Exception as e:  # noqa: BLE001
                log.info("bond details %s: %s", isin, e)
                continue
            _bonds["raw"][isin] = det
            if len(_bonds["raw"]) > 300:
                _bonds["raw"].pop(next(iter(_bonds["raw"])))
            db.put_meta(f"trbond:{isin}", bondsmod.parse(isin, det, _bonds["rows"].get(isin)))

    def _bond_item(isin: str, row: dict) -> dict:
        f = _bond_facts(isin)
        loading = f is None
        if loading and isin not in _bonds["todo"]:
            _bonds["todo"].append(isin)
        f = f or {"isin": isin, "name": row.get("name"), "kind": None}
        t = tr.latest.get(isin) or {}
        last, bid, ask = t.get("p"), t.get("bid"), t.get("ask")
        if ask and bid and ask / bid > 1.05:          # venue closed: a one-sided quote isn't a price to buy at
            ask = None
        buy = ask or last
        return {**f, "years": bondsmod.years_left(f.get("maturity")),
                "next_coupon": bondsmod.next_coupon(f.get("maturity"), f.get("freq") or 1) if f.get("maturity") else None,
                "price": last, "bid": bid, "ask": t.get("ask"), "price_t": t.get("t"),
                "ytm": bondsmod.ytm(buy, f.get("coupon"), f.get("maturity"), f.get("freq") or 1),
                "ytm_at": "ask" if ask else "last" if last else None, "loading": loading}

    @app.get("/api/bonds")
    def bonds_list(q: str = "", page: int = 1):
        """Bonds TR sells matching `q` (name, issuer, country or ISIN; empty = TR's own order), with TR's live price
        and the yield to maturity if you bought at the ask now. Details and prices fill in over a few seconds."""
        if not tr.connected:
            return {"connected": False, "state": tr.state(), "items": [], "has_more": False}
        q = q.strip()[:80]
        page = max(1, min(int(page), 40))
        key = (q.lower(), page)
        hit = _bonds["search"].get(key)
        if hit and time.time() - hit[0] < 6 * 3600:
            rows, total = hit[1], hit[2]
        else:
            try:
                res = tr.ask("search", q, "bond", page, BOND_PAGE)
            except Exception as e:  # noqa: BLE001
                raise HTTPException(502, f"Trade Republic search failed: {e}"[:200]) from None
            rows = [r for r in (res.get("results") or res.get("items") or []) if r.get("isin") or r.get("instrumentId")]
            total = res.get("resultCount") or res.get("totalCount")
            _bonds["search"][key] = (time.time(), rows, total)
        until = time.time() + 120
        items = []
        for r in rows:
            isin = r.get("isin") or r.get("instrumentId")
            _bonds["rows"][isin] = r
            _bonds["want"][isin] = until                          # live prices while the tab shows them
            items.append(_bond_item(isin, r))
        more = (total or 0) > page * BOND_PAGE if total else len(rows) == BOND_PAGE
        return {"connected": True, "items": items, "page": page, "total": total, "has_more": more,
                "pending": sum(1 for i in items if i["loading"])}

    @app.get("/api/bonds/raw")
    def bonds_raw(isin: str):
        """What TR returned for one bond (details, bondInfo, quote): to check the fields the Bonds tab reads."""
        isin = isin.strip().upper()
        if not re.match(r"^[A-Z]{2}[A-Z0-9]{9}\d$", isin):
            raise HTTPException(400, "Not an ISIN")
        det = _bonds["raw"].get(isin) or _tr_call(tr.ask, "instrument_details", isin)
        venue = (tr.instruments.get(isin) or {}).get("venue")
        quote = None
        if venue:
            try:
                quote = tr.ask("ticker", isin, venue, timeout=6)
            except Exception as e:  # noqa: BLE001
                quote = {"error": str(e)[:120]}
        return {"isin": isin, "venue": venue, "bondInfo": det.get("bondInfo"), "parsed": bondsmod.parse(isin, det),
                "quote": quote, "detail_keys": sorted(det.keys()),
                "details": {k: det.get(k) for k in ("name", "shortName", "issuer", "issuerDisplayName", "typeId",
                                                     "notionalCurrency", "exchangeIds", "tags", "instrumentCategory")}}

    def _tr_bars(sym: str, timeframe: str, step_s: int) -> pd.DataFrame | None:
        """Intraday OHLCV from TR's price history ('1d' = the last session, '5d' = five), converted to the listing's
        currency, at `step_s` seconds per bar. None when TR doesn't have it (then the caller uses Yahoo)."""
        if not tr.connected:
            return None
        sym = sym.upper()
        isin = next((i for i, v in _tr_all().items() if sym in v), None) or (_tr_isin_known(sym) or {}).get("isin")
        ins = tr.instruments.get(isin or "") or {}
        if not isin or not ins.get("venue"):
            return None
        q = engine.quotes([sym]).get(sym)
        r = _tr_rate((q.currency if q else None) or "EUR")
        if not r:
            return None
        ck = (isin, timeframe, step_s)
        hit = _tr["hist"].get(ck)
        if hit and time.time() - hit[0] < 60:
            df = hit[1]
        else:
            df = None
            for res in (step_s * 1000, None):                 # the bar size we want, else TR's default
                try:
                    payload = tr.ask("performance_history", isin, timeframe, ins["venue"], res)
                except Exception:  # noqa: BLE001
                    continue
                rows = payload.get("aggregates") or []
                if not rows:
                    continue
                got = int(payload.get("resolution") or 0) // 1000
                if got and got > step_s:
                    break                                     # coarser than asked: not useful
                df = pd.DataFrame({"open": [float(x.get("open") or x.get("close")) for x in rows],
                                   "high": [float(x.get("high") or x.get("close")) for x in rows],
                                   "low": [float(x.get("low") or x.get("close")) for x in rows],
                                   "close": [float(x.get("close")) for x in rows],
                                   "volume": [float(x.get("volume") or 0) for x in rows]},
                                  index=pd.to_datetime([int(x["time"]) for x in rows], unit="ms", utc=True))
                break
            _tr["hist"][ck] = (time.time(), df)
        if df is None or df.empty:
            return None
        out = df.copy()
        for c in ("open", "high", "low", "close"):
            out[c] = out[c] / r
        if len(out) > 1 and (out.index[1] - out.index[0]).total_seconds() < step_s:
            out = out.resample(f"{step_s}s", origin="start_day").agg(
                {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna(subset=["close"])
        return out

    def _tr_venue_label(sym: str) -> str:
        isin = next((i for i, v in _tr_all().items() if sym.upper() in v), None)
        v = (tr.instruments.get(isin or "") or {}).get("venue")
        return f"{'Lang & Schwarz' if v in (None, 'LSX') else v} via Trade Republic"

    def _demo_eur(isin: str) -> float | None:
        """Demo mode: the fake TR feed starts from the dashboard's own price of the ticker an ISIN maps to."""
        sym = next(iter(_tr_all().get(isin) or []), None)
        q = engine.quotes([sym], live=False).get(sym) if sym else None
        r = _tr_rate(q.currency or "EUR") if q and q.ok else None
        return q.price * r if r else None

    # ---- dashboard PIN lock (app/auth.py); the same PIN encrypts the Trade Republic session
    vault = trlive.Vault(db, trlive.load_pepper(os.path.dirname(os.path.abspath(db.path)) if hasattr(db, "path") else DATA_DIR))
    auth = authmod.Auth(vault, lambda: float((db.get_settings().get("auth") or {}).get("idle_minutes") or 10),
                        enabled=REQUIRE_PIN if require_pin is None else require_pin)
    app.state.auth = auth
    tr = trlive.TRLive(db, vault, _on_tr_ticks, key=lambda: auth.key,
                       api_factory=(lambda ph, pin: trlive.FakeTRApi(ph, pin, price_of=_demo_eur)) if provider == "mock" else None)
    app.state.tr = tr
    import threading as _th
    _th.Thread(target=_tr_resolver, name="stonks-tr-resolve", daemon=True).start()
    _th.Thread(target=_bond_worker, name="stonks-tr-bonds", daemon=True).start()
    if auth.enabled:
        app.add_middleware(authmod.AuthMiddleware, auth=auth)       # outermost: nothing below runs while locked
    _stream_keep: list = [0.0, set()]           # keep-until time, last watched keys
    _tr_keep: list = [0.0, set()]
    app.state.streamer = streamer

    def _stream_symbols(keys) -> list[str]:
        """Our tickers behind the results open pages watch: holdings, the board shown, the chart / sheet open."""
        out: list[str] = []
        for key in keys:
            kind, _, rest = key.partition(":")
            if kind == "port":
                out += [x["symbol"] for x in db.list_positions() if x.get("symbol") and x.get("manual_price") is None]
            elif kind == "heat":
                bd = db.get_board(int(rest.split(":")[0]))
                out += [it["symbol"] for it in (bd or {}).get("items", [])]
            elif kind == "sym":
                out.append(rest)
        return list(dict.fromkeys(s_.upper() for s_ in out))[:150]

    def _job_live():
        """Results open pages are showing: refresh each one every live_seconds (dividends: every 10 min)."""
        live = live_seconds()
        watched = bus.watched() if live else set()
        engine.recent_ttl = min(BASE_QUOTE_TTL, max(5.0, live - 2)) if watched else BASE_QUOTE_TTL
        # keep the feed for 90 s after the last page went away (a hidden tab, a reload) so it doesn't flap
        if realtime() and watched:
            _stream_keep[0], _stream_keep[1] = time.time() + 90, set(watched)
        elif realtime() and time.time() < _stream_keep[0]:
            watched = set(_stream_keep[1]) | watched
        # Trade Republic prices every holding plus what open pages show, real-time mode or not
        tw = bus.watched()
        if tw:
            _tr_keep[0], _tr_keep[1] = time.time() + 90, set(tw)
        elif time.time() < _tr_keep[0]:
            tw = set(_tr_keep[1])
        if tr.connected:
            held = [x["symbol"] for x in db.list_positions() if x.get("symbol") and x.get("manual_price") is None]
            _tr_sync_wanted(held + _stream_symbols(tw))
        if realtime() and watched:
            covered = _tr_covered()
            ours = [s_ for s_ in _stream_symbols(watched) if s_ not in covered]      # TR's prices win while they flow
            m: dict[str, list[str]] = {}
            for s_ in ours:
                m.setdefault(engine.sources.get(s_, s_), []).append(s_)
            _stream_map.clear()
            _stream_map.update(m)
            streamer.set_symbols(m)
        else:
            streamer.set_symbols(())
        for key in sorted(k for k in watched if not k.startswith("sym:")):
            age = snap.age(key)
            if age is None or age >= (600 if key.startswith("divs:") else max(live - 1, 30) if key.startswith("pre:") else live - 1):
                try:
                    _refresh_key(key)
                    _live_last[0] = time.time()
                except HTTPException:
                    pass                                  # e.g. a board deleted in another tab
                except Exception as e:  # noqa: BLE001
                    log.info("live refresh %s failed: %s", key, e)

    wcfg = lambda: db.get_settings().get("worker") or {}  # noqa: E731
    worker = wk.Worker([
        wk.Job("portfolio", "Portfolio prices", _job_portfolio, QUOTE_TTL, 15 * 60, delay_s=10),
        wk.Job("levels", "Sell-target levels", lambda: snap.refresh("levels", _levels), 15 * 60, 2 * 3600, delay_s=40),
        wk.Job("alerts", "Telegram alerts", _job_alerts, _alert_iv, lambda: max(_alert_iv(), 3600), delay_s=70),
        wk.Job("moves", "Highs & lows", _job_moves, 15 * 60, 2 * 3600, delay_s=100),
        wk.Job("boards", "Markets heatmaps", _job_boards, 10 * 60, 2 * 3600,
               enabled=lambda: wcfg().get("boards", True) is not False, delay_s=130),
        wk.Job("dividends", "Dividends", lambda: snap.refresh(f"divs:{base_or_default(None)}", lambda: _dividends(base_or_default(None))),
               3 * 3600, 6 * 3600, delay_s=175),
        wk.Job("earnings", "Earnings dates", lambda: snap.refresh("earnings", _earnings), 6 * 3600, 6 * 3600, delay_s=160),
        wk.Job("performance", "P&L history", _job_performance, 3600, 6 * 3600, delay_s=190),
        wk.Job("warm", "Risk, exposure and taxes", _job_warm, 15 * 60, 2 * 3600, delay_s=220),
        wk.Job("summary", "Daily summary clock", monitor.tick, 60, 60, delay_s=30),
        wk.Job("live", "Live prices for open pages", _job_live, 3, 3, delay_s=0),
    ], busy=lambda: wk.in_busy_window() or _held_crypto())
    app.state.worker = worker
    if os.getenv("STONKS_NO_WARMUP") != "1":
        monitor.start()
        worker.start()
        streamer.start()

    @app.get("/api/worker")
    def worker_status():
        out = worker.status()
        p = snap.age(f"port:{base_or_default(None)}")
        out["portfolio_age"] = p
        st = streamer.status() if realtime() else None
        if st:
            st["per_symbol"] = {ours: v for feed, v in st["per_symbol"].items() for ours in _stream_map.get(feed, [feed])}
        if st is not None:
            st["why_idle"] = (None if st["symbols"] else "no page is open (the feed follows what open pages show; a hidden "
                              "browser tab disconnects after 90 s)" if not bus.clients() else "the open pages show no tickers")
        out["live"] = {"seconds": live_seconds(), "realtime": realtime(), "clients": bus.clients(), "watched": sorted(bus.watched()),
                       "last_refresh": _live_last[0], "stream": st}
        # the newest price refresh, whichever job did it (background every minute, or live for open pages)
        port_ok = next((j["last_ok"] for j in out["jobs"] if j["name"] == "portfolio"), None)
        out["fresh_at"] = max([t for t in (port_ok, _live_last[0]) if t], default=None)
        return out

    # ---- dashboard lock (app/auth.py)
    def _cookie(resp: Response, request: Request, tok: str | None):
        if tok is None:
            resp.delete_cookie(authmod.COOKIE, path="/")
        else:
            secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
            resp.set_cookie(authmod.COOKIE, tok, httponly=True, samesite="strict", secure=secure, path="/")

    def _auth_call(fn, *a):
        try:
            return fn(*a)
        except trlive.VaultError as e:
            raise HTTPException(400, str(e)) from None

    @app.get("/api/auth")
    def auth_status(request: Request):
        return auth.status(request.cookies.get(authmod.COOKIE))

    @app.post("/api/auth/setup")
    def auth_setup(body: PinSetIn, request: Request, response: Response):
        tok = _auth_call(auth.setup, body.new_pin)
        _cookie(response, request, tok)
        return auth.status(tok)

    @app.post("/api/auth/unlock")
    def auth_unlock(body: PinIn, request: Request, response: Response):
        tok, payload = _auth_call(auth.unlock, body.pin)
        _cookie(response, request, tok)
        try:
            tr.resume(payload)                    # the Trade Republic feed starts (or keeps running)
        except Exception as e:  # noqa: BLE001
            log.info("TR resume failed: %s", type(e).__name__)
        return auth.status(tok)

    @app.post("/api/auth/ping")
    def auth_ping(request: Request):
        """The page reports that you used it (clicks, keys, scrolling): that's what keeps the session open."""
        tok = request.cookies.get(authmod.COOKIE)
        auth.touch(tok)
        return {"remaining": auth.remaining(tok)}

    @app.post("/api/auth/lock")
    def auth_lock(request: Request, response: Response):
        auth.end(request.cookies.get(authmod.COOKIE))
        _cookie(response, request, None)
        return auth.status(None)

    @app.post("/api/auth/pin")
    def auth_pin(body: PinChangeIn, request: Request):
        tok = request.cookies.get(authmod.COOKIE)
        tr.save()                                 # the newest TR cookies go into the re-encrypted copy
        with vault.lock:
            _auth_call(auth.change_pin, tok, body.pin, body.new_pin)
        return auth.status(tok)

    @app.put("/api/auth/config")
    def auth_config(body: AuthConfigIn, request: Request):
        db.update_settings({"auth": {**(db.get_settings().get("auth") or {}), "idle_minutes": body.idle_minutes}})
        return auth.status(request.cookies.get(authmod.COOKIE))

    # ---- Trade Republic endpoints (no secret ever leaves the Pi: no cookies, no phone number, no PIN)
    def _tr_status():
        st = tr.status()
        mp = _tr_mapping() if tr.portfolio else {}
        lots = db.list_positions()
        sold: dict[tuple, float] = {}
        for x in db.list_transactions():                      # units sold are no longer held
            if (x.get("type") or "").upper() == "SELL" and x.get("symbol"):
                k = (x["symbol"].upper(), (x.get("account") or "").strip().lower())
                sold[k] = sold.get(k, 0.0) + float(x.get("quantity") or 0)

        def units(sym: str | None):
            """Units of `sym` in your Trade Republic account(s), or in all accounts if none is called that."""
            if not sym:
                return None
            mine = [x for x in lots if (x.get("symbol") or "").upper() == sym.upper()]
            tra = [x for x in mine if re.search(r"trade\s*republic", x.get("account") or "", re.I)]
            use = tra or mine
            if not use:
                return None
            accts = {(x.get("account") or "").strip().lower() for x in use}
            return sum(float(x["quantity"] or 0) for x in use) - sum(v for (s_, a), v in sold.items() if s_ == sym.upper() and a in accts)

        st["held"] = sorted({x["symbol"].upper() for x in lots if x.get("symbol") and x.get("manual_price") is None})
        st["positions"] = []
        for p in tr.portfolio:
            m = mp.get(p["isin"]) or {}
            ins = tr.instruments.get(p["isin"]) or {}
            st["positions"].append({**p, "name": ins.get("name"), "venue": ins.get("venue"), "issue": ins.get("error"),
                                    "symbol": m.get("symbol"), "how": m.get("how"), "dash_qty": units(m.get("symbol"))})
        # the other tickers TR prices: everything else you hold, and what open pages show
        now = time.time()
        others = []
        for isin, syms in _tr["extra"].items():
            ins = tr.instruments.get(isin) or {}
            for s_ in syms:
                lv = engine.live_px.get(s_)
                others.append({"symbol": s_, "isin": isin, "name": ins.get("name"), "venue": ins.get("venue"),
                               "issue": ins.get("error"), "how": (_tr_isin_known(s_) or {}).get("how"),
                               "live": bool(lv and now - lv[1] < LIVE_FRESH)})
        for s_ in _tr["pending"]:
            others.append({"symbol": s_, "isin": None, "how": "looking up", "live": False})
        mine = db.get_settings().get("tr_isin") or {}
        for s_, v in mine.items():
            if not v:
                others.append({"symbol": s_, "isin": None, "how": "yours", "live": False})
        st["others"] = sorted(others, key=lambda x: (not x["live"], x["symbol"]))
        st["not_on_tr"] = sorted({s_ for s_ in _stream_symbols(_tr_keep[1]) if (_tr_isin_known(s_) or {}).get("how") in ("not on TR", "no match", "lookup failed")})
        return st

    def _tr_call(fn, *a):
        try:
            return fn(*a)
        except trlive.VaultError as e:
            raise HTTPException(400, str(e)) from None
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            log.info("TR call failed: %s", type(e).__name__)
            raise HTTPException(502, f"Trade Republic: {type(e).__name__}: {str(e)[:160]}") from None

    @app.get("/api/tr")
    def tr_status():
        return _tr_status()

    @app.post("/api/tr/login")
    def tr_login(body: TRLoginIn):
        _tr_call(tr.start_login, body.phone, body.tr_pin)
        return _tr_status()

    @app.post("/api/tr/login/code")
    def tr_login_code(body: TRCodeIn):
        _tr_call(tr.submit_code, body.code)
        return _tr_status()

    @app.post("/api/tr/reconnect")
    def tr_reconnect():
        _tr_call(tr.resume)
        return _tr_status()

    @app.post("/api/tr/disconnect")
    def tr_disconnect():
        tr.disconnect()
        engine.drop_live([s_ for v in _tr["map"].values() for s_ in v])   # back to Yahoo's prices now
        return _tr_status()

    @app.get("/api/tr/quote")
    def tr_quote(symbol: str):
        """Compare with the TR app: TR's raw prices for a ticker (EUR), how they're converted, and what the
        dashboard shows next to Yahoo's own figures."""
        sym = symbol.strip().upper()
        isin = next((i for i, v in _tr_all().items() if sym in v), None)
        raw = dict(tr.latest.get(isin) or {}) if isin else {}
        yq = engine.quotes([sym], live=False).get(sym)
        q = engine.quotes([sym]).get(sym)
        ccy = (yq.currency if yq else None) or "EUR"
        r = _tr_rate(ccy)
        lv = engine.live_px.get(sym)
        return {"symbol": sym, "isin": isin, "instrument": tr.instruments.get(isin or "") or None,
                "tr_eur": {k: raw.get(k) for k in ("p", "bid", "ask", "pre", "t")} if raw else None,
                "tr_day_pct": (raw["p"] / raw["pre"] - 1) * 100 if raw.get("p") and raw.get("pre") else None,
                "currency": ccy, "eur_per_unit": r,
                "shown": {"price": q.price if q and q.ok else None, "prev_close": q.prev_close if q else None,
                          "day_pct": (q.changes or {}).get("1D") if q else None,
                          "from_tr": bool(lv and engine.live_fresh(sym)),
                          "tr_age_s": round(time.time() - lv[1]) if lv else None},
                "yahoo": {"price": yq.price if yq and yq.ok else None, "prev_close": yq.prev_close if yq else None,
                          "day_pct": (yq.changes or {}).get("1D") if yq else None, "last_bar": yq.last_date if yq else None,
                          "via": engine.sources.get(sym)}}

    @app.get("/api/tr/venues")
    def tr_venues(symbol: str):
        """Every venue TR lists a ticker's instrument on, with TR's raw quote there (EUR): to find which one the
        TR app shows when the dashboard's price differs."""
        sym = symbol.strip().upper()
        isin = next((i for i, v in _tr_all().items() if sym in v), None) or (_tr_isin_known(sym) or {}).get("isin")
        if not isin:
            raise HTTPException(404, f"No Trade Republic instrument for {sym}")
        det = _tr_call(tr.ask, "instrument_details", isin)
        ids = det.get("exchangeIds") or [e.get("slug") for e in det.get("exchanges") or [] if e.get("slug")]
        quotes = {}
        for v in ids:
            try:
                raw = tr.ask("ticker", isin, v, timeout=6)
                quotes[v] = {k: raw.get(k) for k in ("last", "bid", "ask", "pre", "open", "close", "qualityId") if k in raw}
            except Exception as e:  # noqa: BLE001
                quotes[v] = {"error": f"{type(e).__name__}: {e}"[:120]}
        return {"symbol": sym, "isin": isin, "used": (tr.instruments.get(isin) or {}).get("venue"),
                "tradingVenue": det.get("tradingVenue"), "primaryExchange": det.get("primaryExchange"),
                "exchangeIds": ids, "exchanges": det.get("exchanges"), "quotes": quotes,
                "detail_keys": sorted(det.keys())}

    @app.get("/api/tr/lookup")
    def tr_lookup(symbol: str):
        """Look a ticker up on Trade Republic now (ignores the cache): which instrument, and how it was matched."""
        sym = symbol.strip().upper()
        if not SYMBOL_RE.match(sym):
            raise HTTPException(400, "Invalid ticker")
        known = _tr_isin_known(sym)
        if known and known.get("how") in ("yours", "holding", "isin"):
            hit = known
        else:
            hit = _tr_call(_tr_isin_lookup, sym)
        isin = hit.get("isin")
        ins = _tr_call(tr.details, isin) if isin else {}
        return {"symbol": sym, **hit, "instrument": ins}

    @app.put("/api/tr/config")
    def tr_config(body: TRConfigIn):
        if body.isin is not None:                              # ticker -> ISIN (or "none" / "auto")
            mine = db.get_settings().get("tr_isin") or {}
            for sym, v in body.isin.items():
                sym = sym.strip().upper()
                v = (v or "").strip().upper()
                if not SYMBOL_RE.match(sym):
                    raise HTTPException(400, f"Invalid ticker: {sym}")
                if v in ("", "AUTO"):
                    mine.pop(sym, None)
                    db.put_meta(f"trisin:{sym}", {})           # look it up again
                elif v == "NONE":
                    mine[sym] = ""
                elif re.match(r"^[A-Z]{2}[A-Z0-9]{9}\d$", v):
                    mine[sym] = v
                else:
                    raise HTTPException(400, f"Not an ISIN: {v}")
            db.update_settings({"tr_isin": mine})
            gone = {s_ for s_, v in mine.items() if not v}
            engine.drop_live(gone)
        cur = db.get_settings().get("tr_map") or {}
        for isin, sym in (body.map or {}).items():
            if not re.match(r"^[A-Z]{2}[A-Z0-9]{9}\d$", isin):
                raise HTTPException(400, f"Not an ISIN: {isin}")
            if sym in (None, "", "auto"):
                cur.pop(isin, None)
            elif sym == "none":                                # don't use TR's price for this holding
                cur[isin] = ""
            else:
                cur[isin] = sym.strip().upper()
        db.update_settings({"tr_map": cur})
        _tr["mapped"] = None                                   # rebuild on the next tick
        old = {s_ for v in _tr["map"].values() for s_ in v}
        out = _tr_status()
        engine.drop_live(old - {s_ for v in _tr["map"].values() for s_ in v})
        return out

    @app.get("/api/stream/test")
    def stream_test(symbols: str = "AAPL,BTC-USD", seconds: float = 10):
        """Check Yahoo's real-time feed from the Pi without any page: connect, subscribe, listen for `seconds`
        and report what arrived. curl 'localhost:8010/api/stream/test?symbols=ASML.AS,BTC-USD&seconds=15'"""
        import threading as _th
        syms = [x.strip().upper() for x in symbols.split(",") if x.strip() and SYMBOL_RE.match(x.strip().upper())][:20]
        feed_syms = {engine.sources.get(s_, s_): s_ for s_ in syms}
        got: dict[str, list] = {}
        closing: list = []                       # set when we close the socket ourselves (not an error)
        res = {"symbols": syms, "feed_symbols": sorted(feed_syms), "connected": False, "error": None, "messages": 0}
        t0 = time.time()
        try:
            ws = _make_feed()
            ws.subscribe(sorted(feed_syms))
            res["connected"] = True
            res["connect_s"] = round(time.time() - t0, 2)

            def handler(d):
                if d.get("id"):
                    got.setdefault(d["id"], []).append({k: d.get(k) for k in ("price", "time", "market_hours", "change_percent")})

            def run():
                try:
                    ws.listen(handler)
                except Exception as e:  # noqa: BLE001
                    if not res["error"] and not closing:
                        res["error"] = f"listen: {type(e).__name__}: {e}"[:300]
            th = _th.Thread(target=run, daemon=True)
            th.start()
            th.join(max(2.0, min(float(seconds), 60.0)))
            closing.append(1)
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass
        except Exception as e:  # noqa: BLE001
            res["error"] = f"{type(e).__name__}: {e}"[:300]
        res["messages"] = sum(len(v) for v in got.values())
        res["per_symbol"] = {s_: {"messages": len(got.get(f, [])), "last": (got.get(f) or [None])[-1]} for f, s_ in feed_syms.items()}
        res["seconds"] = round(time.time() - t0, 1)
        return res

    @app.get("/api/events")
    async def events(request: Request, watch: str = "", limit: int = 0):
        """Server-Sent Events stream. `watch`: comma-separated results this page shows (port:EUR, heat:3:EUR,
        divs:EUR); they're refreshed every live_seconds while the page is open, and every refresh is announced:
        event "update" {key, at, changed} — `changed` false means the prices didn't move, only the time.
        Event "clear": something was edited (here or in another tab), reload. A comment line every 15 s keeps
        proxies from closing the connection. `limit` closes the stream after that many events (tests)."""
        import asyncio
        import json as _json
        def norm(x):
            k, _, r = x.strip().partition(":")
            return f"{k.lower()}:{r.upper()}"
        keys = [k for k in dict.fromkeys(norm(x) for x in watch.split(",") if x.strip()) if _watch_re.match(k)][:6]
        sub = bus.subscribe(keys)
        if any((snap.age(k) or 1e9) > max(5, live_seconds() - 1) for k in keys):
            worker.run_now("live")

        def fmt(kind, data):
            return f"event: {kind}\ndata: {_json.dumps(data)}\n\n"

        tok = request.cookies.get(authmod.COOKIE)

        async def gen():
            n = 0
            try:
                yield "retry: 3000\n\n"
                yield fmt("hello", {"watch": keys, "live_seconds": live_seconds(), "realtime": realtime(),
                                    "ages": {k: snap.age(k) for k in keys}})
                while not limit or n < limit:
                    if await request.is_disconnected() or not auth.valid(tok):
                        break                             # gone, or the dashboard locked
                    try:
                        ev = await asyncio.wait_for(sub.q.get(), 15)
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
                        continue
                    if ev["kind"] == "update" and ev["key"] not in keys and not ev["key"].startswith(("divs:", "pre:")):
                        continue                          # only what this page shows
                    n += 1
                    yield fmt(ev["kind"], ev)
            finally:
                bus.unsubscribe(sub)
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/worker/run")
    def worker_run(job: str | None = None):
        if job and job not in worker.jobs:
            raise HTTPException(404, "unknown job")
        return {"scheduled": worker.run_now(job)}

    def _crosses_safe() -> list:
        try:
            return snap.get_or("crosses", 1800, _crosses)
        except Exception as e:  # noqa: BLE001
            log.info("crosses failed: %s", e)
            return []

    def _alerts_status():
        m = monitor
        cfg = m.config()
        me = None
        if m.token():
            try:
                me = m.tg.me()
            except Exception as e:  # noqa: BLE001
                m.last_error = str(e)
        p = m.pairing if m.pairing and time.time() < m.pairing["until"] else None
        st = m.state()
        return {"config": {k: v for k, v in cfg.items()}, "token": m.token_source(),
                "bot": {"username": me.get("username"), "name": me.get("first_name")} if me else None,
                "pairing": ({"code": p["code"], "until": p["until"],
                             "link": f"https://t.me/{me['username']}?start={p['code']}" if me else None} if p else None),
                "linked": bool(cfg.get("chat_id")), "last_check": m.last_check, "last_error": m.last_error,
                "muted_until": st.get("muted_until") or None, "log": m.log()[:20],
                "crosses": [{"symbol": x["symbol"], "held": x["held"], **{k: x["info"][k] for k in ("state", "gap_pct", "last", "as_of")}}
                            for x in _crosses_safe()],
                "worker": {j["name"]: {"last_ok": j["last_ok"], "error": j["last_error"]} for j in worker.status()["jobs"]}}

    @app.get("/api/alerts")
    def alerts_get():
        return _alerts_status()

    @app.put("/api/alerts/config")
    def alerts_config(body: AlertCfgIn):
        patch = body.model_dump(exclude_unset=True)
        if "summary_time" in patch and not patch["summary_time"]:
            patch["summary_time"] = None
        if "events" in patch:
            patch["events"] = {**monitor.config()["events"], **patch["events"]}
        monitor.save_config(patch)
        return _alerts_status()

    @app.post("/api/alerts/token")
    def alerts_token(body: TokenIn):
        if monitor.token_source() == "env":
            raise HTTPException(400, "The token is set with TELEGRAM_BOT_TOKEN in the environment; change it there.")
        tok = (body.token or "").strip()
        if tok and not __import__("re").fullmatch(r"\d{5,}:[A-Za-z0-9_-]{30,}", tok):
            raise HTTPException(400, "That doesn't look like a bot token (123456789:AA…) — copy it from @BotFather.")
        old = monitor.token()
        monitor.set_token(tok or None)
        if tok:
            try:
                monitor.tg.me(refresh=True)
            except Exception as e:  # noqa: BLE001
                monitor.set_token(old)
                raise HTTPException(400, f"Telegram rejected the token: {e}") from None
        else:
            monitor.save_config({"chat_id": None, "chat_name": None})
        return _alerts_status()

    @app.post("/api/alerts/link")
    def alerts_link():
        if not monitor.token():
            raise HTTPException(400, "Set the bot token first.")
        monitor.new_pairing()
        return _alerts_status()

    @app.post("/api/alerts/unlink")
    def alerts_unlink():
        monitor.save_config({"chat_id": None, "chat_name": None})
        return _alerts_status()

    @app.post("/api/alerts/test")
    def alerts_test():
        if not monitor.config().get("chat_id"):
            raise HTTPException(400, "Link a chat first.")
        ok = monitor.send("🔔 Test from <b>stonks-dash</b>: alerts reach this chat.\n\n" + _alert_summary(), "test")
        if not ok:
            raise HTTPException(502, monitor.last_error or "Telegram send failed")
        return _alerts_status()

    @app.post("/api/alerts/check")
    def alerts_check_now():
        if not monitor.config().get("chat_id"):
            raise HTTPException(400, "Link a chat first.")
        sent = monitor.check(force=True)
        return {"sent": len(sent), **_alerts_status()}

    # ------------------------------------------------------------------ daily moves (Holdings)
    @app.get("/api/moves")
    def moves_view(extra: str = ""):
        """Cached copy (refreshed in the background with the Highs & lows watch list) or a fresh computation."""
        key = f"moves:{extra.strip().upper()}"
        hit = snap.get(key, 120)
        if hit is not None and not (hit.get("missing") and (snap.age(key) or 0) > 30):
            return hit                    # a copy with tickers still missing is retried after 30 s
        return snap.refresh(key, lambda: _moves(extra))

    def _moves(extra: str = ""):
        """Per held symbol (plus `extra`, comma-separated tickers you don't hold): typical daily move over the last
        year, this week's best / worst day, and highs and lows over 15 days / 6 months / 1 year. A listing whose own
        Yahoo history is too short (common for Munich or other secondary listings) borrows the earlier part from
        another listing of the same fund or an ETF on the same index, like the Risk tab; `proxy` says which."""
        lots, _sells, _divs, fr = _context("EUR")
        held = sorted({x["symbol"] for x in lots if fr.remaining.get(x["id"], 0) > ledger.EPS
                       and x["symbol"] and x["manual_price"] is None})
        ext = [t for t in dict.fromkeys(t.strip().upper() for t in extra.split(",")) if t and SYMBOL_RE.match(t)][:40]
        ext = [t for t in ext if t not in held]
        _sync_sources(ext)
        syms = held + ext
        if not syms:
            return {"symbols": {}, "missing": {}, "extra": {}}
        since = date.today() - timedelta(days=380)
        hist = engine.history(syms, since - timedelta(days=20))
        meta = engine.meta(syms)
        quotes = engine.quotes(syms)
        px = {s_: ser.dropna() for s_, ser in hist.items() if ser is not None and not ser.dropna().empty}
        proxies = {}
        for s_ in syms:
            own = px.get(s_)
            if own is not None and len(own) and own.index[0] <= pd.Timestamp(since) + pd.Timedelta(days=30):
                continue
            q = quotes.get(s_)
            ccy = normalize_currency((meta.get(s_) or {}).get("currency") or (q.currency if q else None))[0]
            if not ccy:
                continue
            info = {s_: {"quote_type": (q.quote_type if q else None), "display_name": (q.name if q else None)}}
            try:     # in the fund's own currency: highs and lows are prices, not your FX
                used = _splice_proxies(ccy, px, [s_], meta, info, since)
            except Exception as e:  # noqa: BLE001
                log.warning("moves proxy for %s failed: %s", s_, e)
                used = {}
            if s_ in used:
                proxies[s_] = used[s_]
        bars = engine.bars([s_ for s_ in syms if s_ in px], since - timedelta(days=20))
        out, missing = {}, {}
        for s_ in syms:
            ser = px.get(s_)
            m = risk.daily_moves(levels.clean(ser), bars.get(s_)) if ser is not None and len(ser) else None
            if m:
                if s_ in proxies:
                    m["proxy"] = proxies[s_]
                if s_ in engine.sources:
                    m["source"] = engine.sources[s_]
                out[s_] = m
            else:
                missing[s_] = {"closes": int(len(ser)) if ser is not None else 0,
                               "first": ser.index[0].date().isoformat() if ser is not None and len(ser) else None}
        extra_info = {}
        for s_ in ext:
            q = quotes.get(s_)
            ok = bool(q and q.ok)
            extra_info[s_] = {"ok": ok or s_ in out, "name": (q.name if q else None) or s_,
                              "price": q.price if ok else None, "currency": q.currency if ok else None,
                              "day": (q.changes or {}).get("1D") if ok else None,
                              "quote_type": q.quote_type if q else None}
        return {"symbols": out, "missing": missing, "extra": extra_info, "as_of": time.time()}

    # ------------------------------------------------------------------ US pre-market & after-hours
    US_EXCHANGES = {"NMS", "NYQ", "NGM", "NCM", "ASE", "PCX", "BTS", "NAS", "NYS"}

    def _us_exchange(ex: str | None) -> bool | None:
        """Yahoo exchange code (NMS) or full name (NasdaqGS, NYSE Arca…); None when unknown (e.g. demo data)."""
        if not ex or ex == "MOCK":
            return None
        return ex.upper() in US_EXCHANGES or any(k in ex.upper() for k in ("NASDAQ", "NYSE", "BATS", "CBOE"))
    PRE_FUTURES = [("ES=F", "S&P 500 futures"), ("NQ=F", "Nasdaq 100 futures"), ("YM=F", "Dow Jones futures"),
                   ("RTY=F", "Russell 2000 futures"), ("^VIX", "VIX (expected volatility)"), ("CL=F", "Crude oil (WTI)"),
                   ("GC=F", "Gold"), ("EURUSD=X", "EUR / USD")]

    def _is_us(sym: str, meta: dict, q) -> bool:
        qt = (q.quote_type if q else None) or meta.get("quote_type")
        if qt not in ("EQUITY", "ETF"):
            return False
        us = _us_exchange(meta.get("exchange") or (q.exchange if q else None))
        return us if us is not None else ("." not in sym and ((q.currency if q else None) or meta.get("currency")) == "USD")

    @app.get("/api/premarket")
    def premarket_view(base: str | None = None):
        b = base_or_default(base)
        return snap.get_or(f"pre:{b}", 30, lambda: _premarket(b))

    def _premarket(base: str):
        """Where the US session stands (pre-market 04:00–09:30, regular, after-hours 16:00–20:00 New York, holidays
        included), index futures and other overnight gauges, and the pre-market / after-hours price of every US
        stock or ETF you hold or watch (Highs & lows list), with what the move means for your position."""
        now = int(time.time() * 1000)
        ny = sessions.build(["XNYS"])[0]
        wins = sorted([{"k": w["k"], "s": w["s"], "e": w["e"]} for w in ny.get("ext") or []]
                      + [{"k": "regular", "s": x["o"], "e": x["c"]} for x in ny.get("sessions") or []], key=lambda w: w["s"])
        cur = next((w for w in wins if w["s"] <= now < w["e"]), None)
        nxt = next((w for w in wins if w["s"] > now), None)
        phase = {"k": cur["k"] if cur else "closed", "until": cur["e"] if cur else (nxt["s"] if nxt else None),
                 "next": nxt["k"] if nxt else None, "next_at": nxt["s"] if nxt else None,
                 "holidays": ny.get("holidays") or [], "early": ny.get("early") or []}
        fq = engine.quotes([s_ for s_, _ in PRE_FUTURES])
        futures = [{"symbol": s_, "name": n, "ok": bool(fq.get(s_) and fq[s_].ok),
                    "price": fq[s_].price if fq.get(s_) and fq[s_].ok else None, "currency": fq[s_].currency if fq.get(s_) else None,
                    "change_pct": (fq[s_].changes or {}).get("1D") if fq.get(s_) else None,
                    "spark": fq[s_].spark[-20:] if fq.get(s_) else []} for s_, n in PRE_FUTURES]
        port = snap.get_or(f"port:{base}", QUOTE_TTL, lambda: _portfolio(base))
        held: dict = {}
        for r in port["positions"]:
            if r.get("symbol") and r.get("quote_type") != "MANUAL":
                a = held.setdefault(r["symbol"], {"units": 0.0, "value": 0.0, "name": r.get("display_name")})
                a["units"] += r.get("quantity") or 0
                a["value"] += r.get("value") or 0
        watch = [w for w in _watch_extra() if SYMBOL_RE.match(w) and w not in held]
        syms = list(held) + watch
        meta = engine.meta(syms) if syms else {}
        quotes = engine.quotes(syms) if syms else {}
        us = [s_ for s_ in syms if _is_us(s_, meta.get(s_) or {}, quotes.get(s_))]
        ext = engine.extended(us)
        fx = port.get("fx") or {}
        rows, impact = [], 0.0
        for s_ in us:
            e, q = ext.get(s_) or {}, quotes.get(s_)
            reg = (e.get("regular") or {}).get("price") or (q.price if q and q.ok else None)
            st = (e.get("state") or "").upper()
            kind, blk = None, None
            if st.startswith("PRE") and st != "PREPRE" and e.get("pre"):
                kind, blk = "pre", e["pre"]
            elif e.get("post") and (e["post"].get("time") or 0) >= ((e.get("regular") or {}).get("time") or 0):
                kind, blk = "post", e["post"]
            elif st == "PREPRE" and e.get("pre"):
                kind, blk = "pre", e["pre"]
            ccy = (q.currency if q else None) or "USD"
            h = held.get(s_)
            ch = (blk["price"] / reg - 1) * 100 if blk and reg else None
            imp = h["units"] * (blk["price"] - reg) * fx.get(ccy, 0) if h and blk and reg and fx.get(ccy) else None
            impact += imp or 0
            rows.append({"symbol": s_, "name": (q.name if q else None) or (h or {}).get("name") or s_, "held": bool(h),
                         "units": h["units"] if h else None, "value": h["value"] if h else None, "currency": ccy,
                         "state": st or None, "kind": kind, "regular": reg, "price": blk["price"] if blk else None,
                         "time": blk.get("time") if blk else None, "change_pct": ch, "impact": imp})
        rows.sort(key=lambda r: (not r["held"], -(abs(r["impact"] or 0)), -(abs(r["change_pct"] or 0))))
        us_value = sum(r["value"] or 0 for r in rows if r["held"])
        etfs = _etf_estimates(held, meta, quotes, fx, us)
        etf_impact = sum(r["impact"] or 0 for r in etfs)
        return {"base": base, "phase": phase, "futures": futures, "rows": rows, "etfs": etfs,
                "totals": {"etf_impact": etf_impact, "etf_value": sum(r["value"] or 0 for r in etfs if r["impact"] is not None),
                           "impact": impact, "us_value": us_value, "impact_pct": impact / us_value * 100 if us_value else None,
                           "portfolio_pct": impact / port["totals"]["value"] * 100 if port["totals"].get("value") else None},
                "as_of": time.time()}

    def _fund_session(sym: str):
        """(time zone, open, close) of a European fund listing; German regional listings follow Xetra."""
        sfx = sym.rsplit(".", 1)[-1] if "." in sym else ""
        if sfx in ("L", "IL"):
            return "Europe/London", (8, 0), (16, 30)
        return "Europe/Madrid", (9, 0), (17, 30)

    def _etf_estimates(held: dict, meta: dict, quotes: dict, fx: dict, us: list) -> list[dict]:
        """Funds you hold that aren't US listings: while their exchange is closed, the move their markets and
        currencies have made since the fund's last close (app/implied.py); while it's open, their own price."""
        overrides = db.get_settings().get("fund_profiles") or {}
        out, need, plan = [], set(), {}
        now = app.state.clock() if getattr(app.state, "clock", None) else pd.Timestamp.now(tz="UTC")   # tests set a clock
        for s_, h in held.items():
            m, q = meta.get(s_) or {}, quotes.get(s_)
            qt = (q.quote_type if q else None) or m.get("quote_type")
            if s_ in us or qt not in ("ETF", "MUTUALFUND") or not (q and q.ok):
                continue
            name = m.get("long_name") or m.get("name") or h.get("name") or s_
            _, prof = exposure.fund_profile(s_, {"display_name": h.get("name")}, m, {}, overrides)
            P = exposure.PROFILES.get(prof) or {}
            ccy = q.currency
            hedged = exposure.hedge_currency(name, ccy) == ccy
            g = ({"Gold": ("GC=F", "Gold futures", "USD", 1.0)} if prof == "gold"
                 else {} if P.get("asset") == "Bonds" else implied.gauges_for(P.get("countries") or {}, nasdaq=prof == "nasdaq100"))
            tz, op, cl = _fund_session(engine.sources.get(s_, s_))
            local = now.tz_convert(tz)
            last_day = pd.Timestamp(q.last_date) if q.last_date else local.normalize().tz_localize(None)
            t0 = pd.Timestamp(last_day.date()).tz_localize(tz) + pd.Timedelta(hours=cl[0], minutes=cl[1])
            is_open = local.weekday() < 5 and op <= (local.hour, local.minute) < cl and last_day.date() == local.date()
            plan[s_] = (h, q, name, prof, P, hedged, g, t0, is_open)
            if not is_open:
                need |= {v[0] for v in g.values()}
                if not hedged:
                    need |= {f"{ccy}{c}=X" for c in implied.FX_CCYS if c != ccy}
        series = {}
        if need:
            with ThreadPoolExecutor(max_workers=4) as ex:
                for s_, ser in zip(sorted(need), ex.map(lambda x: engine.intraday(x, "5d", "30m", 300), sorted(need))):
                    series[s_] = ser
        for s_, (h, q, name, prof, P, hedged, g, t0, is_open) in plan.items():
            ccy, rate = q.currency, fx.get(q.currency)
            row = {"symbol": s_, "name": name, "currency": ccy, "profile": P.get("label") or prof, "hedged": hedged,
                   "units": h["units"], "value": h["value"], "state": "open" if is_open else "closed",
                   "last_close": q.price, "last_close_at": int(t0.timestamp() * 1000), "move_pct": None,
                   "est_price": None, "impact": None, "drivers": [], "day_pct": (q.changes or {}).get("1D")}
            if not is_open and g:
                moves = {v[0]: implied.move_since(series.get(v[0]), t0) for v in g.values()}
                fxm = {c: implied.move_since(series.get(f"{ccy}{c}=X"), t0) for c in implied.FX_CCYS if c != ccy}
                est = implied.estimate(g, moves, {k: v for k, v in fxm.items() if v is not None}, ccy, hedged)
                if est["move"] is not None:
                    row.update(move_pct=est["move"] * 100, est_price=q.price * (1 + est["move"]),
                               impact=h["units"] * q.price * est["move"] * rate if rate else None,
                               covered_pct=est["covered"] * 100,
                               drivers=[{"country": d["country"], "label": d["label"], "weight_pct": d["weight"] * 100,
                                         "market_pct": d["market"] * 100, "fx_pct": d["fx"] * 100,
                                         "contribution_pct": d["contribution"] * 100} for d in est["drivers"][:8]])
            out.append(row)
        out.sort(key=lambda r: -(r["value"] or 0))
        return out

    # ------------------------------------------------------------------ detail chart (symbol sheet, mobile-first)
    CHART_RANGES = {   # range: (intraday period, bar, cache seconds) — None = daily closes
        "1D": ("5d", "5m", 60), "1W": ("5d", "30m", 120), "1M": ("1mo", "60m", 900), "1Y": None, "MAX": None}

    @app.get("/api/chart")
    def chart_view(symbol: str, range: str = "1Y"):  # noqa: A002 — the query parameter is called range
        """Line chart for one ticker: 1D (5-minute bars of the last session, against the previous close),
        1W (30-minute bars), 1M (hourly), 1Y (daily closes) and Max (weekly). `ref` is the value the change
        is measured from: the previous close for 1D, the first point otherwise."""
        sym = symbol.strip().upper()
        rng = range.strip().upper()
        if not SYMBOL_RE.match(sym) or rng not in CHART_RANGES:
            raise HTTPException(400, "Invalid ticker or range")
        _sync_sources([sym])
        q = engine.quotes([sym]).get(sym)
        meta = engine.meta([sym]).get(sym) or {}
        intraday = CHART_RANGES[rng] is not None
        ser, ref = None, None
        chart_src = None
        if intraday and rng in ("1D", "1W"):                # Trade Republic first, when it has the instrument
            try:
                tb = _tr_bars(sym, "1d" if rng == "1D" else "5d", 300 if rng == "1D" else 1800)
            except Exception as e:  # noqa: BLE001
                log.info("TR history for %s failed: %s", sym, e)
                tb = None
            if tb is not None and len(tb) > 1:
                ser, chart_src = tb["close"], _tr_venue_label(sym)
                ref = q.prev_close if rng == "1D" and q and q.ok and q.prev_close else None
        if intraday and chart_src is None:
            period, bar, ttl = CHART_RANGES[rng]
            ser = engine.intraday(sym, period, bar, ttl)
            if ser is not None and len(ser):
                if rng == "1D":
                    tz = sessions_tz(meta.get("exchange"))
                    local = ser.index.tz_convert(tz)
                    ser = ser[local.date == local[-1].date()]
                    ref = q.prev_close if q and q.ok and q.prev_close else None
                elif rng == "1W":
                    ser = ser[ser.index >= ser.index[-1] - pd.Timedelta(days=7)]
            else:
                intraday = False                    # no intraday data: fall back to daily closes
        if not intraday:
            days = {"1D": 10, "1W": 10, "1M": 35, "1Y": 366, "MAX": 365 * 40}[rng]
            start = date.today() - timedelta(days=days)
            h = engine.history([sym], start).get(sym)
            if h is not None and len(h):
                h = levels.clean(h[h.index >= pd.Timestamp(start)].dropna())
                if rng == "MAX" and len(h) > 600:
                    h = h.groupby(h.index.to_period("W")).tail(1)     # weekly, on real trading dates
                if rng in ("1D", "1W"):
                    h = h.iloc[-(2 if rng == "1D" else 6):]
                ser = h.tz_localize("UTC") if h.index.tz is None else h
        if ser is None or len(ser) == 0:
            raise HTTPException(404, f"No price history for {sym}")
        if len(ser) > 500:                          # enough for a phone-wide line
            ser = ser.iloc[np.unique(np.linspace(0, len(ser) - 1, 500).astype(int))]
        pts = [[int(t.timestamp() * 1000), round(float(v), 6)] for t, v in ser.items()]
        if ref is None:
            ref = pts[0][1]
        last = pts[-1][1]
        ccy = (q.currency if q else None) or normalize_currency(meta.get("currency"))[0]
        return {"symbol": sym, "name": (q.name if q else None) or meta.get("name") or sym, "currency": ccy,
                "quote_type": (q.quote_type if q else None) or meta.get("quote_type"), "range": rng,
                "intraday": intraday, "points": pts, "ref": ref, "last": last,
                "change": last - ref, "change_pct": (last / ref - 1) * 100 if ref else None,
                "price": q.price if q and q.ok else last, "prev_close": q.prev_close if q else None,
                "sector": meta.get("sector"), "industry": meta.get("industry"), "exchange": meta.get("exchange"),
                "source": engine.sources.get(sym), "chart_source": chart_src, "as_of": time.time()}

    def sessions_tz(exchange: str | None) -> str:
        """Time zone of a Yahoo exchange code, to cut 1D charts at the session's local date."""
        e = (exchange or "").upper()
        if _us_exchange(exchange) or e in ("PNK", "OQB") or "OTC" in e:
            return "America/New_York"
        if e in ("LSE", "IOB") or "LONDON" in e:
            return "Europe/London"
        if e in ("JPX", "TYO"):
            return "Asia/Tokyo"
        if e in ("HKG",):
            return "Asia/Hong_Kong"
        if e in ("CCC", "CCY"):
            return "UTC"
        return "Europe/Madrid"

    # ------------------------------------------------------------------ technical analysis
    TA_INTRADAY = {"1m": ("7d", "1m", 15), "5m": ("60d", "5m", 30), "15m": ("60d", "15m", 45), "30m": ("60d", "30m", 60),
                   "1h": ("730d", "60m", 90), "4h": ("730d", "60m", 120)}
    TA_STEP = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 3600}   # 4h: resampled from hourly

    @app.get("/api/ta")
    def ta_view(symbol: str, years: int = 10, interval: str = "D"):
        """Daily OHLCV for the Analysis tab (indicators are computed in the browser), plus the support /
        resistance zones and volatility the Sell targets tab uses. Bad ticks are cleaned like everywhere else:
        closes by the Hampel filter, highs/lows that overshoot both closes by far fall back to the close, and an
        open outside the day's range is clipped into it (missing opens use the previous close)."""
        sym = symbol.strip().upper()
        if not SYMBOL_RE.match(sym):
            raise HTTPException(400, "Invalid ticker")
        years = max(1, min(int(years), 30))
        _sync_sources([sym])
        start = date.today() - timedelta(days=int(365.25 * years) + 10)
        b = engine.bars([sym], start).get(sym)
        meta = engine.meta([sym]).get(sym) or {}
        q = engine.quotes([sym]).get(sym)
        if b is None or b.empty or b["close"].dropna().empty:
            raise HTTPException(404, f"No price history for {sym}")
        b = b[b.index >= pd.Timestamp(start)]
        close = levels.clean(b["close"].dropna())
        hl = risk.intraday_hilo(close, b)
        hi = hl["high"] if hl is not None else close
        lo = hl["low"] if hl is not None else close
        prev = close.shift(1).fillna(close)
        op = pd.to_numeric(b["open"], errors="coerce").reindex(close.index) if "open" in b else prev
        op = op.where((op > 0) & (op <= hi * 1.5) & (op >= lo / 1.5), prev)
        op = np.minimum(np.maximum(op, lo), hi)
        vol = (pd.to_numeric(b["volume"], errors="coerce").reindex(close.index).fillna(0)
               if "volume" in b else pd.Series(0.0, index=close.index))
        r6 = lambda x: float(f"{float(x):.6g}")  # noqa: E731
        rows = [[d.date().isoformat(), r6(o), r6(h), r6(l_), r6(c), int(v)]
                for d, o, h, l_, c, v in zip(close.index, op, hi, lo, close, vol)]
        an = levels.analyze(close[close.index >= close.index[-1] - pd.Timedelta(days=levels.LOOKBACK_DAYS)],
                            q.price if q and q.ok else None)
        zones = None
        if an:
            zones = {"resistance": an["resistance"], "support": an["support"], "breakout": an["breakout"],
                     "breakdown": an["breakdown"], "vol": an["vol"]}
        ccy = normalize_currency(meta.get("currency") or (q.currency if q else None))[0]
        has_volume = bool((vol > 0).sum() > len(vol) * 0.5)
        iv = interval if interval in TA_INTRADAY else "D"
        tr_from = tr_src = None
        if iv != "D":
            # intraday bars (UTC ISO times: "2026-11-26T14:35:00Z"); zones and volatility stay daily
            period, bar, ttl = TA_INTRADAY[iv]
            ib = engine.intraday_bars(sym, period, bar, ttl)
            # the last five days from Trade Republic when it has the instrument; older bars stay Yahoo's
            try:
                tb = _tr_bars(sym, "5d", TA_STEP[iv])
            except Exception as e:  # noqa: BLE001
                log.info("TR history for %s failed: %s", sym, e)
                tb = None
            if tb is not None and len(tb) > 1:
                tr_from = tb.index[0].strftime("%Y-%m-%dT%H:%M:%SZ")
                tr_src = _tr_venue_label(sym)
                ib = tb if ib is None or ib.empty else pd.concat([ib[ib.index < tb.index[0]][list(tb.columns)], tb])
            if ib is None or ib.empty:
                raise HTTPException(404, f"No {iv} bars for {sym} on Yahoo")
            if iv == "4h":
                ib = ib.resample("4h", origin="start_day").agg({"open": "first", "high": "max", "low": "min", "close": "last",
                                                               "volume": "sum"}).dropna(subset=["close"])
            ib = ib[(ib["close"] > 0)]
            rows = [[t.strftime("%Y-%m-%dT%H:%M:%SZ"), r6(o), r6(max(h, o, c)), r6(min(l_, o, c)), r6(c), int(v or 0)]
                    for t, o, h, l_, c, v in zip(ib.index, ib["open"].fillna(ib["close"]), ib["high"].fillna(ib["close"]),
                                                  ib["low"].fillna(ib["close"]), ib["close"], ib["volume"].fillna(0))]
            has_volume = bool((ib["volume"].fillna(0) > 0).sum() > len(ib) * 0.5)
        return {"symbol": sym, "name": meta.get("long_name") or meta.get("name") or sym, "currency": ccy, "interval": iv,
                "quote_type": meta.get("quote_type"), "exchange": meta.get("exchange"),
                "sector": meta.get("sector"), "source": engine.sources.get(sym),
                "price": q.price if q and q.ok else rows[-1][4], "day": (q.changes or {}).get("1D") if q and q.ok else None,
                "has_volume": has_volume, "bars": rows, "zones": zones, "tr_from": tr_from, "tr_source": tr_src,
                "as_of": time.time()}

    # ------------------------------------------------------------------ valuation (Analysis tab)
    VAL_MARKETS = [("S&P 500", "SPY"), ("Europe", "VGK")]
    VAL_HOME = {"Spain": ("Spain (IBEX 35)", "EWP"), "Japan": ("Japan", "EWJ"), "United Kingdom": ("United Kingdom", "EWU")}

    @app.get("/api/valuation")
    def valuation_view(symbol: str):
        """Is it expensive or cheap? Trailing / forward P/E and other multiples, the stock's own P/E history (from
        quarterly reported EPS), its sector peers (the Ideas screener universe) and the broad market (index ETFs).
        Funds without their own P/E use the ETF that tracks the same index."""
        sym = symbol.strip().upper()
        if not SYMBOL_RE.match(sym):
            raise HTTPException(400, "Invalid ticker")
        _sync_sources([sym])
        meta = engine.meta([sym]).get(sym) or {}
        v = engine.valuation(sym) or {}
        qt = v.get("quote_type") or meta.get("quote_type")
        out = {"symbol": sym, "name": v.get("name") or meta.get("name") or sym, "quote_type": qt, "applicable": True,
               "proxy": None, "history": None, "peers": None, "markets": [], "as_of": time.time()}
        if qt in ("CRYPTOCURRENCY", "CURRENCY", "FUTURE", "INDEX"):
            out.update(applicable=False, reason="P/E needs company earnings; it doesn't exist for crypto, currencies, futures or indices.")
            return out
        src = v
        if qt in ("ETF", "MUTUALFUND") and not (v.get("pe") or v.get("fpe")):
            _, prof = exposure.fund_profile(sym, {"display_name": meta.get("name")}, meta, {}, db.get_settings().get("fund_profiles") or {})
            prx = (exposure.PROFILES.get(prof) or {}).get("proxy")
            pv = engine.valuation(prx) if prx else None
            if pv and (pv.get("pe") or pv.get("fpe")):
                src = pv
                out["proxy"] = {"symbol": prx, "label": exposure.PROFILES[prof].get("label")}
        keys = ("pe", "fpe", "eps", "feps", "peg", "ps", "pb", "ev_ebitda", "ev_rev", "eps_g", "eps_qg", "rev_g",
                "currency", "fin_ccy", "sector", "industry", "country", "market_cap")
        out.update({k: src.get(k) for k in keys})
        if not any(out.get(k) for k in ("pe", "fpe", "ps", "pb", "ev_ebitda")) and not v.get("eps_hist"):
            out.update(applicable=False, reason="Yahoo has no valuation data for this listing" + (" or the index it tracks." if qt in ("ETF", "MUTUALFUND") else "."))
            return out

        # the stock's own P/E history
        if qt == "EQUITY" and v.get("eps_hist"):
            close = engine.history([sym], date.today() - timedelta(days=3700)).get(sym)
            if close is not None and not close.empty:
                ph = valuation.pe_history(levels.clean(close), v["eps_hist"])
                pe = ph["pe"].dropna()
                scaled = None
                if not pe.empty and out.get("pe"):
                    k = out["pe"] / float(pe.iloc[-1])
                    if not 0.5 <= k <= 2:      # EPS in another currency or per a different share class (ADRs): align to Yahoo
                        ph["pe"] = ph["pe"] * k
                        scaled = k
                elif not pe.empty and v.get("fin_ccy") and v.get("currency") and v["fin_ccy"] != v["currency"]:
                    ph = None                  # can't tell which currency the EPS is in
                if ph is not None and ph["pe"].notna().sum() >= 26:
                    last = ph.dropna(subset=["pe"]).iloc[-1]
                    out["history"] = {
                        "basis": "reported quarterly EPS (as announced in earnings releases, usually adjusted)",
                        "scaled": scaled, "ttm": float(last["ttm"]) * (1 / scaled if scaled else 1), "pe_now": float(last["pe"]),
                        "stats5": valuation.pe_stats(ph["pe"], 5), "stats10": valuation.pe_stats(ph["pe"], 10),
                        "series": [[d.date().isoformat(), round(float(r.close), 4), None if np.isnan(r.pe) else round(float(r.pe), 2)]
                                   for d, r in ph.iterrows()],
                    }

        # sector peers from the screener universe (fetched in the background the first time, like Ideas)
        if qt == "EQUITY" and out.get("sector"):
            uni = list(dict.fromkeys(x.upper() for x in seeds.US_MEGACAPS + seeds.EUROPE_LEADERS + seeds.IBEX35 + ideas.WORLD_EXTRA))
            fund, prog = engine.fundamentals(uni)
            same = [(s_, f) for s_, f in fund.items() if s_ != sym and f and f.get("sector") == out["sector"]
                    and f.get("quote_type") in (None, "EQUITY")]
            ind = [x for x in same if out.get("industry") and x[1].get("industry") == out["industry"]]

            def agg(rows):
                return {**{k: valuation.median([f.get(k) for _, f in rows if f.get(k) and f.get(k) > 0])
                           for k in ("pe", "fpe", "pb", "ev_ebitda")}, "n": len(rows)}
            out["peers"] = {
                "sector": out["sector"], "stats": agg(same), "industry": out.get("industry"),
                "industry_stats": agg(ind) if len(ind) >= 3 else None, "pending": prog.get("pending", 0),
                "list": [{"symbol": s_, "name": f.get("name"), "pe": f.get("pe"), "fpe": f.get("fpe"), "pb": f.get("pb"),
                          "ev_ebitda": f.get("ev_ebitda"), "market_cap": f.get("market_cap"), "industry": f.get("industry")}
                         for s_, f in sorted(same, key=lambda x: -(x[1].get("market_cap") or 0))[:12]],
            }

        # the broad market, through index ETFs
        mk = list(VAL_MARKETS)
        if out.get("country") in VAL_HOME:
            mk.append(VAL_HOME[out["country"]])
        for label, etf in mk:
            mv = engine.valuation(etf) or {}
            if mv.get("pe") or mv.get("fpe"):
                out["markets"].append({"label": label, "symbol": etf, "pe": mv.get("pe"), "fpe": mv.get("fpe")})
        return out

    # ------------------------------------------------------------------ latest results vs the previous ones (Analysis tab)
    @app.get("/api/financials")
    def financials_view(symbol: str):
        """Last quarterly and annual results from the income, cash-flow and balance-sheet statements, plus the EPS
        surprises (reported vs analysts' estimate) and the next report date from the earnings calendar."""
        sym = symbol.strip().upper()
        if not SYMBOL_RE.match(sym):
            raise HTTPException(400, "Invalid ticker")
        meta = engine.meta([sym]).get(sym) or {}
        qt = meta.get("quote_type")
        if qt and qt != "EQUITY":
            return {"symbol": sym, "applicable": False,
                    "reason": "Company results only exist for individual stocks (not for funds, crypto, currencies or indices)."}
        f = engine.financials(sym)
        if not f:
            return {"symbol": sym, "applicable": False, "reason": "Yahoo has no financial statements for this ticker."}
        try:
            earn = engine.earnings([sym]).get(sym) or {}
        except Exception as e:  # noqa: BLE001 — optional
            log.info("earnings for financials %s failed: %s", sym, e)
            earn = {}
        hist = sorted((h for h in earn.get("history") or [] if h.get("eps") is not None), key=lambda h: h["date"])
        return {"symbol": sym, "applicable": True, "currency": f.get("currency") or meta.get("currency"),
                "quarterly": f.get("quarterly"), "annual": f.get("annual"), "surprises": hist[-8:],
                "next": (earn.get("next") or [None])[0], "eps_est": earn.get("eps_est"), "rev_est": earn.get("rev_est"),
                "as_of": time.time()}

    # ------------------------------------------------------------------ revenue vs net income, long history (Analysis tab)
    def _sec_history(sym: str, name: str | None) -> dict | None:
        """SEC EDGAR history for companies that file with the SEC. Cached a week; "not an SEC filer" is remembered
        for a day and a failed download (e.g. 403) for 15 minutes — and both are forgotten when STONKS_SEC_UA changes."""
        key, miss = f"sec:hist:{sym}", f"sec:none:{sym}"
        got = db.get_meta([key], 7 * 86400)
        if key in got:
            return got[key]
        m = db.get_meta([miss], 86400).get(miss)
        if m and m.get("ua") == sec.UA:
            if not m.get("error"):
                return None
            if time.time() - m.get("at", 0) < 15 * 60:
                return {"error": m["error"]}
        try:
            tick = db.get_meta(["sec:tickers"], 30 * 86400).get("sec:tickers")
            if not tick:
                tick = sec.fetch_json(sec.TICKERS_URL)
                db.put_meta("sec:tickers", tick)
            cik = sec.find_cik(sym, name, tick)
            if cik is None:
                db.put_meta(miss, {"reason": "not an SEC filer", "ua": sec.UA})
                return None
            h = sec.extract(sec.fetch_json(sec.FACTS_URL.format(cik=cik)))
            h["cik"] = cik
        except Exception as e:  # noqa: BLE001 — network / format problems: fall back to Yahoo
            log.info("SEC history for %s failed: %s", sym, e)
            db.put_meta(miss, {"error": str(e)[:200], "ua": sec.UA, "at": time.time()})
            return {"error": str(e)[:200]}
        if not h.get("annual") and not h.get("quarterly"):
            db.put_meta(miss, {"reason": "no revenue facts", "ua": sec.UA})
            return None
        db.put_meta(key, h)
        return h

    @app.get("/api/fin_history")
    def fin_history_view(symbol: str):
        """Annual and quarterly revenue, net income and operating income over as many years as available: SEC filings
        for SEC filers (~15 years), otherwise Yahoo's statements (~4 years + recent quarters)."""
        sym = symbol.strip().upper()
        if not SYMBOL_RE.match(sym):
            raise HTTPException(400, "Invalid ticker")
        meta = engine.meta([sym]).get(sym) or {}
        if meta.get("quote_type") and meta["quote_type"] != "EQUITY":
            return {"symbol": sym, "applicable": False, "reason": "Revenue and profit only exist for individual companies."}
        h, note = None, None
        if hasattr(prov, "long_financials"):                  # demo data
            try:
                h, src = prov.long_financials(sym), "demo data"
            except LookupError:
                h = None
        else:
            h = _sec_history(sym, meta.get("long_name") or meta.get("name"))
            src = "SEC EDGAR filings (10-K / 10-Q / 20-F)"
            if h and h.get("error"):
                forbidden = "403" in h["error"]
                note = ("Only Yahoo's last few years are shown because the SEC refused the download (HTTP 403). It requires a "
                        "contact in the request: set STONKS_SEC_UA=\"Your Name your@email.com\" in the .env on the server and "
                        "restart the container to get ~15 years." if forbidden else
                        f"Only Yahoo's last few years are shown because the SEC download failed ({h['error']}); it is retried in 15 minutes.")
                h = None
        if not h:
            f = engine.financials(sym)
            if not f:
                return {"symbol": sym, "applicable": False, "reason": "No financial statements available for this company.", "note": note}
            h = {"currency": f.get("currency"), "annual": [], "quarterly": []}
            for freq in ("annual", "quarterly"):
                d = f.get(freq) or {}
                rows = d.get("rows") or {}
                h[freq] = [[p, (rows.get("revenue") or [None] * 99)[i], (rows.get("net") or [None] * 99)[i], (rows.get("operating") or [None] * 99)[i]]
                           for i, p in enumerate(d.get("periods") or [])]
            src = "Yahoo Finance statements (last ~4 years; long history needs an SEC filer)"
        return {"symbol": sym, "applicable": True, "source": src, "note": note, "currency": h.get("currency") or meta.get("currency"),
                "annual": h.get("annual") or [], "quarterly": h.get("quarterly") or [], "as_of": time.time()}

    # ------------------------------------------------------------------ earnings calendar
    @app.get("/api/earnings")
    def earnings_view():
        return snap.get_or("earnings", 3600, _earnings)

    def _earnings():
        lots, _sells, _divs, fr = _context("EUR")
        syms = sorted({x["symbol"] for x in lots if fr.remaining.get(x["id"], 0) > ledger.EPS
                       and x["symbol"] and x["manual_price"] is None})
        if not syms:
            return {"items": []}
        meta = engine.meta(syms)
        quotes = engine.quotes(syms)
        eq = [s_ for s_ in syms if (meta.get(s_) or {}).get("quote_type") == "EQUITY"
              or (quotes.get(s_) and quotes[s_].quote_type == "EQUITY")]
        if not eq:
            return {"items": []}
        cal = engine.earnings(eq)
        start = date.today() - timedelta(days=3 * 365)
        hist = engine.history(eq, start)
        today = date.today()
        items = []
        for s_ in eq:
            c = cal.get(s_) or {}
            nxt = [date.fromisoformat(d) for d in (c.get("next") or []) if d]
            nxt = [d for d in nxt if d >= today - timedelta(days=1)]
            past = [h for h in (c.get("history") or []) if h.get("date") and date.fromisoformat(h["date"]) < today]
            past.sort(key=lambda h: h["date"], reverse=True)
            # typical move: largest close-to-close change on the report day or the next session
            moves = []
            ser = hist.get(s_)
            if ser is not None and len(ser) > 30:
                r = ser.pct_change()
                for h in past[:8]:
                    d = pd.Timestamp(h["date"])
                    win = r[(r.index >= d) & (r.index <= d + pd.Timedelta(days=4))].dropna().iloc[:2]
                    if len(win):
                        moves.append({"date": h["date"], "move": float(win.iloc[win.abs().argmax()]) * 100})
            q = quotes.get(s_)
            items.append({
                "symbol": s_, "name": (q.name if q else None) or (meta.get(s_) or {}).get("name") or s_,
                "next": nxt[0].isoformat() if nxt else None,
                "next_to": nxt[-1].isoformat() if len(nxt) > 1 else None,
                "days": (nxt[0] - today).days if nxt else None,
                "eps_est": c.get("eps_est"), "rev_est": c.get("rev_est"),
                "history": past[:4], "moves": moves,
                "typical_move": float(np.mean([abs(m_["move"]) for m_ in moves])) if moves else None,
                "ex_div": c.get("ex_div"), "div_date": c.get("div_date"),
            })
        items.sort(key=lambda x: (x["days"] is None, x["days"] if x["days"] is not None else 0))
        return {"items": items, "as_of": time.time()}

    # ------------------------------------------------------------------ dividends (Market hours → Dividends)
    @app.get("/api/dividends")
    def dividends_view(base: str | None = None):
        b = base_or_default(base)
        return snap.get_or(f"divs:{b}", 600, lambda: _dividends(b))

    def _dividends(base: str):
        """Per held symbol: payout pattern, next ex-date and payment, what you can expect, what you've recorded,
        and past ex-dates you held units for with no dividend recorded (app/dividends.py)."""
        lots, sells, divs, fr = _context(base)
        open_lots = [x for x in lots if fr.remaining.get(x["id"], 0) > ledger.EPS and x["symbol"] and x["manual_price"] is None]
        held = sorted({x["symbol"] for x in open_lots})
        rz, _ = _realized(base, lots, sells, divs, fr)
        today = date.today()
        port = snap.get_or(f"port:{base}", QUOTE_TTL, lambda: _portfolio(base))
        by_sym: dict = {}
        for r in port["positions"]:
            if r.get("symbol") in held:
                a = by_sym.setdefault(r["symbol"], {"units": 0.0, "value": 0.0, "cost": 0.0, "accounts": set()})
                a["units"] += r["quantity"] or 0
                a["value"] += r["value"] or 0
                a["cost"] += r["cost"] or 0
                a["accounts"].add(r.get("account") or "")
        quotes = engine.quotes(held) if held else {}
        meta = engine.meta(held) if held else {}
        dv = engine.dividends(held) if held else {}
        ccys = {(quotes[s_].currency if s_ in quotes else None) or normalize_currency((meta.get(s_) or {}).get("currency"))[0]
                for s_ in held} - {None}
        fx = engine.fx_rates(ccys | {base}, base)
        items = []
        for s_ in held:
            q, m, d = quotes.get(s_), meta.get(s_) or {}, dv.get(s_) or {}
            ccy = (q.currency if q else None) or normalize_currency(m.get("currency"))[0]
            rate = fx.get(ccy)
            price = q.price if q and q.ok else None
            a = dividends.analyze(d.get("history"), d.get("ex_div"), d.get("pay_date"), price, today)
            sl = [x for x in lots if x["symbol"] == s_]
            ss = [t for t in sells if t["symbol"] == s_]
            sd = [t for t in divs if (t.get("symbol") or "").upper() == s_]
            fu = dividends.follow_up(d.get("history"), sl, ss, sd, today)
            agg = by_sym.get(s_) or {"units": 0.0, "value": 0.0, "cost": 0.0, "accounts": set()}
            units = agg["units"]
            name = (q.name if q else None) or m.get("name") or s_
            qt = (q.quote_type if q else None) or m.get("quote_type")
            kind = ("pays" if a["pays"] and not a["stopped"] else "stopped" if a["stopped"]
                    else "accumulating" if qt in ("ETF", "MUTUALFUND") and re.search(r"\bacc", name, re.I)
                    else "none_fund" if qt in ("ETF", "MUTUALFUND") else "na" if qt in ("CRYPTOCURRENCY", "CURRENCY") else "none")
            nxt = a["next"]
            if nxt:
                nxt["expected"] = units * nxt["amount"] if nxt.get("amount") else None
                nxt["expected_base"] = nxt["expected"] * rate if nxt["expected"] is not None and rate else None
            pp = a["pending_pay"]
            if pp:
                pp["units"] = dividends.units_at(sl, ss, dividends._d(pp["ex"]))
                pp["expected"] = pp["units"] * pp["amount"] if pp.get("amount") else None
                pp["expected_base"] = pp["expected"] * rate if pp["expected"] is not None and rate else None
                if pp["units"] <= 0:
                    pp = None
            rec = [rz["per_div"][t["id"]] for t in sd if t["id"] in rz["per_div"]]
            rec_ytd = [rz["per_div"][t["id"]] for t in sd if t["id"] in rz["per_div"] and ledger.tx_date(t).year == today.year]
            for e in fu:
                e["gross_base"] = e["gross"] * rate if rate else None
            items.append({
                "symbol": s_, "name": name, "quote_type": qt, "currency": ccy, "kind": kind, "source": d.get("source"),
                "accounts": sorted(agg["accounts"]), "units": units, "price": price,
                **{k: a[k] for k in ("freq", "freq_label", "last", "ttm", "yield_ttm", "forward", "next", "history")},
                "pending_pay": pp,
                "yield_on_cost": (a["forward"] * units * rate / agg["cost"] * 100) if a["forward"] and rate and agg["cost"] else None,
                "annual_base": a["forward"] * units * rate if a["forward"] and rate else None,
                "schedule": [{**e, "expected_base": units * e["amount"] * rate if e["amount"] and rate else None} for e in a["schedule"]],
                "received": {"gross": sum(r["gross"] for r in rec), "net": sum(r["net"] for r in rec),
                             "ytd_net": sum(r["net"] for r in rec_ytd), "count": len(rec)},
                "follow_up": fu,
            })
        order = {"pays": 0, "stopped": 1, "none": 2, "none_fund": 3, "accumulating": 4, "na": 5}
        items.sort(key=lambda x: (order[x["kind"]], (x["next"] or {}).get("days", 9999)))
        # income calendar: next 12 months expected (by ex-date month) and the last 12 months recorded (by pay date)
        months: dict = {}
        for x in items:
            for e in x["schedule"]:
                if e["expected_base"]:
                    mo = months.setdefault(e["ex"][:7], {"expected": 0.0, "received": 0.0, "items": []})
                    mo["expected"] += e["expected_base"]
                    mo["items"].append({"symbol": x["symbol"], "ex": e["ex"], "amount": e["expected_base"], "estimated": e["estimated"]})
        for t in divs:
            d_ = ledger.tx_date(t)
            if d_ > today - timedelta(days=365) and t["id"] in rz["per_div"]:
                mo = months.setdefault(d_.isoformat()[:7], {"expected": 0.0, "received": 0.0, "items": []})
                mo["received"] += rz["per_div"][t["id"]]["net"]
        all_rec = list(rz["per_div"].values())
        ytd = [rz["per_div"][t["id"]] for t in divs if t["id"] in rz["per_div"] and ledger.tx_date(t).year == today.year]
        soon = [x for x in items if x["next"] and 0 <= x["next"]["days"] <= 90 and x["next"].get("expected_base")]
        totals = {"annual": sum(x["annual_base"] or 0 for x in items),
                  "next90": sum(x["next"]["expected_base"] for x in soon),
                  "ytd_net": sum(r["net"] for r in ytd), "ytd_gross": sum(r["gross"] for r in ytd),
                  "all_net": sum(r["net"] for r in all_rec),
                  "value": sum(a["value"] for a in by_sym.values()),
                  "payers": sum(1 for x in items if x["kind"] == "pays"),
                  "missing": sum(1 for x in items for e in x["follow_up"] if e["status"] == "missing"),
                  "awaiting": sum(1 for x in items for e in x["follow_up"] if e["status"] == "awaiting")}
        totals["yield"] = totals["annual"] / totals["value"] * 100 if totals["value"] else None
        return {"base": base, "items": items, "totals": totals,
                "months": [{"month": k, **v} for k, v in sorted(months.items())], "as_of": time.time()}

    # ------------------------------------------------------------------ look-through exposure
    @app.get("/api/exposure")
    def exposure_view(base: str | None = None):
        base = base_or_default(base)
        return snap.get_or(f"expo:{base}", 15 * 60, lambda: _exposure_view(base))

    def _exposure_view(base: str):
        lots, _sells, _divs, fr = _context(base)
        rows, _, _ = _open_rows(base, lots, fr)
        syms = sorted({r["symbol"] for r in rows if r.get("symbol") and r["manual_price"] is None})
        meta = engine.meta(syms) if syms else {}
        fund_syms = [s for s in syms if ((meta.get(s) or {}).get("quote_type") in ("ETF", "MUTUALFUND"))
                     or any(r["symbol"] == s and r.get("quote_type") in ("ETF", "MUTUALFUND") for r in rows)]
        funds = engine.funds(fund_syms) if fund_syms else {}
        st = db.get_settings()
        overrides = st.get("fund_profiles") or {}
        # funds Yahoo has no composition for (common for European listings) borrow it from a proxy ETF
        proxy_syms = set()
        for s_ in fund_syms:
            if exposure.needs_proxy(funds.get(s_)):
                row = next(r for r in rows if r["symbol"] == s_)
                _, prof = exposure.fund_profile(s_, row, meta.get(s_) or {}, funds.get(s_) or {}, overrides)
                px = exposure.PROFILES.get(prof, {}).get("proxy")
                if px:
                    proxy_syms.add(px)
        proxies = engine.funds(sorted(proxy_syms)) if proxy_syms else {}
        return {"base": base, **exposure.compute(rows, meta, funds, overrides, base, proxies=proxies,
                                                 ter_overrides=st.get("fund_ter") or {})}

    # ------------------------------------------------------------------ costs
    def _fee_rule(account: str | None):
        rules = db.get_settings().get("account_fees") or {}
        return rules.get(account or "") or None

    def _apply_rule(rule: dict, gross: float) -> float:
        fee = float(rule.get("fixed") or 0) + float(rule.get("pct") or 0) / 100 * gross
        if rule.get("min") is not None:
            fee = max(fee, float(rule["min"]))
        return round(fee, 4)

    @app.get("/api/costs")
    def costs(base: str | None = None):
        base = base_or_default(base)
        today = date.today()
        lots, sells, divs, fr = _context(base)
        dates = [ledger.lot_date(x) for x in lots] + [ledger.tx_date(t) for t in sells]
        ccys = {x["currency"] for x in lots} | {t["currency"] for t in sells}
        fx = _fxbook(base, ccys, min(dates) if dates else today)
        trades = []
        for x in lots:
            if x.get("manual_price") is not None and not x.get("symbol"):
                continue
            d = ledger.lot_date(x)
            rate = fx.at(x["currency"], d)
            gross = float(x["quantity"]) * float(x["avg_cost"])
            fee = x.get("fees")
            trades.append({"kind": "BUY", "id": x["id"], "date": d.isoformat(), "symbol": x["symbol"],
                           "account": x["account"], "amount": gross * rate,
                           "fee": None if fee is None else float(fee) * rate,
                           "pct": None if fee is None or not gross else float(fee) / gross * 100})
        for t in sells:
            d = ledger.tx_date(t)
            rate = fx.at(t["currency"], d)
            gross = float(t["quantity"]) * float(t["price"])
            fee = t.get("fees")
            trades.append({"kind": "SELL", "id": t["id"], "date": t["date"], "symbol": t["symbol"],
                           "account": t["account"], "amount": gross * rate,
                           "fee": None if fee is None else float(fee) * rate,
                           "pct": None if fee is None or not gross else float(fee) / gross * 100})

        def agg(key):
            out: dict = {}
            for tr in trades:
                k = key(tr)
                a = out.setdefault(k, {"key": k, "trades": 0, "with_fee": 0, "missing": 0, "fees": 0.0,
                                       "volume": 0.0, "volume_with_fee": 0.0})
                a["trades"] += 1
                a["volume"] += tr["amount"]
                if tr["fee"] is None:
                    a["missing"] += 1
                else:
                    a["with_fee"] += 1
                    a["fees"] += tr["fee"]
                    a["volume_with_fee"] += tr["amount"]
            for a in out.values():
                a["avg_pct"] = a["fees"] / a["volume_with_fee"] * 100 if a["volume_with_fee"] else None
            return out

        by_account = agg(lambda t: t["account"] or "")
        rules = db.get_settings().get("account_fees") or {}
        for k, a in by_account.items():
            a["rule"] = rules.get(k)
        by_year = agg(lambda t: t["date"][:4])
        with_fee = [t for t in trades if t["pct"] is not None]
        total_fees = sum(t["fee"] for t in with_fee)
        money_in = sum(t["amount"] for t in trades if t["kind"] == "BUY")

        rows, tot, _ = _open_rows(base, lots, fr)
        fund_syms = sorted({r["symbol"] for r in rows if r.get("quote_type") in ("ETF", "MUTUALFUND")})
        funds = engine.funds(fund_syms) if fund_syms else {}
        meta = engine.meta(fund_syms) if fund_syms else {}
        ongoing, fund_value = [], 0.0
        for s_ in fund_syms:
            v = sum(r["value"] or 0 for r in rows if r["symbol"] == s_)
            ter_o = (db.get_settings().get("fund_ter") or {}).get(s_)
            ter = (ter_o / 100) if ter_o is not None else ((funds.get(s_) or {}).get("ter") or (meta.get(s_) or {}).get("ter"))
            ongoing.append({"symbol": s_, "name": next((r["display_name"] for r in rows if r["symbol"] == s_), s_),
                            "value": v, "ter": ter, "per_year": v * ter if ter else None})
            fund_value += v
        ongoing.sort(key=lambda o: -(o["per_year"] or 0))
        ongoing_total = sum(o["per_year"] or 0 for o in ongoing)
        return {
            "base": base,
            "summary": {
                "total_fees": total_fees,
                "this_year": sum(t["fee"] for t in with_fee if t["date"].startswith(str(today.year))),
                "trades": len(trades), "missing": sum(1 for t in trades if t["fee"] is None),
                "avg_pct": total_fees / sum(t["amount"] for t in with_fee) * 100 if with_fee else None,
                "expensive": sum(1 for t in with_fee if t["pct"] > 1),
                "money_in": money_in, "pct_of_invested": total_fees / money_in * 100 if money_in else None,
                "ongoing_per_year": ongoing_total,
                "weighted_ter": ongoing_total / fund_value if fund_value else None,
                "portfolio_value": tot["value"],
            },
            "by_account": sorted(by_account.values(), key=lambda a: -a["volume"]),
            "by_year": sorted(by_year.values(), key=lambda a: a["key"], reverse=True),
            "top": sorted(with_fee, key=lambda t: -t["pct"])[:12],
            "ongoing": ongoing,
            "rules": rules,
            "fx_approx": sorted(fx.approx),
        }

    @app.post("/api/costs/fill")
    def fill_fees(body: FillIn):
        """Fill missing fees from the account's fee rule (buys and sales)."""
        rule = _fee_rule(body.account)
        if not rule:
            raise HTTPException(400, "set a fee rule for this account first")
        n = 0
        for x in db.list_positions():
            if (x["account"] or "") == (body.account or "") and (body.overwrite or x.get("fees") is None):
                db.update_position(x["id"], {"fees": _apply_rule(rule, float(x["quantity"]) * float(x["avg_cost"]))})
                n += 1
        for t in db.list_transactions():
            if t["type"] == "SELL" and (t["account"] or "") == (body.account or "") and (body.overwrite or t.get("fees") is None):
                db.update_transaction(t["id"], {"fees": _apply_rule(rule, float(t["quantity"]) * float(t["price"]))})
                n += 1
        return {"updated": n}

    # ------------------------------------------------------------------ backup
    @app.get("/api/export")
    def export():
        return JSONResponse(db.export_all(),
                            headers={"Content-Disposition": "attachment; filename=stonks-dash-backup.json"})

    @app.post("/api/import")
    def import_(data: dict, replace: bool = True):
        if not isinstance(data.get("boards", []), list) or not isinstance(data.get("positions", []), list):
            raise HTTPException(400, "invalid backup file")
        db.import_all(data, replace=replace)
        return {"ok": True}

    # ------------------------------------------------------------------ frontend
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

        @app.get("/")
        def index():
            # cache-bust JS/CSS so a rebuilt container never runs with stale browser-cached assets
            html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
            for name in ("app.js", "hours.js", "planner.js", "portfolio.js", "insights.js", "targets.js", "telegram.js", "risk.js", "ideas.js", "ranges.js", "ta.js", "ta-ind.js", "ta-ext.js", "pnlhist.js", "dividends.js", "sheet.js", "premarket.js", "trpanel.js", "lock.js", "bonds.js", "projection.js", "theme.js", "app.css"):
                f = STATIC_DIR / name
                if f.exists():
                    v = hashlib.sha1(f.read_bytes()).hexdigest()[:10]
                    html = html.replace(f"/static/{name}\"", f"/static/{name}?v={v}\"")
            return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    return app


app = build_app() if os.getenv("STONKS_NO_AUTOAPP") != "1" else None
