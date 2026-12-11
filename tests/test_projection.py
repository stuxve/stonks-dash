"""Portfolio → Projection: Monte Carlo of the portfolio (app/projection.py)."""
import os

os.environ.setdefault("STONKS_NO_WARMUP", "1")

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app import projection as P
from app.main import build_app


def _hist(n=300, crypto_from=None):
    rng = np.random.default_rng(1)
    idx = pd.date_range("2000-01-31", periods=n, freq="ME")
    eq = rng.normal(0.006, 0.15 / np.sqrt(12), n)
    cr = rng.normal(0.02, 0.18, n)
    if crypto_from:
        cr[:crypto_from] = np.nan
    return pd.DataFrame({"Equity": eq, "Bonds": rng.normal(0.002, 0.05 / np.sqrt(12), n), "Crypto": cr}, index=idx)


def test_median_follows_the_expected_return_not_history():
    R = _hist()
    R["Equity"] += 0.02                                    # a history with a huge bull run (~27 % a year)
    o = P.simulate(R, {"Equity": 1}, {"Equity": 6}, 10000, 0, 0, 10, None, 2, False)
    assert o["final"]["50"] == pytest.approx(10000 * 1.06 ** 10, rel=0.05)
    assert o["final"]["5"] < o["final"]["50"] < o["final"]["95"]
    assert o["mdd"]["p5"] < o["mdd"]["median"] < 0


def test_contributions_target_inflation_and_short_histories():
    R = _hist(crypto_from=170)                             # crypto only from 2014
    o = P.simulate(R, {"Equity": 90, "Crypto": 10}, {"Equity": 6, "Crypto": 5}, 5000, 200, 2, 15, 60000, 2, True)
    assert o["history"]["from"] == "2000-01" and o["history"]["filled"] == {"Crypto": "2014-03"}
    assert len(o["bands"]["50"]) == 15 * 12 + 1 and o["paid"][0] == 5000
    nominal_paid = 5000 + sum(200 * 1.02 ** (m // 12) for m in range(180))
    assert o["paid_total"] == pytest.approx(nominal_paid / 1.02 ** 15, rel=1e-6)      # today's money
    assert 0 <= o["p_target"] <= 100 and len(o["p_target_by_year"]) == 15
    assert o["p_target_by_year"] == sorted(o["p_target_by_year"]) or o["p_target_by_year"][-1] >= o["p_target_by_year"][0]
    # same inputs, same answer
    assert P.simulate(R, {"Equity": 90, "Crypto": 10}, {"Equity": 6, "Crypto": 5}, 5000, 200, 2, 15, 60000, 2, True)["final"] == o["final"]
    with pytest.raises(ValueError):
        P.simulate(R.iloc[:20], {"Equity": 1}, {}, 1, 0, 0, 5, None, 2, False)


def test_projection_api(tmp_path):
    c = TestClient(build_app(db_path=str(tmp_path / "t.db"), provider="mock"))
    d = c.get("/api/projection/defaults").json()
    assert d["value"] > 0 and abs(sum(d["mix"].values()) - 100) < 0.1 and d["mu"]["Equity"] == 6.0
    assert "NVDA" in d["holdings"]["Equity"] and "BTC-USD" in d["holdings"]["Crypto"]
    r = c.post("/api/projection", json={"years": 12, "monthly": 300, "target": 250000}).json()
    assert r["months"] == 144 and r["final"]["10"] < r["final"]["50"] < r["final"]["90"] and "p_target" in r
    assert c.get("/api/settings").json()["projection"]["monthly"] == 300          # remembered
    assert c.post("/api/projection", json={"years": 10, "mix": {"Equity": 0}}).status_code == 400
    assert c.post("/api/projection", json={"years": 10, "mu": {"Equity": 90}}).status_code == 400
    assert c.post("/api/projection", json={"years": 99}).status_code == 422
