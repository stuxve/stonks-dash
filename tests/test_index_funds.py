from fastapi.testclient import TestClient

from app import exposure
from app.main import build_app


def test_index_fund_from_isin_to_portfolio(tmp_path):
    c = TestClient(build_app(db_path=str(tmp_path / "t.db"), provider="mock"))
    pop = c.get("/api/funds/popular").json()
    assert any(f["isin"] == "IE00B03HD191" for f in pop) and all(len(f["isin"]) == 12 for f in pop)
    r = c.get("/api/funds/lookup?isin=IE00B03HD191").json()
    assert r["symbol"] == "0P00000WLG.F" and r["type"] == "MUTUALFUND" and r["currency"] == "EUR" and r["price"] > 0
    assert "Vanguard" in r["name"]
    assert c.get("/api/funds/lookup?isin=XX0000000000").json()["symbol"] is None      # not on Yahoo → manual price
    assert c.get("/api/funds/lookup?isin=nope").status_code == 422
    pid = c.post("/api/positions", json={"symbol": "0P00000WLG.F", "quantity": 10, "avg_cost": 40, "currency": "EUR",
                                         "bought_at": "2025-03-03"}).json()["id"]
    row = next(p for p in c.get("/api/portfolio?base=EUR").json()["positions"] if p["id"] == pid)
    assert row["ok"] and row["quote_type"] == "MUTUALFUND" and row["last_date"]
    assert exposure.detect_profile("Vanguard Glb Stk Idx € Acc") == "msci_world"
    assert exposure.detect_profile("Vanguard US 500 Stk Idx € Acc") == "sp500"
