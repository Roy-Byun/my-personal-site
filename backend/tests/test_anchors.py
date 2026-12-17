"""Statement anchors: bank balances as checkpoints / valuations (finance/anchors.py)."""
import copy
import json
import os
import sys
import tempfile
from datetime import date, timedelta

import pytest

os.environ.setdefault("DATABASE_URL", f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'anchors_test.db')}")
os.environ.setdefault("STATEMENTS_DIR", tempfile.mkdtemp())
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from auth_utils import require_admin  # noqa: E402
from database import Base, SessionLocal, engine  # noqa: E402
from finance import anchors  # noqa: E402
from routers import finance, finance_imports  # noqa: E402


@pytest.fixture()
def client():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    finance.invalidate_summary_cache()
    app = FastAPI()
    app.include_router(finance.router)
    app.include_router(finance_imports.router)
    app.dependency_overrides[require_admin] = lambda: None
    c = TestClient(app)
    assert c.post("/finance/categories/seed-defaults").status_code == 200
    return c


def statement(month_end: str, accounts: list, txns: list, start: str | None = None):
    end = date.fromisoformat(month_end)
    return {
        "schema_version": "1.1",
        "statement": {"institution": "Bank", "statement_period_start": start or end.replace(day=1).isoformat(),
                      "statement_period_end": month_end, "source_currency": "SGD"},
        "accounts": accounts,
        "transactions": [
            {"account_ref": t[0], "transaction_date": t[1], "description_raw": f"row {i} {month_end}",
             "transaction_type": t[3] if len(t) > 3 else ("income" if t[2] > 0 else "expense"),
             "amount": t[2], "currency": t[4] if len(t) > 4 else "SGD",
             "category": "income" if t[2] > 0 else "food", "subcategory": "salary" if t[2] > 0 else "groceries",
             "confidence": 0.99, **({"posting_date": t[5]} if len(t) > 5 else {})}
            for i, t in enumerate(txns)],
        "warnings": [],
    }


def cash(ref="bank", closing=None, opening=None, ccy="SGD", base=None, atype="savings"):
    a = {"external_account_ref": ref, "account_name": ref.title(), "account_type": atype, "currency": ccy}
    if closing is not None:
        a["statement_closing_balance"] = closing
    if opening is not None:
        a["statement_opening_balance"] = opening
    if base is not None:
        a["statement_closing_balance_base"] = base
    return a


def load(c, payload):
    r = c.post("/finance/imports", content=json.dumps(payload))
    assert r.status_code == 201, r.text
    iid = r.json()["id"]
    c.post(f"/finance/imports/{iid}/accounts")
    rows = [x["id"] for x in c.get(f"/finance/imports/{iid}/queue").json() if x["status"] != "approved"]
    assert c.post(f"/finance/imports/{iid}/approve", json={"row_ids": rows}).status_code == 200
    return iid


def balance(c, ref):
    return {a["external_ref"]: a for a in c.get("/finance/accounts").json()}[ref]["balance"]


def recon(c, name):
    return {r["name"]: r for r in c.get("/finance/accounts/reconciliation").json()}[name]


def test_balance_follows_the_bank_even_without_an_opening_balance(client):
    # Account created by the import: opening balance 0, but the bank says 5,100.
    load(client, statement("2026-09-30", [cash(closing=5100)], [("bank", "2026-09-28", 100)]))
    assert balance(client, "bank") == 5100
    r = recon(client, "Bank")
    assert r["checkpoints"][0]["tracker"] == 100 and r["checkpoints"][0]["difference"] == 5000
    assert r["mismatches"] == 1

    # Next month lines up: the running total is compared from the bank's figure.
    load(client, statement("2026-10-31", [cash(closing=5050)], [("bank", "2026-10-05", -50)]))
    assert balance(client, "bank") == 5050
    assert recon(client, "Bank")["checkpoints"][1]["difference"] == 0


def test_a_missing_month_does_not_carry_forward(client):
    load(client, statement("2026-07-31", [cash(closing=1000)], [("bank", "2026-07-10", -10)]))
    # August never uploaded (the account spent 200 that month).
    load(client, statement("2026-09-30", [cash(closing=750)], [("bank", "2026-09-10", -50)]))
    assert balance(client, "bank") == 750
    sep = recon(client, "Bank")["checkpoints"][-1]
    assert sep["tracker"] == 950 and sep["difference"] == -200    # the gap shows up, once


def test_transactions_posted_after_the_statement_count_next_month(client):
    # Bought on 30 Sep, posted 2 Oct: belongs to October's statement.
    load(client, statement("2026-09-30", [cash(closing=1000)], [("bank", "2026-09-15", -5)]))
    load(client, statement("2026-10-31", [cash(closing=970)], [
        ("bank", "2026-09-30", -30, "expense", "SGD", "2026-10-02")]))
    assert balance(client, "bank") == 970
    assert recon(client, "Bank")["checkpoints"][1]["difference"] == 0


def test_opening_balance_from_the_statement(client):
    load(client, statement("2026-09-30", [cash(opening=4000, closing=4100)], [("bank", "2026-09-10", 100)]))
    checks = recon(client, "Bank")["checkpoints"]
    assert [(c["as_of"], c["kind"]) for c in checks] == [("2026-08-31", "opening"), ("2026-09-30", "closing")]
    assert checks[1]["difference"] == 0          # opening + transactions = closing


def test_investment_closing_becomes_a_valuation(client):
    acct = cash(ref="fund", closing=12000, atype="investment")
    load(client, statement("2026-11-30", [acct], [("fund", "2026-11-05", 1000, "investment_contribution")]))
    assert balance(client, "fund") == 12000
    vals = client.get("/finance/valuations").json()
    assert [(v["as_of"], v["market_value"]) for v in vals] == [("2026-11-30", 12000)]
    assert recon(client, "Fund")["last_checked"] == "2026-11-30"


def test_manual_valuation_on_the_same_day_is_kept(client):
    acc = client.post("/finance/accounts", json={"name": "Fund", "account_type": "investment",
                                                  "currency": "SGD", "external_ref": "fund"}).json()
    client.post("/finance/valuations", json={"account_id": acc["id"], "as_of": "2026-11-30", "market_value": 999})
    load(client, statement("2026-11-30", [cash(ref="fund", closing=12000, atype="investment")], [
        ("fund", "2026-11-05", 1000, "investment_contribution")]))
    vals = client.get("/finance/valuations").json()
    assert [v["market_value"] for v in vals] == [999]


def test_foreign_currency_keeps_the_statements_base_value(client):
    usd = cash(ref="usd", closing=500.0, ccy="USD", base=640.0)
    load(client, statement("2026-11-30", [usd], [("usd", "2026-11-04", 500, "income", "USD")]))
    cp = recon(client, "Usd")["checkpoints"][0]
    assert cp["statement"] == 500.0 and cp["statement_base"] == 640.0 and cp["base_currency"] == "SGD"


def test_adjustment_closes_the_gap_without_moving_the_balance(client):
    load(client, statement("2026-09-30", [cash(closing=5100)], [("bank", "2026-09-28", 100)]))
    acc_id = recon(client, "Bank")["account_id"]
    r = client.post(f"/finance/accounts/{acc_id}/reconcile", json={"as_of": "2026-09-30"})
    assert r.status_code == 201, r.text
    assert r.json()["amount"] == 5000 and r.json()["transaction_type"] == "adjustment"
    assert balance(client, "bank") == 5100
    assert recon(client, "Bank")["mismatches"] == 0
    assert client.post(f"/finance/accounts/{acc_id}/reconcile", json={"as_of": "2026-09-30"}).status_code == 400


def test_stale_and_backfill_is_idempotent(client):
    client.post("/finance/accounts", json={"name": "Robo", "account_type": "investment",
                                           "currency": "USD", "external_ref": "robo"})
    recent = (date.today() - timedelta(days=3)).replace(day=1) - timedelta(days=1)
    load(client, statement(recent.isoformat(), [cash(closing=10)], [("bank", recent.isoformat(), 10)]))
    rows = {r["name"]: r for r in client.get("/finance/accounts/reconciliation").json()}
    assert rows["Robo"]["stale"] is True and rows["Robo"]["last_checked"] is None
    assert rows["Bank"]["stale"] is False

    db = SessionLocal()
    before = len(anchors.reconcile(db, db.query(finance.FinanceAccount).filter_by(external_ref="bank").one()))
    anchors.backfill(db); anchors.backfill(db); db.commit()
    after = len(anchors.reconcile(db, db.query(finance.FinanceAccount).filter_by(external_ref="bank").one()))
    db.close()
    assert before == after == 1


def test_import_balance_check_still_compares_the_raw_total(client):
    # The statement check must not be fooled by the checkpoint it creates.
    iid = load(client, statement("2026-09-30", [cash(closing=5100)], [("bank", "2026-09-28", 100)]))
    warnings = client.get(f"/finance/imports/{iid}").json()["warnings"]
    assert any(w["type"] == "account_balance_mismatch" for w in warnings)
