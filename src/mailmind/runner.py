"""The sync → triage → alerts pipeline, the digest schedule and the long-running loop."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from . import notify, triage
from .bot import Bot
from .config import Settings
from .llm import make_llm
from .notify import Sender
from .sync import SyncResult
from .telegram import TelegramClient, TelegramError

log = logging.getLogger("mailmind.run")

MAX_BACKOFF_SECONDS = 3600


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
    ) -> None:
        self.settings = settings
        self.conn = conn
        self.sync_fn = sync_fn
        self.triage_fn = triage_fn
        self.sender = sender
        self.chat_id = chat_id
        self.clock = clock

    def _guard(self, name: str, result: CycleResult, fn: Callable[[], str]) -> None:
        try:
            result.parts.append(fn())
        except Exception as exc:  # keep going: log and report, never crash the loop
            log.exception("%s failed", name)
            result.errors.append(f"{name} failed: {type(exc).__name__}: {str(exc)[:200]}")

    def cycle(self) -> CycleResult:
        """One sync → triage → alerts pass. Each step is isolated from the others' failures."""
        result = CycleResult()

        def do_sync() -> str:
            r = self.sync_fn(self.conn)
            return (
                f"Sync ({r.mode}): {r.fetched} fetched, {r.changed_threads} threads changed, "
                f"{r.deleted} deleted."
            )

        def do_triage() -> str:
            run = self.triage_fn(self.conn)
            msg = f"Triaged {run.done} thread(s), {run.failed} failed."
            reasons = "; ".join(f"{n}x {m}" for m, n in run.reasons())
            return f"{msg} Reasons: {reasons}" if reasons else msg

        def do_alerts() -> str:
            if self.sender is None or self.chat_id is None:
                return "Alerts skipped: Telegram is not configured."
            n = notify.send_alerts(
                self.conn, self.settings, self.sender, self.chat_id, self.clock()
            )
            return f"Alerts sent: {n}."

        self._guard("sync", result, do_sync)
        self._guard("triage", result, do_triage)
        self._guard("alerts", result, do_alerts)
        return result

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

    return Pipeline(settings, conn, sync_fn, triage_fn, sender, chat_id)


def next_delay(base_seconds: int, failures: int) -> float:
    """Seconds until the next cycle: the normal interval, doubling per consecutive failure."""
    if not failures:
        return base_seconds
    return min(base_seconds * 2**failures, max(base_seconds, MAX_BACKOFF_SECONDS))


def run_loop(
    bot: Bot,
    pipeline: Pipeline,
    client: TelegramClient,
    settings: Settings,
    *,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    stop: Callable[[], bool] = lambda: False,
    poll_timeout: int = 25,
) -> None:
    """Run until `stop()` (or KeyboardInterrupt): scheduled cycles, digest, Telegram polling."""
    base = max(1, settings.sync_interval_minutes) * 60
    next_cycle = 0.0
    cycle_failures = telegram_failures = 0
    offset: int | None = None
    while not stop():
        if monotonic() >= next_cycle:
            result = pipeline.cycle()
            cycle_failures = cycle_failures + 1 if result.failed else 0
            next_cycle = monotonic() + next_delay(base, cycle_failures)
            if result.failed:
                log.warning("cycle had errors; next attempt in %ss", int(next_cycle - monotonic()))
        pipeline.digest_if_due()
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
