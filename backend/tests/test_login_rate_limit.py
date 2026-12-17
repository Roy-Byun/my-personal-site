"""Failed-login throttling (rate_limit.py)."""
import os
import sys
import tempfile

import pytest

os.environ.setdefault("DATABASE_URL", f"sqlite:///{os.path.join(tempfile.mkdtemp(), 'ratelimit_test.db')}")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import rate_limit  # noqa: E402
from auth_utils import hash_password  # noqa: E402
from database import Base, SessionLocal, engine  # noqa: E402
from models import User  # noqa: E402
from routers import auth  # noqa: E402


@pytest.fixture()
def client():
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    rate_limit.reset()
    db = SessionLocal()
    db.add_all([User(username="mum", hashed_password=hash_password("right-pw-1"), role="user"),
                User(username="dad", hashed_password=hash_password("right-pw-2"), role="user")])
    db.commit()
    db.close()
    app = FastAPI()
    app.include_router(auth.router)
    return TestClient(app)


def _login(c, user, pw, xff=None):
    headers = {"X-Forwarded-For": xff} if xff else {}
    return c.post("/auth/login", json={"username": user, "password": pw}, headers=headers)


def test_username_locks_after_five_failures(client):
    codes = [_login(client, "mum", "wrong").status_code for _ in range(5)]
    assert codes == [401] * 5
    r = _login(client, "mum", "right-pw-1")  # even the right password is refused now
    assert r.status_code == 429
    assert "Try again in 15 minutes" in r.json()["detail"]
    assert r.headers["Retry-After"] == "900"


def test_success_clears_the_count(client):
    for _ in range(4):
        _login(client, "mum", "wrong")
    assert _login(client, "mum", "right-pw-1").status_code == 200
    assert [_login(client, "mum", "wrong").status_code for _ in range(4)] == [401] * 4


def test_lockout_is_per_username(client):
    for _ in range(5):
        _login(client, "mum", "wrong", xff="81.2.69.160")
    assert _login(client, "dad", "right-pw-2", xff="81.2.69.161").status_code == 200


def test_one_client_spraying_usernames_is_locked(client):
    codes = [_login(client, f"guess{i}", "pw", xff="81.2.69.160").status_code for i in range(21)]
    assert codes[:20] == [401] * 20 and codes[20] == 429
    # a different client is unaffected
    assert _login(client, "dad", "right-pw-2", xff="81.2.69.161").status_code == 200


def test_spoofed_forwarded_for_does_not_dodge_the_ip_limit(client):
    # The attacker rotates a fake left-most address; our proxy appended the real one.
    codes = [_login(client, f"guess{i}", "pw", xff=f"1.2.3.{i}, 81.2.69.160, 172.18.0.1").status_code
             for i in range(21)]
    assert codes[20] == 429


def test_window_expiry(client, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: t[0])
    for _ in range(5):
        _login(client, "mum", "wrong")
    assert _login(client, "mum", "right-pw-1").status_code == 429
    t[0] += rate_limit.WINDOW_SECONDS
    assert _login(client, "mum", "right-pw-1").status_code == 200


def test_no_public_ip_means_username_limit_only(client):
    # Tailnet/LAN traffic carries no public address: don't pool everyone into
    # one IP bucket (that would let one person lock the whole family out).
    codes = [_login(client, f"guess{i}", "pw", xff="172.18.0.1").status_code for i in range(25)]
    assert set(codes) == {401}
    assert _login(client, "dad", "right-pw-2", xff="172.18.0.1").status_code == 200
