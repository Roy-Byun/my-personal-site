"""Statement anchors: the balances banks report, used as the source of truth.

Every approved statement carries, per account, the bank's closing balance (and
optionally its opening balance). This module turns those into:

- cash-like accounts -> FinanceBalanceCheckpoint rows ("closing" on the period
  end, "opening" on the day before the period starts);
- investment accounts -> a FinanceValuation on the period end (market value).

ledger.account_balances() then computes a cash account's balance as the latest
checkpoint + settled transactions posted after it, and an investment account's
as the latest valuation + contributions since (that part already existed).

reconcile() replays the ledger between checkpoints and reports where the
tracker's own running total disagrees with the bank, so a missing or doubled
transaction is caught in the month it happens.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Dict, List, Optional

from sqlalchemy.orm import Session

from models import (
    FinanceAccount, FinanceBalanceCheckpoint, FinanceStatementImport,
    FinanceTransaction, FinanceValuation,
)

STATEMENT_NOTE = "From statement import #{id}"
TOLERANCE = 0.005          # amounts are stored to the cent
STALE_DAYS = 35            # a monthly statement + a few days' grace


def effective_date(t: FinanceTransaction) -> date:
    """The date a transaction hits the account: its posting date when known.
    A card purchase on 29 Oct posted on 2 Nov is in November's statement."""
    return t.posting_date or t.transaction_date


def _payload_accounts(imp: FinanceStatementImport) -> List[dict]:
    try:
        return json.loads(imp.accounts_json or "[]")
    except ValueError:
        return []


def _upsert_checkpoint(db: Session, acc: FinanceAccount, as_of: date, kind: str, balance: float,
                       import_id: int, balance_base: Optional[float] = None,
                       base_currency: Optional[str] = None) -> None:
    cp = db.query(FinanceBalanceCheckpoint).filter(
        FinanceBalanceCheckpoint.account_id == acc.id,
        FinanceBalanceCheckpoint.as_of == as_of,
        FinanceBalanceCheckpoint.kind == kind,
    ).first()
    if cp is None:
        cp = FinanceBalanceCheckpoint(account_id=acc.id, as_of=as_of, kind=kind)
        db.add(cp)
    cp.balance = round(float(balance), 2)
    cp.balance_base = None if balance_base is None else round(float(balance_base), 2)
    cp.base_currency = base_currency
    cp.import_id = import_id


def _upsert_statement_valuation(db: Session, acc: FinanceAccount, as_of: date, value: float,
                                import_id: int) -> None:
    """Record the statement's market value. A valuation you entered by hand on
    the same date is left alone; one from an earlier statement is updated."""
    existing = db.query(FinanceValuation).filter(
        FinanceValuation.account_id == acc.id, FinanceValuation.as_of == as_of,
    ).all()
    from_statement = [v for v in existing if (v.note or "").startswith("From statement import #")]
    if existing and not from_statement:
        return
    v = from_statement[0] if from_statement else FinanceValuation(account_id=acc.id, as_of=as_of)
    if not from_statement:
        db.add(v)
    v.market_value = round(float(value), 2)
    v.currency = acc.currency
    v.note = STATEMENT_NOTE.format(id=import_id)


def record_from_import(db: Session, imp: FinanceStatementImport, base_currency: str = "SGD") -> int:
    """Create/refresh the anchors one statement provides. Idempotent. Returns
    how many anchors were written."""
    if imp.period_end is None:
        return 0
    by_ref = {a.external_ref: a for a in db.query(FinanceAccount).all() if a.external_ref}
    written = 0
    for pa in _payload_accounts(imp):
        acc = by_ref.get(pa.get("external_account_ref"))
        if acc is None:
            continue
        closing = pa.get("statement_closing_balance")
        opening = pa.get("statement_opening_balance")
        if acc.account_type == "investment":
            if closing is not None:
                _upsert_statement_valuation(db, acc, imp.period_end, closing, imp.id)
                written += 1
            continue
        if closing is not None:
            base_val = pa.get("statement_closing_balance_base") if acc.currency != base_currency else None
            _upsert_checkpoint(db, acc, imp.period_end, "closing", closing, imp.id,
                               base_val, base_currency if base_val is not None else None)
            written += 1
        if opening is not None and imp.period_start is not None:
            _upsert_checkpoint(db, acc, imp.period_start - timedelta(days=1), "opening", opening, imp.id)
            written += 1
    return written


def backfill(db: Session) -> int:
    """Anchors for statements approved before this existed. Safe to rerun."""
    n = 0
    for imp in db.query(FinanceStatementImport).filter(
        FinanceStatementImport.status.in_(("completed", "partially_approved"))
    ).order_by(FinanceStatementImport.period_end).all():
        n += record_from_import(db, imp)
    return n


def latest_checkpoints(db: Session, account_ids: List[int],
                       as_of: Optional[date] = None) -> Dict[int, FinanceBalanceCheckpoint]:
    """Latest checkpoint per account (closing wins over opening on the same day)."""
    q = db.query(FinanceBalanceCheckpoint).filter(FinanceBalanceCheckpoint.account_id.in_(account_ids))
    if as_of is not None:
        q = q.filter(FinanceBalanceCheckpoint.as_of <= as_of)
    out: Dict[int, FinanceBalanceCheckpoint] = {}
    for cp in q.all():
        cur = out.get(cp.account_id)
        if cur is None or (cp.as_of, cp.kind == "closing") > (cur.as_of, cur.kind == "closing"):
            out[cp.account_id] = cp
    return out


def reconcile(db: Session, acc: FinanceAccount) -> List[dict]:
    """Walk the account's checkpoints oldest first. At each one, compare the
    tracker's running total (previous checkpoint, or the opening balance, plus
    settled transactions in between) with what the bank reported."""
    cps = db.query(FinanceBalanceCheckpoint).filter(
        FinanceBalanceCheckpoint.account_id == acc.id
    ).all()
    cps.sort(key=lambda c: (c.as_of, c.kind == "closing"))
    txns = [t for t in db.query(FinanceTransaction).filter(
        FinanceTransaction.account_id == acc.id, FinanceTransaction.status == "settled").all()]
    txns.sort(key=effective_date)

    out = []
    prev_bal, prev_date = float(acc.opening_balance or 0.0), None
    for cp in cps:
        moved = sum(t.amount for t in txns
                    if (prev_date is None or effective_date(t) > prev_date) and effective_date(t) <= cp.as_of)
        expected = round(prev_bal + moved, 2)
        diff = round(cp.balance - expected, 2)
        out.append({
            "as_of": cp.as_of, "kind": cp.kind, "import_id": cp.import_id,
            "statement": cp.balance, "tracker": expected, "difference": diff,
            "matches": abs(diff) < TOLERANCE,
            "statement_base": cp.balance_base, "base_currency": cp.base_currency,
        })
        prev_bal, prev_date = cp.balance, cp.as_of
    return out


def last_checked(db: Session, acc: FinanceAccount) -> Optional[date]:
    """Most recent date the bank (statement) or you (valuation) confirmed a value."""
    dates = [cp.as_of for cp in db.query(FinanceBalanceCheckpoint).filter(
        FinanceBalanceCheckpoint.account_id == acc.id)]
    dates += [v.as_of for v in db.query(FinanceValuation).filter(FinanceValuation.account_id == acc.id)]
    return max(dates) if dates else None
