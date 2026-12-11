import pytest
from fastapi.testclient import TestClient

from app import alerts, autoexit
from app.main import build_app


@pytest.fixture
def client(tmp_path):
    return TestClient(build_app(db_path=str(tmp_path / "t.db"), provider="mock"))


def L(support=(), resistance=(), atr=2.0, closes=(100, 100), breakout=None, analyst=None):
    z = lambda lv, n=3: {"level": lv, "lo": lv - 1, "hi": lv + 1, "touches": n}  # noqa: E731
    return {"vol": {"atr": atr}, "support": [z(x) for x in support], "resistance": [z(x) for x in resistance],
            "last_closes": list(closes), "breakout": breakout, "analyst": analyst}


def test_stop_under_support_and_only_moves_up():
    # risk 100 − 88 = 12 → a target needs ≥ 118 (1.5×): 110 is too close, 125 qualifies
    a = autoexit.step(None, 100.0, L(support=[90, 80], resistance=[110, 125]))
    assert a["stop"] == pytest.approx(88)                 # lo 89 − ½ ATR
    assert a["target"] == 125 and "resistance" in a["target_why"] and "support" in a["stop_why"]
    # the price falls through the support: the nearest one is now 80, but the stop never goes down
    b = autoexit.step(a, 87.0, L(support=[80], resistance=[90, 110]))
    assert b["stop"] == pytest.approx(88) and b["target"] == 125          # target kept, not pulled down
    # a new, higher support: the stop follows it up
    c = autoexit.step(b, 104.0, L(support=[98], resistance=[125]))
    assert c["stop"] == pytest.approx(96)


def test_confirmed_break_of_the_target_moves_both_up():
    a = autoexit.step(None, 100.0, L(support=[96], resistance=[110, 125]))
    assert a["stop"] == pytest.approx(94) and a["target"] == 110          # risk 6 → needs ≥ 109
    # at the target but not confirmed (closes not one ATR above): target stays → "target hit"
    b = autoexit.step(a, 111.0, L(support=[96], resistance=[125], closes=(109, 111)))
    assert b["target"] == 110
    c = autoexit.step(b, 113.0, L(support=[96], resistance=[125], closes=(112.5, 113)))
    assert c["target"] == 125 and c["stop"] == pytest.approx(109)        # under the old target
    assert "old target" in c["stop_why"]


def test_no_support_uses_a_chandelier_and_no_resistance_the_analysts():
    a = autoexit.step(None, 100.0, L(analyst={"mean": 130.0}))
    assert a["stop"] == pytest.approx(94) and a["target"] == 130          # 100 − 3 × 2
    a2 = autoexit.step(a, 110.0, L())                                     # the high goes up: so does the stop
    assert a2["stop"] == pytest.approx(104) and a2["high"] == 110
    assert autoexit.step(a2, 101.0, L())["stop"] == pytest.approx(104)  # …and stays when the price falls
    b = autoexit.step(None, 100.0, L())
    assert b["target"] is None and "stop does the work" in b["target_why"]
    c = autoexit.step(None, 100.0, L(analyst={"mean": 104.0}))   # risk 6 → needs ≥ 109: too close
    assert c["target"] is None
    d = autoexit.step(None, 100.0, L(support=[70]))                       # support 15 ATR away: too far
    assert d["stop"] == pytest.approx(94) and "high since auto" in d["stop_why"]


def test_breakout_flip_and_enabled_switches():
    bk = {"level": 95, "lo": 94, "hi": 96, "touches": 2}
    a = autoexit.step(None, 100.0, L(support=[85], resistance=[120], breakout=bk))
    assert a["stop"] == pytest.approx(93) and "broken resistance" in a["stop_why"]
    assert autoexit.enabled({"all": True}, 3) and not autoexit.enabled({"all": True, "lots": {"3": False}}, 3)
    assert autoexit.enabled({"lots": {"3": True}}, "3") and not autoexit.enabled(None, 3)


def test_alerts_use_the_automatic_levels():
    fx = {"EUR": 1.0}
    p = {"id": 7, "symbol": "X", "currency": "EUR", "price_currency": "EUR", "avg_cost": 95.0, "ok": True, "price": 88.0,
         "quantity": 10, "cost": 950.0, "pnl": -70, "pnl_pct": -7.4, "stop_price": 50.0, "target_price": 200.0}
    rows = autoexit.apply([p], {"7": {"stop": 88.5, "target": 110.0}})
    r = alerts.eval_lot(rows[0], fx, {"vol": {"atr": 2.0}}, None, 5, {})
    assert r["status"] == "sl" and r["stop_src"] == "auto" and r["auto"]
    assert "Automatic stop" in alerts.lot_message(r, "EUR", None)
    msg = alerts.auto_message({"symbol": "X", "ccy": "EUR", "price": 104.0, "stop0": 88.0, "stop": 96.0,
                               "stop_why": "under the support 98 (3× touched)", "target0": 110.0, "target": 110.0})
    assert "Stop raised — X" in msg and "88,00 €" in msg and "<b>96,00 €</b>" in msg and "Target" not in msg


def test_auto_exits_api(client):
    pid = client.post("/api/positions", json={"symbol": "MSFT", "quantity": 2, "avg_cost": 300, "currency": "USD",
                                              "bought_at": "2025-01-02"}).json()["id"]
    try:
        r = client.post("/api/targets/auto", json={"ids": [pid], "on": True}).json()
        assert r["auto_exits"]["lots"][str(pid)] is True
        lv = client.get("/api/targets/levels").json()
        a = lv["auto"][str(pid)]
        assert a["stop"] is not None and a["stop"] < lv["symbols"]["MSFT"]["price"]
        # the alerts see the same automatic levels
        ev = next(x for x in client.app.state.alerts.snapshot()["lots"] if x["id"] == pid)
        assert ev["auto"] and ev["stop"] == pytest.approx(a["stop"])
        # every buy on, then this one off: its own switch wins
        client.post("/api/targets/auto", json={"all": True})
        client.post("/api/targets/auto", json={"ids": [pid], "on": False})
        assert str(pid) not in client.get("/api/targets/levels").json()["auto"]
    finally:
        client.post("/api/targets/auto", json={"all": False})
        client.delete(f"/api/positions/{pid}")


def test_telegram_reports_a_raised_automatic_stop(client, monkeypatch):
    m = client.app.state.alerts
    sent = []
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:" + "A" * 35)
    monkeypatch.setattr(m.tg, "call", lambda method, http_timeout=15, **p: sent.append(p) or {"message_id": 1}
                        if method == "sendMessage" else {"username": "b"})
    m.save_config({"chat_id": 42, "events": {"earnings": False, "dividend": False, "golden": False, "death": False}})
    pid = client.post("/api/positions", json={"symbol": "MSFT", "quantity": 2, "avg_cost": 300, "currency": "USD",
                                              "bought_at": "2025-01-02"}).json()["id"]
    client.post("/api/targets/auto", json={"ids": [pid], "on": True})
    client.post("/api/alerts/check")                     # first levels: nothing "moved" yet
    assert not any("automatic" in s.get("text", "") for s in sent)
    ax = autoexit.AutoExits(m.db)
    st = ax.state()
    st["lots"][str(pid)]["stop"] -= 5                    # as if the stop had been lower before
    ax.db.put_meta(autoexit.STATE_KEY, st)
    client.post("/api/alerts/check")
    msg = next(s["text"] for s in sent if "automatic" in s.get("text", ""))
    assert "Stop raised — MSFT" in msg and "→ <b>" in msg
    client.post("/api/alerts/check")                     # reported once
    assert sum("automatic" in s.get("text", "") for s in sent) == 1
