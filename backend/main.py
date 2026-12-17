import logging
import os

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from auth_utils import hash_password
from database import Base, SessionLocal, engine
from fx_fetcher import fetch_fx_rates
from github_client import sync_all_github_projects
from models import User
from news_fetcher import cleanup_old_articles, run_fetch_cycle
from routers import auth, health, system, users
from routers import news as news_router
from routers import tasks as tasks_router
from routers import about, announcements, events, family_tree, finance, finance_imports, invites, posts, projects, utils as utils_router

logging.basicConfig(level=logging.INFO)

if os.path.exists("/host/proc"):
    os.environ["PROCFS_PATH"] = "/host/proc"

app = FastAPI(title="Roika Mini PC API")

ALLOWED_ORIGINS = [
    o.strip().rstrip("/")
    for o in os.getenv(
        "ALLOWED_ORIGINS",
        "http://localhost:5173,http://localhost:5174",
    ).split(",")
    if o.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.exception_handler(IntegrityError)
async def _integrity_error(request: Request, exc: IntegrityError) -> JSONResponse:
    """A unique/foreign-key constraint caught what an app-level check missed —
    usually two simultaneous requests creating the same thing. That's a
    conflict, not a server crash, so answer 409 instead of 500."""
    logging.getLogger(__name__).warning("integrity error on %s %s: %s",
                                        request.method, request.url.path, exc.orig)
    return JSONResponse(status_code=409, content={"detail": "Conflict: this was already created or changed by another request. Refresh and try again."})


# NOTE: this scheduler runs inside the API process. Running uvicorn with
# --workers N would start N schedulers and run every job N times (duplicate
# recurring transactions, news fetches). Move it to its own process before
# adding workers.
_scheduler = BackgroundScheduler(timezone="UTC")


def _news_fetch_job() -> None:
    db = SessionLocal()
    try:
        run_fetch_cycle(db)
    finally:
        db.close()


def _news_cleanup_job() -> None:
    db = SessionLocal()
    try:
        cleanup_old_articles(db)
    finally:
        db.close()


def _github_sync_job() -> None:
    db = SessionLocal()
    try:
        sync_all_github_projects(db)
    finally:
        db.close()


def _fx_sync_job() -> None:
    db = SessionLocal()
    try:
        fetch_fx_rates(db)
    finally:
        db.close()


def _finance_recurring_job() -> None:
    db = SessionLocal()
    try:
        finance.materialise_recurring(db)
    except Exception:  # noqa: BLE001 - a scheduled job must never crash the app
        logging.getLogger(__name__).exception("finance recurring job failed")
    finally:
        db.close()


def _finance_month_end_job() -> None:
    db = SessionLocal()
    try:
        finance.month_end_maintenance(db)
    except Exception:  # noqa: BLE001
        logging.getLogger(__name__).exception("finance month-end job failed")
    finally:
        db.close()


@app.on_event("startup")
def startup() -> None:
    _reset_legacy_finance()
    Base.metadata.create_all(bind=engine)
    _run_migrations()
    _seed_admin()
    _seed_finance_categories()

    _scheduler.add_job(_news_fetch_job,   "interval", minutes=30, id="news_fetch",   replace_existing=True)
    _scheduler.add_job(_news_cleanup_job, "interval", hours=24,   id="news_cleanup", replace_existing=True)
    _scheduler.add_job(_github_sync_job,  "interval", minutes=60, id="github_sync",  replace_existing=True)
    _scheduler.add_job(_fx_sync_job,      "interval", hours=12,   id="fx_sync",      replace_existing=True)
    _scheduler.add_job(_finance_recurring_job, "interval", hours=12, id="finance_recurring", replace_existing=True)
    _scheduler.add_job(_finance_month_end_job, "interval", hours=12, id="finance_month_end", replace_existing=True)
    _scheduler.start()


@app.on_event("shutdown")
def shutdown() -> None:
    _scheduler.shutdown(wait=False)


def _run_migrations() -> None:
    # Each column gets its own transaction so a "column already exists" error
    # on one does not abort the PostgreSQL transaction and skip the rest.
    migrations = [
        ("users",         "first_name",          "VARCHAR"),
        ("users",         "last_name",           "VARCHAR"),
        ("users",         "western_name",        "VARCHAR"),
        ("users",         "birthday",            "DATE"),
        ("users",         "birthday_lunar",      "DATE"),
        ("users",         "is_lunar",            "BOOLEAN DEFAULT FALSE"),
        ("users",         "country_code",        "VARCHAR(10)"),
        ("users",         "phone_number",        "VARCHAR(20)"),
        ("users",         "profile_picture_url", "TEXT"),
        ("news_articles", "is_archived",         "BOOLEAN DEFAULT FALSE"),
        ("family_events", "recurrence_type",     "VARCHAR(20)"),
        ("family_events", "recurrence_interval", "INTEGER DEFAULT 1"),
        ("family_events", "recurrence_end",      "DATE"),
        # Account status columns
        ("users", "is_active",          "BOOLEAN DEFAULT TRUE"),
        ("users", "deactivated_at",     "TIMESTAMP"),
        ("users", "is_suspended",       "BOOLEAN DEFAULT FALSE"),
        ("users", "suspended_until",    "TIMESTAMP"),
        ("users", "suspension_reason",  "VARCHAR"),
        # Finance Tracker refinement (emergency fund)
        ("finance_profile",      "emergency_fund_opening", "FLOAT"),
        ("finance_profile",      "alert_email",            "VARCHAR"),
        ("finance_profile",      "focus_category_id",      "INTEGER"),
        # Yearly recurring items (e.g. an annual subscription)
        ("finance_recurring",    "frequency",              "VARCHAR(10) DEFAULT 'monthly'"),
        ("finance_recurring",    "month_of_year",          "INTEGER"),
    ]
    for table, col, col_type in migrations:
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}"))
        except Exception:
            pass


# Ledger tables replaced by the signed-amount / two-leg-transfer model
# (docs/finance/decisions.md). Profile, goals and FX rates are kept.
_LEGACY_FINANCE_TABLES = (
    "finance_transactions", "finance_accounts", "finance_valuations",
    "finance_allocations", "finance_categories", "finance_recurring",
    "finance_monthly_close",
)


def _reset_legacy_finance() -> None:
    """One-time switch to the new finance ledger: if finance_transactions still
    has the old schema (no transaction_type column), drop the old ledger tables
    so create_all builds the new ones. A no-op on every later start."""
    insp = inspect(engine)
    if not insp.has_table("finance_transactions"):
        return
    cols = {c["name"] for c in insp.get_columns("finance_transactions")}
    if "transaction_type" in cols:
        return
    dropped = []
    with engine.begin() as conn:
        for table in _LEGACY_FINANCE_TABLES:
            if insp.has_table(table):
                conn.execute(text(f"DROP TABLE {table}"))
                dropped.append(table)
    logging.getLogger(__name__).warning("finance: dropped legacy ledger tables %s", dropped)


def _seed_finance_categories() -> None:
    """Give a fresh (or just-reset) tracker the standard category tree, so
    imports and the AI prompt have categories to match against."""
    from finance.ledger import seed_default_categories
    from models import FinanceCategory

    from finance.ledger import get_profile

    db = SessionLocal()
    try:
        if not db.query(FinanceCategory).count():
            seed_default_categories(db)
        get_profile(db)  # make sure the singleton profile row exists
        from routers.finance_imports import refresh_all_import_statuses
        refresh_all_import_statuses(db)  # repair statuses left stale by older code
        db.commit()
        # Statement balances -> checkpoints/valuations for imports approved
        # before anchors existed. Idempotent, so it simply runs every start.
        from finance import anchors
        try:
            n = anchors.backfill(db)
            db.commit()
            logging.getLogger(__name__).info("statement anchors refreshed: %d", n)
        except Exception:
            db.rollback()
            logging.getLogger(__name__).exception("statement anchor backfill failed")
    finally:
        db.close()


def _seed_admin() -> None:
    username = os.getenv("ADMIN_USERNAME")
    password = os.getenv("ADMIN_PASSWORD")
    if not username or not password:
        return
    db = SessionLocal()
    try:
        if not db.query(User).filter(User.username == username).first():
            db.add(
                User(
                    username=username,
                    hashed_password=hash_password(password),
                    role="admin",
                    full_name=os.getenv("ADMIN_FULL_NAME", username),
                )
            )
            db.commit()
    finally:
        db.close()


app.include_router(health.router)
app.include_router(auth.router)
app.include_router(system.router)
app.include_router(users.router)
app.include_router(invites.router)
app.include_router(family_tree.router)
app.include_router(utils_router.router)
app.include_router(news_router.router)
app.include_router(announcements.router)
app.include_router(events.router)
app.include_router(posts.router)
app.include_router(projects.router)
app.include_router(tasks_router.router)
app.include_router(about.router)
app.include_router(finance.router)
app.include_router(finance_imports.router)
