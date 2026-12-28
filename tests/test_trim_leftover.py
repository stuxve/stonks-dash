from fastapi.testclient import TestClient

from app.main import build_app


def test_leftover_after_a_sale_can_be_trimmed(tmp_path):
    c = TestClient(build_app(db_path=str(tmp_path / "t.db"), provider="mock"))
    a = c.post("/api/positions", json={"symbol": "IBCF.DE", "quantity": 1.3477, "avg_cost": 140, "currency": "EUR",
                                       "account": "Revolut", "bought_at": "2026-10-01"}).json()["id"]
    b = c.post("/api/positions", json={"symbol": "IBCF.DE", "quantity": 1.63679, "avg_cost": 148.4, "currency": "EUR",
                                       "account": "Revolut", "bought_at": "2026-11-23"}).json()["id"]
    assert c.post("/api/transactions", json={"type": "SELL", "symbol": "IBCF.DE", "account": "Revolut", "date": "2026-12-01",
                                             "quantity": 2.98119, "price": 150, "currency": "EUR"}).status_code == 201
    realized = lambda: c.get("/api/ledger?base=EUR").json()["total_gain"]  # noqa: E731
    before = realized()
    left = next(p for p in c.get("/api/portfolio?base=EUR").json()["positions"] if p["id"] == b)
    assert abs(left["quantity"] - 0.0033) < 1e-6 and left["orig_quantity"] == 1.63679
    r = c.delete(f"/api/positions/{b}")
    assert r.status_code == 400 and "needs this buy" in r.json()["detail"]
    t = c.post(f"/api/positions/{b}/trim").json()
    assert abs(t["quantity"] - 1.63349) < 1e-9 and abs(t["removed"] - 0.0033) < 1e-9
    assert not any(p["id"] == b for p in c.get("/api/portfolio?base=EUR").json()["positions"])
    assert abs(realized() - before) < 1e-9                                    # the sale's P&L didn't move
    assert c.post(f"/api/positions/{a}/trim").json()["removed"] == 0.0      # fully sold already: nothing to do
    c2 = c.post("/api/positions", json={"symbol": "MSFT", "quantity": 1, "avg_cost": 10, "currency": "USD"}).json()["id"]
    assert c.post(f"/api/positions/{c2}/trim").status_code == 400          # never sold: delete it instead
