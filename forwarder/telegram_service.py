from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Awaitable, Callable

from telethon import TelegramClient, utils
from telethon.errors import (
    ChannelPrivateError,
    ChatWriteForbiddenError,
    FloodWaitError,
    ServerError,
    SessionPasswordNeededError,
    SlowModeWaitError,
    UserBannedInChannelError,
)
from telethon.sessions import StringSession
from telethon.tl.types import (
    Channel,
    Chat,
    InputPeerChannel,
    InputPeerChat,
    MessageEmpty,
    PeerChannel,
    PeerChat,
    ReactionEmoji,
)


_TELETHON_INTERNALS_MOVED = (
    "This Telethon version no longer matches what _SendOnlyClient overrides, so its "
    "update loop would run again. Re-verify _SendOnlyClient before upgrading Telethon."
)


class _DiscardQueue(asyncio.Queue):
    def put_nowait(self, item) -> None:
        pass


class _SendOnlyClient(TelegramClient):
    """TelegramClient with its update machinery actually switched off.

    receive_updates=False does not do that: connect() still starts the
    update loop, and every send's own result registers that group for
    catch-up, so 15 minutes later the loop starts downloading everything
    posted in every group the account has sent to, for as long as the
    client stays connected. Nothing in this app reads updates. Measured in
    production with 17 broadcasts running: ~25 MB/min inbound from Telegram
    against ~0.4 MB/min outbound, one CPU core pinned parsing it, 12 GB RSS,
    and every HTTP request starved of the GIL behind it.

    Relies on Telethon private names, hence the exact version pin in
    requirements and the checks that fail at boot if they ever move.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        if getattr(self._sender, "_updates_queue", None) is not self._updates_queue:
            raise RuntimeError(_TELETHON_INTERNALS_MOVED)
        self._updates_queue = _DiscardQueue()
        self._sender._updates_queue = self._updates_queue

    async def _update_loop(self) -> None:
        return


# Fail the deploy at boot rather than quietly regress at the first broadcast.
if not asyncio.iscoroutinefunction(getattr(TelegramClient, "_update_loop", None)):
    raise RuntimeError(_TELETHON_INTERNALS_MOVED)
_SendOnlyClient(StringSession(), 1, "0")


@dataclass
class TelegramTarget:
    id: str
    name: str
    kind: str
    slowmode_seconds: int = 0
    stars_required: int = 0
    access_hash: int | None = None


#: Telegram's answers meaning the group itself won't take messages from this
#: account, whatever the pace (CHAT_SEND_*_FORBIDDEN is matched separately).
_GROUP_REFUSES_MESSAGES = {
    "CHAT_RESTRICTED",
    "CHAT_GUEST_SEND_FORBIDDEN",
    "CHAT_ADMIN_REQUIRED",
    "TOPIC_CLOSED",
}


class SessionExpired(RuntimeError):
    """Telegram no longer accepts this profile's login (logged out from
    another device, or the account's sessions were reset)."""


@dataclass
class SendResult:
    target_id: str
    target_name: str
    status: str
    detail: str = ""
    # True for a Telegram-side server error (DC outage, overload, etc.) --
    # distinct from account-level throttling (FloodWait/slowmode). The
    # job runner's self-throttle backoff should not escalate for this: a
    # bigger delay doesn't fix a flaky DC, it only adds artificial delay on
    # top of Telethon's own built-in retries.
    server_side: bool = False
    #: For status "flood_wait": how long Telegram says this account must
    #: wait before sending anything again.
    wait_seconds: int | None = None
    #: True when Telegram pushed back on the pace (a FloodWait it made us sit
    #: out, or a connection-level failure) -- the only results that should
    #: make the broadcast slow down. A group's own setting refusing the
    #: message says nothing about the pace.
    throttled: bool = False
    #: With defer_verify: still to check that the group didn't wipe the
    #: message. Resolves True if it was kept. Lets the caller move on to the
    #: next group instead of sitting out the check.
    verify: Callable[[], Awaitable[bool]] | None = None
    wiped_detail: str = ""


@dataclass
class SavedMessageOption:
    id: int
    tag: str
    preview: str
    has_media: bool


def _reaction_tag(msg) -> str | None:
    """Telegram's own 'Saved Messages tags' feature: reactions on a saved
    message double as searchable tags. Returns a printable tag string, or
    None if the message has no reactions at all."""
    reactions = getattr(msg, "reactions", None)
    results = getattr(reactions, "results", None) if reactions else None
    if not results:
        return None
    parts = []
    for r in results:
        reaction = getattr(r, "reaction", None)
        if isinstance(reaction, ReactionEmoji):
            parts.append(reaction.emoticon)
        else:
            parts.append("\U0001F3F7️")  # generic tag icon for custom/premium emoji reactions
    return " ".join(parts) if parts else None


_STARS_HINT = re.compile(
    r"paid.?messages|send.?paid|stars|PAYMENT_REQUIRED|PAID_MEDIA",
    re.IGNORECASE,
)
_DELETED_HINT = re.compile(
    r"missing message mapping|MessageEmpty",
    re.IGNORECASE,
)


def _known_input_peer(marked_id: int, access_hash: int | None):
    """Exactly the peer Telethon builds after looking a group up, minus the
    lookup. Listing the account's groups already returned each one's access
    hash; without it every target costs two extra round trips to Telegram
    (resolve the id, then fetch the entity) before its message is even sent."""
    peer_id, kind = utils.resolve_id(marked_id)
    if kind is PeerChat:
        return InputPeerChat(peer_id)
    if kind is PeerChannel and access_hash:
        return InputPeerChannel(peer_id, access_hash)
    return None


class TelegramService:
    def __init__(self, api_id: int | None, api_hash: str, session: str = "") -> None:
        self.api_id = api_id
        self.api_hash = api_hash
        self.session = session

    def configured(self) -> bool:
        return bool(self.api_id and self.api_hash)

    def has_session(self) -> bool:
        return bool(self.session)

    def _client(self) -> TelegramClient:
        if not self.api_id or not self.api_hash:
            raise RuntimeError("TELEGRAM_API_ID and TELEGRAM_API_HASH are required")
        # We never register live event handlers -- every call here is a plain
        # RPC (connect, send, list dialogs, disconnect). receive_updates=False
        # only stops Telegram pushing updates to this connection; the update
        # loop itself is disabled by _SendOnlyClient.
        # connection_retries/request_retries default to 5 each with a 1s
        # retry_delay, but that budget is per attempt -- as long as
        # auto_reconnect is on and this client stays connected, a prolonged
        # Telegram-side outage makes it start a fresh 5-retry cycle again and
        # again with barely a pause between cycles. That's what happened on
        # 2026-09-28: ~16:19-17:23 UTC of continuous "Telegram is having
        # internal issues" (GetDifferenceRequest) in the logs, one long
        # outage on Telegram's end, but our client hammered it the entire
        # hour instead of backing off, burning enough CPU to help exhaust the
        # DB pool for unrelated requests too. Capping the retries and adding
        # a real delay between cycles bounds the damage from the next one.
        return _SendOnlyClient(
            StringSession(self.session or ""),
            self.api_id,
            self.api_hash,
            receive_updates=False,
            connection_retries=3,
            request_retries=3,
            retry_delay=5,
        )

    async def status(self) -> dict[str, str | bool]:
        if not self.configured():
            return {"ok": False, "detail": "Missing TELEGRAM_API_ID / TELEGRAM_API_HASH"}
        if not self.has_session():
            return {"ok": False, "detail": "No TELEGRAM_SESSION yet — complete login"}
        client = self._client()
        try:
            await client.connect()
            if not await client.is_user_authorized():
                return {"ok": False, "detail": "Session is not authorized"}
            me = await client.get_me()
            name = " ".join(filter(None, [me.first_name, me.last_name])) or (
                me.username or str(me.id)
            )
            return {"ok": True, "detail": f"Logged in as {name}"}
        except Exception as exc:
            return {"ok": False, "detail": str(exc)[:300]}
        finally:
            await client.disconnect()

    async def send_to_self(self, text: str) -> bool:
        """DM the account's own Saved Messages -- used for login
        notifications. Deliberately bypasses _send_one (built for broadcast
        targets: numeric peer ids, deletion-verification, Stars checks,
        none of which apply to messaging yourself). Returns False instead
        of raising on any failure -- a notification is never allowed to
        block or fail a login."""
        if not self.has_session():
            return False
        client = self._client()
        try:
            await client.connect()
            if not await client.is_user_authorized():
                return False
            await client.send_message("me", text)
            return True
        except Exception:
            return False
        finally:
            await client.disconnect()

    async def login_step(self, step, *args):
        """Run one forwarder.telegram_login step on this (not yet
        authorized) session and keep the session it leaves behind -- the
        next step must reuse it, since Telegram ties the code to it."""
        client = self._client()
        try:
            await asyncio.wait_for(client.connect(), timeout=30)
            result = await asyncio.wait_for(step(client, *args), timeout=60)
            self.session = client.session.save()
            return result
        finally:
            await client.disconnect()

    async def request_code(self, phone: str) -> tuple[str, str]:
        """Returns (phone_code_hash, updated_session_string)."""
        client = self._client()
        try:
            await client.connect()
            sent = await client.send_code_request(phone)
            self.session = client.session.save()
            return sent.phone_code_hash, self.session
        finally:
            await client.disconnect()

    async def submit_code(
        self, phone: str, code: str, phone_code_hash: str
    ) -> tuple[bool, str]:
        """Submit the login code on the SAME (still-unauthorized) session that
        requested it — reconnecting with a fresh session here would fail,
        since Telegram ties the code to the session that requested it, not
        to the phone number. Returns (needs_2fa_password, session_string);
        the returned session must be reused for submit_password if needed."""
        client = self._client()
        try:
            await client.connect()
            try:
                await client.sign_in(phone, code=code, phone_code_hash=phone_code_hash)
            except SessionPasswordNeededError:
                return True, client.session.save()
            return False, client.session.save()
        finally:
            await client.disconnect()

    async def submit_password(self, password: str) -> str:
        """Second step after submit_code() reports needs_2fa_password=True.
        Must be constructed with the session string submit_code() returned."""
        client = self._client()
        try:
            await client.connect()
            await client.sign_in(password=password)
            self.session = client.session.save()
            return self.session
        finally:
            await client.disconnect()

    async def list_groups(self, skip_ids: set[str] | None = None) -> list[TelegramTarget]:
        """List every group/supergroup on the account (not DMs / broadcast channels)."""
        skip_ids = skip_ids or set()
        client = self._client()
        try:
            await asyncio.wait_for(client.connect(), timeout=30)
            if not await asyncio.wait_for(client.is_user_authorized(), timeout=30):
                raise SessionExpired("Telegram session is not authorized")
            # A stalled connection here previously hung forever with no
            # timeout at all -- the job would sit at "Loading Telegram
            # groups..." indefinitely with a technically-alive worker thread,
            # so even the stuck-job reaper wouldn't catch it (nothing to
            # reap; it's not dead, just frozen). Bounded now so a bad
            # connection fails the job cleanly instead of hanging it.
            return await asyncio.wait_for(self._collect_groups(client, skip_ids), timeout=120)
        finally:
            await client.disconnect()

    async def _collect_groups(
        self, client: TelegramClient, skip_ids: set[str]
    ) -> list[TelegramTarget]:
        targets: list[TelegramTarget] = []
        async for dialog in client.iter_dialogs():
            entity = dialog.entity
            tid = str(dialog.id)
            if tid in skip_ids:
                continue
            if isinstance(entity, Chat):
                targets.append(
                    TelegramTarget(
                        id=tid,
                        name=dialog.name or tid,
                        kind="group",
                    )
                )
            elif isinstance(entity, Channel) and not entity.broadcast:
                stars = int(getattr(entity, "send_paid_messages_stars", None) or 0)
                targets.append(
                    TelegramTarget(
                        id=tid,
                        name=dialog.name or tid,
                        kind="supergroup",
                        stars_required=stars,
                        access_hash=entity.access_hash,
                    )
                )
        targets.sort(key=lambda t: t.name.lower())
        return targets

    async def list_tagged_saved_messages(self, limit: int = 200) -> list[SavedMessageOption]:
        """Saved Messages entries the account has reacted to — Telegram's own
        'tags' feature. Broadcasting from one of these preserves native
        formatting and media exactly, since nothing is round-tripped through
        plain text."""
        client = self._client()
        options: list[SavedMessageOption] = []
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError("Telegram session is not authorized")
            async for msg in client.iter_messages("me", limit=limit):
                tag = _reaction_tag(msg)
                if not tag:
                    continue
                text = (msg.message or "").strip().replace("\n", " ")
                if len(text) > 90:
                    text = text[:90] + "…"
                if not text:
                    text = "[media]" if msg.media else "(empty message)"
                options.append(
                    SavedMessageOption(
                        id=msg.id, tag=tag, preview=text, has_media=bool(msg.media)
                    )
                )
            return options
        finally:
            await client.disconnect()

    @staticmethod
    def _is_deleted_response(msg, exc: Exception | None = None) -> bool:
        if isinstance(msg, MessageEmpty):
            return True
        if exc is not None and _DELETED_HINT.search(str(exc)):
            return True
        # Telethon sometimes returns a Message with no text/media after anti-spam wipe
        if msg is not None and not isinstance(msg, MessageEmpty):
            text = getattr(msg, "message", None)
            media = getattr(msg, "media", None)
            msg_id = getattr(msg, "id", None)
            if msg_id and text in (None, "") and media is None:
                # Could be a service message; treat empty body as suspicious only with hint
                return False
        return False

    @staticmethod
    def _stars_required(entity) -> int:
        return int(getattr(entity, "send_paid_messages_stars", None) or 0)

    async def _send_one(
        self,
        client: TelegramClient,
        target_id: str,
        name: str,
        message: str,
        max_slowmode_wait: int,
        verify_seconds: float = 1.5,
        source_message_id: int | None = None,
        access_hash: int | None = None,
        defer_verify: bool = False,
        defer_slowmode: bool = False,
    ) -> SendResult:
        peer = int(target_id)
        entity = _known_input_peer(peer, access_hash)
        if entity is None:
            try:
                entity = await asyncio.wait_for(client.get_entity(peer), timeout=30)
            except Exception as exc:
                return SendResult(target_id, name, "skipped", f"cannot resolve peer: {exc}"[:280])

            # Groups listed for a broadcast were already Stars-checked when
            # listed, and Telegram itself refuses an unpaid send to a paid
            # group (classified as skipped_stars below) -- this pre-check is
            # only needed on this path, where nothing has looked yet.
            stars = self._stars_required(entity)
            if stars > 0:
                return SendResult(
                    target_id,
                    name,
                    "skipped_stars",
                    f"requires {stars} Telegram Stars to send — auto-skipped",
                )

        async def do_send():
            if source_message_id is not None:
                # Forward from Saved Messages without the "Forwarded from" tag,
                # so formatting/media/custom emoji are preserved natively —
                # requires Telegram Premium on the sending account.
                sent = await asyncio.wait_for(
                    client.forward_messages(
                        entity, source_message_id, from_peer="me", drop_author=True
                    ),
                    timeout=60,
                )
                return sent[0] if isinstance(sent, list) else sent
            return await asyncio.wait_for(client.send_message(entity, message), timeout=60)

        async def verify_kept(msg) -> bool:
            """Return False if the group wiped the message shortly after send."""
            if self._is_deleted_response(msg):
                return False
            msg_id = getattr(msg, "id", None)
            if not msg_id:
                return True
            await asyncio.sleep(verify_seconds)
            try:
                fetched = await asyncio.wait_for(
                    client.get_messages(entity, ids=msg_id), timeout=30
                )
                if fetched is None or isinstance(fetched, MessageEmpty):
                    return False
                if isinstance(fetched, list):
                    if not fetched or all(
                        x is None or isinstance(x, MessageEmpty) for x in fetched
                    ):
                        return False
            except Exception:
                return True
            return True

        async def finish(msg, ok_detail: str, wiped_detail: str, throttled: bool = False) -> SendResult:
            if defer_verify and not self._is_deleted_response(msg):
                return SendResult(
                    target_id, name, "ok", ok_detail, throttled=throttled,
                    verify=lambda: verify_kept(msg), wiped_detail=wiped_detail,
                )
            if not await verify_kept(msg):
                return SendResult(target_id, name, "auto_deleted", wiped_detail, throttled=throttled)
            return SendResult(target_id, name, "ok", ok_detail, throttled=throttled)

        try:
            msg = await do_send()
            return await finish(msg, "sent", "message wiped by group shortly after send — blacklisted")
        except SlowModeWaitError as exc:
            wait = int(exc.seconds) + 1
            if wait > max_slowmode_wait:
                return SendResult(
                    target_id,
                    name,
                    "skipped_slowmode",
                    f"slowmode {wait}s exceeds max wait {max_slowmode_wait}s — try next run",
                )
            if defer_slowmode:
                # One group's slowmode says nothing about the others: let the
                # caller send to them meanwhile and come back to this one.
                return SendResult(
                    target_id, name, "slowmode_wait", f"slowmode {wait}s — coming back to it", wait_seconds=wait
                )
            await asyncio.sleep(wait)
            try:
                msg = await do_send()
                return await finish(msg, f"sent after slowmode wait {wait}s", "wiped after slowmode wait — group blacklisted")
            except Exception as retry_exc:
                return self._classify_send_error(target_id, name, retry_exc)
        except FloodWaitError as exc:
            wait = int(exc.seconds) + 1
            if wait > max_slowmode_wait:
                # A FloodWait on sending is account-wide: every other group
                # would get the same answer until it runs out. The job runner
                # pauses the whole broadcast instead of failing each group.
                return SendResult(
                    target_id,
                    name,
                    "flood_wait",
                    f"Telegram rate-limited this account for {wait}s",
                    wait_seconds=wait,
                )
            await asyncio.sleep(wait)
            try:
                msg = await do_send()
                return await finish(msg, f"sent after FloodWait {wait}s", "wiped after FloodWait — group blacklisted", throttled=True)
            except Exception as retry_exc:
                result = self._classify_send_error(target_id, name, retry_exc)
                result.throttled = result.throttled or result.status == "error"
                return result
        except Exception as exc:
            return self._classify_send_error(target_id, name, exc)

    def _classify_send_error(self, target_id: str, name: str, exc: Exception) -> SendResult:
        text = str(exc)
        if isinstance(exc, ServerError):
            # e.g. RpcCallFailError ("Telegram is having internal issues"),
            # InterdcCallRichErrorError -- Telegram's own DC having trouble,
            # not something our send rate caused or can fix by slowing down.
            return SendResult(
                target_id,
                name,
                "error",
                f"Telegram-side server error (not account throttling): {text[:240]}",
                server_side=True,
            )
        if self._is_deleted_response(None, exc):
            return SendResult(
                target_id,
                name,
                "auto_deleted",
                "message wiped by group (missing mapping) — blacklisted",
            )
        if _STARS_HINT.search(text) or "PAYMENT" in text.upper():
            return SendResult(
                target_id,
                name,
                "skipped_stars",
                f"stars/paid messages required — auto-skipped ({text[:180]})",
            )
        if isinstance(exc, ChatWriteForbiddenError):
            return SendResult(target_id, name, "skipped_forbidden", "no permission to send")
        if isinstance(exc, UserBannedInChannelError):
            return SendResult(target_id, name, "skipped_banned", "account banned in this group")
        if isinstance(exc, ChannelPrivateError):
            return SendResult(target_id, name, "skipped_private", "channel/group is private or left")
        code = str(getattr(exc, "message", "") or "")
        if code in _GROUP_REFUSES_MESSAGES or (code.startswith("CHAT_SEND_") and code.endswith("_FORBIDDEN")):
            # The group's own settings refuse this account's messages (text
            # turned off, members muted, topic closed…). Same as no permission:
            # skip-listed so later broadcasts don't spend time on it again.
            return SendResult(target_id, name, "skipped_forbidden", f"group doesn't accept these messages ({code})")
        connection = isinstance(exc, (ConnectionError, OSError, asyncio.TimeoutError)) or "session" in text.lower()
        return SendResult(target_id, name, "error", text[:300], throttled=connection)

    async def broadcast_all_groups(
        self,
        message: str,
        delay_seconds: float,
        skip_ids: set[str] | None = None,
        max_slowmode_wait: int = 1800,
        progress_cb=None,
    ) -> list[SendResult]:
        """
        Send once to every group on the account (minus skip_ids), then stop.

        Automatically:
        - skips Telegram Stars / paid-message groups
        - waits for slowmode / FloodWait (up to max_slowmode_wait seconds)
        - detects auto-deleted posts and marks them auto_deleted for blacklisting
        """
        if not message.strip():
            raise ValueError("Message is empty")

        skip_ids = set(skip_ids or set())
        client = self._client()
        results: list[SendResult] = []
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError("Telegram session is not authorized")

            targets = await self._collect_targets(client, skip_ids)
            total = len(targets)
            for index, target in enumerate(targets):
                if progress_cb:
                    progress_cb(index, total, target.name)

                # Stars known from listing
                if target.stars_required > 0:
                    result = SendResult(
                        target.id,
                        target.name,
                        "skipped_stars",
                        f"requires {target.stars_required} Stars — auto-skipped",
                    )
                else:
                    result = await self._send_one(
                        client,
                        target.id,
                        target.name,
                        message,
                        max_slowmode_wait=max_slowmode_wait,
                    )
                results.append(result)

                if index < total - 1 and delay_seconds > 0:
                    await asyncio.sleep(delay_seconds)

            if progress_cb:
                progress_cb(total, total, "done")
            return results
        finally:
            await client.disconnect()

    async def _collect_targets(
        self, client: TelegramClient, skip_ids: set[str]
    ) -> list[TelegramTarget]:
        targets: list[TelegramTarget] = []
        async for dialog in client.iter_dialogs():
            entity = dialog.entity
            tid = str(dialog.id)
            if tid in skip_ids:
                continue
            if isinstance(entity, Chat):
                targets.append(
                    TelegramTarget(id=tid, name=dialog.name or tid, kind="group")
                )
            elif isinstance(entity, Channel) and not entity.broadcast:
                stars = int(getattr(entity, "send_paid_messages_stars", None) or 0)
                targets.append(
                    TelegramTarget(
                        id=tid,
                        name=dialog.name or tid,
                        kind="supergroup",
                        stars_required=stars,
                    )
                )
        targets.sort(key=lambda t: t.name.lower())
        return targets

    async def send_to_group(
        self,
        message: str,
        target_id: str,
        name: str,
        max_slowmode_wait: int = 300,
        verify_seconds: float = 1.5,
        source_message_id: int | None = None,
    ) -> SendResult:
        """Connect, send to one group, disconnect. For a single one-off send.

        Bulk broadcasts must NOT call this per target -- see connect_client()
        / send_one_over() below, which reuse one connection across the whole
        job instead of a fresh MTProto handshake per target.

        If source_message_id is given, forwards that Saved Messages entry
        instead of sending `message` as plain text (message may be empty)."""
        if source_message_id is None and not message.strip():
            raise ValueError("Message is empty")
        client = self._client()
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError("Telegram session is not authorized")
            return await self._send_one(
                client,
                target_id,
                name,
                message,
                max_slowmode_wait=max_slowmode_wait,
                verify_seconds=verify_seconds,
                source_message_id=source_message_id,
            )
        finally:
            await client.disconnect()

    async def connect_client(self) -> TelegramClient:
        """For a bulk broadcast: one connection reused across every target in
        the job, instead of send_to_group's reconnect-per-call. Caller owns
        the returned client and must client.disconnect() it when done (see
        job_runner._send_pending). Reconnecting per target -- what this
        service used to do for every send in a broadcast -- means hundreds or
        thousands of fresh MTProto handshakes on the same session back to
        back, which is both slow on its own and prone to Telegram replying
        with a stale/mismatched session ID when the previous connection
        hasn't finished tearing down server-side before the next one
        reconnects with the same auth key."""
        client = self._client()
        await asyncio.wait_for(client.connect(), timeout=30)
        if not await asyncio.wait_for(client.is_user_authorized(), timeout=30):
            await client.disconnect()
            raise SessionExpired("Telegram session is not authorized")
        return client

    async def send_one_over(
        self,
        client: TelegramClient,
        target_id: str,
        name: str,
        message: str,
        max_slowmode_wait: int = 300,
        verify_seconds: float = 1.5,
        source_message_id: int | None = None,
        access_hash: int | None = None,
        defer_verify: bool = False,
        defer_slowmode: bool = False,
    ) -> SendResult:
        """Send to one group over an already-connected client from
        connect_client() -- the bulk-broadcast counterpart to send_to_group."""
        if source_message_id is None and not message.strip():
            raise ValueError("Message is empty")
        return await self._send_one(
            client,
            target_id,
            name,
            message,
            max_slowmode_wait=max_slowmode_wait,
            verify_seconds=verify_seconds,
            source_message_id=source_message_id,
            access_hash=access_hash,
            defer_verify=defer_verify,
            defer_slowmode=defer_slowmode,
        )

    async def leave_groups(
        self, targets: list[dict], delay_seconds: float = 2.0
    ) -> list[SendResult]:
        """Leave each given group/supergroup (id/name dicts). Used to clean up
        blacklisted groups the account no longer wants to be a member of."""
        client = self._client()
        results: list[SendResult] = []
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError("Telegram session is not authorized")
            for index, target in enumerate(targets):
                target_id = str(target["id"])
                name = str(target.get("name") or target_id)
                try:
                    entity = await asyncio.wait_for(
                        client.get_entity(int(target_id)), timeout=30
                    )
                    await asyncio.wait_for(client.delete_dialog(entity), timeout=30)
                    results.append(SendResult(target_id, name, "left", "left the group"))
                except Exception as exc:
                    results.append(SendResult(target_id, name, "error", str(exc)[:280]))
                if index < len(targets) - 1 and delay_seconds > 0:
                    await asyncio.sleep(delay_seconds)
            return results
        finally:
            await client.disconnect()

    async def broadcast(
        self,
        message: str,
        target_ids: list[str],
        delay_seconds: float,
        max_targets: int,
        name_lookup: dict[str, str] | None = None,
        skip_ids: set[str] | None = None,
        max_slowmode_wait: int = 1800,
    ) -> list[SendResult]:
        if not message.strip():
            raise ValueError("Message is empty")
        skip_ids = set(skip_ids or set())
        name_lookup = name_lookup or {}
        selected = [tid for tid in target_ids[:max_targets] if tid not in skip_ids]
        results: list[SendResult] = []
        client = self._client()
        try:
            await client.connect()
            if not await client.is_user_authorized():
                raise RuntimeError("Telegram session is not authorized")
            for index, target_id in enumerate(selected):
                name = name_lookup.get(target_id, target_id)
                results.append(
                    await self._send_one(
                        client,
                        target_id,
                        name,
                        message,
                        max_slowmode_wait,
                    )
                )
                if index < len(selected) - 1 and delay_seconds > 0:
                    await asyncio.sleep(delay_seconds)
            return results
        finally:
            await client.disconnect()
