"""What visitors who aren't logged in can see.

The site is published to the internet (Tailscale Funnel), so family data must
stay behind login: private events, birthdays (names + dates of birth) and
family posts. Public events and holidays stay visible.
"""
import os
import sys
import tempfile
from datetime import date, datetime, timedelta

import pytest

os.environ.setdefault("DATABASE_URL", f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'privacy_test.db')}")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from auth_utils import hash_password  # noqa: E402
from database import Base, SessionLocal, engine  # noqa: E402
from models import FamilyEvent, FamilyPost, User  # noqa: E402
from routers import auth, events, posts  # noqa: E402

TODAY = date.today()
SOON = TODAY + timedelta(days=5)
RANGE = {"start": TODAY.isoformat(), "end": (TODAY + timedelta(days=30)).isoformat()}


@pytest.fixture()
def app():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = SessionLocal()
    mum = User(username="mum", hashed_password=hash_password("pw-mum-123"), role="user",
               first_name="Jane", last_name="Doe", birthday=SOON.replace(year=1970))
    banned = User(username="banned", hashed_password=hash_password("pw-ban-123"), role="user",
                  is_suspended=True, suspended_until=datetime.utcnow() + timedelta(days=30))
    db.add_all([mum, banned])
    db.flush()
    db.add_all([
        FamilyEvent(title="Public picnic", event_date=SOON, event_type="custom",
                    is_public=True, created_by_id=mum.id),
        FamilyEvent(title="Private dentist", event_date=SOON, event_type="custom",
                    is_public=False, created_by_id=mum.id),
        FamilyPost(title="Family news", content="secret", post_type="update", author_id=mum.id),
    ])
    db.commit()
    db.close()
    a = FastAPI()
    for r in (auth.router, events.router, posts.router):
        a.include_router(r)
    return a


def _titles(client):
    return {e["title"] for e in client.get("/events", params=RANGE).json()}


def _login(app, username, password):
    c = TestClient(app)
    r = c.post("/auth/login", json={"username": username, "password": password})
    return c, r


def test_visitor_sees_only_public_events(app):
    titles = _titles(TestClient(app))
    assert "Public picnic" in titles
    assert "Private dentist" not in titles
    assert not any("Doe" in t or "Jane" in t for t in titles), "birthday leaked to a visitor"


def test_visitor_gets_no_posts(app):
    body = TestClient(app).get("/posts").json()
    assert body["posts"] == [] and body["total"] == 0


def test_family_member_sees_everything(app):
    c, r = _login(app, "mum", "pw-mum-123")
    assert r.status_code == 200
    titles = _titles(c)
    assert {"Public picnic", "Private dentist"} <= titles
    assert any("Jane" in t or "Doe" in t for t in titles), "birthday missing for a member"
    assert c.get("/posts").json()["total"] == 1


def test_suspended_cookie_is_treated_as_visitor(app):
    # Log in as mum, then reuse that cookie after she is suspended.
    c, _ = _login(app, "mum", "pw-mum-123")
    db = SessionLocal()
    u = db.query(User).filter(User.username == "mum").one()
    u.is_suspended, u.suspended_until = True, datetime.utcnow() + timedelta(days=1)
    db.commit()
    db.close()
    assert "Private dentist" not in _titles(c)
    assert c.get("/posts").json()["total"] == 0
