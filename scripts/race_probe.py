"""Concurrency / race-condition probe for my-personal-site backend.

Fires N identical requests at the same instant and checks whether the
database ends up in a state that a single request could never produce.

Usage:  python scripts/race_probe.py [BASE_URL] [N]
        (BASE_URL defaults to http://127.0.0.1:8000, N to 10)
Needs an admin account (ADMIN_USERNAME / ADMIN_PASSWORD env, default admin/adminpass).
Run it against a local/test copy, never the real server: it creates junk data.
"""
import asyncio
import copy
import json
import os
import sys
import time
import uuid

import httpx

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
N = int(sys.argv[2]) if len(sys.argv) > 2 else 10
ADMIN = (os.getenv("ADMIN_USERNAME", "admin"), os.getenv("ADMIN_PASSWORD", "adminpass"))

PAYLOAD = {
    "schema_version": "1.1",
    "statement": {"institution": "DBS", "statement_period_start": "2026-09-01",
                  "statement_period_end": "2026-09-30", "source_currency": "SGD"},
    "accounts": [{"external_account_ref": "dbs", "account_name": "DBS Multiplier",
                  "account_type": "savings", "currency": "SGD"}],
    "transactions": [
        {"account_ref": "dbs", "transaction_date": "2026-09-01", "description_raw": "SALARY ACME",
         "transaction_type": "income", "amount": 5000, "currency": "SGD",
         "category": "income", "subcategory": "salary", "confidence": 0.99},
        {"account_ref": "dbs", "transaction_date": "2026-09-06", "description_raw": "COLD STORAGE",
         "transaction_type": "expense", "amount": -182, "currency": "SGD",
         "category": "food", "subcategory": "groceries", "confidence": 0.9},
    ],
    "warnings": [],
}


def status_summary(responses):
    out = {}
    for r in responses:
        key = r.status_code if isinstance(r, httpx.Response) else type(r).__name__
        out[key] = out.get(key, 0) + 1
    return out


async def burst(make_request):
    """Run N coroutines that all start together."""
    gate = asyncio.Event()

    async def one(i):
        await gate.wait()
        return await make_request(i)

    tasks = [asyncio.create_task(one(i)) for i in range(N)]
    await asyncio.sleep(0.05)
    gate.set()
    return await asyncio.gather(*tasks, return_exceptions=True)


async def main():
    limits = httpx.Limits(max_connections=N * 2)
    async with httpx.AsyncClient(base_url=BASE, timeout=60, limits=limits) as admin:
        r = await admin.post("/auth/login", json={"username": ADMIN[0], "password": ADMIN[1]})
        r.raise_for_status()
        cookies = admin.cookies

        # ── 1. One invite link, N people register at once ────────────────
        inv = (await admin.post("/invites", json={"expires_days": 1})).json()["token"]
        tag = uuid.uuid4().hex[:6]

        async def reg_same_invite(i):
            async with httpx.AsyncClient(base_url=BASE, timeout=60) as c:
                return await c.post("/auth/register", json={
                    "invite_token": inv, "username": f"u{tag}_{i}", "password": "pw123456!",
                })

        res = await burst(reg_same_invite)
        ok = sum(1 for r in res if isinstance(r, httpx.Response) and r.status_code == 201)
        print(f"[1] single-use invite, {N} simultaneous sign-ups -> accounts created: {ok} "
              f"(expected 1)  statuses={status_summary(res)}")

        # ── 2. N people grab the same username at once (each with own invite)
        invites = [(await admin.post("/invites", json={"expires_days": 1})).json()["token"] for _ in range(N)]
        uname = f"dup{tag}"

        async def reg_same_name(i):
            async with httpx.AsyncClient(base_url=BASE, timeout=60) as c:
                return await c.post("/auth/register", json={
                    "invite_token": invites[i], "username": uname, "password": "pw123456!",
                })

        res = await burst(reg_same_name)
        print(f"[2] same username, {N} simultaneous sign-ups -> statuses={status_summary(res)} "
              f"(want one 201 and the rest 400, never 500)")

        # ── 3. Double-click 'Approve' on a statement import ──────────────
        p = copy.deepcopy(PAYLOAD)
        p["accounts"][0]["external_account_ref"] = acc_ref = f"dbs{tag}"
        for t in p["transactions"]:
            t["account_ref"] = acc_ref
            t["description_raw"] += f" {tag}"
        iid = (await admin.post("/finance/imports", content=json.dumps(p))).json()["id"]
        await admin.post(f"/finance/imports/{iid}/accounts")

        res = await burst(lambda i: admin.post(f"/finance/imports/{iid}/approve", json={}))
        promoted = sum(r.json().get("promoted", 0) for r in res
                       if isinstance(r, httpx.Response) and r.status_code == 200)
        txns = (await admin.get("/finance/transactions", params={"limit": 1000})).json()
        mine = [t for t in txns if tag in (t.get("description_raw") or "")]
        print(f"[3] {N} simultaneous approvals of a 2-row import -> transactions in ledger: "
              f"{len(mine)} (expected 2), sum promoted={promoted}  statuses={status_summary(res)}")

        # ── 4. Does a slow upload freeze everyone else? ──────────────────
        big = "BEGIN:VCALENDAR\nVERSION:2.0\n" + "".join(
            f"BEGIN:VEVENT\nSUMMARY:e{i}\nDTSTART;VALUE=DATE:2027{(i % 12) + 1:02d}{(i % 28) + 1:02d}\nEND:VEVENT\n"
            for i in range(4000)) + "END:VCALENDAR\n"

        async def ping_loop(stop):
            worst = 0.0
            while not stop.is_set():
                t0 = time.perf_counter()
                await admin.get("/health")
                worst = max(worst, time.perf_counter() - t0)
                await asyncio.sleep(0.02)
            return worst

        stop = asyncio.Event()
        pinger = asyncio.create_task(ping_loop(stop))
        await asyncio.sleep(0.3)
        t0 = time.perf_counter()
        up = await admin.post("/events/import-ics", files={"file": ("big.ics", big, "text/calendar")})
        took = time.perf_counter() - t0
        stop.set()
        worst = await pinger
        print(f"[4] .ics import of 4000 events took {took:.2f}s (status {up.status_code}); "
              f"worst /health latency meanwhile: {worst * 1000:.0f} ms")


if __name__ == "__main__":
    asyncio.run(main())
