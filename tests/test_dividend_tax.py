import pytest
from fastapi.testclient import TestClient

from app import tax
from app.main import build_app


def test_credit_per_country_with_treaty_limits():
    div = {"by_country": {"US": {"gross": 100.0, "withheld": 30.0},      # no W-8BEN: 30 % withheld
                          "DK": {"gross": 100.0, "withheld": 27.0},      # no treaty with Denmark since 2009
                          "DE": {"gross": 100.0, "withheld": 26.375}},
           "spanish": 10.0}
    y = tax.year_result(0.0, 300.0, 0.0, [], 2026, None, div)
    assert y["avg_rate"] == pytest.approx(0.19)                         # 300 € of base: all in the 19 % bracket
    rows = {r["country"]: r for r in y["dd_countries"]}
    assert rows["US"]["deductible"] == pytest.approx(15) and rows["US"]["reclaimable"] == pytest.approx(15)
    assert rows["DK"]["deductible"] == pytest.approx(19) and rows["DK"]["not_deductible"] == pytest.approx(8)
    assert rows["DE"]["deductible"] == pytest.approx(15) and rows["DE"]["reclaimable"] == pytest.approx(11.375)
    assert y["dd_deduction"] == pytest.approx(49) and y["tax"] == pytest.approx(57)
    assert y["after_deductions"] == pytest.approx(8) and y["to_pay"] == pytest.approx(-2)   # Spanish withholding: refund
    # a treaty override from the settings
    y2 = tax.year_result(0.0, 100.0, 0.0, [], 2026, None, {"by_country": {"US": {"gross": 100.0, "withheld": 30.0}}}, {"US": 30})
    assert y2["dd_deduction"] == pytest.approx(19)
    # older callers (no breakdown): limited by the Spanish tax only, as before
    assert tax.year_result(0.0, 100.0, 15.0, [], 2026)["dd_deduction"] == pytest.approx(15)


def test_dividend_country():
    assert tax.dividend_country("MSFT") == "US"
    assert tax.dividend_country("SAN.MC") == "ES"
    assert tax.dividend_country("ALV.DE") == "DE"
    assert tax.dividend_country("NESN.SW", "Switzerland") == "CH"
    assert tax.dividend_country("ALV.DE", None, "us") == "US"           # your choice wins
    assert tax.dividend_country("BTC-USD") is None


def test_tax_view_splits_foreign_and_spanish_withholding(tmp_path):
    c = TestClient(build_app(db_path=str(tmp_path / "t.db"), provider="mock"))
    c.put("/api/settings", json={"base_currency": "EUR"})
    assert c.post("/api/transactions", json={"type": "DIVIDEND", "symbol": "SAN.MC", "date": "2026-05-04", "amount": 100,
                                             "withholding": 19, "currency": "EUR"}).status_code == 201
    assert c.post("/api/transactions", json={"type": "DIVIDEND", "symbol": "ITX.MC", "date": "2026-05-05", "amount": 100,
                                             "withholding": 30, "country": "us", "currency": "EUR"}).status_code == 201
    assert c.post("/api/transactions", json={"type": "DIVIDEND", "symbol": "SAN.MC", "date": "2026-05-06", "amount": 10,
                                             "withholding": 6, "withholding_es": 5, "currency": "EUR"}).status_code == 400
    d = c.get("/api/tax?year=2026").json()
    y = d["selected"]
    assert y["withheld_es"] == pytest.approx(19)                         # the Spanish dividend's 19 %: pago a cuenta
    us = next(r for r in y["dd_countries"] if r["country"] == "US")
    assert us["deductible"] == pytest.approx(15) and us["reclaimable"] == pytest.approx(15)
    assert y["to_pay"] == pytest.approx(y["tax"] - 15 - 19)
    assert {x["country"] for x in d["dividends"]} == {"ES", "US"} and d["treaty_rates"]["US"] == 15
