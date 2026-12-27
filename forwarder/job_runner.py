from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from forwarder.config import get_settings
from forwarder.discord_service import DiscordService
from forwarder.storage import Storage
from forwarder.telegram_service import SessionExpired, TelegramService

log = logging.getLogger("forwarder.job_runner")


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _human(seconds: float) -> str:
    if seconds < 60:
        return f"{max(int(seconds), 1)}s"
    hours, rest = divmod(int(seconds), 3600)
    minutes = rest // 60
    if hours:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{max(minutes, 1)}m"


@dataclass
class _ProfileWorker:
    thread: threading.Thread
    stop: threading.Event
    active_job_id: int


class JobRunner:
    """Runs broadcasts in background threads, one per profile, so Streamlit
    navigation cannot stop them and different profiles never block each other."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._workers: dict[int, _ProfileWorker] = {}
        self._started = False
        self._scheduler_started = False

    def ensure_started(self, store: Storage) -> None:
        """Call on app boot: interrupt orphans from a dead process, then
        resume every profile that has its own pending/interrupted job."""
        with self._lock:
            if self._started:
                return
            self._started = True
            store.mark_orphaned_jobs_interrupted()

        profile_ids = {job.profile_id for job in store.list_resumable_jobs()}
        for profile_id in profile_ids:
            profile = store.get_profile(profile_id)
            session = profile.telegram_session if profile else ""
            self.resume_interrupted(profile_id, store, session)

    def is_worker_alive(self, profile_id: int) -> bool:
        worker = self._workers.get(profile_id)
        return bool(worker and worker.thread.is_alive())

    def active_count(self) -> int:
        return sum(1 for w in list(self._workers.values()) if w.thread.is_alive())

    def active_job_id(self, profile_id: int) -> int | None:
        worker = self._workers.get(profile_id)
        return worker.active_job_id if worker else None

    def request_cancel(self, profile_id: int) -> None:
        worker = self._workers.get(profile_id)
        if worker:
            worker.stop.set()

    def start_broadcast(
        self,
        profile_id: int,
        store: Storage,
        message: str,
        delay_seconds: float,
        max_slowmode_wait: int,
        include_discord: bool,
        telegram_session: str,
        source_message_id: int | None = None,
        messages: list[str] | None = None,
        source_message_ids: list[int] | None = None,
        scheduled_at: str | None = None,
    ) -> int:
        with self._lock:
            # Scheduling doesn't need the profile to be free right now — it
            # only needs to be free when scheduled_at arrives, which the
            # scheduler loop checks itself before launching.
            if not scheduled_at:
                if self.is_worker_alive(profile_id):
                    raise RuntimeError("A broadcast is already running for this profile")
                active = store.get_active_job(profile_id)
                if active:
                    raise RuntimeError(f"Job #{active.id} is already {active.status}")
                paused = store.get_paused_job(profile_id)
                if paused:
                    raise RuntimeError(
                        "Telegram has limited sending from this account. Job "
                        f"#{paused.id} resumes by itself when the limit ends; cancel it on Progress to start over."
                    )

            job_id = store.create_job(
                profile_id=profile_id,
                message=message,
                delay_seconds=delay_seconds,
                max_slowmode_wait=max_slowmode_wait,
                include_discord=include_discord,
                source_message_id=source_message_id,
                messages=messages,
                source_message_ids=source_message_ids,
                scheduled_at=scheduled_at,
                status="scheduled" if scheduled_at else "queued",
            )
            if scheduled_at:
                return job_id

            stop = threading.Event()
            thread = threading.Thread(
                target=self._run_job,
                args=(job_id, profile_id, telegram_session, stop),
                name=f"broadcast-job-{job_id}",
                daemon=True,
            )
            self._workers[profile_id] = _ProfileWorker(
                thread=thread, stop=stop, active_job_id=job_id
            )
            thread.start()
            return job_id

    def cancel_scheduled(self, job_id: int, store: Storage) -> bool:
        return store.cancel_scheduled_job(job_id)

    def start_scheduler(self) -> None:
        """Background poll loop that launches scheduled broadcasts when
        their time comes. Idempotent — safe to call on every boot."""
        with self._lock:
            if self._scheduler_started:
                return
            self._scheduler_started = True
        thread = threading.Thread(
            target=self._scheduler_loop, name="broadcast-scheduler", daemon=True
        )
        thread.start()

    def _scheduler_loop(self) -> None:
        settings = get_settings()
        store = Storage(settings.database_url, pool_key="jobs")
        last_prune = 0.0
        while True:
            try:
                self._reap_stuck_jobs(store)
                if time.time() - last_prune > 6 * 3600:
                    self._prune_old_data(store)
                    last_prune = time.time()
                for job in store.list_due_scheduled_jobs():
                    if self.is_worker_alive(job.profile_id):
                        continue  # profile busy — picked up on a later tick
                    profile = store.get_profile(job.profile_id)
                    session = profile.telegram_session if profile else ""
                    if not session:
                        continue
                    self._launch_scheduled(job.id, job.profile_id, session, store)
            except Exception:
                log.exception("Scheduler tick failed")
            time.sleep(20)

    def _prune_old_data(self, store: Storage) -> None:
        """job_results/send_log have no retention of their own and grow one
        row per broadcast target — this is what filled the Postgres volume
        and crash-looped it in production. Keep 14 days of history."""
        try:
            deleted_jobs = store.delete_old_jobs(days=14)
            deleted_logs = store.delete_old_send_logs(days=14)
            deleted_audit = store.delete_old_login_audit(days=90)
            if deleted_jobs or deleted_logs or deleted_audit:
                log.info(
                    "Pruned %d old jobs, %d old send_log rows, %d old login_audit rows",
                    deleted_jobs,
                    deleted_logs,
                    deleted_audit,
                )
        except Exception:
            log.exception("Retention prune failed")

    def _reap_stuck_jobs(self, store: Storage) -> None:
        """A job can be left at queued/running in the database with no
        worker thread actually processing it — e.g. if _run_job's own thread
        died from something outside its try/except before that was hardened,
        or from a redeploy race. That's a real bug users hit: 'a broadcast is
        already running' forever, blocking every future start for that
        profile, even though nothing is actually sending. Self-heal by
        treating any such job as orphaned and running it through the exact
        same interrupt-then-resume path a normal process restart already
        uses — no redeploy required to recover."""
        for job in store.list_stuck_jobs():
            if self.is_worker_alive(job.profile_id):
                continue
            store.update_job(
                job.id, status="interrupted", current_detail="Recovered a stalled job"
            )
            profile = store.get_profile(job.profile_id)
            session = profile.telegram_session if profile else ""
            if session:
                self.resume_interrupted(job.profile_id, store, session)

    def _launch_scheduled(
        self, job_id: int, profile_id: int, telegram_session: str, store: Storage
    ) -> None:
        with self._lock:
            if self.is_worker_alive(profile_id):
                return
            job = store.get_job(job_id, include_pending=False)
            resuming = job is not None and job.status == "paused"
            extra = {}
            if resuming:
                # The job was last touched when it paused.
                paused_since = _parse_ts(job.updated_at)
                if paused_since:
                    gap = (datetime.now(timezone.utc) - paused_since).total_seconds()
                    extra["paused_seconds"] = float(job.paused_seconds or 0) + max(gap, 0.0)
            store.update_job(
                job_id,
                status="queued",
                current_detail="Resuming after Telegram's limit…" if resuming else "Starting scheduled broadcast…",
                **extra,
            )
            stop = threading.Event()
            thread = threading.Thread(
                target=self._run_job,
                args=(job_id, profile_id, telegram_session, stop),
                name=f"broadcast-job-{job_id}",
                daemon=True,
            )
            self._workers[profile_id] = _ProfileWorker(
                thread=thread, stop=stop, active_job_id=job_id
            )
            thread.start()

    def resume_interrupted(
        self, profile_id: int, store: Storage, telegram_session: str | None = None
    ) -> int | None:
        with self._lock:
            if self.is_worker_alive(profile_id):
                return self.active_job_id(profile_id)
            jobs = [
                job for job in store.list_resumable_jobs() if job.profile_id == profile_id
            ]
            # Prefer interrupted with remaining work, else queued
            candidate = None
            for job in reversed(jobs):
                if job.status == "interrupted" and (job.pending or job.done == 0):
                    candidate = job
                    break
            if candidate is None:
                for job in reversed(jobs):
                    if job.status == "queued":
                        candidate = job
                        break
            if candidate is None:
                return None

            session = telegram_session
            if not session:
                profile = store.get_profile(profile_id)
                session = profile.telegram_session if profile else ""
            if not session:
                store.update_job(
                    candidate.id,
                    status="interrupted",
                    current_detail="Waiting for a Telegram session to resume",
                )
                return None

            store.update_job(
                candidate.id,
                status="queued",
                current_detail="Resuming…",
                error="",
            )
            stop = threading.Event()
            thread = threading.Thread(
                target=self._run_job,
                args=(candidate.id, profile_id, session, stop),
                name=f"broadcast-job-{candidate.id}",
                daemon=True,
            )
            self._workers[profile_id] = _ProfileWorker(
                thread=thread, stop=stop, active_job_id=candidate.id
            )
            thread.start()
            return candidate.id

    def _run_job(
        self, job_id: int, profile_id: int, telegram_session: str, stop: threading.Event
    ) -> None:
        settings = get_settings()
        store = Storage(settings.database_url, pool_key="jobs")

        try:
            profile = store.get_profile(profile_id)
            api_id = (profile.telegram_api_id if profile and profile.telegram_api_id else settings.telegram_api_id)
            api_hash = (profile.telegram_api_hash if profile and profile.telegram_api_hash else settings.telegram_api_hash)
            tg = TelegramService(api_id, api_hash, telegram_session)
            dc = DiscordService(settings.discord_bot_token)

            store.update_job(
                job_id,
                status="running",
                current_name="",
                current_detail="Loading Telegram groups…",
            )
            job = store.get_job(job_id)
            if not job:
                return

            pending = list(job.pending or [])
            if not pending:
                skips = set(store.get_telegram_skips(profile_id).keys())
                targets = asyncio.run(tg.list_groups(skip_ids=skips))
                pending = []
                for t in targets:
                    if t.stars_required > 0:
                        self._record(
                            store,
                            job_id,
                            profile_id,
                            "telegram",
                            t.id,
                            t.name,
                            "skipped_stars",
                            f"requires {t.stars_required} Stars — auto-skipped",
                        )
                    else:
                        entry = {"id": t.id, "name": t.name}
                        if t.access_hash:
                            entry["h"] = t.access_hash
                        pending.append(entry)

                store.update_job(
                    job_id,
                    pending=pending,
                    total=len(pending),
                    done=0,
                    current_detail=f"Loaded {len(pending)} groups",
                )

            job = store.get_job(job_id)
            assert job is not None
            delay = float(job.delay_seconds)
            max_slow = int(job.max_slowmode_wait)

            if job.pending:
                paused = asyncio.run(self._send_pending(tg, store, job_id, profile_id, stop, delay, max_slow))
                if paused:
                    return  # the scheduler resumes it when Telegram's wait is over
            if stop.is_set():
                return

            # Optional Discord after Telegram
            job = store.get_job(job_id)
            if job and job.include_discord and not stop.is_set():
                store.update_job(
                    job_id,
                    current_name="Discord",
                    current_detail="Sending Discord channels…",
                )
                channels = store.get_selected_discord_channels(profile_id)
                if channels and dc.configured():
                    # Discord always sends the primary/first variant,
                    # independent of whichever variant the last Telegram
                    # target happened to rotate to — and this also can't be
                    # undefined even if the Telegram loop ran zero
                    # iterations (e.g. an empty group list).
                    discord_message = job.messages[0] if job.messages else job.message
                    try:
                        results = asyncio.run(
                            dc.broadcast(
                                discord_message,
                                channels,
                                delay,
                                max(len(channels), 1),
                                None,
                            )
                        )
                        for r in results:
                            self._record(
                                store,
                                job_id,
                                profile_id,
                                "discord",
                                r.target_id,
                                r.target_name,
                                r.status,
                                r.detail,
                            )
                    except Exception as exc:
                        store.update_job(job_id, error=f"Discord error: {exc}"[:300])

            job = store.get_job(job_id)
            results = store.list_job_results(job_id)
            summary = {
                "ok": sum(1 for r in results if r.status == "ok"),
                "auto_deleted": sum(1 for r in results if r.status == "auto_deleted"),
                "skipped_stars": sum(1 for r in results if r.status == "skipped_stars"),
                "other_skips": sum(
                    1
                    for r in results
                    if r.status.startswith("skipped") and r.status != "skipped_stars"
                ),
                "errors": sum(1 for r in results if r.status == "error"),
                "total_results": len(results),
            }
            store.update_job(
                job_id,
                status="completed",
                current_name="",
                current_detail="Broadcast finished",
                pending=[],
                summary=summary,
            )
        except SessionExpired:
            # Telegram ended this login, so every broadcast on it would fail
            # the same way. Drop it: the profile then shows "No session" and
            # asks to be reconnected instead of letting broadcasts be started.
            log.warning("Job %s (profile %s): Telegram session ended, clearing it", job_id, profile_id)
            try:
                store.update_profile_session(profile_id, "")
            except Exception:
                log.exception("could not clear session of profile %s", profile_id)
            msg = (
                "Telegram has logged this profile out (it was ended from another device or expired). "
                "Reconnect it in Profiles, then start the broadcast again."
            )
            store.update_job(job_id, status="failed", error=msg, current_detail=msg[:240])
        except Exception as exc:
            log.exception("Job %s (profile %s) failed", job_id, profile_id)
            store.update_job(
                job_id,
                status="failed",
                error=str(exc)[:500],
                current_detail=f"Failed: {exc}"[:240],
            )
        finally:
            with self._lock:
                worker = self._workers.get(profile_id)
                if worker and worker.active_job_id == job_id:
                    del self._workers[profile_id]

    async def _send_pending(
        self,
        tg: TelegramService,
        store: Storage,
        job_id: int,
        profile_id: int,
        stop: threading.Event,
        delay: float,
        max_slow: int,
    ) -> bool:
        """Returns True if Telegram rate-limited the account for longer than
        the job's max wait, and the job was paused to resume later.

        One Telegram connection, reused for every target still pending in
        this job — see TelegramService.connect_client's docstring for why
        reconnecting per target (the previous behavior here) was both slow
        and prone to 'wrong session ID' errors.

        Also self-throttles: a 0s (or very low) configured delay doesn't make
        Telegram accept sends any faster -- it makes the account trip
        FloodWait/slowmode far more often, and each of those penalties (which
        _send_one correctly waits out) costs far more real time than a modest
        proactive gap would have. Real data from recent jobs bore this out
        directly: jobs run at 0s delay were measured at 15-55+ seconds per
        target, dominated by throttling penalties, not the configured pace.
        A FloodWait/slowmode hit (or a generic connection-level error, which
        is what a 'wrong session ID' collision surfaces as) means the current
        pace is currently too fast for this account/group -- back off past
        whatever the user configured, then decay back down once sends are
        clean again."""
        client = await tg.connect_client()
        throttle_backoff = 0.0
        job = store.get_job(job_id)
        if not job:
            await client.disconnect()
            return False
        # Kept here rather than re-read every group: nothing else writes this
        # job's progress while this loop owns it, and each re-read pulled the
        # whole pending list (hundreds of KB on a big account).
        pending = list(job.pending or [])
        done = job.done
        checks: set[asyncio.Task] = set()
        # Groups in slowmode, set aside until Telegram lets us post there
        # again: (monotonic time they are ready, target). Sending to the rest
        # meanwhile is what keeps one slowmode group from stalling everything.
        deferred: list[tuple[float, dict]] = []

        def saved_list() -> list[dict]:
            # What a resume (after a restart or a pause) still has to do.
            return pending + [t for _, t in sorted(deferred, key=lambda d: d[0])]
        if job.resume_at:
            # Coming back from a FloodWait pause: ease in rather than hit
            # Telegram at full speed the moment its limit ends.
            throttle_backoff = self.RESUME_WARMUP * 2  # halved by the first clean send
            store.update_job(job_id, resume_at=None)

        def cancelled() -> bool:
            store.update_job(job_id, status="cancelled", current_detail="Cancelled by user")
            return False

        try:
            while pending or deferred:
                if stop.is_set():
                    return cancelled()

                deferred.sort(key=lambda d: d[0])
                retry = bool(deferred) and (not pending or deferred[0][0] <= time.monotonic())
                if retry:
                    ready_at, target = deferred[0]
                    if ready_at > time.monotonic():
                        tname = target.get("name") or target.get("id")
                        store.update_job(
                            job_id,
                            current_name=str(tname),
                            current_detail=f"Waiting {_human(ready_at - time.monotonic())} for this group's slowmode",
                        )
                        while time.monotonic() < ready_at:
                            if stop.is_set():
                                return cancelled()
                            await asyncio.sleep(min(0.5, max(0.0, ready_at - time.monotonic())))
                    deferred.pop(0)
                else:
                    target = pending.pop(0)

                # Rotation, keyed off the persisted done-count so it's
                # correct across a resume too. Empty lists (jobs created
                # before this feature, or single-message jobs) fall back to
                # the original single message/source_message_id untouched.
                if job.messages:
                    message = job.messages[done % len(job.messages)]
                else:
                    message = job.message
                if job.source_message_ids:
                    source_message_id = job.source_message_ids[done % len(job.source_message_ids)]
                else:
                    source_message_id = job.source_message_id

                name = target.get("name") or target.get("id")
                try:
                    result = await tg.send_one_over(
                        client,
                        str(target["id"]),
                        str(name),
                        message,
                        max_slowmode_wait=max_slow,
                        verify_seconds=1.5,
                        source_message_id=source_message_id,
                        access_hash=target.get("h"),
                        defer_verify=True,
                        # A group already waited for gets its wait sat out.
                        defer_slowmode=not retry,
                    )
                except Exception as exc:
                    from forwarder.telegram_service import SendResult

                    result = SendResult(str(target["id"]), str(name), "error", str(exc)[:300], throttled=True)

                if result.status == "flood_wait":
                    # Put the refused group back first, then save the list.
                    pending.insert(0, target)
                    store.update_job(job_id, pending=saved_list())
                    self._pause_for_flood_wait(store, job, result.wait_seconds or max_slow, delay)
                    return True

                if result.status == "slowmode_wait":
                    deferred.append((time.monotonic() + (result.wait_seconds or 1), target))
                    store.update_job(
                        job_id,
                        pending=saved_list(),
                        current_detail=f"{name}: {result.detail}"[:240],
                    )
                    continue  # nothing was sent, so no delay before the next one

                # Slow down only when Telegram pushed back on the pace (a
                # FloodWait sat out, a dropped connection), past whatever
                # delay_seconds says, and decay once sends are clean again.
                # A group refusing the message by its own settings, a
                # slowmode in one group, or Telegram's DC having trouble say
                # nothing about the pace: slowing down for those is what used
                # to stretch broadcasts with many locked groups to 30-60s a
                # group.
                if result.throttled and not result.server_side:
                    throttle_backoff = min(max(throttle_backoff, 3.0) * 2, 60.0)
                elif result.status == "ok":
                    throttle_backoff = max(0.0, throttle_backoff / 2)

                if result.verify is not None:
                    # Whether the group wiped the message is checked while the
                    # next group is already being sent.
                    task = asyncio.create_task(self._record_after_check(store, job_id, profile_id, result))
                    checks.add(task)
                    task.add_done_callback(checks.discard)
                else:
                    self._record(
                        store, job_id, profile_id, "telegram",
                        result.target_id, result.target_name, result.status, result.detail,
                    )

                done += 1
                remaining = saved_list()
                total = job.total if job.total else done + len(remaining)
                upcoming = (remaining[0].get("name") or remaining[0].get("id")) if remaining else ""
                store.update_job(
                    job_id,
                    done=done,
                    total=total,
                    pending=remaining,
                    current_name=str(upcoming),
                    current_detail=f"{result.status}: {result.detail}"[:240],
                )

                effective_delay = max(delay, throttle_backoff)
                if (pending or deferred) and effective_delay > 0:
                    end = time.time() + effective_delay
                    while time.time() < end:
                        if stop.is_set():
                            return cancelled()
                        await asyncio.sleep(min(0.5, max(0.0, end - time.time())))
            return False
        finally:
            if checks:
                await asyncio.gather(*checks, return_exceptions=True)
            await client.disconnect()

    async def _record_after_check(self, store: Storage, job_id: int, profile_id: int, result) -> None:
        try:
            kept = await result.verify()
        except Exception:
            kept = True  # couldn't look: count it as sent, as before
        status, detail = ("ok", result.detail) if kept else ("auto_deleted", result.wiped_detail)
        self._record(store, job_id, profile_id, "telegram", result.target_id, result.target_name, status, detail)

    #: Gap before the first group after a FloodWait pause; it halves with
    #: every clean send, so the user's own delay is back within a few groups.
    RESUME_WARMUP = 10.0

    #: Never resume sooner than this after Telegram's own wait runs out.
    FLOOD_RESUME_MARGIN = 120

    def _pause_for_flood_wait(self, store: Storage, job, wait: int, delay: float) -> None:
        """Telegram told this account to stop sending for `wait` seconds --
        account-wide, so carrying on just fails every remaining group (and
        risks a longer limit). Keep the whole list, including the group that
        was refused, and hand the job to the scheduler to pick up after the
        wait.

        The job's own delay is left as the user set it: raising it here used
        to stick, since "Broadcast all" reuses each profile's last delay, so
        one limit made every later broadcast crawl at 10-60s a group. The
        resume eases in instead (see RESUME_WARMUP) and then runs at the
        user's pace, slowing down again only if Telegram pushes back."""
        resume = datetime.now(timezone.utc) + timedelta(seconds=wait + self.FLOOD_RESUME_MARGIN)
        store.update_job(
            job.id,
            status="paused",
            resume_at=resume.isoformat(),
            current_name="",
            current_detail=(
                f"Telegram limited sending from this account for {_human(wait)}. "
                f"Resumes by itself at {resume:%H:%M} UTC."
            ),
        )
        log.info("job %s paused for FloodWait %ss", job.id, wait)

    def _record(
        self,
        store: Storage,
        job_id: int,
        profile_id: int,
        platform: str,
        target_id: str,
        target_name: str,
        status: str,
        detail: str,
    ) -> None:
        store.record_send_result(job_id, profile_id, platform, target_id, target_name, status, detail)


_RUNNER = JobRunner()


def get_job_runner() -> JobRunner:
    return _RUNNER
