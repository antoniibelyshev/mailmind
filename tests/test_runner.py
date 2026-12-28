import logging
import threading

import pytest

from conftest import NOW, add_thread
from mailmind import runner
from mailmind.bot import Bot
from mailmind.config import Settings
from mailmind.gmail import AuthError
from mailmind.runner import SYNC_BUSY
from mailmind.sync import SyncResult
from mailmind.telegram import TelegramError
from mailmind.triage import TriageRun


def pipeline(conn, sender, sync=None, triage=None, chat="9", settings=None):
    return runner.Pipeline(
        settings or Settings(),
        conn,
        sync or (lambda c: SyncResult("incremental", 2, 1, 0)),
        triage or (lambda c: TriageRun(1, 0)),
        sender,
        chat,
        clock=lambda: NOW,
    )


def test_cycle_then_digest_runs_sync_triage_alerts_and_digest(conn, sender):
    add_thread(conn, "a", subject="Urgent", priority=5)
    order = []
    p = pipeline(
        conn,
        sender,
        sync=lambda c: order.append("sync") or SyncResult("incremental", 2, 1, 0),
        triage=lambda c: order.append("triage") or TriageRun(1, 0),
    )
    res = p.cycle()
    assert order == ["sync", "triage"] and not res.failed
    assert "Alerts sent: 1" in res.summary() and p.digest_if_due()
    assert len(sender.sent) == 3  # alert + digest header + digest item
    assert not p.digest_if_due()  # not due again today


def test_errors_are_isolated_and_reported(conn, sender):
    add_thread(conn, "a", priority=5)

    def bad_sync(c):
        raise ConnectionError("offline")

    res = pipeline(conn, sender, sync=bad_sync).cycle()
    assert res.failed and "sync failed: ConnectionError" in res.summary()
    assert "Triaged 1" in res.summary() and "Alerts sent: 1" in res.summary()


def test_auth_error_logs_one_line_without_traceback(conn, sender, caplog):
    def unauthorized(c):
        raise AuthError("not authorized; run `mailmind auth` first")

    with caplog.at_level(logging.ERROR, logger="mailmind.run"):
        res = pipeline(conn, sender, sync=unauthorized).cycle()
    assert "sync failed: AuthError: not authorized" in res.summary()
    recs = [r for r in caplog.records if r.name == "mailmind.run"]
    assert len(recs) == 1 and recs[0].exc_info is None
    assert recs[0].getMessage().startswith("sync failed: AuthError: not authorized")


def test_unexpected_error_logs_traceback(conn, sender, caplog):
    def bad(c):
        raise ConnectionError("offline")

    with caplog.at_level(logging.ERROR, logger="mailmind.run"):
        pipeline(conn, sender, sync=bad).cycle()
    assert any(r.exc_info for r in caplog.records)


def test_without_telegram_alerts_and_digest_are_skipped(conn):
    p = pipeline(conn, None, chat=None)
    assert not p.digest_if_due()
    res = p.cycle()
    assert not res.failed and "Telegram is not configured" in res.summary()


def test_backoff_grows_and_is_capped():
    assert runner.next_delay(600, 0) == 600
    assert runner.next_delay(600, 1) == 1200
    assert runner.next_delay(600, 10) == runner.MAX_BACKOFF_SECONDS
    assert runner.next_delay(7200, 3) == 7200


class FakeClient:
    """Scripted getUpdates: lists are returned, exceptions raised, callables called (their
    return value is the step); after the last step stop is signalled."""

    def __init__(self, *script, stop):
        self.script, self.stop, self.offsets = list(script), stop, []

    def get_updates(self, offset, timeout):
        self.offsets.append(offset)
        step = self.script.pop(0)
        if not self.script:
            self.stop.append(1)
        if callable(step):
            step = step()
        if isinstance(step, BaseException):
            raise step
        return step


def msg(uid, text):
    return {"update_id": uid, "message": {"chat": {"id": 9}, "text": text}}


class SlowSync:
    """A sync that blocks until released, so a cycle is deterministically 'in progress'."""

    def __init__(self):
        self.started, self.release = threading.Event(), threading.Event()
        self.calls = self.active = self.max_active = 0
        self.lock = threading.Lock()

    def __call__(self, c):
        with self.lock:
            self.calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        self.started.set()
        assert self.release.wait(5), "test never released the slow sync"
        with self.lock:
            self.active -= 1
        return SyncResult("incremental", 2, 1, 0)

    def wait_started(self):
        assert self.started.wait(5), "cycle never started"
        return []


def run(bot, p, client, stop, worker, **kw):
    runner.run_loop(
        bot,
        p,
        client,
        Settings(),
        sleep=kw.pop("sleep", lambda s: None),
        monotonic=lambda: 0.0,
        stop=lambda: bool(stop),
        worker=worker,
        **kw,
    )


def test_run_loop_polls_handles_chat_and_survives_telegram_errors(conn, sender):
    stop, sleeps, cycles = [], [], []
    p = pipeline(conn, sender, sync=lambda c: cycles.append(1) or SyncResult("incremental"))
    bot = Bot(Settings(), conn, sender, "9", None, lambda: "s", clock=lambda: NOW)
    client = FakeClient(TelegramError("down", network=True), [msg(5, "/help")], [], stop=stop)
    worker = runner.CycleWorker(p)
    run(bot, p, client, stop, worker, sleep=sleeps.append)
    worker.join(5)
    assert sleeps == [2]  # backoff after the network failure, loop kept going
    assert client.offsets == [None, None, 6]  # offset advanced past the handled update
    assert cycles == [1]
    assert any("/digest" in t for _, t in sender.sent)  # /help answered


def test_run_loop_keeps_going_when_cycle_fails(conn, sender):
    stop = []

    def boom(c):
        raise RuntimeError("x")

    p = pipeline(conn, sender, sync=boom, triage=boom)
    bot = Bot(Settings(), conn, sender, "9", None, lambda: "s", clock=lambda: NOW)
    worker = runner.CycleWorker(p)
    client = FakeClient([], stop=stop)
    run(bot, p, client, stop, worker)
    worker.join(5)
    assert client.offsets == [None]
    assert worker.take_result().failed


def test_chat_is_answered_while_the_first_cycle_is_still_running(conn, sender, caplog):
    caplog.set_level(logging.INFO, logger="mailmind.run")
    stop, slow = [], SlowSync()
    p = pipeline(conn, sender, sync=slow)
    bot = Bot(Settings(), conn, sender, "9", None, p.sync_now, clock=lambda: NOW)
    worker = runner.CycleWorker(p)
    # 1st poll waits until the first cycle is in progress, then a message arrives.
    client = FakeClient(lambda: slow.wait_started() + [msg(1, "/help")], [], stop=stop)
    run(bot, p, client, stop, worker)
    assert any("/digest" in t for _, t in sender.sent)  # answered...
    assert worker.busy and not slow.release.is_set()  # ...while the cycle is still running
    assert "cycle started" in caplog.messages
    assert not any(m.startswith("cycle finished") for m in caplog.messages)
    slow.release.set()
    worker.join(5)
    assert any(
        m.startswith("cycle finished: Sync (incremental): 2 fetched") for m in caplog.messages
    )


def test_chat_sync_never_overlaps_a_scheduled_cycle(conn, sender):
    stop, slow = [], SlowSync()
    p = pipeline(conn, sender, sync=slow)
    bot = Bot(Settings(), conn, sender, "9", None, p.sync_now, clock=lambda: NOW)
    worker = runner.CycleWorker(p)
    client = FakeClient(lambda: slow.wait_started() + [msg(1, "/sync")], [], stop=stop)
    run(bot, p, client, stop, worker)
    assert sender.sent[-1][1] == SYNC_BUSY
    slow.release.set()
    worker.join(5)
    assert slow.calls == 1 and slow.max_active == 1
    # once the scheduled cycle is done, a chat sync runs normally
    assert "Sync (incremental)" in p.sync_now()
    assert slow.calls == 2 and slow.max_active == 1


def test_scheduled_cycle_waits_for_a_running_chat_sync(conn, sender):
    slow = SlowSync()
    p = pipeline(conn, sender, sync=slow)
    chat = threading.Thread(target=p.sync_now)
    chat.start()
    slow.wait_started()
    worker = runner.CycleWorker(p)
    worker.start()
    assert worker.start() is False  # one scheduled cycle at a time
    slow.release.set()
    chat.join(5)
    worker.join(5)
    assert not worker.take_result().failed
    assert slow.calls == 2 and slow.max_active == 1


def test_ctrl_c_stops_without_waiting_for_a_running_cycle(conn, sender):
    stop, slow = [], SlowSync()
    p = pipeline(conn, sender, sync=slow)
    bot = Bot(Settings(), conn, sender, "9", None, p.sync_now, clock=lambda: NOW)
    worker = runner.CycleWorker(p)
    client = FakeClient(lambda: slow.wait_started() + [], KeyboardInterrupt(), stop=stop)
    with pytest.raises(KeyboardInterrupt):  # cmd_run maps SIGTERM to KeyboardInterrupt too
        run(bot, p, client, stop, worker)
    assert worker.busy and worker._thread.daemon  # a stuck cycle cannot hold the exit
    slow.release.set()
    worker.join(5)
