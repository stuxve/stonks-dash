"""Automatic exits for the Sell targets tab: a stop and a target worked out from the support / resistance zones
(app/levels.py) instead of typed by hand, kept on the Pi so the page and the Telegram bot use the same numbers.

The stop works like a broker's trailing stop (MetaTrader, cTrader, Interactive Brokers…): it only ever moves in
your favour. Each check it proposes a level from the chart and keeps the higher of that and the current stop:

* after a confirmed upside break of a resistance: half a typical daily move (ATR) under the broken level;
* otherwise: half an ATR under the nearest strong support below the price, if it's within 6 ATR;
* no support that close: 3 ATR under the highest price since automatic exits were switched on (a chandelier
  stop — like a broker's trailing stop it starts from the price when you turn it on, so a buy that already fell
  isn't stopped out the moment you switch).

The target is the nearest resistance above the price that pays at least 1.5× what the stop risks from today's
price (reward / risk ≥ 1.5, the usual minimum), set once. It moves up only when the price has closed above
it by more than one ATR for 2 days (the same rule as the "Broke out" alert); the stop then goes to half an ATR
under the old target. With no resistance above, the analyst consensus if it's higher, otherwise no target (the
stop does the work).

Which buys use automatic exits is the "auto_exits" setting: {"all": bool, "lots": {id: bool}} (a buy's own
switch wins over "all"). State and the log of level changes live in meta_cache under STATE_KEY.
"""
from __future__ import annotations

import threading
import time

STATE_KEY = "autoexit:state"
CHAIN = 0.5            # stop = level − CHAIN × ATR
CHANDELIER_K = 3.0     # fallback: highest price since switched on − K × ATR
MAX_SUPPORT_ATR = 6.0  # a support further than this below the price is too far to be the stop
MIN_RR = 1.5           # a target must pay at least 1.5× what the stop risks from today's price
KEEP_EVENTS_S = 7 * 86400


def enabled(cfg: dict | None, lot_id) -> bool:
    cfg = cfg or {}
    own = (cfg.get("lots") or {}).get(str(lot_id))
    return bool(cfg.get("all")) if own is None else bool(own)


def _px(v: float) -> str:
    return f"{v:,.2f}" if abs(v) >= 1 else f"{v:.4g}"


def _zone_txt(z: dict) -> str:
    return f"{_px(z['level'])} ({z.get('touches', '?')}× touched)"


def propose_stop(price: float, L: dict, high: float | None) -> tuple[float | None, str]:
    atr = ((L or {}).get("vol") or {}).get("atr")
    if not atr or price is None:
        return None, ""
    floor = price - MAX_SUPPORT_ATR * atr
    bk = L.get("breakout")
    if bk and price > bk["hi"]:
        v = bk["lo"] - CHAIN * atr
        if floor <= v < price:
            return v, f"under the broken resistance {_zone_txt(bk)}"
    sup = next((z for z in (L.get("support") or []) if z["hi"] < price and z["lo"] >= floor), None)
    if sup:
        return sup["lo"] - CHAIN * atr, f"under the support {_zone_txt(sup)}"
    top = max(high or price, price)
    return top - CHANDELIER_K * atr, f"{CHANDELIER_K:g}× the typical daily move under the high since auto was on (no support close below)"


def propose_target(price: float, L: dict, stop: float | None = None) -> tuple[float | None, str]:
    atr = ((L or {}).get("vol") or {}).get("atr") or 0
    risk = price - stop if stop is not None and stop < price else atr
    need = price + MIN_RR * risk
    res = next((z for z in (L.get("resistance") or []) if z["lo"] > price and z["level"] >= need), None)
    if res:
        return res["level"], f"resistance {_zone_txt(res)}"
    a = L.get("analyst") or {}
    if a.get("mean") and a["mean"] >= need:
        return a["mean"], "analyst consensus" + (" (implied from the fund's holdings)" if a.get("implied") else "")
    return None, f"no resistance far enough above (≥ {_px(need)}, 1.5× the risk) — the stop does the work"


def step(prev: dict | None, price: float | None, L: dict | None) -> dict | None:
    """One check for one buy: the new {stop, target, …}, never with a lower stop than `prev`."""
    if price is None or not L or not (L.get("vol") or {}).get("atr"):
        return prev
    atr = L["vol"]["atr"]
    prev = prev or {}
    out = dict(prev)
    out["high"] = max(prev.get("high") or price, price)        # highest price seen since switched on
    tp = prev.get("target")
    closes = (L.get("last_closes") or [])[-2:]
    if tp is not None and price >= tp and len(closes) == 2 and all(c >= tp + atr for c in closes):
        # confirmed break above the target: lock in under it, aim at the next resistance
        out["stop"] = max(prev.get("stop") or float("-inf"), tp - CHAIN * atr)
        out["stop_why"] = f"under the old target {_px(tp)}, broken for 2 days"
        tp = None
    s, why = propose_stop(price, L, out["high"])
    if s is not None and (out.get("stop") is None or s > out["stop"] + 1e-9):
        out["stop"], out["stop_why"] = s, why
    if tp is None:
        t, why = propose_target(price, L, out.get("stop"))
        out["target"], out["target_why"] = t, why
    if out.get("target") is not None and out.get("stop") is not None and out["target"] <= out["stop"]:
        out["target"], out["target_why"] = None, "no resistance above the stop"
    return out


class AutoExits:
    """Keeps the automatic levels of every buy and the log of changes the Telegram bot reports."""

    def __init__(self, db):
        self.db = db
        self._lock = threading.Lock()

    def state(self) -> dict:
        return self.db.get_meta([STATE_KEY], 10 * 365 * 86400).get(STATE_KEY) or {"lots": {}, "events": []}

    def reset(self, ids):
        with self._lock:
            st = self.state()
            for i in ids:
                st["lots"].pop(str(i), None)
            self.db.put_meta(STATE_KEY, st)

    def update(self, rows: list[dict], fx: dict, levels: dict, cfg: dict | None) -> dict:
        """Recompute the automatic levels of the buys that use them; returns {lot id: levels}."""
        syms = (levels or {}).get("symbols") or {}
        now = time.time()
        with self._lock:
            st = self.state()
            old, events = st.get("lots") or {}, st.get("events") or []
            new = {}
            for p in rows:
                key = str(p["id"])
                if (p.get("quantity") or 0) <= 0 or not enabled(cfg, key):
                    continue
                L = syms.get(p.get("symbol"))
                price = p.get("price") if p.get("ok") else None
                prev = old.get(key)
                cur = step(prev, price, L)
                if not cur:
                    continue
                cur = {**cur, "ccy": p.get("price_currency") or p.get("currency"), "at": prev.get("at", now) if prev else now}
                if prev and (_moved(prev.get("stop"), cur.get("stop")) or _moved(prev.get("target"), cur.get("target"))):
                    cur["at"] = now
                    events.append({"t": now, "id": p["id"], "symbol": p.get("symbol"), "ccy": cur["ccy"], "price": price,
                                   "stop0": prev.get("stop"), "stop": cur.get("stop"), "stop_why": cur.get("stop_why"),
                                   "target0": prev.get("target"), "target": cur.get("target"),
                                   "target_why": cur.get("target_why")})
                new[key] = cur
            st = {"lots": new, "events": [e for e in events if now - e["t"] < KEEP_EVENTS_S][-100:]}
            self.db.put_meta(STATE_KEY, st)
            return new


def _moved(a, b) -> bool:
    if a is None or b is None:
        return a is not b
    return abs(a - b) > 1e-6 * max(abs(a), 1)


def apply(rows: list[dict], auto: dict) -> list[dict]:
    """Rows with the automatic levels in place of the typed ones (for app/alerts.py eval_lot)."""
    out = []
    for p in rows:
        a = auto.get(str(p["id"]))
        if a:
            p = {**p, "stop_price": a.get("stop"), "target_price": a.get("target"), "trail_pct": None, "atr_k": None,
                 "auto": True}
        out.append(p)
    return out
