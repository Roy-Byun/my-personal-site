"""Statement import + merchant rules API (admin-only).

Flow (docs/finance/import-contract.md):
  POST /finance/imports                 raw JSON -> JSON Schema gate -> Pydantic
                                        -> merchant rules + business rules -> staged rows
  GET  /finance/imports/{id}/queue      staged rows with review reasons
  PATCH /finance/imports/rows/{row_id}  fix a row (optionally remember as a rule)
  POST /finance/imports/{id}/approve    promote rows into finance_transactions
                                        (transfers become two linked legs)

Nothing reaches finance_transactions without passing through approve.
"""

import json
import logging
import uuid
from datetime import date, datetime, timedelta
from typing import List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy import func
from sqlalchemy.orm import Session

from auth_utils import require_admin
from database import get_db
from finance import constants as C
from finance import anchors, ledger, statement_archive
from finance.import_validation import (
    IMPORT_SCHEMA,
    ImportAccount,
    ImportPayload,
    StagingContext,
    evaluate_row,
    schema_errors,
    stage_transactions,
    unknown_refs,
)
from finance.ledger import CategoryIndex, FxIndex
from models import (
    FinanceAccount,
    FinanceCategory,
    FinanceImportTransaction,
    FinanceImportWarning,
    FinanceMerchantRule,
    FinanceStatementImport,
    FinanceTransaction,
    FinanceValuation,
    User,
)
from routers.finance import invalidate_summary_cache

log = logging.getLogger(__name__)

router = APIRouter(prefix="/finance", tags=["finance:imports"])

MAX_IMPORT_BYTES = 2_000_000


# ── Schemas ──────────────────────────────────────────────────────────────────

class ImportOut(BaseModel):
    id: int
    schema_version: str
    institution: Optional[str]
    statement_type: Optional[str]
    period_start: Optional[date]
    period_end: Optional[date]
    source_currency: Optional[str]
    status: str
    import_notes: Optional[str]
    created_at: datetime
    counts: dict = {}
    # Where the uploaded JSON is kept on the Mini PC (relative to
    # STATEMENTS_DIR), or None if there's no file for this import.
    original_file: Optional[str] = None
    archive_error: Optional[str] = None
    model_config = {"from_attributes": True}


class StagedRowOut(BaseModel):
    id: int
    import_id: int
    line_index: int
    account_ref: str
    transaction_date: date
    description_raw: str
    merchant_normalized: Optional[str]
    transaction_type: str
    amount: float
    currency: str
    original_amount: Optional[float]
    original_currency: Optional[str]
    category: Optional[str]
    subcategory: Optional[str]
    category_id: Optional[int]
    transfer_account_ref: Optional[str]
    confidence: Optional[float]
    notes: Optional[str]
    status: str
    review_reasons: List[str] = []
    rule_id: Optional[int]
    user_edited: bool
    duplicate_of_id: Optional[int]
    approved_transaction_id: Optional[int]
    model_config = {"from_attributes": True}


class StagedRowUpdate(BaseModel):
    account_ref: Optional[str] = None
    transaction_date: Optional[str] = None
    description_raw: Optional[str] = None
    merchant_normalized: Optional[str] = None
    transaction_type: Optional[str] = None
    amount: Optional[float] = None
    category_id: Optional[int] = None
    transfer_account_ref: Optional[str] = None
    notes: Optional[str] = None
    # Create a merchant rule from this row's merchant/description → category.
    remember_rule: bool = False
    rule_auto_approve: bool = False


class RuleOut(BaseModel):
    id: int
    match_type: str
    pattern: str
    category_id: Optional[int]
    set_transaction_type: Optional[str]
    priority: int
    auto_approve: bool
    is_active: bool
    created_at: datetime
    model_config = {"from_attributes": True}


class RuleIn(BaseModel):
    match_type: str = "contains"
    pattern: str
    category_id: Optional[int] = None
    set_transaction_type: Optional[str] = None
    priority: int = 100
    auto_approve: bool = False
    is_active: bool = True


class RuleUpdate(BaseModel):
    match_type: Optional[str] = None
    pattern: Optional[str] = None
    category_id: Optional[int] = None
    set_transaction_type: Optional[str] = None
    priority: Optional[int] = None
    auto_approve: Optional[bool] = None
    is_active: Optional[bool] = None


# ── Helpers ──────────────────────────────────────────────────────────────────

def _row_out(row: FinanceImportTransaction) -> StagedRowOut:
    data = {c.name: getattr(row, c.name) for c in row.__table__.columns}
    data["review_reasons"] = [r for r in (row.review_reasons or "").split(",") if r]
    return StagedRowOut.model_validate(data)


def _counts(db: Session, import_id: int) -> dict:
    counts = {s: 0 for s in C.IMPORT_ITEM_STATUSES}
    for (st,) in db.query(FinanceImportTransaction.status).filter(
        FinanceImportTransaction.import_id == import_id
    ).all():
        counts[st] = counts.get(st, 0) + 1
    counts["total"] = sum(counts[s] for s in C.IMPORT_ITEM_STATUSES)
    return counts


def _import_out(db: Session, imp: FinanceStatementImport) -> ImportOut:
    out = ImportOut.model_validate(imp)
    out.counts = _counts(db, imp.id)
    kept = statement_archive.find(imp.id)
    out.original_file = statement_archive.relative(kept) if kept else None
    return out


def _context(db: Session, payload_refs=()) -> StagingContext:
    return StagingContext(
        categories=CategoryIndex(db.query(FinanceCategory).all()),
        rules=db.query(FinanceMerchantRule).filter(FinanceMerchantRule.is_active == True).all(),  # noqa: E712
        db_account_refs={a.external_ref: a.currency for a in db.query(FinanceAccount).all() if a.external_ref},
        payload_account_refs=set(payload_refs),
        existing_fingerprints={
            fp: tid for tid, fp in db.query(FinanceTransaction.id, FinanceTransaction.fingerprint)
            .filter(FinanceTransaction.fingerprint.isnot(None)).all()
        },
    )


def _get_import(db: Session, import_id: int, lock: bool = False) -> FinanceStatementImport:
    """Fetch an import. With lock=True the row is held (SELECT ... FOR UPDATE)
    until the transaction ends, so two requests acting on the same import
    (double-clicked Approve, two tabs) run one after the other instead of both
    promoting the same staged rows. SQLite ignores FOR UPDATE (fine for dev)."""
    q = db.query(FinanceStatementImport).filter(FinanceStatementImport.id == import_id)
    if lock:
        q = q.with_for_update()
    imp = q.first()
    if not imp:
        raise HTTPException(404, "Import not found")
    return imp


def _payload_accounts(imp: FinanceStatementImport) -> List[ImportAccount]:
    try:
        return [ImportAccount(**a) for a in json.loads(imp.accounts_json or "[]")]
    except (ValueError, ValidationError):
        return []


def _reevaluate(db: Session, import_id: int) -> None:
    """Re-run the rules over an import's open rows (after accounts/rules change)."""
    imp = _get_import(db, import_id)
    ctx = _context(db, [a.external_account_ref for a in _payload_accounts(imp)])
    rows = db.query(FinanceImportTransaction).filter(
        FinanceImportTransaction.import_id == import_id
    ).order_by(FinanceImportTransaction.line_index).all()
    for row in rows:
        evaluate_row(row, ctx)


def refresh_all_import_statuses(db: Session) -> int:
    """Recompute every import's status from its rows (repairs ones left stale).
    Returns how many changed."""
    changed = 0
    for imp in db.query(FinanceStatementImport).all():
        before = imp.status
        _refresh_import_status(db, imp)
        changed += imp.status != before
    if changed:
        db.commit()
    return changed


def _refresh_import_status(db: Session, imp: FinanceStatementImport) -> None:
    # Sessions don't autoflush: write pending row-status changes first, or the
    # counts below still see the old statuses and the import stays half-done.
    db.flush()
    counts = _counts(db, imp.id)
    open_rows = counts["pending"] + counts["needs_review"] + counts["duplicate"]
    if counts["approved"] == 0:
        imp.status = "validated"
    else:
        imp.status = "partially_approved" if open_rows else "completed"


# ── Upload ───────────────────────────────────────────────────────────────────

@router.post("/imports", status_code=status.HTTP_201_CREATED)
async def upload_import(
    request: Request, _: User = Depends(require_admin), db: Session = Depends(get_db),
):
    raw_bytes = await request.body()
    if len(raw_bytes) > MAX_IMPORT_BYTES:
        raise HTTPException(413, "Import payload too large (max 2 MB)")
    # Validation + DB work is blocking; run it off the event loop so one big
    # upload doesn't freeze every other request on this (single) worker.
    return await run_in_threadpool(_create_import, raw_bytes, db)


def _create_import(raw_bytes: bytes, db: Session):
    try:
        raw = json.loads(raw_bytes or b"null")
    except ValueError as e:
        raise HTTPException(422, {"errors": [f"Not valid JSON: {e}"]})

    # 1. JSON Schema gate — rejects unknown fields/wrong types (Pydantic coerces).
    errors = schema_errors(raw)
    if errors:
        raise HTTPException(422, {"errors": errors})
    # 2. Pydantic parse.
    try:
        payload = ImportPayload(**raw)
    except ValidationError as e:
        raise HTTPException(422, {"errors": [f"{'/'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors()]})

    ctx = _context(db, [a.external_account_ref for a in payload.accounts])
    ref_errors = unknown_refs(payload, set(ctx.db_account_refs))
    if ref_errors:
        raise HTTPException(422, {"errors": ref_errors})

    st = payload.statement
    imp = FinanceStatementImport(
        schema_version=payload.schema_version,
        institution=st.institution, statement_type=st.statement_type,
        period_start=st.statement_period_start, period_end=st.statement_period_end,
        source_currency=st.source_currency, import_notes=st.import_notes,
        accounts_json=json.dumps([a.model_dump() for a in payload.accounts]),
        status="validated",
    )
    db.add(imp)
    db.flush()

    # 3. Merchant rules + business rules -> staged rows.
    for row in stage_transactions(payload, imp.id, ctx):
        db.add(row)
    for w in payload.warnings:
        db.add(FinanceImportWarning(
            import_id=imp.id, type=w.type, message=w.message, transaction_index=w.transaction_index,
        ))
    db.commit()
    db.refresh(imp)

    # 4. Keep the original upload as a file on the Mini PC, filed by statement
    #    month. The import itself is already saved: if the disk write fails,
    #    say so in the response rather than losing the import.
    end = st.statement_period_end or max((t.transaction_date for t in payload.transactions), default=None)
    archive_error = None
    try:
        statement_archive.save(
            imp.id, raw_bytes,
            statement_month=end.replace(day=1) if end else None,
            period_end=st.statement_period_end, institution=st.institution,
            refs=[a.external_account_ref for a in payload.accounts] or {t.account_ref for t in payload.transactions},
        )
    except OSError as e:
        log.error("could not keep original JSON for import %s: %s", imp.id, e)
        archive_error = f"Imported, but the original JSON could not be saved to the statements folder ({e.strerror or e})."
    out = _import_out(db, imp)
    out.archive_error = archive_error
    return out


@router.get("/imports/{import_id}/original")
def download_original(import_id: int, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    """The JSON exactly as it was uploaded, from the statements folder."""
    _get_import(db, import_id)
    path = statement_archive.find(import_id)
    if path is None:
        raise HTTPException(404, "No original JSON is kept for this import (uploaded before files were kept).")
    return FileResponse(path, media_type="application/json", filename=path.name)


@router.get("/imports/schema")
def import_schema(_: User = Depends(require_admin)):
    return IMPORT_SCHEMA


@router.get("/imports/prompt")
def import_prompt(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    """A ready-to-paste instruction for an AI (cloud or local) that turns a bank
    statement into import JSON — built from the LIVE categories and accounts so
    the contract never drifts from the database."""
    cidx = CategoryIndex(db.query(FinanceCategory).filter(FinanceCategory.is_active == True).all())  # noqa: E712
    tops = sorted((c for c in cidx.by_id.values() if c.parent_id is None), key=lambda c: (c.sort_order, c.name))
    cat_lines = []
    for c in tops:
        subs = sorted((s for s in cidx.by_id.values() if s.parent_id == c.id), key=lambda s: (s.sort_order, s.name))
        sub_txt = ", ".join(C.slugify(s.name) for s in subs)
        cat_lines.append(f"- {C.slugify(c.name)}" + (f" (subcategories: {sub_txt})" if sub_txt else ""))
    accounts = db.query(FinanceAccount).filter(FinanceAccount.is_active == True).all()  # noqa: E712
    acc_lines = [
        f"- {a.external_ref}: {a.name} ({a.institution or '-'}, {a.account_type}, {a.currency})"
        for a in accounts if a.external_ref
    ] or ["- (none yet — declare every account you use in accounts[])"]

    prompt = f"""Convert the attached bank/card/brokerage statement into JSON for my finance tracker.
Output ONLY one JSON object that validates against the JSON Schema below (schema_version "{C.IMPORT_SCHEMA_VERSION}"). No prose.

Rules:
1. amount is SIGNED in the account's currency: money INTO the account is positive, money OUT is negative. A card purchase is negative; a refund is positive.
2. transaction_type is one of: {", ".join(C.TRANSACTION_TYPES)}.
   - Moving money between two of MY accounts is "transfer" (or "investment_contribution"/"investment_withdrawal" for brokerage/robo-advisor accounts) and MUST set transfer_account_ref. It is never income or expense.
   - If BOTH sides of such a move appear in this statement (e.g. an SGD→USD conversion), output both rows, each with transfer_account_ref pointing at the other account.
   - Bank interest → "interest"; dividends/coupons → "dividend"; bank/card/FX charges → "fee".
3. account_ref must be one of my account refs below, or declare a new account in accounts[] (short snake_case slug, never the account number).
4. category/subcategory: use the slugs below. If unsure use "uncategorised" and set needs_review=true. Never invent categories.
5. For foreign-currency charges fill original_amount (signed like amount) and original_currency (any ISO code, e.g. JPY, CAD), and exchange_rate if shown.
6. Set confidence 0–1 per row; set needs_review=true for anything ambiguous.
7. Put statement-level problems (parse issues, balance mismatch, unclear rows) in warnings[].
8. Fill accounts[].statement_closing_balance and accounts[].statement_opening_balance when the statement shows them, in the account's currency. The tracker uses them as the bank's confirmed balances. For investment accounts the closing balance is the market value on the statement date.
9. List EVERY account the statement shows in accounts[], including accounts with no transactions this period (e.g. a fixed deposit in a consolidated statement). That is how the tracker knows this month's statement for that account is in.

My accounts (external_ref: name):
{chr(10).join(acc_lines)}

Categories:
{chr(10).join(cat_lines) or "- uncategorised"}

JSON Schema:
{json.dumps(IMPORT_SCHEMA, indent=1)}
"""
    return {"prompt": prompt, "schema_version": C.IMPORT_SCHEMA_VERSION}


# ── Batches & queue ──────────────────────────────────────────────────────────

@router.get("/imports", response_model=List[ImportOut])
def list_imports(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    imps = db.query(FinanceStatementImport).order_by(FinanceStatementImport.id.desc()).all()
    return [_import_out(db, i) for i in imps]


# ── Coverage: which statements are in, per account and month ───────────────

_STAGE_ORDER = {"accounts": 0, "review": 1, "done": 2}  # lower = further from done


def _import_refs(db: Session, imp: FinanceStatementImport) -> set[str]:
    refs = {a.external_account_ref for a in _payload_accounts(imp)}
    refs |= {r for (r,) in db.query(FinanceImportTransaction.account_ref)
             .filter(FinanceImportTransaction.import_id == imp.id).distinct()}
    return {r for r in refs if r}


def _statement_month(db: Session, imp: FinanceStatementImport) -> Optional[date]:
    """A statement belongs to the month its period ENDS (a 15 Aug - 14 Sep card
    cycle is the September statement), so each account gets one per month."""
    end = imp.period_end
    if end is None:
        (end,) = db.query(func.max(FinanceImportTransaction.transaction_date)).filter(
            FinanceImportTransaction.import_id == imp.id).one()
    return end.replace(day=1) if end else None


@router.get("/imports/coverage")
def import_coverage(
    year: int = Query(default_factory=lambda: date.today().year, ge=2000, le=2100),
    _: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Year grid for the Import tab: for each statement account and month,
    whether that month's statement is uploaded and how far it got.

    Cell state:
      accounts - uploaded, but the account doesn't exist yet (create it)
      review   - uploaded, rows still waiting for review / approval
      done     - uploaded and every row approved or ignored
      missing  - month is over and no statement yet
      open     - current month (statement not out yet)
      future   - later month
      none     - before this account's first statement (not tracked yet)
    """
    accounts = db.query(FinanceAccount).all()
    by_ref = {a.external_ref: a for a in accounts if a.external_ref}
    today = date.today()
    this_month = today.replace(day=1)

    first_month: dict[str, date] = {}           # earliest statement month per ref, any year
    payload_names: dict[str, tuple] = {}        # ref -> (name, institution) from uploads
    cells: dict[tuple[str, int], dict] = {}     # (ref, month) -> cell for this year
    for imp in db.query(FinanceStatementImport).all():
        month = _statement_month(db, imp)
        if month is None:
            continue
        refs = _import_refs(db, imp)
        for a in _payload_accounts(imp):
            payload_names.setdefault(a.external_account_ref, (a.account_name, imp.institution))
        missing_acct = any(r not in by_ref for r in refs)
        counts = _counts(db, imp.id)
        open_rows = counts.get("pending", 0) + counts.get("needs_review", 0) + counts.get("duplicate", 0)
        # Done once no row is left to decide on (approved or ignored).
        stage = "accounts" if missing_acct else ("review" if open_rows else "done")
        for ref in refs:
            if ref not in first_month or month < first_month[ref]:
                first_month[ref] = month
            if month.year != year:
                continue
            cell = cells.setdefault((ref, month.month), {"state": stage, "imports": []})
            if _STAGE_ORDER[stage] < _STAGE_ORDER[cell["state"]]:
                cell["state"] = stage
            cell["imports"].append({
                "id": imp.id, "institution": imp.institution,
                "period_start": imp.period_start, "period_end": imp.period_end,
                "status": imp.status, "open_rows": open_rows, "total_rows": counts.get("total", 0),
            })

    # Rows: every account that takes statements (has an external ref), plus refs
    # seen in uploads whose account hasn't been created yet.
    def _label(r):
        name, inst = payload_names.get(r, (r, None))
        if r in by_ref:
            return by_ref[r].name, by_ref[r].institution or inst
        return name, inst

    refs = sorted(set(by_ref) | set(first_month), key=lambda r: (_label(r)[0] or r).lower())
    rows = []
    for ref in refs:
        acct = by_ref.get(ref)
        if acct is not None and not acct.is_active and ref not in first_month:
            continue
        start = first_month.get(ref)
        months = []
        for m in range(1, 13):
            mdate = date(year, m, 1)
            cell = cells.get((ref, m))
            if cell is None:
                if mdate > this_month:
                    state = "future"
                elif mdate == this_month:
                    state = "open"
                elif start is None or mdate < start:
                    state = "none"
                else:
                    state = "missing"
                cell = {"state": state, "imports": []}
            months.append({"month": m, **cell})
        rows.append({
            "ref": ref,
            "account_id": acct.id if acct else None,
            "name": _label(ref)[0] or ref,
            "institution": _label(ref)[1],
            "exists": acct is not None,
            "months": months,
        })

    summary = {s: 0 for s in ("accounts", "review", "done", "missing")}
    for row in rows:
        for c in row["months"]:
            if c["state"] in summary:
                summary[c["state"]] += 1
    return {"year": year, "accounts": rows, "summary": summary}


@router.get("/imports/{import_id}")
def get_import(import_id: int, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    imp = _get_import(db, import_id)
    known = {a.external_ref for a in db.query(FinanceAccount).all() if a.external_ref}
    accounts = []
    for a in _payload_accounts(imp):
        d = a.model_dump()
        d["exists"] = a.external_account_ref in known
        accounts.append(d)
    warnings = db.query(FinanceImportWarning).filter(
        FinanceImportWarning.import_id == import_id
    ).order_by(FinanceImportWarning.id).all()
    return {
        "import": _import_out(db, imp),
        "accounts": accounts,
        "warnings": [
            {"id": w.id, "type": w.type, "message": w.message, "transaction_index": w.transaction_index}
            for w in warnings
        ],
    }


@router.get("/imports/{import_id}/queue", response_model=List[StagedRowOut])
def review_queue(
    import_id: int, only_open: bool = False,
    _: User = Depends(require_admin), db: Session = Depends(get_db),
):
    _get_import(db, import_id)
    q = db.query(FinanceImportTransaction).filter(FinanceImportTransaction.import_id == import_id)
    if only_open:
        q = q.filter(FinanceImportTransaction.status.in_(("pending", "needs_review", "duplicate")))
    return [_row_out(r) for r in q.order_by(FinanceImportTransaction.line_index).all()]


@router.patch("/imports/rows/{row_id}", response_model=StagedRowOut)
def update_row(
    row_id: int, body: StagedRowUpdate,
    _: User = Depends(require_admin), db: Session = Depends(get_db),
):
    row = db.query(FinanceImportTransaction).filter(FinanceImportTransaction.id == row_id).first()
    if not row:
        raise HTTPException(404, "Row not found")
    if row.status == "approved":
        raise HTTPException(409, "Row already approved — edit the transaction instead")
    data = body.model_dump(exclude_unset=True)
    remember = data.pop("remember_rule", False)
    auto_approve = data.pop("rule_auto_approve", False)
    if data.get("transaction_type") is not None and data["transaction_type"] not in C.TRANSACTION_TYPES:
        raise HTTPException(400, f"transaction_type must be one of {C.TRANSACTION_TYPES}")
    if data.get("category_id") is not None and not db.query(FinanceCategory).filter(
        FinanceCategory.id == data["category_id"]
    ).first():
        raise HTTPException(400, "category_id does not exist")
    if "transaction_date" in data:
        try:
            data["transaction_date"] = datetime.fromisoformat(data["transaction_date"]).date()
        except (TypeError, ValueError):
            raise HTTPException(400, "transaction_date must be YYYY-MM-DD")
    for field, val in data.items():
        setattr(row, field, val)
    row.user_edited = True
    if row.status == "ignored":
        row.status = "needs_review"

    if remember:
        pattern = (row.merchant_normalized or row.description_raw or "").strip()
        if not pattern:
            raise HTTPException(400, "Nothing to build a rule from")
        db.add(FinanceMerchantRule(
            match_type="contains", pattern=pattern[:200], category_id=row.category_id,
            set_transaction_type=data.get("transaction_type"), auto_approve=auto_approve,
        ))
    db.flush()
    imp = _get_import(db, row.import_id)
    ctx = _context(db, [a.external_account_ref for a in _payload_accounts(imp)])
    evaluate_row(row, ctx, apply_rules=False)
    db.commit()
    db.refresh(row)
    if remember:
        # Let the new rule classify the batch's other (unedited) rows too.
        _reevaluate(db, row.import_id)
        db.commit()
        db.refresh(row)
    return _row_out(row)


@router.post("/imports/{import_id}/accounts")
def create_missing_accounts(
    import_id: int, _: User = Depends(require_admin), db: Session = Depends(get_db),
):
    """Create the accounts declared in the payload's accounts[] that don't exist yet."""
    imp = _get_import(db, import_id, lock=True)
    known = {a.external_ref for a in db.query(FinanceAccount).all() if a.external_ref}
    created = []
    for a in _payload_accounts(imp):
        if a.external_account_ref in known:
            continue
        acc = FinanceAccount(
            name=a.account_name, institution=a.institution, account_type=a.account_type,
            currency=a.currency, external_ref=a.external_account_ref,
            masked_identifier=a.masked_identifier, opening_balance=0.0,
            sort_order=len(known) + len(created),
        )
        db.add(acc)
        known.add(a.external_account_ref)
        created.append(a.external_account_ref)
    db.flush()
    _reevaluate(db, import_id)
    db.commit()
    invalidate_summary_cache()
    return {"created": created}


@router.post("/imports/{import_id}/revalidate")
def revalidate(import_id: int, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Re-run merchant rules + checks (e.g. after adding rules or categories)."""
    _reevaluate(db, import_id)
    db.commit()
    return _counts(db, import_id)


@router.post("/imports/{import_id}/approve")
def approve_import(
    import_id: int,
    row_ids: Optional[List[int]] = Body(default=None, embed=True),
    _: User = Depends(require_admin), db: Session = Depends(get_db),
):
    """Promote staged rows to authoritative transactions.

    With `row_ids`, exactly those rows are promoted (an explicit decision — even
    flagged or duplicate rows). Without, every READY row (status "pending") is
    promoted and flagged rows stay in the queue. Transfer rows become two
    linked legs; if the other statement already produced the counter leg it is
    linked instead of duplicated.
    """
    imp = _get_import(db, import_id, lock=True)
    q = db.query(FinanceImportTransaction).filter(
        FinanceImportTransaction.import_id == import_id,
        FinanceImportTransaction.approved_transaction_id.is_(None),
    )
    if row_ids:
        q = q.filter(FinanceImportTransaction.id.in_(row_ids),
                     FinanceImportTransaction.status != "approved")
    else:
        q = q.filter(FinanceImportTransaction.status == "pending")

    accounts = {a.external_ref: a for a in db.query(FinanceAccount).all() if a.external_ref}
    idx, base = FxIndex(db), ledger.base_currency(db)
    promoted, skipped = 0, []
    for s in q.order_by(FinanceImportTransaction.line_index).all():
        acc = accounts.get(s.account_ref)
        if acc is None:
            skipped.append({"row_id": s.id, "reason": f"account {s.account_ref!r} not created yet"})
            continue
        counter = accounts.get(s.transfer_account_ref) if s.transaction_type in C.TRANSFER_TYPES else None
        if counter is not None and counter.id == acc.id:
            counter = None

        existing = None
        if counter is not None:
            # Did the counter-account's statement already create this leg?
            existing = ledger.find_matching_leg(
                db, acc.id, s.amount, s.currency, s.transaction_date, counter_account_id=counter.id,
            )
        if existing is None and counter is None:
            # A recurring item's expected entry for this charge? The statement
            # confirms it: fill it in rather than adding a second one.
            existing = _match_recurring(db, acc, s, idx, base)
            if existing is not None:
                existing.account_id = acc.id
                existing.transaction_date, existing.posting_date = s.transaction_date, s.posting_date
                existing.transaction_type = s.transaction_type
                existing.amount, existing.currency = s.amount, s.currency
                existing.original_amount, existing.original_currency = s.original_amount, s.original_currency
                existing.exchange_rate = s.exchange_rate
                existing.status = "settled"
                existing.notes = s.notes or existing.notes
                ledger.lock_base_amount(existing, idx, base)
        if existing is not None:
            existing.description_raw = s.description_raw
            existing.merchant_normalized = s.merchant_normalized
            existing.source, existing.import_id = "import", imp.id
            existing.fingerprint = s.fingerprint
            existing.category_id = existing.category_id or s.category_id
            txn = existing
        else:
            txn = FinanceTransaction(
                account_id=acc.id, transaction_date=s.transaction_date, posting_date=s.posting_date,
                description_raw=s.description_raw, merchant_normalized=s.merchant_normalized,
                transaction_type=s.transaction_type, amount=s.amount, currency=s.currency,
                original_amount=s.original_amount, original_currency=s.original_currency,
                exchange_rate=s.exchange_rate, category_id=s.category_id,
                is_fixed_expense=s.is_fixed_expense, status="settled",
                source="import", import_id=imp.id, fingerprint=s.fingerprint, notes=s.notes,
            )
            ledger.lock_base_amount(txn, idx, base)
            db.add(txn)
            db.flush()
            sibling = _sibling_row(db, imp.id, s) if counter is not None else None
            if sibling is not None:
                # Both sides of this transfer are rows of the same statement
                # (e.g. an SGD→USD conversion): each keeps its exact amount and
                # the two legs are linked, instead of synthesising a leg.
                txn.transfer_account_id = counter.id
                sib_txn = db.get(FinanceTransaction, sibling.approved_transaction_id) \
                    if sibling.approved_transaction_id else None
                if sib_txn is not None:
                    group = str(uuid.uuid4())
                    for leg in (txn, sib_txn):
                        leg.transfer_group_id = group
            elif counter is not None:
                other = ledger.find_matching_leg(
                    db, counter.id, ledger.counter_amount(s.amount, s.currency, counter.currency, idx)[0],
                    counter.currency, s.transaction_date,
                )
                if other is not None and other.id != txn.id:
                    # Link the unlinked leg we already have instead of adding one.
                    group = str(uuid.uuid4())
                    for leg, opp in ((txn, other), (other, txn)):
                        leg.transfer_group_id = group
                        leg.transfer_account_id = opp.account_id
                    # The statement shows the money moved: a pending leg has
                    # settled. It was not part of any valuation taken while it
                    # was in flight, so it must land after the latest one.
                    if other.status == "pending":
                        other.status = "settled"
                        other.transaction_date = _settlement_date(db, other, s.transaction_date)
                else:
                    ledger.create_counter_leg(db, txn, counter, idx, base)
        s.approved_transaction_id = txn.id
        s.status = "approved"
        promoted += 1

    db.flush()
    _check_closing_balances(db, imp)
    # The statement's own balances become the tracker's anchors (checkpoints for
    # cash accounts, valuations for investments) — see finance/anchors.py.
    anchors.record_from_import(db, imp, ledger.base_currency(db))
    _refresh_import_status(db, imp)
    db.commit()
    invalidate_summary_cache()
    return {"import_id": import_id, "promoted": promoted, "skipped": skipped, "counts": _counts(db, import_id)}


RECURRING_MATCH_DAYS = 10


def _match_recurring(db: Session, acc: FinanceAccount, s: FinanceImportTransaction,
                     idx: FxIndex, base: str) -> Optional[FinanceTransaction]:
    """The unconfirmed entry a recurring item generated for this statement row.

    Same direction (spend vs income), same account (or none — or another
    account with the exact same category), same top-level category when both
    have one, charge date within ±10 days, and amount
    within 15% (min 1.00) in base currency — subscriptions billed in USD
    drift with FX. Closest date wins."""
    if s.transaction_type in C.SPEND_TYPES:
        kinds = C.SPEND_TYPES
    elif s.transaction_type in C.INCOME_TYPES:
        kinds = C.INCOME_TYPES
    else:
        return None
    cidx = CategoryIndex(db.query(FinanceCategory).all())
    row_top = cidx.top(s.category_id)
    row_base = abs(idx.to_base(s.amount, s.currency, base) or s.amount)
    best, best_gap = None, None
    for t in db.query(FinanceTransaction).filter(
        FinanceTransaction.source == "recurring",
        FinanceTransaction.recurring_id.isnot(None),
        FinanceTransaction.transaction_type.in_(kinds),
        FinanceTransaction.transaction_date >= s.transaction_date - timedelta(days=RECURRING_MATCH_DAYS),
        FinanceTransaction.transaction_date <= s.transaction_date + timedelta(days=RECURRING_MATCH_DAYS),
    ).all():
        if (t.amount < 0) != (s.amount < 0):
            continue
        if t.account_id not in (None, acc.id) and (
            t.category_id is None or t.category_id != s.category_id
        ):
            # Charged to a different account (e.g. the subscription moved to
            # another card): only accept an exact category match.
            continue
        t_top = cidx.top(t.category_id)
        if row_top is not None and t_top is not None and row_top.id != t_top.id:
            continue
        t_base = abs(ledger.base_value(t, idx, base))
        if abs(t_base - row_base) > max(1.0, 0.15 * max(t_base, row_base)):
            continue
        gap = abs((t.transaction_date - s.transaction_date).days)
        if best is None or gap < best_gap:
            best, best_gap = t, gap
    return best


def _sibling_row(db: Session, import_id: int, s: FinanceImportTransaction):
    """The other side of transfer row `s` inside the same import: a row in the
    counter-account pointing back at s's account, opposite sign, within ±3
    days, not ignored."""
    for row in db.query(FinanceImportTransaction).filter(
        FinanceImportTransaction.import_id == import_id,
        FinanceImportTransaction.id != s.id,
        FinanceImportTransaction.account_ref == s.transfer_account_ref,
        FinanceImportTransaction.transfer_account_ref == s.account_ref,
        FinanceImportTransaction.status != "ignored",
    ).order_by(FinanceImportTransaction.line_index).all():
        if row.amount * s.amount < 0 and abs((row.transaction_date - s.transaction_date).days) <= 3:
            return row
    return None


def _settlement_date(db: Session, leg: FinanceTransaction, statement_date: date) -> date:
    """Date for a pending leg that a statement just settled: the statement's
    date, but never on/before a valuation taken while the leg was still
    pending (that valuation excluded it, and balances only add settled rows
    dated after the latest valuation)."""
    val = db.query(FinanceValuation).filter(
        FinanceValuation.account_id == leg.account_id,
        FinanceValuation.as_of >= leg.transaction_date,
    ).order_by(FinanceValuation.as_of.desc()).first()
    if val is not None and statement_date <= val.as_of:
        return val.as_of + timedelta(days=1)
    return statement_date


def _check_closing_balances(db: Session, imp: FinanceStatementImport) -> None:
    """Compare each account's computed balance at period_end with the statement's
    closing balance; record a warning on mismatch (cash-like accounts only)."""
    if imp.period_end is None:
        return
    db.query(FinanceImportWarning).filter(
        FinanceImportWarning.import_id == imp.id,
        FinanceImportWarning.type == "account_balance_mismatch",
        FinanceImportWarning.message.like("[check]%"),
    ).delete(synchronize_session=False)
    by_ref = {a.external_ref: a for a in db.query(FinanceAccount).all() if a.external_ref}
    for pa in _payload_accounts(imp):
        acc = by_ref.get(pa.external_account_ref)
        if acc is None or pa.statement_closing_balance is None or acc.account_type == "investment":
            continue
        settled, pending = ledger.account_balances(db, [acc], as_of=imp.period_end, use_checkpoints=False)[acc.id]
        if abs(settled - pa.statement_closing_balance) > 0.01:
            db.add(FinanceImportWarning(
                import_id=imp.id, type="account_balance_mismatch",
                message=(f"[check] {acc.name}: tracker balance {settled:,.2f} {acc.currency} on "
                         f"{imp.period_end.isoformat()} vs statement {pa.statement_closing_balance:,.2f}. "
                         "Check the opening balance or missing transactions."),
            ))


@router.post("/imports/{import_id}/ignore")
def ignore_rows(
    import_id: int, row_ids: List[int] = Body(..., embed=True),
    _: User = Depends(require_admin), db: Session = Depends(get_db),
):
    imp = _get_import(db, import_id, lock=True)
    n = 0
    for row in db.query(FinanceImportTransaction).filter(
        FinanceImportTransaction.import_id == import_id,
        FinanceImportTransaction.id.in_(row_ids),
        FinanceImportTransaction.status != "approved",
    ).all():
        row.status = "ignored"
        n += 1
    _refresh_import_status(db, imp)
    db.commit()
    return {"ignored": n, "counts": _counts(db, import_id)}


@router.delete("/imports/{import_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_import(import_id: int, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    imp = _get_import(db, import_id, lock=True)
    if _counts(db, import_id)["approved"]:
        raise HTTPException(409, "This import has approved rows — delete those transactions first")
    db.query(FinanceImportTransaction).filter(FinanceImportTransaction.import_id == import_id).delete()
    db.query(FinanceImportWarning).filter(FinanceImportWarning.import_id == import_id).delete()
    db.delete(imp)
    db.commit()
    try:
        statement_archive.retire(import_id)   # kept in _deleted/, not erased
    except OSError as e:
        log.error("could not move original JSON of deleted import %s: %s", import_id, e)


# ── Merchant rules ───────────────────────────────────────────────────────────

def _validate_rule(db: Session, data: dict) -> None:
    if data.get("match_type") is not None and data["match_type"] not in C.RULE_MATCH_TYPES:
        raise HTTPException(400, f"match_type must be one of {C.RULE_MATCH_TYPES}")
    if data.get("set_transaction_type") and data["set_transaction_type"] not in C.TRANSACTION_TYPES:
        raise HTTPException(400, f"set_transaction_type must be one of {C.TRANSACTION_TYPES}")
    if data.get("category_id") is not None and not db.query(FinanceCategory).filter(
        FinanceCategory.id == data["category_id"]
    ).first():
        raise HTTPException(400, "category_id does not exist")
    if "pattern" in data and not (data["pattern"] or "").strip():
        raise HTTPException(400, "pattern is required")
    if data.get("match_type") == "regex":
        import re
        try:
            re.compile(data.get("pattern") or "")
        except re.error as e:
            raise HTTPException(400, f"invalid regex: {e}")


@router.get("/rules", response_model=List[RuleOut])
def list_rules(_: User = Depends(require_admin), db: Session = Depends(get_db)):
    return db.query(FinanceMerchantRule).order_by(
        FinanceMerchantRule.priority.asc(), FinanceMerchantRule.id.asc()
    ).all()


@router.post("/rules", response_model=RuleOut, status_code=status.HTTP_201_CREATED)
def create_rule(body: RuleIn, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    data = body.model_dump()
    _validate_rule(db, data)
    rule = FinanceMerchantRule(**data)
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return rule


@router.put("/rules/{rule_id}", response_model=RuleOut)
def update_rule(
    rule_id: int, body: RuleUpdate, _: User = Depends(require_admin), db: Session = Depends(get_db),
):
    rule = db.query(FinanceMerchantRule).filter(FinanceMerchantRule.id == rule_id).first()
    if not rule:
        raise HTTPException(404, "Rule not found")
    data = body.model_dump(exclude_unset=True)
    _validate_rule(db, {"match_type": rule.match_type, "pattern": rule.pattern, **data})
    for field, val in data.items():
        setattr(rule, field, val)
    db.commit()
    db.refresh(rule)
    return rule


@router.delete("/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_rule(rule_id: int, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    rule = db.query(FinanceMerchantRule).filter(FinanceMerchantRule.id == rule_id).first()
    if not rule:
        raise HTTPException(404, "Rule not found")
    db.delete(rule)
    db.commit()
