from conftest import NOW, add_thread
from mailmind import runner
from mailmind.bot import Bot
from mailmind.config import Settings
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


def test_tick_runs_sync_triage_alerts_and_digest(conn, sender):
    add_thread(conn, "a", subject="Urgent", priority=5)
    order = []
    p = pipeline(
        conn,
        sender,
        sync=lambda c: order.append("sync") or SyncResult("incremental", 2, 1, 0),
        triage=lambda c: order.append("triage") or TriageRun(1, 0),
    )
    res = p.tick()
    assert order == ["sync", "triage"] and not res.failed
    assert "Alerts sent: 1" in res.summary() and "Digest sent" in res.summary()
    assert len(sender.sent) == 2  # alert + digest
    assert p.tick().summary().count("Digest sent") == 0  # not due again today


def test_errors_are_isolated_and_reported(conn, sender):
    add_thread(conn, "a", priority=5)

    def bad_sync(c):
        raise ConnectionError("offline")

    res = pipeline(conn, sender, sync=bad_sync).tick()
    assert res.failed and "sync failed: ConnectionError" in res.summary()
    assert "Triaged 1" in res.summary() and "Alerts sent: 1" in res.summary()


def test_without_telegram_alerts_and_digest_are_skipped(conn):
    res = pipeline(conn, None, chat=None).tick()
    assert not res.failed and "Telegram is not configured" in res.summary()


def test_backoff_grows_and_is_capped():
    assert runner.next_delay(600, 0) == 600
    assert runner.next_delay(600, 1) == 1200
    assert runner.next_delay(600, 10) == runner.MAX_BACKOFF_SECONDS
    assert runner.next_delay(7200, 3) == 7200


class FakeClient:
    """Scripted getUpdates: lists are returned, exceptions raised; then stop is signalled."""

    def __init__(self, *script, stop):
        self.script, self.stop, self.offsets = list(script), stop, []

    def get_updates(self, offset, timeout):
        self.offsets.append(offset)
        step = self.script.pop(0)
        if not self.script:
            self.stop.append(1)
        if isinstance(step, Exception):
            raise step
        return step


def test_run_loop_polls_handles_chat_and_survives_telegram_errors(conn, sender):
    stop, sleeps, cycles = [], [], []
    p = pipeline(conn, sender, sync=lambda c: cycles.append(1) or SyncResult("incremental"))
    bot = Bot(Settings(), conn, sender, "9", None, lambda: "s", clock=lambda: NOW)
    client = FakeClient(
        TelegramError("down", network=True),
        [{"update_id": 5, "message": {"chat": {"id": 9}, "text": "/help"}}],
        [],
        stop=stop,
    )
    runner.run_loop(
        bot,
        p,
        client,
        Settings(),
        sleep=sleeps.append,
        monotonic=lambda: 0.0,
        stop=lambda: bool(stop),
    )
    assert sleeps == [2]  # backoff after the network failure, loop kept going
    assert client.offsets == [None, None, 6]  # offset advanced past the handled update
    assert cycles == [1] * len(cycles) and len(cycles) >= 1
    assert any("/digest" in t for _, t in sender.sent)  # /help answered


def test_run_loop_keeps_going_when_cycle_fails(conn, sender):
    stop = []

    def boom(c):
        raise RuntimeError("x")

    p = pipeline(conn, sender, sync=boom, triage=boom)
    bot = Bot(Settings(), conn, sender, "9", None, lambda: "s", clock=lambda: NOW)
    client = FakeClient([], stop=stop)
    runner.run_loop(
        bot,
        p,
        client,
        Settings(),
        sleep=lambda s: None,
        monotonic=lambda: 0.0,
        stop=lambda: bool(stop),
    )
    assert client.offsets == [None]
