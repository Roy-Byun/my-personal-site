"""Regression tests for bugs found in the December 2026 site review.

- the last admin could deactivate or demote themselves and lock everyone out
- a project's GitHub repo saved as a full URL never synced
- ignoring/approving rows left the import's status stale (sessions don't
  autoflush), so the Import grid stayed amber
"""
import os
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from auth_utils import get_current_user, hash_password, require_admin  # noqa: E402
from database import Base, SessionLocal, engine  # noqa: E402
from github_client import normalize_repo  # noqa: E402
from models import FinanceImportTransaction, FinanceStatementImport, User  # noqa: E402
from routers import auth, users  # noqa: E402
from routers.finance_imports import refresh_all_import_statuses  # noqa: E402


@pytest.fixture()
def db():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    s = SessionLocal()
    yield s
    s.close()


def _client(db, acting):
    app = FastAPI()
    app.include_router(auth.router)
    app.include_router(users.router)
    app.dependency_overrides[get_current_user] = lambda: db.get(User, acting.id)
    app.dependency_overrides[require_admin] = lambda: db.get(User, acting.id)
    return TestClient(app)


def _user(db, name, role):
    u = User(username=name, hashed_password=hash_password("pw-123456"), role=role)
    db.add(u)
    db.commit()
    return u


# ── Admin lock-out ───────────────────────────────────────────────────────────

def test_only_admin_cannot_deactivate_themselves(db):
    admin = _user(db, "roy", "admin")
    c = _client(db, admin)
    r = c.post("/auth/deactivate")
    assert r.status_code == 400
    db.refresh(admin)
    assert admin.is_active


def test_admin_can_deactivate_when_another_admin_exists(db):
    admin = _user(db, "roy", "admin")
    _user(db, "second", "admin")
    c = _client(db, admin)
    assert c.post("/auth/deactivate").status_code == 200


def test_only_admin_cannot_be_demoted(db):
    admin = _user(db, "roy", "admin")
    c = _client(db, admin)
    r = c.put(f"/users/{admin.id}", json={"role": "user"})
    assert r.status_code == 400
    db.refresh(admin)
    assert admin.role == "admin"


def test_unknown_role_is_refused(db):
    admin = _user(db, "roy", "admin")
    member = _user(db, "sam", "user")
    c = _client(db, admin)
    assert c.put(f"/users/{member.id}", json={"role": "superuser"}).status_code == 400
    assert c.post("/users", json={"username": "newbie", "password": "pw-123456",
                                  "role": "root"}).status_code == 400


# ── GitHub repo names ────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw", [
    "https://github.com/Roy-Byun/my-personal-site",
    "https://github.com/Roy-Byun/my-personal-site/",
    "https://github.com/Roy-Byun/my-personal-site.git",
    "github.com/Roy-Byun/my-personal-site",
    "git@github.com:Roy-Byun/my-personal-site.git",
    "https://github.com/Roy-Byun/my-personal-site/tree/main",
    " Roy-Byun/my-personal-site ",
])
def test_repo_url_normalised(raw):
    assert normalize_repo(raw) == "Roy-Byun/my-personal-site"


# ── Import status ────────────────────────────────────────────────────────────

def test_stale_import_status_is_repaired(db):
    imp = FinanceStatementImport(
        schema_version="1.1", institution="Bank", status="partially_approved",
    )
    db.add(imp)
    db.flush()
    for i, st in enumerate(("approved", "approved", "ignored")):
        db.add(FinanceImportTransaction(import_id=imp.id, line_index=i, status=st,
                                        account_ref="bank", transaction_date=date(2026, 9, 1),
                                        description_raw="r", transaction_type="expense",
                                        amount=-1, currency="SGD"))
    db.commit()
    assert refresh_all_import_statuses(db) == 1
    db.refresh(imp)
    assert imp.status == "completed"
    assert refresh_all_import_statuses(db) == 0


# ── User list shows account status ──────────────────────────────────────────

def test_user_list_reports_suspension(db):
    admin = _user(db, "roy", "admin")
    other = _user(db, "tester", "user")
    c = _client(db, admin)
    prefix = users.router.prefix
    r = c.post(f"{prefix}/{other.id}/suspend", json={"duration": "permanent"})
    assert r.status_code == 200
    rows = {u["username"]: u for u in c.get(prefix).json()}
    assert rows["tester"]["is_suspended"] is True
    assert rows["tester"]["suspended_until"] is None
    assert rows["roy"]["is_suspended"] is False
    assert rows["roy"]["is_active"] is True
