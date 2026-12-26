"""A long FloodWait is account-wide: the broadcast must pause with every
remaining group kept (the refused one included), resume via the scheduler
after the wait at a slower pace, and not record a failure per group.

Needs a real Postgres:  TEST_DATABASE_URL=postgresql://... python -m unittest discover -s tests
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from unittest import mock
import unittest
import uuid
from datetime import datetime, timezone

from cryptography.fernet import Fernet

os.environ.setdefault("SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())

from telethon.errors import FloodWaitError  # noqa: E402

from forwarder.job_runner import JobRunner  # noqa: E402
from forwarder.storage import Storage  # noqa: E402
from forwarder.telegram_service import SendResult, TelegramService  # noqa: E402

DSN = os.getenv("TEST_DATABASE_URL", "")


class _Client:
    async def disconnect(self):
        pass


class _Tg:
    """Sends ok until `flood_at`, then Telegram answers with a long FloodWait."""

    def __init__(self, flood_at: int) -> None:
        self.flood_at = flood_at
        self.calls: list[str] = []
        self.times: list[float] = []

    async def connect_client(self):
        return _Client()

    async def send_one_over(self, client, target_id, name, message, max_slowmode_wait, **kw):
        self.calls.append(target_id)
        self.times.append(time.monotonic())
        if len(self.calls) == self.flood_at:
            return SendResult(target_id, name, "flood_wait", "limited", wait_seconds=40000)
        return SendResult(target_id, name, "ok", "sent")


@unittest.skipUnless(DSN, "TEST_DATABASE_URL not set")
class FloodPauseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Storage(DSN)
        uid = self.store.create_user(f"{uuid.uuid4().hex}@example.test", "x", "user", False)
        self.profile = self.store.create_profile(uid, "P", "sess")
        self.job = self.store.create_job(self.profile, "hi", 0.0, 300, False)
        targets = [{"id": str(i), "name": f"g{i}"} for i in range(1, 7)]
        self.store.update_job(self.job, status="running", pending=targets, total=6)

    def run_pending(self, tg) -> bool:
        return asyncio.run(JobRunner()._send_pending(tg, self.store, self.job, self.profile, threading.Event(), 0.0, 300))

    def test_pauses_keeping_every_unsent_group(self) -> None:
        tg = _Tg(flood_at=3)
        self.assertTrue(self.run_pending(tg))
        self.assertEqual(tg.calls, ["1", "2", "3"])  # stopped poking Telegram at once
        job = self.store.get_job(self.job)
        self.assertEqual(job.status, "paused")
        self.assertEqual([t["id"] for t in job.pending], ["3", "4", "5", "6"])
        self.assertEqual(job.done, 2)
        self.assertEqual([r.status for r in self.store.list_job_results(self.job)], ["ok", "ok"])
        self.assertEqual(job.delay_seconds, 0.0)  # the user's own delay is kept, not raised for good
        resume = datetime.fromisoformat(job.resume_at)
        wait = (resume - datetime.now(timezone.utc)).total_seconds()
        self.assertTrue(40000 < wait < 40000 + JobRunner.FLOOD_RESUME_MARGIN + 5, wait)

        # Not due yet; due once the wait is over, and then picked up again.
        self.assertNotIn(self.job, [j.id for j in self.store.list_due_scheduled_jobs()])
        self.store.update_job(self.job, resume_at="2000-01-01T00:00:00+00:00")
        self.assertIn(self.job, [j.id for j in self.store.list_due_scheduled_jobs()])
        self.store.update_job(self.job, status="running")
        tg = _Tg(flood_at=99)
        with mock.patch.object(JobRunner, "RESUME_WARMUP", 0.4):
            self.assertFalse(self.run_pending(tg))
        job = self.store.get_job(self.job)
        self.assertEqual((job.done, job.pending, job.resume_at), (6, [], None))
        gaps = [b - a for a, b in zip(tg.times, tg.times[1:])]
        self.assertGreaterEqual(gaps[0], 0.35)  # eases in after the pause…
        self.assertLess(gaps[-1], 0.2)  # …and is back at the user's 0s delay

    def test_paused_job_blocks_a_new_broadcast_and_can_be_cancelled(self) -> None:
        self.run_pending(_Tg(flood_at=1))
        with self.assertRaisesRegex(RuntimeError, "limited"):
            JobRunner().start_broadcast(self.profile, self.store, "x", 5.0, 300, False, "sess")
        self.assertEqual(self.store.cancel_paused_jobs(self.profile), 1)
        self.assertEqual(self.store.get_job(self.job).status, "cancelled")
        self.assertIsNone(self.store.get_paused_job(self.profile))


class SendOneFloodTest(unittest.TestCase):
    def test_long_flood_wait_is_reported_not_failed(self) -> None:
        class C:
            async def send_message(self, *a, **k):
                raise FloodWaitError(request=None, capture=40000)

        tg = TelegramService.__new__(TelegramService)
        r = asyncio.run(tg._send_one(C(), "-100123", "g", "hi", max_slowmode_wait=300, access_hash=1))
        self.assertEqual((r.status, r.wait_seconds), ("flood_wait", 40001))


if __name__ == "__main__":
    unittest.main()
