from __future__ import annotations

import json
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterator

import psycopg2
import psycopg2.extras
from psycopg2 import pool as pg_pool

from forwarder import crypto
from forwarder.crypto import verify_password

# psycopg2 connections are relatively expensive to open, and Storage() is
# constructed fresh on every Streamlit rerun and on every job-runner thread.
# Share one small pool per (database_url, pool_key) across all Storage
# instances instead of opening a pool per instance (which would exhaust
# Postgres connections).
#
# Two separate pools, not one shared across everything: job_runner.py's
# background threads (one per broadcasting profile) and FastAPI's sync HTTP
# route handlers used to draw from the SAME pool. Whenever Telegram itself
# was degraded, job threads spent much longer per message retrying
# (telegram_service.py's retry/backoff) while still polling/writing to
# Postgres throughout, so more of the pool stayed checked out for longer --
# starving ordinary page-load/polling requests even though neither the API
# process's CPU nor Postgres's were anywhere near their limits (requests
# were queuing for a connection, not doing real work). Doubling the pool
# size once already (30 -> 60) only bought a few hours before the same
# pattern returned under normal growth. Giving job threads their own
# smaller pool means a Telegram-side outage can only ever starve
# *broadcasts*, never the rest of the app.
_POOLS: dict[tuple[str, str], "_ConnectionPool"] = {}
_POOLS_LOCK = threading.Lock()

# The two pools together must stay under Postgres's max_connections (100 by
# default). A checkout is held for one short query, so 40 covers far more
# concurrency than either side generates; a caller that does find the pool
# busy waits for a connection instead of failing.
API_POOL_MAXCONN = 40
JOBS_POOL_MAXCONN = 40

POOL_ACQUIRE_TIMEOUT = 30.0
# An idle connection can die without us noticing (Postgres restart, the
# network dropping an idle flow). Ping before reusing one that has sat this
# long, and close ones that have sat much longer so quiet hours don't hold
# server backends open for nothing.
POOL_VALIDATE_AFTER_SECONDS = 15.0
POOL_MAX_IDLE_SECONDS = 300.0


class _ConnectionPool:
    """Keeps connections open between queries.

    psycopg2's ThreadedConnectionPool(1, n) -- what this replaced -- closes
    every returned connection beyond `minconn`, so with any concurrency
    nearly every query opened a fresh connection (DNS lookup, TCP, SCRAM
    auth, backend fork), and it did so while holding the pool-wide lock:
    one slow connect stalled every other thread. Measured in production:
    251 new Postgres connections in 78 seconds.
    """

    def __init__(self, dsn: str, max_size: int) -> None:
        self._dsn = dsn
        self._slots = threading.BoundedSemaphore(max_size)
        self._lock = threading.Lock()
        self._idle: list[tuple[psycopg2.extensions.connection, float]] = []
        self.opened_total = 0
        self.in_use = 0

    def _connect(self) -> psycopg2.extensions.connection:
        # Long-lived connections need their own failure detection: keepalives
        # catch a peer that vanished while idle, tcp_user_timeout one that
        # vanishes mid-query (otherwise a thread hangs for TCP's ~15 minutes).
        conn = psycopg2.connect(
            self._dsn,
            connect_timeout=10,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=3,
            tcp_user_timeout=15000,
        )
        with self._lock:
            self.opened_total += 1
        return conn

    @staticmethod
    def _close(conn: psycopg2.extensions.connection) -> None:
        try:
            conn.close()
        except Exception:
            pass

    @staticmethod
    def _alive(conn: psycopg2.extensions.connection) -> bool:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            conn.rollback()
            return True
        except Exception:
            return False

    def getconn(self) -> psycopg2.extensions.connection:
        if not self._slots.acquire(timeout=POOL_ACQUIRE_TIMEOUT):
            raise pg_pool.PoolError(
                f"no database connection became free within {POOL_ACQUIRE_TIMEOUT:.0f}s"
            )
        try:
            conn = None
            while conn is None:
                with self._lock:
                    entry = self._idle.pop() if self._idle else None
                if entry is None:
                    conn = self._connect()  # outside the lock: never blocks other threads
                    break
                candidate, returned_at = entry
                idle_for = time.monotonic() - returned_at
                if candidate.closed or idle_for > POOL_MAX_IDLE_SECONDS:
                    self._close(candidate)
                elif idle_for > POOL_VALIDATE_AFTER_SECONDS and not self._alive(candidate):
                    self._close(candidate)
                else:
                    conn = candidate
        except BaseException:
            self._slots.release()
            raise
        with self._lock:
            self.in_use += 1
        return conn

    @staticmethod
    def _reusable(conn: psycopg2.extensions.connection) -> bool:
        try:
            if conn.closed:
                return False
            status = conn.info.transaction_status
            if status == psycopg2.extensions.TRANSACTION_STATUS_UNKNOWN:
                return False
            if status != psycopg2.extensions.TRANSACTION_STATUS_IDLE:
                conn.rollback()
            return True
        except Exception:
            return False

    def putconn(self, conn: psycopg2.extensions.connection) -> None:
        try:
            reusable = self._reusable(conn)
            expired: list[psycopg2.extensions.connection] = []
            now = time.monotonic()
            with self._lock:
                self.in_use -= 1
                if reusable:
                    self._idle.append((conn, now))
                # Newest connections are reused first, so the oldest idle
                # ones sit at the front.
                while self._idle and now - self._idle[0][1] > POOL_MAX_IDLE_SECONDS:
                    expired.append(self._idle.pop(0)[0])
            if not reusable:
                self._close(conn)
            for old in expired:
                self._close(old)
        finally:
            self._slots.release()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"in_use": self.in_use, "idle": len(self._idle), "opened_total": self.opened_total}


def pool_stats() -> dict[str, dict[str, int]]:
    return {key[1]: pool.stats() for key, pool in list(_POOLS.items())}


# _init_db()'s DDL (CREATE TABLE/INDEX IF NOT EXISTS, ALTER TABLE ADD COLUMN
# IF NOT EXISTS) takes a real lock even when it ends up a no-op. Storage() is
# constructed on every Streamlit rerun and every background job thread, so
# without this guard, concurrent Storage() calls race on the same DDL and can
# deadlock in Postgres (seen in production: psycopg2.errors.DeadlockDetected
# on AccessExclusiveLock during _init_db). Run it once per process instead.
_SCHEMA_READY: set[str] = set()
_SCHEMA_LOCK = threading.Lock()


def _get_pool(database_url: str, pool_key: str) -> _ConnectionPool:
    cache_key = (database_url, pool_key)
    if cache_key not in _POOLS:
        with _POOLS_LOCK:
            if cache_key not in _POOLS:
                maxconn = API_POOL_MAXCONN if pool_key == "api" else JOBS_POOL_MAXCONN
                _POOLS[cache_key] = _ConnectionPool(database_url, maxconn)
    return _POOLS[cache_key]


# A job row's pending_json is the full list of targets still to send -- hundreds
# of KB on a large account. The UI polls job status every couple of seconds and
# never shows that list, so those reads leave it out (4 ms -> 0.3 ms per poll
# measured at 3000 targets) instead of fetching and parsing it each time.
_JOB_COLUMNS_WITHOUT_PENDING = (
    "id, profile_id, created_at, updated_at, status, message, source_message_id, "
    "delay_seconds, max_slowmode_wait, include_discord, total, done, current_name, "
    "current_detail, error, '[]'::jsonb AS pending_json, summary_json, messages_json, "
    "source_message_ids_json, scheduled_at, resume_at, paused_seconds"
)


def _job_columns(include_pending: bool) -> str:
    return "*" if include_pending else _JOB_COLUMNS_WITHOUT_PENDING


def _jsonval(value: Any) -> Any:
    """psycopg2 auto-parses jsonb columns into Python objects, but be
    defensive in case a driver version ever returns raw text."""
    if isinstance(value, (list, dict)):
        return value
    if value is None:
        return None
    return json.loads(value)


@dataclass
class UserRow:
    id: int
    email: str
    password_hash: str
    role: str
    is_active: bool
    must_change_password: bool
    created_at: str
    default_delay_seconds: float | None = None
    totp_enabled: bool = False
    totp_exempt: bool = False
    session_id: str | None = None
    last_login_at: str | None = None
    last_login_ip: str | None = None


@dataclass
class ProfileRow:
    id: int
    user_id: int
    label: str
    telegram_session: str
    telegram_api_id: int | None
    telegram_api_hash: str | None
    phone: str | None
    draft_message: str
    draft_saved_message_id: int | None
    draft_mode: str
    draft_messages: list[str]
    draft_saved_message_ids: list[int]
    created_at: str
    updated_at: str


@dataclass
class SendLogRow:
    id: int
    created_at: str
    profile_id: int
    platform: str
    target_id: str
    target_name: str
    status: str
    detail: str


@dataclass
class JobRow:
    id: int
    profile_id: int
    created_at: str
    updated_at: str
    status: str
    message: str
    source_message_id: int | None
    delay_seconds: float
    max_slowmode_wait: int
    include_discord: bool
    total: int
    done: int
    current_name: str
    current_detail: str
    error: str
    pending: list[dict]
    summary: dict
    messages: list[str]
    source_message_ids: list[int]
    scheduled_at: str | None
    #: For a job Telegram rate-limited (status "paused"): when it picks up again.
    resume_at: str | None = None
    #: Time spent paused for Telegram's limits; not part of the sending time.
    paused_seconds: float = 0.0


@dataclass
class TrendPointRow:
    day: str
    sent: int
    errors: int
    total: int


@dataclass
class UserStatsRow:
    total_sent: int
    total_errors: int
    total_attempts: int
    last_activity: str | None
    profiles: list[dict]


@dataclass
class LoginAuditRow:
    id: int
    identifier: str
    user_id: int | None
    stage: str
    success: bool
    ip: str | None
    detail: str
    at: str


@dataclass
class JobResultRow:
    id: int
    job_id: int
    created_at: str
    platform: str
    target_id: str
    target_name: str
    status: str
    detail: str


class Storage:
    def __init__(self, database_url: str, pool_key: str = "api") -> None:
        if not database_url:
            raise RuntimeError("DATABASE_URL is not set")
        self._pool = _get_pool(database_url, pool_key)
        if database_url not in _SCHEMA_READY:
            with _SCHEMA_LOCK:
                if database_url not in _SCHEMA_READY:
                    self._init_db()
                    _SCHEMA_READY.add(database_url)

    @contextmanager
    def _conn(self) -> Iterator[psycopg2.extensions.connection]:
        conn = self._pool.getconn()
        conn.cursor_factory = psycopg2.extras.RealDictCursor
        try:
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass  # connection already dead; putconn discards it
            raise
        finally:
            self._pool.putconn(conn)

    def _init_db(self) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id SERIAL PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'user',
                    is_active BOOLEAN NOT NULL DEFAULT TRUE,
                    must_change_password BOOLEAN NOT NULL DEFAULT TRUE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );

                CREATE TABLE IF NOT EXISTS profiles (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    label TEXT NOT NULL,
                    telegram_session_enc BYTEA NOT NULL,
                    telegram_api_id INTEGER,
                    telegram_api_hash TEXT,
                    draft_message TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS idx_profiles_user ON profiles(user_id);

                CREATE TABLE IF NOT EXISTS jobs (
                    id SERIAL PRIMARY KEY,
                    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    status TEXT NOT NULL,
                    message TEXT NOT NULL,
                    delay_seconds DOUBLE PRECISION NOT NULL,
                    max_slowmode_wait INTEGER NOT NULL,
                    include_discord BOOLEAN NOT NULL DEFAULT FALSE,
                    total INTEGER NOT NULL DEFAULT 0,
                    done INTEGER NOT NULL DEFAULT 0,
                    current_name TEXT NOT NULL DEFAULT '',
                    current_detail TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT '',
                    pending_json JSONB NOT NULL DEFAULT '[]',
                    summary_json JSONB NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_jobs_profile_status ON jobs(profile_id, status);

                CREATE TABLE IF NOT EXISTS job_results (
                    id SERIAL PRIMARY KEY,
                    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    platform TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    target_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_job_results_job ON job_results(job_id);

                CREATE TABLE IF NOT EXISTS send_log (
                    id SERIAL PRIMARY KEY,
                    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    platform TEXT NOT NULL,
                    target_id TEXT NOT NULL,
                    target_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_send_log_profile ON send_log(profile_id, id DESC);

                CREATE TABLE IF NOT EXISTS telegram_skips (
                    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    target_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT '',
                    at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (profile_id, target_id)
                );

                CREATE TABLE IF NOT EXISTS discord_selected_channels (
                    profile_id INTEGER NOT NULL REFERENCES profiles(id) ON DELETE CASCADE,
                    channel_id TEXT NOT NULL,
                    PRIMARY KEY (profile_id, channel_id)
                );
                """
            )
            # Added after the initial deploy — ALTER ... IF NOT EXISTS keeps
            # this idempotent for both fresh and already-provisioned databases.
            cur.execute(
                """
                ALTER TABLE profiles ADD COLUMN IF NOT EXISTS draft_saved_message_id BIGINT;
                ALTER TABLE profiles ADD COLUMN IF NOT EXISTS draft_mode TEXT NOT NULL DEFAULT 'text';
                ALTER TABLE jobs ADD COLUMN IF NOT EXISTS source_message_id BIGINT;
                """
            )
            # Message rotation + scheduling. Empty-list/NULL defaults mean any
            # job created before this migration (still queued/running/
            # interrupted through the deploy) falls back to the original
            # single message/source_message_id behavior untouched — see
            # job_runner._run_job.
            cur.execute(
                """
                ALTER TABLE profiles ADD COLUMN IF NOT EXISTS draft_messages JSONB NOT NULL DEFAULT '[]';
                ALTER TABLE profiles ADD COLUMN IF NOT EXISTS draft_saved_message_ids JSONB NOT NULL DEFAULT '[]';
                ALTER TABLE jobs ADD COLUMN IF NOT EXISTS messages_json JSONB NOT NULL DEFAULT '[]';
                ALTER TABLE jobs ADD COLUMN IF NOT EXISTS source_message_ids_json JSONB NOT NULL DEFAULT '[]';
                ALTER TABLE jobs ADD COLUMN IF NOT EXISTS scheduled_at TIMESTAMPTZ;
                CREATE INDEX IF NOT EXISTS idx_jobs_scheduled ON jobs(status, scheduled_at)
                    WHERE status = 'scheduled';
                ALTER TABLE jobs ADD COLUMN IF NOT EXISTS resume_at TIMESTAMPTZ;
                ALTER TABLE jobs ADD COLUMN IF NOT EXISTS paused_seconds DOUBLE PRECISION NOT NULL DEFAULT 0;
                """
            )
            # Generic key-value store for admin-configurable settings (e.g.
            # default_delay_seconds) that shouldn't need an env var + redeploy
            # to change.
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            # NULL = use the app-wide default_delay_seconds setting above;
            # set = this user's Compose always starts at this delay instead.
            cur.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS default_delay_seconds DOUBLE PRECISION;"
            )
            # _reap_stuck_jobs (job_runner.py) scans for queued/running jobs
            # with a stale updated_at on every scheduler tick (20s). Without
            # this, that's a sequential scan of the whole jobs table each
            # time -- cheap when the table is small, but it grows with every
            # job ever run and was never indexed for this access pattern,
            # so the scan (and the connection it holds) gets more expensive
            # over time and competes with the connections active broadcasts
            # need for their own per-target updates.
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_jobs_active_updated ON jobs(updated_at)
                    WHERE status IN ('queued', 'running');
                """
            )
            # 2FA (TOTP) + single-active-session enforcement.
            # - totp_secret_enc/totp_enabled: NULL/FALSE until the user
            #   completes setup; a fresh secret is generated and held pending
            #   (not yet enabled) on first login until confirmed with a code.
            # - session_id: identifies the one JWT currently considered
            #   valid. Rotated on every completed login, so logging in
            #   anywhere immediately invalidates whatever token the previous
            #   session was holding -- see backend/deps.get_current_user.
            cur.execute(
                """
                ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_secret_enc BYTEA;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_enabled BOOLEAN NOT NULL DEFAULT FALSE;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS session_id TEXT;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMPTZ;
                ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login_ip TEXT;

                CREATE TABLE IF NOT EXISTS totp_backup_codes (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    code_hash TEXT NOT NULL,
                    used_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS idx_totp_backup_codes_user ON totp_backup_codes(user_id);
                """
            )
            # Every login attempt (password, TOTP, setup-confirm), success
            # or failure. Two jobs: rate-limiting (count recent failures for
            # an identifier before even checking credentials) and the
            # admin-visible login history that's also the raw material for
            # spotting account sharing/abuse (many distinct IPs for one
            # user in a short window).
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS login_audit (
                    id SERIAL PRIMARY KEY,
                    identifier TEXT NOT NULL,
                    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    stage TEXT NOT NULL,
                    success BOOLEAN NOT NULL,
                    ip TEXT,
                    detail TEXT NOT NULL DEFAULT '',
                    at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                CREATE INDEX IF NOT EXISTS idx_login_audit_identifier_at
                    ON login_audit(identifier, at DESC);
                CREATE INDEX IF NOT EXISTS idx_login_audit_user_at
                    ON login_audit(user_id, at DESC);
                """
            )
            # The Telegram phone number used to log this account in, so the
            # Profiles page can show which number each profile actually is
            # (it's otherwise invisible once the session string exists).
            cur.execute("ALTER TABLE profiles ADD COLUMN IF NOT EXISTS phone TEXT;")
            # Admin-granted override: lets a specific user log in without
            # ever being prompted for 2FA, bypassing the otherwise-mandatory
            # setup/verification -- see Storage.set_totp_exempt.
            cur.execute(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS totp_exempt BOOLEAN NOT NULL DEFAULT FALSE;"
            )

    # ---------------------------------------------------------------- users

    def create_user(
        self,
        email: str,
        password_hash: str,
        role: str = "user",
        must_change_password: bool = True,
    ) -> int:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users(email, password_hash, role, must_change_password)
                VALUES (%s, %s, %s, %s)
                RETURNING id
                """,
                (email.strip().lower(), password_hash, role, must_change_password),
            )
            return int(cur.fetchone()["id"])

    @staticmethod
    def _user_from_row(row: Any) -> UserRow:
        return UserRow(
            id=row["id"],
            email=row["email"],
            password_hash=row["password_hash"],
            role=row["role"],
            is_active=bool(row["is_active"]),
            must_change_password=bool(row["must_change_password"]),
            created_at=str(row["created_at"]),
            default_delay_seconds=row["default_delay_seconds"],
            totp_enabled=bool(row["totp_enabled"]),
            totp_exempt=bool(row["totp_exempt"]),
            session_id=row["session_id"],
            last_login_at=str(row["last_login_at"]) if row["last_login_at"] else None,
            last_login_ip=row["last_login_ip"],
        )

    def get_user_by_email(self, email: str) -> UserRow | None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM users WHERE email = %s", (email.strip().lower(),)
            )
            row = cur.fetchone()
        return self._user_from_row(row) if row else None

    def get_user_by_id(self, user_id: int) -> UserRow | None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
        return self._user_from_row(row) if row else None

    # --------------------------------------------------- 2FA / sessions

    def get_totp_secret(self, user_id: int) -> str | None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT totp_secret_enc FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
        enc = row["totp_secret_enc"] if row else None
        return crypto.decrypt(bytes(enc)) if enc else None

    def set_pending_totp_secret(self, user_id: int, secret: str) -> None:
        """Stores a freshly-generated secret without enabling 2FA yet --
        enable_totp() flips it on only once the user proves they scanned it
        by submitting a valid code."""
        enc = crypto.encrypt(secret)
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET totp_secret_enc = %s, totp_enabled = FALSE WHERE id = %s",
                (psycopg2.Binary(enc), user_id),
            )

    def enable_totp(self, user_id: int) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("UPDATE users SET totp_enabled = TRUE WHERE id = %s", (user_id,))

    def disable_totp(self, user_id: int) -> None:
        """Admin-initiated reset: clears the secret and backup codes, so the
        account goes through setup again on its next login."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE users
                SET totp_secret_enc = NULL, totp_enabled = FALSE, session_id = NULL
                WHERE id = %s
                """,
                (user_id,),
            )
            cur.execute("DELETE FROM totp_backup_codes WHERE user_id = %s", (user_id,))

    def set_totp_exempt(self, user_id: int, exempt: bool) -> None:
        """Admin override, distinct from disable_totp(): when exempt, this
        user's login skips 2FA entirely (no setup prompt, no code), where
        disable_totp alone still forces fresh enrollment on the next login
        since 2FA is otherwise mandatory. Granting the exemption also wipes
        any existing secret/backup codes -- "remove authenticator" leaves
        nothing to verify. Revoking it clears the flag only; the account
        goes through mandatory setup again next login, same as any other
        account without a secret."""
        with self._conn() as conn, conn.cursor() as cur:
            if exempt:
                cur.execute(
                    """
                    UPDATE users
                    SET totp_exempt = TRUE, totp_secret_enc = NULL, totp_enabled = FALSE
                    WHERE id = %s
                    """,
                    (user_id,),
                )
                cur.execute("DELETE FROM totp_backup_codes WHERE user_id = %s", (user_id,))
            else:
                cur.execute("UPDATE users SET totp_exempt = FALSE WHERE id = %s", (user_id,))

    def replace_backup_codes(self, user_id: int, code_hashes: list[str]) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM totp_backup_codes WHERE user_id = %s", (user_id,))
            for h in code_hashes:
                cur.execute(
                    "INSERT INTO totp_backup_codes(user_id, code_hash) VALUES (%s, %s)",
                    (user_id, h),
                )

    def count_unused_backup_codes(self, user_id: int) -> int:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM totp_backup_codes WHERE user_id = %s AND used_at IS NULL",
                (user_id,),
            )
            return int(cur.fetchone()["n"])

    def consume_backup_code(self, user_id: int, code: str) -> bool:
        """Checks `code` against every unused backup code hash for this
        user. Low volume (<=10 unused codes), so a Python-side bcrypt loop
        is simple and fast enough -- no need for a lookup index on the
        hash itself."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, code_hash FROM totp_backup_codes WHERE user_id = %s AND used_at IS NULL",
                (user_id,),
            )
            rows = cur.fetchall()
            for row in rows:
                if verify_password(code, row["code_hash"]):
                    cur.execute(
                        "UPDATE totp_backup_codes SET used_at = now() WHERE id = %s",
                        (row["id"],),
                    )
                    return True
        return False

    def rotate_session(
        self, user_id: int, login_ip: str | None = None, enforce_single_session: bool = True
    ) -> str:
        """Generates a session id for the new token. When
        enforce_single_session is True (the default, every non-exempt user),
        it's also written to users.session_id, superseding whatever
        token/session was previously valid for this user -- this is the
        single-active-session enforcement: logging in anywhere invalidates
        every other device's token the moment this runs.

        A 2FA-exempt user explicitly trades that away for multi-device
        persistence (backend/deps.py skips the session_id match for them
        entirely, so this returned id is never checked against anything) --
        only last_login_at/ip get recorded, users.session_id is left alone
        so an earlier device's token keeps working instead of being kicked
        the moment a second device logs in."""
        session_id = secrets.token_urlsafe(32)
        with self._conn() as conn, conn.cursor() as cur:
            if enforce_single_session:
                cur.execute(
                    """
                    UPDATE users
                    SET session_id = %s, last_login_at = now(), last_login_ip = %s
                    WHERE id = %s
                    """,
                    (session_id, login_ip, user_id),
                )
            else:
                cur.execute(
                    "UPDATE users SET last_login_at = now(), last_login_ip = %s WHERE id = %s",
                    (login_ip, user_id),
                )
        return session_id

    def clear_session(self, user_id: int) -> None:
        """Explicit logout: the token the caller was holding stops working
        immediately instead of staying valid until it naturally expires."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("UPDATE users SET session_id = NULL WHERE id = %s", (user_id,))

    # ------------------------------------------------------------ login audit

    def record_login_attempt(
        self,
        identifier: str,
        stage: str,
        success: bool,
        ip: str | None = None,
        user_id: int | None = None,
        detail: str = "",
    ) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO login_audit(identifier, user_id, stage, success, ip, detail)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (identifier.strip().lower(), user_id, stage, success, ip, detail),
            )

    def count_recent_failed_attempts(self, identifier: str, minutes: int = 15) -> int:
        """Failures across every login stage for this identifier -- an
        attacker bouncing between /auth/login and /auth/login/totp still
        gets throttled as one actor."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*) AS n FROM login_audit
                WHERE identifier = %s AND success = FALSE
                  AND at > now() - (%s || ' minutes')::interval
                """,
                (identifier.strip().lower(), minutes),
            )
            return int(cur.fetchone()["n"])

    def list_login_audit(self, user_id: int, limit: int = 20) -> list[LoginAuditRow]:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM login_audit
                WHERE user_id = %s
                ORDER BY id DESC
                LIMIT %s
                """,
                (user_id, limit),
            )
            rows = cur.fetchall()
        return [
            LoginAuditRow(
                id=r["id"],
                identifier=r["identifier"],
                user_id=r["user_id"],
                stage=r["stage"],
                success=bool(r["success"]),
                ip=r["ip"],
                detail=r["detail"],
                at=str(r["at"]),
            )
            for r in rows
        ]

    def distinct_login_ips(self, user_id: int, days: int = 7) -> int:
        """A rough abuse signal: how many different IPs successfully logged
        into this account recently. One person on a stable connection is
        usually 1-3; many more suggests the credentials are shared."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(DISTINCT ip) AS n FROM login_audit
                WHERE user_id = %s AND success = TRUE AND ip IS NOT NULL
                  AND at > now() - (%s || ' days')::interval
                """,
                (user_id, days),
            )
            return int(cur.fetchone()["n"])

    def delete_old_login_audit(self, days: int = 90) -> int:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM login_audit WHERE at < now() - (%s || ' days')::interval",
                (days,),
            )
            return cur.rowcount

    def set_user_default_delay(self, user_id: int, value: float | None) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET default_delay_seconds = %s WHERE id = %s", (value, user_id)
            )

    def list_users(self) -> list[UserRow]:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM users ORDER BY created_at ASC")
            rows = cur.fetchall()
        return [self._user_from_row(r) for r in rows]

    def get_user_stats(self, user_id: int) -> UserStatsRow:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    COUNT(*) FILTER (WHERE sl.status = 'ok') AS total_sent,
                    COUNT(*) FILTER (WHERE sl.status = 'error') AS total_errors,
                    COUNT(sl.id) AS total_attempts,
                    MAX(sl.created_at) AS last_activity
                FROM profiles p
                LEFT JOIN send_log sl ON sl.profile_id = p.id
                WHERE p.user_id = %s
                """,
                (user_id,),
            )
            agg = cur.fetchone()

            cur.execute(
                """
                SELECT
                    p.id, p.label, p.phone,
                    COUNT(sl.id) FILTER (WHERE sl.status = 'ok') AS sent,
                    COUNT(sl.id) FILTER (WHERE sl.status = 'error') AS errors,
                    COUNT(sl.id) AS attempts,
                    MAX(sl.created_at) AS last_activity
                FROM profiles p
                LEFT JOIN send_log sl ON sl.profile_id = p.id
                WHERE p.user_id = %s
                GROUP BY p.id, p.label, p.phone
                ORDER BY p.id ASC
                """,
                (user_id,),
            )
            profile_rows = cur.fetchall()

        return UserStatsRow(
            total_sent=int(agg["total_sent"] or 0),
            total_errors=int(agg["total_errors"] or 0),
            total_attempts=int(agg["total_attempts"] or 0),
            last_activity=str(agg["last_activity"]) if agg["last_activity"] else None,
            profiles=[
                {
                    "id": r["id"],
                    "label": r["label"],
                    "phone": r["phone"],
                    "sent": int(r["sent"] or 0),
                    "errors": int(r["errors"] or 0),
                    "attempts": int(r["attempts"] or 0),
                    "last_activity": str(r["last_activity"]) if r["last_activity"] else None,
                }
                for r in profile_rows
            ],
        )

    def count_admins(self) -> int:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS n FROM users WHERE role = 'admin'")
            return int(cur.fetchone()["n"])

    def set_user_active(self, user_id: int, active: bool) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET is_active = %s WHERE id = %s", (active, user_id)
            )

    def set_user_password(
        self, user_id: int, password_hash: str, must_change_password: bool = False
    ) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET password_hash = %s, must_change_password = %s WHERE id = %s",
                (password_hash, must_change_password, user_id),
            )

    # ------------------------------------------------------------- profiles

    def create_profile(
        self,
        user_id: int,
        label: str,
        telegram_session: str,
        telegram_api_id: int | None = None,
        telegram_api_hash: str | None = None,
        phone: str | None = None,
    ) -> int:
        enc = crypto.encrypt(telegram_session)
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO profiles(
                    user_id, label, telegram_session_enc, telegram_api_id, telegram_api_hash, phone
                ) VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (user_id, label, psycopg2.Binary(enc), telegram_api_id, telegram_api_hash, phone),
            )
            return int(cur.fetchone()["id"])

    @staticmethod
    def _profile_from_row(row: Any) -> ProfileRow:
        return ProfileRow(
            id=row["id"],
            user_id=row["user_id"],
            label=row["label"],
            telegram_session=crypto.decrypt(row["telegram_session_enc"]),
            telegram_api_id=row["telegram_api_id"],
            telegram_api_hash=row["telegram_api_hash"],
            phone=row["phone"],
            draft_message=row["draft_message"] or "",
            draft_saved_message_id=row["draft_saved_message_id"],
            draft_mode=row["draft_mode"] or "text",
            draft_messages=_jsonval(row["draft_messages"]) or [],
            draft_saved_message_ids=_jsonval(row["draft_saved_message_ids"]) or [],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def get_profile(self, profile_id: int) -> ProfileRow | None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM profiles WHERE id = %s", (profile_id,))
            row = cur.fetchone()
        return self._profile_from_row(row) if row else None

    def list_profiles_for_user(self, user_id: int) -> list[ProfileRow]:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM profiles WHERE user_id = %s ORDER BY created_at ASC",
                (user_id,),
            )
            rows = cur.fetchall()
        return [self._profile_from_row(r) for r in rows]

    # ---------------------------------------------------------- app_settings

    def get_setting(self, key: str) -> str | None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("SELECT value FROM app_settings WHERE key = %s", (key,))
            row = cur.fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO app_settings(key, value) VALUES (%s, %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                """,
                (key, value),
            )

    def delete_profile(self, profile_id: int) -> None:
        # jobs/send_log/telegram_skips/discord_selected_channels all have
        # ON DELETE CASCADE on profile_id, so this is the only query needed.
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM profiles WHERE id = %s", (profile_id,))

    def update_profile_session(self, profile_id: int, telegram_session: str) -> None:
        enc = crypto.encrypt(telegram_session)
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE profiles
                SET telegram_session_enc = %s, updated_at = now()
                WHERE id = %s
                """,
                (psycopg2.Binary(enc), profile_id),
            )

    def update_profile_phone(self, profile_id: int, phone: str) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE profiles SET phone = %s, updated_at = now() WHERE id = %s",
                (phone, profile_id),
            )

    def set_draft_message(self, profile_id: int, message: str) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE profiles
                SET draft_message = %s, draft_mode = 'text', updated_at = now()
                WHERE id = %s
                """,
                (message, profile_id),
            )

    def set_draft_saved_message(self, profile_id: int, saved_message_id: int) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE profiles
                SET draft_saved_message_id = %s, draft_mode = 'saved', updated_at = now()
                WHERE id = %s
                """,
                (saved_message_id, profile_id),
            )

    def set_draft_messages(self, profile_id: int, messages: list[str]) -> None:
        """Rotation-capable draft (2+ text variants). Also mirrors the first
        variant into the legacy single draft_message column so the Streamlit
        dashboard shows something sensible if the same profile is opened
        there — Streamlit itself never writes this new column."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE profiles
                SET draft_messages = %s, draft_message = %s, draft_saved_message_ids = '[]',
                    draft_mode = 'text', updated_at = now()
                WHERE id = %s
                """,
                (psycopg2.extras.Json(messages), messages[0] if messages else "", profile_id),
            )

    def set_draft_saved_messages(self, profile_id: int, saved_message_ids: list[int]) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE profiles
                SET draft_saved_message_ids = %s, draft_saved_message_id = %s, draft_messages = '[]',
                    draft_mode = 'saved', updated_at = now()
                WHERE id = %s
                """,
                (
                    psycopg2.extras.Json(saved_message_ids),
                    saved_message_ids[0] if saved_message_ids else None,
                    profile_id,
                ),
            )

    # --------------------------------------------------------- skip / block

    def get_telegram_skips(self, profile_id: int) -> dict[str, dict]:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM telegram_skips WHERE profile_id = %s", (profile_id,)
            )
            rows = cur.fetchall()
        return {
            row["target_id"]: {
                "name": row["name"],
                "reason": row["reason"],
                "detail": row["detail"],
                "at": str(row["at"]),
            }
            for row in rows
        }

    def remove_telegram_skip(self, profile_id: int, target_id: str) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM telegram_skips WHERE profile_id = %s AND target_id = %s",
                (profile_id, str(target_id)),
            )

    def clear_telegram_skips(self, profile_id: int) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM telegram_skips WHERE profile_id = %s", (profile_id,)
            )

    # --------------------------------------------------------------- discord

    def get_selected_discord_channels(self, profile_id: int) -> list[str]:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT channel_id FROM discord_selected_channels WHERE profile_id = %s",
                (profile_id,),
            )
            rows = cur.fetchall()
        return [r["channel_id"] for r in rows]

    def set_selected_discord_channels(
        self, profile_id: int, channel_ids: list[str]
    ) -> None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM discord_selected_channels WHERE profile_id = %s",
                (profile_id,),
            )
            for cid in channel_ids:
                cur.execute(
                    """
                    INSERT INTO discord_selected_channels(profile_id, channel_id)
                    VALUES (%s, %s) ON CONFLICT DO NOTHING
                    """,
                    (profile_id, str(cid)),
                )

    # ------------------------------------------------------------- send log

    def list_send_logs(self, profile_id: int, limit: int = 100) -> list[SendLogRow]:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, created_at, profile_id, platform, target_id, target_name, status, detail
                FROM send_log
                WHERE profile_id = %s
                ORDER BY id DESC
                LIMIT %s
                """,
                (profile_id, limit),
            )
            rows = cur.fetchall()
        return [
            SendLogRow(
                id=r["id"],
                created_at=str(r["created_at"]),
                profile_id=r["profile_id"],
                platform=r["platform"],
                target_id=r["target_id"],
                target_name=r["target_name"],
                status=r["status"],
                detail=r["detail"],
            )
            for r in rows
        ]

    def get_send_trend(self, profile_id: int, days: int = 30) -> list[TrendPointRow]:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    date_trunc('day', created_at)::date AS day,
                    COUNT(*) FILTER (WHERE status = 'ok') AS sent,
                    COUNT(*) FILTER (WHERE status = 'error') AS errors,
                    COUNT(*) AS total
                FROM send_log
                WHERE profile_id = %s
                  AND created_at >= now() - (%s || ' days')::interval
                GROUP BY day
                ORDER BY day ASC
                """,
                (profile_id, days),
            )
            rows = cur.fetchall()
        return [
            TrendPointRow(
                day=str(r["day"]), sent=int(r["sent"]), errors=int(r["errors"]), total=int(r["total"])
            )
            for r in rows
        ]

    # ----------------------------------------------------------------- jobs

    @staticmethod
    def _job_from_row(row: Any) -> JobRow:
        return JobRow(
            id=row["id"],
            profile_id=row["profile_id"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            status=row["status"],
            message=row["message"],
            source_message_id=row["source_message_id"],
            delay_seconds=float(row["delay_seconds"]),
            max_slowmode_wait=int(row["max_slowmode_wait"]),
            include_discord=bool(row["include_discord"]),
            total=int(row["total"]),
            done=int(row["done"]),
            current_name=row["current_name"] or "",
            current_detail=row["current_detail"] or "",
            error=row["error"] or "",
            pending=_jsonval(row["pending_json"]) or [],
            summary=_jsonval(row["summary_json"]) or {},
            messages=_jsonval(row["messages_json"]) or [],
            source_message_ids=_jsonval(row["source_message_ids_json"]) or [],
            scheduled_at=str(row["scheduled_at"]) if row["scheduled_at"] else None,
            resume_at=str(row["resume_at"]) if row.get("resume_at") else None,
            paused_seconds=float(row.get("paused_seconds") or 0.0),
        )

    def create_job(
        self,
        profile_id: int,
        message: str,
        delay_seconds: float,
        max_slowmode_wait: int,
        include_discord: bool,
        source_message_id: int | None = None,
        messages: list[str] | None = None,
        source_message_ids: list[int] | None = None,
        scheduled_at: str | None = None,
        status: str = "queued",
    ) -> int:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO jobs(
                    profile_id, status, message, source_message_id, delay_seconds,
                    max_slowmode_wait, include_discord, total, done,
                    current_name, current_detail, error, pending_json, summary_json,
                    messages_json, source_message_ids_json, scheduled_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, 0, 0,
                    '', %s, '', '[]', '{}', %s, %s, %s
                )
                RETURNING id
                """,
                (
                    profile_id,
                    status,
                    message,
                    source_message_id,
                    delay_seconds,
                    max_slowmode_wait,
                    include_discord,
                    "Scheduled" if status == "scheduled" else "Queued",
                    psycopg2.extras.Json(messages or []),
                    psycopg2.extras.Json(source_message_ids or []),
                    scheduled_at,
                ),
            )
            return int(cur.fetchone()["id"])

    def get_job(self, job_id: int, include_pending: bool = True) -> JobRow | None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_job_columns(include_pending)} FROM jobs WHERE id = %s", (job_id,)
            )
            row = cur.fetchone()
        return self._job_from_row(row) if row else None

    def get_recent_job_durations(self, limit: int = 25) -> list[dict]:
        """Diagnostic for 'broadcasts are slower than before': per-job target
        count, configured delay, and wall-clock duration, so a trend of more
        targets vs. more seconds-per-target (Telegram throttling getting
        worse) can be told apart from each other at a glance."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT j.id, j.profile_id, p.label AS profile_label, j.total, j.done,
                       j.delay_seconds, j.max_slowmode_wait, j.created_at, j.updated_at,
                       EXTRACT(EPOCH FROM (j.updated_at - j.created_at)) AS duration_seconds
                FROM jobs j
                JOIN profiles p ON p.id = j.profile_id
                WHERE j.status = 'completed'
                ORDER BY j.id DESC
                LIMIT %s
                """,
                (limit,),
            )
            rows = cur.fetchall()
        out = []
        for r in rows:
            duration = float(r["duration_seconds"]) if r["duration_seconds"] is not None else None
            total = int(r["total"] or 0)
            out.append(
                {
                    "id": r["id"],
                    "profile_id": r["profile_id"],
                    "profile_label": r["profile_label"],
                    "total": total,
                    "done": r["done"],
                    "delay_seconds": r["delay_seconds"],
                    "max_slowmode_wait": r["max_slowmode_wait"],
                    "created_at": str(r["created_at"]),
                    "updated_at": str(r["updated_at"]),
                    "duration_seconds": duration,
                    "seconds_per_target": round(duration / total, 2) if duration and total else None,
                }
            )
        return out

    def get_active_job(self, profile_id: int, include_pending: bool = True) -> JobRow | None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_job_columns(include_pending)} FROM jobs
                WHERE profile_id = %s AND status IN ('queued', 'running')
                ORDER BY id DESC
                LIMIT 1
                """,
                (profile_id,),
            )
            row = cur.fetchone()
        return self._job_from_row(row) if row else None

    def list_stuck_jobs(self, stale_seconds: int = 90) -> list[JobRow]:
        """queued/running jobs that haven't been touched in a while — a
        healthy job updates its row on every send, so staleness this long
        means no worker is actually processing it anymore."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM jobs
                WHERE status IN ('queued', 'running')
                  AND updated_at < now() - (%s || ' seconds')::interval
                ORDER BY id ASC
                """,
                (stale_seconds,),
            )
            rows = cur.fetchall()
        return [self._job_from_row(r) for r in rows]

    def get_latest_job(self, profile_id: int, include_pending: bool = True) -> JobRow | None:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_job_columns(include_pending)} FROM jobs
                WHERE profile_id = %s ORDER BY id DESC LIMIT 1
                """,
                (profile_id,),
            )
            row = cur.fetchone()
        return self._job_from_row(row) if row else None

    def get_last_run_job(self, profile_id: int) -> JobRow | None:
        """The profile's most recent broadcast that actually started, i.e.
        not one still waiting for its scheduled time."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_job_columns(False)} FROM jobs
                WHERE profile_id = %s AND status <> 'scheduled'
                ORDER BY id DESC LIMIT 1
                """,
                (profile_id,),
            )
            row = cur.fetchone()
        return self._job_from_row(row) if row else None

    def list_resumable_jobs(self) -> list[JobRow]:
        """Unscoped across all profiles — used on boot to resume every
        profile's own interrupted/queued job."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM jobs
                WHERE status IN ('interrupted', 'queued', 'running')
                ORDER BY id ASC
                """
            )
            rows = cur.fetchall()
        return [self._job_from_row(r) for r in rows]

    def list_scheduled_jobs_for_profile(self, profile_id: int) -> list[JobRow]:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM jobs
                WHERE profile_id = %s AND status = 'scheduled'
                ORDER BY scheduled_at ASC
                """,
                (profile_id,),
            )
            rows = cur.fetchall()
        return [self._job_from_row(r) for r in rows]

    def list_due_scheduled_jobs(self) -> list[JobRow]:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM jobs
                WHERE (status = 'scheduled' AND scheduled_at <= now())
                   OR (status = 'paused' AND resume_at <= now())
                ORDER BY id ASC
                """
            )
            rows = cur.fetchall()
        return [self._job_from_row(r) for r in rows]

    def get_paused_job(self, profile_id: int) -> JobRow | None:
        """The profile's broadcast that Telegram rate-limited and that is
        waiting to resume, if any."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_job_columns(False)} FROM jobs
                WHERE profile_id = %s AND status = 'paused'
                ORDER BY id DESC
                LIMIT 1
                """,
                (profile_id,),
            )
            row = cur.fetchone()
        return self._job_from_row(row) if row else None

    def cancel_paused_jobs(self, profile_id: int) -> int:
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE jobs SET status = 'cancelled', current_detail = 'Cancelled by user',
                    resume_at = NULL, updated_at = now()
                WHERE profile_id = %s AND status = 'paused'
                """,
                (profile_id,),
            )
            return cur.rowcount

    def cancel_scheduled_job(self, job_id: int) -> bool:
        """Only cancels a job that hasn't started yet (still 'scheduled').
        Returns False if it already launched — use request_cancel for that."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE jobs SET status = 'cancelled', current_detail = 'Cancelled before it started',
                    updated_at = now()
                WHERE id = %s AND status = 'scheduled'
                """,
                (job_id,),
            )
            return cur.rowcount > 0

    def update_job(self, job_id: int, **fields: Any) -> None:
        if not fields:
            return
        allowed = {
            "status",
            "total",
            "done",
            "current_name",
            "current_detail",
            "error",
            "pending",
            "summary",
            "message",
            "delay_seconds",
            "max_slowmode_wait",
            "include_discord",
            "resume_at",
            "paused_seconds",
        }
        cols: list[str] = []
        vals: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key == "pending":
                cols.append("pending_json = %s")
                vals.append(psycopg2.extras.Json(value))
            elif key == "summary":
                cols.append("summary_json = %s")
                vals.append(psycopg2.extras.Json(value))
            else:
                cols.append(f"{key} = %s")
                vals.append(value)
        cols.append("updated_at = now()")
        vals.append(job_id)
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                f"UPDATE jobs SET {', '.join(cols)} WHERE id = %s",
                vals,
            )

    def list_job_results(
        self, job_id: int, limit: int = 20000, newest_first: bool = False
    ) -> list[JobResultRow]:
        """newest_first=True is for the live Progress feed, which only ever
        displays the most recent `limit` rows (see backend/routers/progress.py)
        -- without it, a long-running job's every-2-second poll was fetching
        and serializing its ENTIRE result history (up to the 20000-row
        default), getting slower every target sent for as long as anyone
        kept that job's Progress tab open, which is exactly the kind of
        steadily-building slowness users were reporting. The other two
        callers (job_runner.py's end-of-job summary, the Streamlit app's
        full results table) still want every row, so the default stays
        unbounded -- only the hot polling path opts into this."""
        with self._conn() as conn, conn.cursor() as cur:
            if newest_first:
                cur.execute(
                    """
                    SELECT id, job_id, created_at, platform, target_id, target_name, status, detail
                    FROM (
                        SELECT id, job_id, created_at, platform, target_id, target_name, status, detail
                        FROM job_results
                        WHERE job_id = %s
                        ORDER BY id DESC
                        LIMIT %s
                    ) recent
                    ORDER BY id ASC
                    """,
                    (job_id, limit),
                )
            else:
                cur.execute(
                    """
                    SELECT id, job_id, created_at, platform, target_id, target_name, status, detail
                    FROM job_results
                    WHERE job_id = %s
                    ORDER BY id ASC
                    LIMIT %s
                    """,
                    (job_id, limit),
                )
            rows = cur.fetchall()
        return [
            JobResultRow(
                id=r["id"],
                job_id=r["job_id"],
                created_at=str(r["created_at"]),
                platform=r["platform"],
                target_id=r["target_id"],
                target_name=r["target_name"],
                status=r["status"],
                detail=r["detail"],
            )
            for r in rows
        ]

    def list_recent_result_times(self, job_id: int, limit: int) -> list[datetime]:
        """When this job's latest Telegram results were recorded, newest
        first -- what the live estimate measures the job's pace from."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT created_at FROM job_results
                WHERE job_id = %s AND platform = 'telegram'
                ORDER BY created_at DESC, id DESC
                LIMIT %s
                """,
                (job_id, limit),
            )
            return [r["created_at"] for r in cur.fetchall()]

    def count_job_results(self, job_id: int) -> dict[str, int]:
        """How many of this job's results ended in each status so far."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT status, COUNT(*) AS n FROM job_results WHERE job_id = %s GROUP BY status",
                (job_id,),
            )
            return {r["status"]: int(r["n"]) for r in cur.fetchall()}

    def record_send_result(
        self,
        job_id: int,
        profile_id: int,
        platform: str,
        target_id: str,
        target_name: str,
        status: str,
        detail: str = "",
    ) -> None:
        """job_runner.py's _record(): one target sent used to mean 2-4
        separate pool checkouts (add_job_result, add_send_log, sometimes
        add_telegram_skip), each its own round trip and its own brief
        connection hold -- multiplied across every target in every
        concurrently-broadcasting profile, this was the dominant source of
        "jobs" pool demand (see the pool_key split in forwarder/storage.py's
        module docstring), not the DB actually being slow. One connection,
        one transaction, same end state."""
        skip_reason = (
            "auto_deleted"
            if status == "auto_deleted"
            else "stars_required"
            if status == "skipped_stars"
            else status
            if status in {"skipped_forbidden", "skipped_banned", "skipped_private"}
            else None
        )
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO job_results(
                    job_id, platform, target_id, target_name, status, detail
                ) VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (job_id, platform, target_id, target_name, status, detail),
            )
            cur.execute(
                """
                INSERT INTO send_log(profile_id, platform, target_id, target_name, status, detail)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (profile_id, platform, target_id, target_name, status, detail),
            )
            if skip_reason:
                cur.execute(
                    """
                    INSERT INTO telegram_skips(profile_id, target_id, name, reason, detail, at)
                    VALUES (%s, %s, %s, %s, %s, now())
                    ON CONFLICT (profile_id, target_id)
                    DO UPDATE SET name = excluded.name, reason = excluded.reason,
                                  detail = excluded.detail, at = excluded.at
                    """,
                    (profile_id, str(target_id), target_name, skip_reason, detail),
                )

    def mark_orphaned_jobs_interrupted(self) -> list[int]:
        """Mark queued/running jobs as interrupted after process restart."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM jobs WHERE status IN ('queued', 'running')"
            )
            ids = [int(row["id"]) for row in cur.fetchall()]
            if ids:
                cur.execute(
                    """
                    UPDATE jobs
                    SET status = 'interrupted',
                        current_detail = 'Process restarted — waiting to resume',
                        updated_at = now()
                    WHERE id = ANY(%s)
                    """,
                    (ids,),
                )
        return ids

    # --------------------------------------------------------- retention

    def delete_old_jobs(self, days: int = 14) -> int:
        """Finished jobs older than this many days. job_results cascades
        (ON DELETE CASCADE on job_id) and has no retention of its own —
        one row per broadcast target, unbounded, is what filled the
        Postgres volume in production. Scheduled/active jobs are untouched
        regardless of age."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM jobs
                WHERE status IN ('completed', 'failed', 'cancelled')
                  AND updated_at < now() - (%s || ' days')::interval
                """,
                (days,),
            )
            return cur.rowcount

    def delete_old_send_logs(self, days: int = 14) -> int:
        """send_log is independent of job lifecycle (kept for the per-profile
        activity feed), so it needs its own age-based cleanup."""
        with self._conn() as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM send_log WHERE created_at < now() - (%s || ' days')::interval",
                (days,),
            )
            return cur.rowcount
