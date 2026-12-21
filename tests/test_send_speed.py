"""Broadcast speed: groups that refuse a message by their own settings must
not slow the broadcast down, whether a group wiped the message is checked in
the background while the next group is sent, and such groups are skip-listed.

Needs a real Postgres:  TEST_DATABASE_URL=postgresql://... python -m unittest discover -s tests
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
import unittest
import uuid

from cryptography.fernet import Fernet

os.environ.setdefault("SESSION_ENCRYPTION_KEY", Fernet.generate_key().decode())

from telethon.errors import RPCError  # noqa: E402

from forwarder.job_runner import JobRunner  # noqa: E402
from forwarder.storage import Storage  # noqa: E402
from forwarder.telegram_service import SendResult, TelegramService  # noqa: E402

DSN = os.getenv("TEST_DATABASE_URL", "")


class _Client:
    async def disconnect(self):
        pass


class _Tg:
    def __init__(self, script) -> None:
        self.script = list(script)
        self.sent_at: list[float] = []

    async def connect_client(self):
        return _Client()

    async def send_one_over(self, client, target_id, name, message, max_slowmode_wait, **kw):
        self.sent_at.append(time.monotonic())
        kind = self.script.pop(0)
        if kind == "refused":
            return SendResult(target_id, name, "error", "You can't send plain text here")
        if kind == "throttled":
            return SendResult(target_id, name, "ok", "sent after FloodWait 2s", throttled=True)

        async def check(kept=(kind != "wiped")):
            await asyncio.sleep(0.3)
            return kept

        return SendResult(target_id, name, "ok", "sent", verify=check, wiped_detail="wiped")


@unittest.skipUnless(DSN, "TEST_DATABASE_URL not set")
class SendSpeedTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Storage(DSN)
        uid = self.store.create_user(f"{uuid.uuid4().hex}@example.test", "x", "user", False)
        self.profile = self.store.create_profile(uid, "P", "sess")
        self.job = self.store.create_job(self.profile, "hi", 0.0, 300, False)

    def run_job(self, tg, n) -> float:
        targets = [{"id": str(i), "name": f"g{i}"} for i in range(n)]
        self.store.update_job(self.job, status="running", pending=targets, total=n)
        start = time.monotonic()
        asyncio.run(JobRunner()._send_pending(tg, self.store, self.job, self.profile, threading.Event(), 0.0, 300))
        return time.monotonic() - start

    def test_refusing_groups_do_not_slow_it_down(self) -> None:
        # The old backoff waited 6s, 12s, 24s… after each of these.
        took = self.run_job(_Tg(["refused"] * 4 + ["ok"]), 5)
        self.assertLess(took, 2.0)

    def test_real_throttling_still_backs_off(self) -> None:
        tg = _Tg(["throttled", "ok"])
        self.run_job(tg, 2)
        self.assertGreaterEqual(tg.sent_at[1] - tg.sent_at[0], 5.5)

    def test_wipe_check_runs_alongside_the_next_send(self) -> None:
        tg = _Tg(["ok", "wiped", "ok", "ok"])
        took = self.run_job(tg, 4)
        self.assertLess(took, 1.0)  # four 0.3s checks back to back would be 1.2s
        statuses = {r.target_id: r.status for r in self.store.list_job_results(self.job)}
        self.assertEqual(statuses, {"0": "ok", "1": "auto_deleted", "2": "ok", "3": "ok"})
        job = self.store.get_job(self.job)
        self.assertEqual((job.done, job.pending), (4, []))


class ClassifyTest(unittest.TestCase):
    def classify(self, code: str) -> SendResult:
        tg = TelegramService.__new__(TelegramService)
        return tg._classify_send_error("1", "g", RPCError(None, code, 403))

    def test_group_settings_refusals_are_skipped_not_errors(self) -> None:
        for code in ("CHAT_SEND_PLAIN_FORBIDDEN", "CHAT_SEND_MEDIA_FORBIDDEN", "CHAT_RESTRICTED", "TOPIC_CLOSED"):
            r = self.classify(code)
            self.assertEqual(r.status, "skipped_forbidden", code)
            self.assertFalse(r.throttled)

    def test_unknown_errors_are_not_treated_as_throttling(self) -> None:
        r = self.classify("SOMETHING_ODD")
        self.assertEqual((r.status, r.throttled), ("error", False))


if __name__ == "__main__":
    unittest.main()
