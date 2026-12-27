"""One group's slowmode must not stall the broadcast: it is set aside and
sent once its wait is over, while the other groups go out meanwhile. A
profile whose Telegram login ended gets its dead session dropped.

Needs a real Postgres:  TEST_DATABASE_URL=postgresql://... python -m unittest discover -s tests
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone

from cryptography.fernet import Fernet

os.environ.setdefault("SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())

from backend.eta import elapsed_seconds  # noqa: E402
from forwarder.job_runner import JobRunner  # noqa: E402
from forwarder.storage import Storage  # noqa: E402
from forwarder.telegram_service import SendResult, SessionExpired  # noqa: E402

DSN = os.getenv("TEST_DATABASE_URL", "")


class _Client:
    async def disconnect(self):
        pass


class _Tg:
    """Group "slow" answers with slowmode the first time it is tried."""

    def __init__(self, wait: int = 1) -> None:
        self.wait = wait
        self.order: list[tuple[str, bool]] = []
        self.sent_at: dict[str, float] = {}

    async def connect_client(self):
        return _Client()

    async def send_one_over(self, client, target_id, name, message, max_slowmode_wait, defer_slowmode=False, **kw):
        self.order.append((target_id, defer_slowmode))
        if target_id == "slow" and defer_slowmode:
            return SendResult(target_id, name, "slowmode_wait", "slowmode", wait_seconds=self.wait)
        self.sent_at[target_id] = time.monotonic()
        return SendResult(target_id, name, "ok", "sent")


class _Expired:
    async def connect_client(self):
        raise SessionExpired("Telegram session is not authorized")


@unittest.skipUnless(DSN, "TEST_DATABASE_URL not set")
class SlowmodeDeferTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Storage(DSN)
        uid = self.store.create_user(f"{uuid.uuid4().hex}@example.test", "x", "user", False)
        self.profile = self.store.create_profile(uid, "P", "sess")
        self.job = self.store.create_job(self.profile, "hi", 0.0, 300, False)

    def run_job(self, tg, ids) -> float:
        targets = [{"id": i, "name": i} for i in ids]
        self.store.update_job(self.job, status="running", pending=targets, total=len(targets))
        start = time.monotonic()
        asyncio.run(JobRunner()._send_pending(tg, self.store, self.job, self.profile, threading.Event(), 0.0, 300))
        return time.monotonic() - start

    def test_other_groups_go_out_while_one_is_in_slowmode(self) -> None:
        tg = _Tg(wait=1)
        start = time.monotonic()
        self.run_job(tg, ["slow", "a", "b", "c"])
        # a, b and c did not wait for the slowmode group…
        for g in ("a", "b", "c"):
            self.assertLess(tg.sent_at[g] - start, 0.5)
        # …which was sent once its wait was over, without asking again to defer.
        self.assertGreaterEqual(tg.sent_at["slow"] - start, 0.9)
        self.assertEqual(tg.order[-1], ("slow", False))
        job = self.store.get_job(self.job)
        self.assertEqual((job.done, job.pending), (4, []))
        self.assertEqual(len(self.store.list_job_results(self.job)), 4)

    def test_set_aside_group_is_kept_for_a_resume(self) -> None:
        tg = _Tg(wait=30)
        stop = threading.Event()
        targets = [{"id": i, "name": i} for i in ["slow", "a"]]
        self.store.update_job(self.job, status="running", pending=targets, total=2)

        async def go():
            task = asyncio.create_task(
                JobRunner()._send_pending(tg, self.store, self.job, self.profile, stop, 0.0, 300)
            )
            await asyncio.sleep(0.8)  # "a" sent, now waiting on "slow"
            stop.set()
            await task

        asyncio.run(go())
        job = self.store.get_job(self.job)
        self.assertEqual(job.status, "cancelled")
        self.assertEqual([t["id"] for t in job.pending], ["slow"])

    def test_ended_login_clears_the_session(self) -> None:
        runner = JobRunner()
        with unittest.mock.patch("forwarder.job_runner.TelegramService", lambda *a, **k: _Expired()), \
                unittest.mock.patch("forwarder.job_runner.Storage", lambda *a, **k: self.store):
            self.store.update_job(self.job, pending=[{"id": "1", "name": "g"}], total=1)
            runner._run_job(self.job, self.profile, "sess", threading.Event())
        job = self.store.get_job(self.job)
        self.assertEqual(job.status, "failed")
        self.assertIn("Reconnect", job.error)
        self.assertEqual(self.store.get_profile(self.profile).telegram_session, "")

    def test_paused_time_is_not_elapsed_time(self) -> None:
        job = self.store.get_job(self.job)
        created = datetime.now(timezone.utc) - timedelta(hours=5)
        job.created_at = str(created)
        job.status = "running"
        job.paused_seconds = 4.5 * 3600
        self.assertAlmostEqual(elapsed_seconds(job), 1800, delta=5)


import unittest.mock  # noqa: E402

if __name__ == "__main__":
    unittest.main()
