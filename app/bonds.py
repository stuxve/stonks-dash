"""Bonds Trade Republic sells: static facts from TR's instrument details, yield to maturity from TR's live price.

TR's bond fields aren't documented, so every fact is read from several candidate keys and, failing those, from the
bond's name ("Spain 3.45% 31/07/2043"); `/api/bonds/raw?isin=` shows what TR actually returned. Prices are in % of
the face value (99.50 = 99.50 % of nominal), as TR quotes them.
"""
from __future__ import annotations

import math
import re
from datetime import date, datetime, timedelta

GOV_WORDS = re.compile(
    r"\b(republi[ck]|republique|repubblica|kingdom|k[öo]nigreich|reino|bundes|bund\b|bundesrepublik|treasury|"
    r"t-?bills?|united states|usa\b|government|gobierno|estado|tesoro|letras|obligaciones del|bonos del|"
    r"spain|spanien|españa|germany|deutschland|france|frankreich|oat\b|italy|italien|btp\b|portugal|"
    r"netherlands|niederlande|austria|[öo]sterreich|belgium|belgien|ireland|irland|finland|finnland|greece|"
    r"griechenland|poland|polen|european union|europ[äa]ische union|\beu\b|eib\b|kfw\b|land\b|freistaat)\b", re.I)


def _first(d: dict, *keys):
    for k in keys:
        v = d.get(k)
        if v not in (None, "", []):
            return v
    return None


def _num(v) -> float | None:
    if v is None:
        return None
    if isinstance(v, dict):
        v = _first(v, "value", "amount", "rate", "price")
    try:
        x = float(str(v).replace(",", ".").replace("%", "").strip())
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _date(v) -> date | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):                            # epoch ms or s
        x = float(v)
        try:
            return datetime.utcfromtimestamp(x / 1000 if x > 1e11 else x).date()
        except (OverflowError, OSError, ValueError):
            return None
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y%m%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _freq(v) -> int | None:
    """Coupons a year from TR's wording or a number."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v) if v in (1, 2, 4, 12) else None
    s = str(v).upper()
    for words, n in ((("SEMI", "HALF", "HALBJ", "SEMEST"), 2), (("QUART", "VIERTELJ", "TRIMEST"), 4),
                     (("MONTH", "MONAT", "MENSU"), 12), (("ANNU", "YEAR", "JÄHR", "JAHR", "ANUAL"), 1)):
        if any(w in s for w in words):
            return n
    return None


NAME_COUPON = re.compile(r"(\d{1,2}(?:[.,]\d{1,4})?)\s*%")
NAME_DATE = re.compile(r"(\d{1,2})[./](\d{1,2})[./](\d{2,4})")
NAME_YEARS = re.compile(r"\b(\d{2})/(\d{2})\b")                  # "23/43": issued 2023, matures 2043


def from_name(name: str | None) -> tuple[float | None, date | None]:
    if not name:
        return None, None
    c = NAME_COUPON.search(name)
    coupon = float(c.group(1).replace(",", ".")) if c else None
    mat = None
    dates = NAME_DATE.findall(name)
    if dates:
        d, m, y = dates[-1]
        y = int(y) + (2000 if len(y) == 2 else 0)
        try:
            mat = date(y, int(m), int(d))
        except ValueError:
            mat = None
    else:
        yy = NAME_YEARS.findall(name)
        if yy:
            mat = date(2000 + int(yy[-1][1]), 12, 31)            # only the year is known
    return coupon, mat


def parse(isin: str, details: dict, row: dict | None = None) -> dict:
    """The facts the Bonds tab shows, from TR's instrument details (and its search row)."""
    row = row or {}
    bi = details.get("bondInfo") or {}
    if not isinstance(bi, dict):
        bi = {}
    name = _first(details, "name", "shortName") or row.get("name")
    issuer = _first(details, "issuerDisplayName", "issuer") or _first(bi, "issuerName", "issuer")
    if isinstance(issuer, dict):
        issuer = _first(issuer, "name", "displayName")
    coupon = _num(_first(bi, "interestRate", "couponRate", "coupon", "nominalInterestRate", "interest"))
    maturity = _date(_first(bi, "maturityDate", "maturity", "redemptionDate", "repaymentDate", "finalMaturityDate"))
    n_coupon, n_maturity = from_name(name if isinstance(name, str) else None)
    coupon = coupon if coupon is not None else n_coupon
    maturity = maturity or n_maturity
    ccy = _first(details, "notionalCurrency") or _first(bi, "currency", "nominalCurrency") or row.get("currency")
    freq = _freq(_first(bi, "interestPaymentFrequency", "couponFrequency", "paymentFrequency", "interestFrequency"))
    klass = _first(bi, "issuerClassification", "issuerType", "issuerCategory", "issuerSector", "bondType")
    text = " ".join(str(x) for x in (klass, issuer, name) if x)
    if klass and re.search(r"gov|sovereign|staat|public|treasury|municipal|agency|supra", str(klass), re.I):
        kind = "government"
    elif klass and re.search(r"corp|unternehm|financ|bank|company|industr", str(klass), re.I):
        kind = "corporate"
    else:
        kind = "government" if GOV_WORDS.search(text) else "corporate"
    rating = _first(bi, "rating", "creditRating", "issuerRating")
    if isinstance(rating, dict):
        rating = _first(rating, "rating", "value", "grade")
    exch = details.get("exchanges") or []
    ids = details.get("exchangeIds") or [e.get("slug") for e in exch if e.get("slug")]
    min_amount = _num(_first(bi, "minimumTradingVolume", "minimumInvestment", "denomination", "nominalValue",
                             "minTradeAmount"))
    return {"isin": isin, "name": name, "issuer": issuer, "kind": kind, "coupon": coupon,
            "maturity": maturity.isoformat() if maturity else None, "currency": ccy,
            "freq": freq or (2 if ccy == "USD" else 1), "rating": rating, "venues": ids,
            "min_amount": min_amount, "perpetual": bool(_first(bi, "isPerpetual", "perpetual")),
            "callable": bool(_first(bi, "isCallable", "callable"))}


def _add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    y += d.year
    m += 1
    last = [31, 29 if y % 4 == 0 and (y % 100 or y % 400 == 0) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return date(y, m, min(d.day, last))


def ytm(price: float | None, coupon: float | None, maturity: str | date | None, freq: int = 1,
        today: date | None = None) -> float | None:
    """Yield to maturity in % a year from a clean price in % of face value (accrued interest added on top, as on
    the exchange), coupons `freq` times a year on the maturity date's day, compounded `freq` times a year."""
    if not price or price <= 0 or coupon is None or not maturity:
        return None
    mat = maturity if isinstance(maturity, date) else _date(maturity)
    today = today or date.today()
    if not mat or mat <= today:
        return None
    step = 12 // max(1, freq)
    dates, d, k = [], mat, 0
    while d > today:                                           # coupon dates from maturity backwards
        dates.append(d)
        k += 1
        d = _add_months(mat, -step * k)
    prev = d                                                    # the last coupon before today
    dates.reverse()
    cpn = coupon / freq
    period = (dates[0] - prev).days or 1
    accrued = cpn * (today - prev).days / period
    dirty = price + accrued
    times = [(x - today).days / 365.25 for x in dates]

    def pv(y):
        r = 1 + y / freq
        return sum(cpn / r ** (t * freq) for t in times) + 100 / r ** (times[-1] * freq)

    lo, hi = -0.9, 2.0
    if not (pv(hi) <= dirty <= pv(lo)):
        return None
    for _ in range(100):
        mid = (lo + hi) / 2
        if pv(mid) > dirty:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2 * 100, 3)


def years_left(maturity: str | None, today: date | None = None) -> float | None:
    mat = _date(maturity)
    if not mat:
        return None
    return round(((mat - (today or date.today())).days) / 365.25, 2)


def next_coupon(maturity: str | None, freq: int, today: date | None = None) -> str | None:
    mat = _date(maturity)
    today = today or date.today()
    if not mat or mat <= today:
        return None
    step, k, d = 12 // max(1, freq), 0, mat
    while True:
        nxt = _add_months(mat, -12 // max(1, freq) * (k + 1))
        if nxt <= today:
            return d.isoformat()
        d, k = nxt, k + 1
        if k > 400:
            return None
