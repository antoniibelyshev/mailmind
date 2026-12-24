"""The sync → triage → alerts pipeline, the digest schedule and the long-running loop."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path

from . import db, notify, triage
from .bot import Bot
from .config import Settings
from .gmail import AuthError
from .hub import HubTelegram
from .llm import make_llm
from .notify import Sender
from .sync import SyncResult
from .telegram import TelegramClient, TelegramError

log = logging.getLogger("mailmind.run")

MAX_BACKOFF_SECONDS = 3600
SYNC_BUSY = "A sync is already running; new mail will be alerted when it finishes."


def _now() -> datetime:
    return datetime.now().astimezone()


@dataclass
class CycleResult:
    parts: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        return bool(self.errors)

    def summary(self) -> str:
        return "\n".join([*self.parts, *self.errors]) or "Nothing to do."


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        conn: sqlite3.Connection,
        sync_fn: Callable[[sqlite3.Connection], SyncResult],
        triage_fn: Callable[[sqlite3.Connection], triage.TriageRun],
        sender: Sender | None = None,
        chat_id: str | None = None,
        clock: Callable[[], datetime] = _now,
        mailbox_syncs: Mapping[str, Callable[[], SyncResult]] | None = None,
    ) -> None:
        self.settings = settings
        self.conn = conn
        self.sync_fn = sync_fn
        self.triage_fn = triage_fn
        self.sender = sender
        self.chat_id = chat_id
        self.clock = clock
        self.mailbox_syncs = dict(mailbox_syncs or {})
        self._cycle_lock = threading.Lock()  # at most one cycle at a time, across threads
        # read here: `conn` may only be used on the thread that created it
        self._db_file = conn.execute("PRAGMA database_list").fetchone()[2]

    def open_conn(self) -> sqlite3.Connection:
        """A new connection to the same database file, for use on another thread."""
        return db.connect(Path(self._db_file))

    def _guard(self, name: str, result: CycleResult, fn: Callable[[], str]) -> None:
        try:
            result.parts.append(fn())
        except Exception as exc:  # keep going: log and report, never crash the loop
            if isinstance(exc, AuthError):  # expected and user-actionable: no traceback
                log.error("%s failed: %s: %s", name, type(exc).__name__, exc)
            else:
                log.exception("%s failed", name)
            result.errors.append(f"{name} failed: {type(exc).__name__}: {str(exc)[:200]}")

    def cycle(self, conn: sqlite3.Connection | None = None) -> CycleResult:
        """One sync → triage → alerts pass; waits if another cycle is running.

        `conn` overrides the pipeline's connection (a cycle on another thread needs its own).
        """
        with self._cycle_lock:
            return self._cycle(conn or self.conn)

    def try_cycle(self, conn: sqlite3.Connection | None = None) -> CycleResult | None:
        """Like `cycle`, but return None at once if another cycle is running."""
        if not self._cycle_lock.acquire(blocking=False):
            return None
        try:
            return self._cycle(conn or self.conn)
        finally:
            self._cycle_lock.release()

    def sync_now(self) -> str:
        """Chat-triggered cycle: never overlaps a scheduled one, says so instead."""
        result = self.try_cycle()
        return SYNC_BUSY if result is None else result.summary()

    def _cycle(self, conn: sqlite3.Connection) -> CycleResult:
        """Each step is isolated from the others' failures."""
        result = CycleResult()

        def do_sync() -> str:
            r = self.sync_fn(conn)
            return (
                f"Sync ({r.mode}): {r.fetched} fetched, {r.changed_threads} threads changed, "
                f"{r.deleted} deleted."
            )

        def do_triage() -> str:
            run = self.triage_fn(conn)
            msg = f"Triaged {run.done} thread(s), {run.failed} failed."
            reasons = "; ".join(f"{n}x {m}" for m, n in run.reasons())
            return f"{msg} Reasons: {reasons}" if reasons else msg

        def do_alerts() -> str:
            if self.sender is None or self.chat_id is None:
                return "Alerts skipped: Telegram is not configured."
            n = notify.send_alerts(conn, self.settings, self.sender, self.chat_id, self.clock())
            return f"Alerts sent: {n}."

        self._guard("sync", result, do_sync)
        self._guard("triage", result, do_triage)

        def do_closes() -> str:
            if self.sender is None or self.chat_id is None:
                return "Auto-close announcements skipped: Telegram is not configured."
            n = notify.send_closes(conn, self.settings, self.sender, self.chat_id, self.clock())
            return f"Auto-closes announced: {n}."

        self._guard("alerts", result, do_alerts)
        self._guard("closes", result, do_closes)
        self._sync_mailboxes(result)
        return result

    def _sync_mailboxes(self, result: CycleResult) -> None:
        """Sync the extra mailboxes last. A failure is reported but does not fail the cycle, so an
        expired login of an extra mailbox never slows down the main one (`next_delay`)."""
        for name, fn in self.mailbox_syncs.items():
            try:
                r = fn()
                result.parts.append(f"Mailbox {name} ({r.mode}): {r.fetched} fetched.")
            except Exception as exc:
                log.error("mailbox %s failed: %s: %s", name, type(exc).__name__, exc)
                result.parts.append(
                    f"Mailbox {name} failed: {type(exc).__name__}: {str(exc)[:200]} "
                    f"(sign in again: mailmind auth --mailbox {name})"
                )

    def digest_if_due(self) -> bool:
        if self.sender is None or self.chat_id is None:
            return False
        try:
            return notify.send_digest_if_due(
                self.conn, self.settings, self.sender, self.chat_id, self.clock()
            )
        except Exception:
            log.exception("digest failed")
            return False

    def tick(self) -> CycleResult:
        """One-shot cron run: cycle, then the digest if it is due."""
        result = self.cycle()
        try:
            if self.sender is not None and self.chat_id is not None:
                if notify.send_digest_if_due(
                    self.conn, self.settings, self.sender, self.chat_id, self.clock()
                ):
                    result.parts.append("Digest sent.")
        except Exception as exc:
            log.exception("digest failed")
            result.errors.append(f"digest failed: {type(exc).__name__}: {str(exc)[:200]}")
        return result


def sync_mailbox(settings: Settings) -> SyncResult:
    """Sync one extra mailbox (settings from `Settings.for_mailbox`) into its own database."""
    from .gmail import RestGmailClient, load_credentials
    from .sync import run_sync

    creds = load_credentials(settings.credentials_file, settings.token_path, interactive=False)
    conn = db.connect(settings.db_path)
    try:
        return run_sync(conn, RestGmailClient.from_credentials(creds), settings.backfill_days)
    finally:
        conn.close()


def build_pipeline(
    settings: Settings,
    conn: sqlite3.Connection,
    sender: Sender | None = None,
    chat_id: str | None = None,
) -> Pipeline:
    """Wire the real Gmail sync and Claude triage into a Pipeline."""

    def sync_fn(c: sqlite3.Connection) -> SyncResult:
        from .gmail import RestGmailClient, load_credentials
        from .sync import run_sync

        creds = load_credentials(settings.credentials_file, settings.token_path, interactive=False)
        return run_sync(c, RestGmailClient.from_credentials(creds), settings.backfill_days)

    def triage_fn(c: sqlite3.Connection) -> triage.TriageRun:
        llm = make_llm(settings)
        return triage.triage_pending(c, llm, settings)

    return Pipeline(
        settings,
        conn,
        sync_fn,
        triage_fn,
        sender,
        chat_id,
        mailbox_syncs={
            name: partial(sync_mailbox, settings.for_mailbox(name)) for name in settings.mailboxes
        },
    )


def next_delay(base_seconds: int, failures: int) -> float:
    """Seconds until the next cycle: the normal interval, doubling per consecutive failure."""
    if not failures:
        return base_seconds
    return min(base_seconds * 2**failures, max(base_seconds, MAX_BACKOFF_SECONDS))


class CycleWorker:
    """Runs scheduled cycles on a background daemon thread, one at a time.

    The thread opens its own DB connection (sqlite3 connections are per-thread). It is a daemon
    so Ctrl-C/SIGTERM never waits for a slow triage to finish; an interrupted cycle only loses
    uncommitted work, which the next cycle redoes.
    """

    def __init__(self, pipeline: Pipeline) -> None:
        self.pipeline = pipeline
        self._thread: threading.Thread | None = None
        self._result: CycleResult | None = None

    @property
    def busy(self) -> bool:
        """A cycle was started and its result has not been taken yet."""
        return self._thread is not None

    def start(self) -> bool:
        if self.busy:
            return False
        self._result = None
        self._thread = threading.Thread(target=self._run, name="mailmind-cycle", daemon=True)
        self._thread.start()
        return True

    def _run(self) -> None:
        log.info("cycle started")
        try:
            conn = self.pipeline.open_conn()
        except Exception as exc:
            log.exception("cycle could not open the database")
            result = CycleResult(errors=[f"database failed: {type(exc).__name__}: {exc}"])
        else:
            try:
                result = self.pipeline.cycle(conn)
            finally:
                conn.close()
        log.info("cycle finished: %s", result.summary())
        self._result = result

    def take_result(self) -> CycleResult | None:
        """The finished cycle's result (once), or None while it runs or when none was started."""
        if self._thread is None or self._thread.is_alive():
            return None
        self._thread = None
        return self._result or CycleResult(errors=["cycle crashed"])

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)


def run_loop(
    bot: Bot,
    pipeline: Pipeline,
    client: TelegramClient | HubTelegram,
    settings: Settings,
    *,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    stop: Callable[[], bool] = lambda: False,
    poll_timeout: int = 25,
    worker: CycleWorker | None = None,
) -> None:
    """Run until `stop()` (or KeyboardInterrupt): Telegram polling and the digest on this
    thread, scheduled cycles on a background `CycleWorker`, so the chat stays responsive."""
    worker = worker or CycleWorker(pipeline)
    base = max(1, settings.sync_interval_minutes) * 60
    next_cycle = 0.0
    cycle_failures = telegram_failures = 0
    offset: int | None = None
    while not stop():
        result = worker.take_result()
        if result is not None:
            cycle_failures = cycle_failures + 1 if result.failed else 0
            next_cycle = monotonic() + next_delay(base, cycle_failures)
            if result.failed:
                log.warning("cycle had errors; next attempt in %ss", int(next_cycle - monotonic()))
        if not worker.busy and monotonic() >= next_cycle:
            worker.start()
        pipeline.digest_if_due()
        if worker.busy:
            timeout = poll_timeout
        else:
            timeout = max(1, min(poll_timeout, int(next_cycle - monotonic())))
        try:
            updates = client.get_updates(offset, timeout)
            telegram_failures = 0
        except TelegramError as exc:
            telegram_failures += 1
            delay = min(2**telegram_failures, 60)
            log.warning("telegram poll failed (%s); retrying in %ss", exc, delay)
            sleep(delay)
            continue
        new_offset = bot.process_updates(updates)
        if new_offset is not None:
            offset = new_offset
