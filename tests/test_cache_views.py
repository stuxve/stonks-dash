from fastapi.testclient import TestClient

from app.main import build_app


def test_slow_views_are_cached_and_dropped_on_edits(tmp_path):
    c = TestClient(build_app(db_path=str(tmp_path / "t.db"), provider="mock"))
    snap = c.app.state.snap
    assert c.get("/api/exposure?base=EUR").status_code == 200
    assert c.get("/api/tax").status_code == 200
    assert c.get("/api/risk?base=EUR&years=3&bench=iwda.as").status_code == 200
    assert snap.get("expo:EUR", 60) is not None and snap.get("risk:EUR:3:IWDA.AS", 60) is not None
    assert any(k.startswith("tax:") for k in snap._d)
    # any edit drops them, and so do the settings they read
    c.post("/api/positions", json={"symbol": "MSFT", "quantity": 1, "avg_cost": 10, "currency": "USD"})
    assert snap.get("expo:EUR", 60) is None and snap.get("risk:EUR:3:IWDA.AS", 60) is None
    c.get("/api/exposure?base=EUR")
    c.put("/api/settings", json={"fund_profiles": {}})
    assert snap.get("expo:EUR", 60) is None
