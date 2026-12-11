"""Monte Carlo projection of the portfolio, 10–15 years out (Portfolio → Projection).

How a scenario is built:
* History gives the *shape* of returns: monthly returns per asset class (your holdings in that class, their gaps
  filled with a long index), with each class's own average removed. Whole 12-month blocks of history are drawn at
  random (block bootstrap), the same months for every class, so a scenario keeps real crashes, streaks and the way
  the classes moved together; volatility and fat tails come from what actually happened.
* Your assumptions give the *trend*: an expected yearly return per class (prudent defaults, editable), so a
  scenario doesn't project the last few years' bull market forward. The monthly drift is set so a class's median
  growth matches the return you entered.
* Before a class's own history starts (crypto from 2014, say), its months move like the class with the longest
  history, at its own volatility, so old crises stay in the draw.
* The mix is rebalanced monthly to the weights you set. Monthly contributions (growing by a % a year) are added at
  each month's end. Amounts can be shown in today's money (deflated by the inflation you set).
Nothing here is a forecast: it shows how wide the range of outcomes is under those assumptions.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

CLASSES = ["Equity", "Bonds", "Commodities", "Crypto"]
# prudent long-run expectations, nominal, a year, before taxes and fees
DEFAULT_MU = {"Equity": 6.0, "Bonds": 3.0, "Commodities": 3.0, "Crypto": 5.0}
PERCENTILES = [5, 10, 25, 50, 75, 90, 95]


def monthly(px: pd.Series) -> pd.Series:
    """Month-end closes -> monthly returns."""
    s = px.dropna()
    if s.empty:
        return s
    m = s.resample("ME").last().dropna()
    return m.pct_change().dropna()


def class_returns(series: dict[str, pd.Series], weights: dict[str, float], proxy: pd.Series | None) -> pd.Series:
    """One class's monthly returns: the value-weighted average of its holdings that have that month (weights
    renormalised), else the proxy's. `series` are monthly returns."""
    cols = {k: v for k, v in series.items() if v is not None and len(v)}
    frames = pd.DataFrame(cols) if cols else pd.DataFrame()
    idx = frames.index
    if proxy is not None and len(proxy):
        idx = idx.union(proxy.index) if len(idx) else proxy.index
    if not len(idx):
        return pd.Series(dtype=float)
    out = pd.Series(np.nan, index=idx)
    if cols:
        frames = frames.reindex(idx)
        w = pd.Series({k: max(weights.get(k, 0.0), 0.0) for k in frames.columns})
        if w.sum() <= 0:
            w[:] = 1.0
        avail = frames.notna()
        ww = avail.mul(w, axis=1)
        tot = ww.sum(axis=1)
        val = frames.fillna(0).mul(w, axis=1).sum(axis=1)
        out = (val / tot).where(tot > 0)
    if proxy is not None and len(proxy):
        out = out.fillna(proxy.reindex(idx))
    return out.dropna()


def simulate(R: pd.DataFrame, weights: dict[str, float], mu: dict[str, float], start_value: float,
             monthly_contrib: float, growth_pct: float, years: int, target: float | None,
             inflation_pct: float, real: bool, n: int = 10000, block: int = 12, seed: int = 7) -> dict:
    """R: monthly returns, one column per class (only classes in use, rows where all have data)."""
    cls = [c for c in R.columns if weights.get(c, 0) > 0]
    if not cls:
        raise ValueError("Give at least one asset class a weight above 0.")
    R = R[cls]
    # the class with the longest history anchors the months; before another class's history starts, its months
    # move like the anchor's, at that class's own volatility (so 2008 stays in even with crypto in the mix)
    anchor = max(cls, key=lambda c: R[c].notna().sum())
    R = R[R[anchor].notna()]
    T = len(R)
    if T < 36:
        raise ValueError("Not enough history (need 3 years of monthly returns) for this mix.")
    w = np.array([weights[c] for c in cls], dtype=float)
    w = w / w.sum()
    X = R.to_numpy(dtype=float)
    mean_c, std_c = np.nanmean(X, axis=0), np.nanstd(X, axis=0)
    resid = X - mean_c                                         # history's shape, without its own trend
    a = cls.index(anchor)
    filled = {}
    for j, c in enumerate(cls):
        miss = np.isnan(resid[:, j])
        if miss.any():
            resid[miss, j] = resid[miss, a] / (std_c[a] or 1) * std_c[j]
            filled[c] = R.index[~miss][0].strftime("%Y-%m") if (~miss).any() else None
    var_c = resid.var(axis=0)
    m_c = (1 + np.array([mu.get(c, DEFAULT_MU.get(c, 5.0)) for c in cls]) / 100) ** (1 / 12) - 1
    drift = float(w @ (m_c + var_c / 2))                        # median growth of each class ≈ what you entered
    port = resid @ w                                            # monthly rebalanced mix
    M = int(years * 12)
    rng = np.random.default_rng(seed)
    nb = -(-M // block)
    starts = rng.integers(0, T, size=(n, nb))
    idx = ((starts[:, :, None] + np.arange(block)) % T).reshape(n, nb * block)[:, :M]
    r = port[idx] + drift                                      # (n, M)
    r = np.maximum(r, -0.95)

    contrib = monthly_contrib * (1 + growth_pct / 100) ** (np.arange(M) // 12)
    V = np.empty((n, M + 1))
    V[:, 0] = start_value
    for t in range(M):
        V[:, t + 1] = V[:, t] * (1 + r[:, t]) + contrib[t]
    paid = np.concatenate([[start_value], start_value + np.cumsum(contrib)])
    defl = (1 + inflation_pct / 100) ** (np.arange(M + 1) / 12)
    Vs, paid_s = (V / defl, paid / defl) if real else (V, paid)

    # the mix's own path (no contributions): worst fall from a peak along the way
    wealth = np.cumprod(1 + r, axis=1)
    peak = np.maximum.accumulate(wealth, axis=1)
    mdd = (wealth / peak - 1).min(axis=1) * 100

    pct = np.percentile(Vs, PERCENTILES, axis=0)              # (7, M+1)
    final = Vs[:, -1]
    out = {
        "months": M, "paths": n, "classes": cls, "weights": {c: round(float(x) * 100, 2) for c, x in zip(cls, w)},
        "bands": {str(p): [round(float(x), 2) for x in pct[i]] for i, p in enumerate(PERCENTILES)},
        "paid": [round(float(x), 2) for x in paid_s],
        "final": {str(p): round(float(np.percentile(final, p)), 2) for p in PERCENTILES},
        "paid_total": round(float(paid_s[-1]), 2),
        "p_loss": round(float((V[:, -1] < paid[-1]).mean()) * 100, 1),
        "mdd": {"median": round(float(np.median(mdd)), 1), "p5": round(float(np.percentile(mdd, 5)), 1)},
        "mix_return": round(float((np.median(wealth[:, -1]) ** (12 / M) - 1) * 100), 2),
        "mix_vol": round(float(port.std() * np.sqrt(12) * 100), 2),
        "history": {"from": R.index[0].strftime("%Y-%m"), "to": R.index[-1].strftime("%Y-%m"), "months": T,
                    "anchor": anchor, "filled": filled},
    }
    if target and target > 0:
        tv = target                                           # the target is in today's money when `real`
        out["target"] = target
        out["p_target"] = round(float((final >= tv).mean()) * 100, 1)
        out["p_target_by_year"] = [round(float((Vs[:, y * 12] >= tv).mean()) * 100, 1) for y in range(1, years + 1)]
    return out
