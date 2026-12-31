"""Telegram "Got it" alarm: button only on actionable alerts, repeats, ack via getUpdates / webhook."""
import json

import pytest
from fastapi.testclient import TestClient

from app import alarm as alarm_mod
from app.alerts import AlertRouter, TelegramSender
from app.config import Settings
from app.main import create_app
from app.market_data import TwelveDataClient
from app.notifier import Notifier
from app.state import StateStore
from app.strategy import MIN_MS
from tests.helpers import bar, make_daily, make_short_setup
from tests.test_api import FakeClient, FakeSession
from tests.test_twelvedata import SetupTD

LINE = "\u2014" * 16


class TGResp:
    def __init__(self, data, status=200):
        self._d = data
        self.status_code = status

    def json(self):
        return self._d


class FakeTG:
    """Fake Telegram Bot API. Records every call as (method, payload)."""

    def __init__(self):
        self.calls = []
        self.next_id = 100
        self.updates = []          # pending updates returned by getUpdates
        self.fail_methods = set()  # methods that raise (network error)
        self.error_methods = set() # methods that return ok=false

    def _handle(self, method, payload):
        self.calls.append((method, dict(payload or {})))
        if method in self.fail_methods:
            raise ConnectionError("telegram down")
        if method in self.error_methods:
            return TGResp({"ok": False, "description": "Bad Request"}, 400)
        if method == "sendMessage":
            self.next_id += 1
            return TGResp({"ok": True, "result": {"message_id": self.next_id}})
        if method == "getUpdates":
            off = (payload or {}).get("offset")
            ups = [u for u in self.updates if off is None or u["update_id"] >= int(off)]
            return TGResp({"ok": True, "result": ups})
        return TGResp({"ok": True, "result": True})

    def post(self, url, json=None, timeout=None, **kw):
        return self._handle(url.rsplit("/", 1)[-1], json)

    def get(self, url, params=None, timeout=None, **kw):
        return self._handle(url.rsplit("/", 1)[-1], params)

    def of(self, method):
        return [p for m, p in self.calls if m == method]

    def methods(self):
        return [m for m, _ in self.calls]


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def build(tmp_path, tg=None, setup=None, **overrides):
    m1, h1, h4 = setup or make_short_setup()
    env = {"STATE_FILE": str(tmp_path / "state.json"), "NTFY_TOPIC": "unit-test-topic",
           "TELEGRAM_BOT_TOKEN": "TOKEN", "TELEGRAM_CHAT_ID": "42", "RANGE_NOTIFY_REGIME": "false"}
    env.update(overrides)
    settings = Settings.from_env(env)
    client = FakeClient(m1, h1, h4, make_daily("DOWN"))
    ntfy_sess = FakeSession()
    tg = tg or FakeTG()
    notifier = AlertRouter(Notifier(settings.ntfy_base_url, settings.ntfy_topic, settings.dry_run, session=ntfy_sess),
                           TelegramSender("TOKEN", "42", session=tg), settings.alert_channels, settings.dry_run)
    store = StateStore(settings.state_file, settings.account_balance)
    app = create_app(settings, client=client, notifier=notifier, store=store)
    return TestClient(app), client, ntfy_sess, tg, store, app


def use_clock(monkeypatch, clock):
    monkeypatch.setattr("app.scanner.now_ms", clock)
    monkeypatch.setattr("app.alarm.now_ms", clock)


def start_clock(client, monkeypatch, offset_ms=2000):
    clock = Clock(client.m1[-1]["t"] + MIN_MS + offset_ms)
    use_clock(monkeypatch, clock)
    return clock


def tg_sends(tg):
    return tg.of("sendMessage")


def button_id(payload):
    kb = payload.get("reply_markup") or {}
    rows = kb.get("inline_keyboard") or []
    if not rows:
        return None
    return rows[0][0]


def tap(tg, alert_id, update_id=500, chat=42):
    tg.updates.append({"update_id": update_id, "callback_query": {
        "id": "cq%d" % update_id, "data": "gotit:" + alert_id, "message": {"chat": {"id": chat}}}})


def append(client, o, h, l, c):
    t_next = client.m1[-1]["t"] + MIN_MS
    client.m1.append(bar(t_next, o, h, l, c))


# ------------------------------------------------------------------ buttons
def test_new_trade_alert_has_got_it_button_and_starts_alarm(tmp_path, monkeypatch):
    tc, client, ntfy, tg, store, app = build(tmp_path)
    start_clock(client, monkeypatch)
    j = tc.get("/scan").json()
    assert j["signal_fired"] is True
    sends = tg_sends(tg)
    assert len(sends) == 1
    btn = button_id(sends[0])
    assert btn["text"] == "\u2705 Got it" and btn["callback_data"].startswith("gotit:")
    a = store.state["alarm"]
    assert a["status"] == "active" and a["kind"] == "new_trade"
    assert btn["callback_data"] == "gotit:" + a["alert_id"]
    assert a["original_message_id"] == 101
    assert len(ntfy.posts) == 1  # ntfy backup unchanged, once
    h = tc.get("/health").json()["alarm"]
    assert h["active"] is True and h["repeats_so_far"] == 0 and h["acknowledged"] is False


def test_normal_close_has_no_button_and_stops_alarm(tmp_path, monkeypatch):
    tc, client, ntfy, tg, store, app = build(tmp_path)
    clock = start_clock(client, monkeypatch)
    tc.get("/scan")
    tr = store.state["active_trade"]
    append(client, tr["entry"], tr["initial_sl"] + 0.5, tr["entry"] - 1, tr["initial_sl"])
    clock.t += 120_000
    tc.get("/scan")
    assert store.state["last_closed_trade"]["result"] == "SL"
    sends = tg_sends(tg)
    close = sends[-1]
    assert "CLOSED" in close["text"] and "reply_markup" not in close
    assert store.state["alarm"]["status"] == "trade_closed"
    assert tc.get("/health").json()["alarm"]["active"] is False
    # no reminders afterwards
    n = len(tg_sends(tg))
    clock.t += 120_000
    tc.get("/scan")
    assert len(tg_sends(tg)) == n


def test_alarm_disabled_sends_without_button(tmp_path, monkeypatch):
    tc, client, ntfy, tg, store, app = build(tmp_path, ALARM_ENABLED="false")
    start_clock(client, monkeypatch)
    tc.get("/scan")
    assert "reply_markup" not in tg_sends(tg)[0]
    assert store.state.get("alarm") is None


# ------------------------------------------------------------------ repeats
def test_repeat_timing_and_reminder_text(tmp_path, monkeypatch):
    tc, client, ntfy, tg, store, app = build(tmp_path)
    clock = start_clock(client, monkeypatch)
    tc.get("/scan")
    original = tg_sends(tg)[0]["text"]
    clock.t += 30_000
    tc.get("/scan")
    assert len(tg_sends(tg)) == 1  # too soon
    clock.t += 30_000
    tc.get("/scan")
    sends = tg_sends(tg)
    assert len(sends) == 2
    rem = sends[1]
    lines = rem["text"].split("\n")
    assert lines[0] == LINE
    assert lines[1].startswith("\U0001F514 Reminder 1 \u00b7 \U0001F534 <b>SELL")
    assert lines[2:] == original.split("\n")[2:]
    assert button_id(rem)["callback_data"] == button_id(sends[0])["callback_data"]
    assert not rem.get("disable_notification")
    assert len(ntfy.posts) == 1  # ntfy never repeats
    assert store.state["alarm"]["repeat_count"] == 1


def test_each_reminder_deletes_previous_reminder_keeps_original(tmp_path, monkeypatch):
    tc, client, ntfy, tg, store, app = build(tmp_path)
    clock = start_clock(client, monkeypatch)
    tc.get("/scan")
    for _ in range(3):
        clock.t += 60_000
        tc.get("/scan")
    sends = tg_sends(tg)
    assert len(sends) == 4
    assert "Reminder 3" in sends[3]["text"]
    deleted = [p["message_id"] for p in tg.of("deleteMessage")]
    # reminder 1 (102) deleted when reminder 2 arrived, reminder 2 (103) when reminder 3 arrived
    assert deleted == [102, 103]
    assert 101 not in deleted
    assert store.state["alarm"]["reminder_message_id"] == 104


def test_stops_repeating_after_max_minutes(tmp_path, monkeypatch):
    tc, client, ntfy, tg, store, app = build(tmp_path, ALARM_MAX_MINUTES="5")
    clock = start_clock(client, monkeypatch)
    tc.get("/scan")
    for _ in range(10):
        clock.t += 60_000
        tc.get("/scan")
    sends = tg_sends(tg)
    assert len(sends) == 1 + 4  # reminders at 1,2,3,4 min; none at/after 5 min
    assert store.state["alarm"]["status"] == "expired"


# ------------------------------------------------------------------ acknowledgement
def test_ack_via_get_updates(tmp_path, monkeypatch):
    tc, client, ntfy, tg, store, app = build(tmp_path)
    clock = start_clock(client, monkeypatch)
    tc.get("/scan")
    clock.t += 60_000
    tc.get("/scan")  # reminder 1 (message 102)
    aid = store.state["alarm"]["alert_id"]
    tap(tg, aid, update_id=700)
    clock.t += 60_000
    tc.get("/scan")
    polls = tg.of("getUpdates")
    assert polls[-1]["allowed_updates"] == json.dumps(["callback_query"])
    assert store.state["tg_offset"] == 701
    ans = tg.of("answerCallbackQuery")
    assert ans and ans[-1]["text"] == "Got it \u2705"
    assert 102 in [p["message_id"] for p in tg.of("deleteMessage")]  # outstanding reminder removed
    edit = tg.of("editMessageText")[-1]
    assert edit["message_id"] == 101
    assert "\u2705 Acknowledged <b>" in edit["text"] and "IST</b>" in edit["text"]
    assert edit["reply_markup"] == {"inline_keyboard": []}
    a = store.state["alarm"]
    assert a["acknowledged"] is True and a["status"] == "acknowledged"
    h = tc.get("/health").json()["alarm"]
    assert h["active"] is False and h["acknowledged"] is True
    # next poll uses the advanced offset, and no more reminders
    n = len(tg_sends(tg))
    clock.t += 60_000
    tc.get("/scan")
    assert tg.of("getUpdates")[-1]["offset"] == 701
    assert len(tg_sends(tg)) == n


def test_ack_line_goes_before_closing_dashed_line(tmp_path, monkeypatch):
    text = "\u23f3 <b>72H LIMIT \u2014 CLOSE Trade 1 of 12-12-26</b>\nExit: <b>1.00</b>\n" + LINE
    out = alarm_mod.acknowledged_text(text, 0)
    lines = out.split("\n")
    assert lines[-1] == LINE and lines[-2].startswith("\u2705 Acknowledged")


def test_ack_via_webhook_with_secret(tmp_path, monkeypatch):
    tc, client, ntfy, tg, store, app = build(tmp_path, TELEGRAM_WEBHOOK_SECRET="s3cret",
                                             TELEGRAM_WEBHOOK_MODE="true")
    clock = start_clock(client, monkeypatch)
    tc.get("/scan")
    aid = store.state["alarm"]["alert_id"]
    body = {"update_id": 9, "callback_query": {"id": "cq9", "data": "gotit:" + aid,
                                               "message": {"chat": {"id": 42}}}}
    assert tc.post("/telegram-webhook", json=body).status_code == 403
    assert tc.post("/telegram-webhook", json=body,
                   headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"}).status_code == 403
    assert store.state["alarm"]["acknowledged"] is False
    r = tc.post("/telegram-webhook", json=body, headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"})
    assert r.status_code == 200 and r.json()["status"] == "acknowledged"
    assert store.state["alarm"]["acknowledged"] is True
    assert tg.of("answerCallbackQuery")[-1]["text"] == "Got it \u2705"
    assert tg.of("editMessageText")[-1]["message_id"] == 101
    # webhook mode: scans do not poll getUpdates
    assert tg.of("getUpdates") == []


def test_webhook_disabled_without_secret(tmp_path):
    tc, *_ = build(tmp_path)
    assert tc.post("/telegram-webhook", json={}).status_code == 403


# ------------------------------------------------------------------ superseding / closing
def test_move_sl_supersedes_unacknowledged_new_trade(tmp_path, monkeypatch):
    tc, client, ntfy, tg, store, app = build(tmp_path)
    clock = start_clock(client, monkeypatch)
    tc.get("/scan")
    first = store.state["alarm"]["alert_id"]
    tr = store.state["active_trade"]
    entry, risk = tr["entry"], tr["risk"]
    append(client, entry - 3.0 * risk, entry - 3.0 * risk, entry - 4.5 * risk, entry - 4.4 * risk)
    clock.t += 120_000
    tc.get("/scan")
    a = store.state["alarm"]
    assert a["kind"] == "move_sl" and a["alert_id"] != first and a["status"] == "active"
    move = tg_sends(tg)[-1]
    assert "MOVE SL" in move["text"] and button_id(move) is not None
    # old original lost its button
    assert 101 in [p["message_id"] for p in tg.of("editMessageReplyMarkup")]
    # tapping the old button does nothing to the new alarm
    tap(tg, first, update_id=800)
    clock.t += 60_000
    tc.get("/scan")
    assert store.state["alarm"]["acknowledged"] is False
    assert "Reminder" in tg_sends(tg)[-1]["text"] and "MOVE SL" in tg_sends(tg)[-1]["text"]


def test_72h_close_is_actionable_and_replaces_alarm(tmp_path, monkeypatch):
    tc, client, ntfy, tg, store, app = build(tmp_path)
    clock = start_clock(client, monkeypatch)
    tc.get("/scan")
    tr = store.state["active_trade"]
    e = tr["entry"]
    for _ in range(1080):
        append(client, e, e + 0.3, e - 0.3, e + 0.1)
    for _ in range(10):
        clock.t += 120_000
        tc.get("/scan")
        if store.state["active_trade"] is None:
            break
    assert store.state["last_closed_trade"]["result"] == "DEAD"
    last = tg_sends(tg)[-1]
    assert "DEAD TRADE" in last["text"] and button_id(last) is not None
    a = store.state["alarm"]
    assert a["kind"] == "close_dead" and a["status"] == "active"


# ------------------------------------------------------------------ credits, errors, persistence
def test_ack_only_scans_use_no_twelve_data_credits(tmp_path, monkeypatch):
    fake = SetupTD()
    tg = FakeTG()
    env = {"STATE_FILE": str(tmp_path / "state.json"), "NTFY_TOPIC": "unit-test-topic",
           "DATA_FEED": "twelvedata", "TWELVEDATA_API_KEY": "k",
           "TELEGRAM_BOT_TOKEN": "TOKEN", "TELEGRAM_CHAT_ID": "42", "RANGE_NOTIFY_REGIME": "false"}
    settings = Settings.from_env(env)
    client = TwelveDataClient(settings.twelvedata_api_key, settings.twelvedata_symbol, session=fake)
    notifier = AlertRouter(Notifier(settings.ntfy_base_url, settings.ntfy_topic, False, session=FakeSession()),
                           TelegramSender("TOKEN", "42", session=tg), settings.alert_channels, False)
    store = StateStore(settings.state_file, settings.account_balance)
    tc = TestClient(create_app(settings, client=client, notifier=notifier, store=store))
    clock = Clock(fake.data["1min"][-1]["t"] + MIN_MS + 2000)
    use_clock(monkeypatch, clock)
    assert tc.get("/scan").json()["signal_fired"] is True
    calls = len(fake.calls)
    assert calls > 0
    aid = store.state["alarm"]["alert_id"]
    clock.t += 60_000
    j = tc.get("/scan").json()
    assert j["status"] == "throttled"
    assert len(fake.calls) == calls
    assert len(tg_sends(tg)) == 2  # reminder went out on the throttled scan
    tap(tg, aid, update_id=11)
    clock.t += 10_000
    j = tc.get("/scan").json()
    assert j["status"] == "throttled"
    assert len(fake.calls) == calls
    assert store.state["alarm"]["acknowledged"] is True


def test_weekend_scan_still_handles_alarm(tmp_path, monkeypatch):
    tc, client, ntfy, tg, store, app = build(tmp_path)
    clock = start_clock(client, monkeypatch)
    tc.get("/telegram-test-alarm")
    assert store.state["alarm"]["kind"] == "test"
    # Saturday
    from datetime import datetime, timezone
    sat = int(datetime(2026, 12, 12, 10, tzinfo=timezone.utc).timestamp() * 1000)
    clock.t = sat
    store.state["alarm"]["first_sent_ms"] = sat - 60_000
    store.state["alarm"]["last_sent_ms"] = sat - 60_000
    tc.get("/scan")
    assert len(tg_sends(tg)) == 2


def test_telegram_errors_never_break_scanning(tmp_path, monkeypatch):
    tg = FakeTG()
    tg.fail_methods = {"getUpdates", "deleteMessage", "editMessageText", "answerCallbackQuery"}
    tc, client, ntfy, tg, store, app = build(tmp_path, tg=tg)
    clock = start_clock(client, monkeypatch)
    r = tc.get("/scan")
    assert r.status_code == 200 and r.json()["signal_fired"] is True
    aid = store.state["alarm"]["alert_id"]
    tap(tg, aid)
    clock.t += 60_000
    assert tc.get("/scan").status_code == 200
    assert len(tg_sends(tg)) == 2  # reminder still sent
    tg.error_methods = {"sendMessage"}
    clock.t += 60_000
    assert tc.get("/scan").status_code == 200
    assert store.state["alarm"]["repeat_count"] == 1  # failed reminder not counted


def test_alarm_survives_restart_and_bad_state(tmp_path, monkeypatch):
    tc, client, ntfy, tg, store, app = build(tmp_path)
    clock = start_clock(client, monkeypatch)
    tc.get("/scan")
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["alarm"]["status"] == "active"
    # restart
    settings = app.state.settings
    store2 = StateStore(settings.state_file, settings.account_balance)
    app2 = create_app(settings, client=client, notifier=app.state.notifier, store=store2)
    tc2 = TestClient(app2)
    clock.t += 60_000
    tc2.get("/scan")
    assert store2.state["alarm"]["repeat_count"] == 1
    # corrupt alarm value: no crash
    store2.state["alarm"] = "garbage"
    clock.t += 60_000
    assert tc2.get("/scan").status_code == 200
    assert tc2.get("/health").status_code == 200


def test_alarm_stop_endpoint(tmp_path, monkeypatch):
    tc, client, ntfy, tg, store, app = build(tmp_path)
    clock = start_clock(client, monkeypatch)
    assert tc.get("/alarm-stop").json()["status"] == "no_active_alarm"
    tc.get("/telegram-test-alarm")
    assert len(ntfy.posts) == 0  # test alarm is Telegram only
    assert button_id(tg_sends(tg)[0]) is not None
    assert tc.get("/alarm-stop").json()["status"] == "stopped"
    assert store.state["alarm"]["status"] == "stopped"
    clock.t += 60_000
    tc.get("/scan")
    assert not any("Reminder" in p["text"] for p in tg_sends(tg))  # stopped alarm never repeats


def test_chat_id_helper_requests_messages_without_offset(tmp_path):
    tc, client, ntfy, tg, store, app = build(tmp_path)
    store.state["tg_offset"] = 50
    r = tc.get("/telegram-chat-id").json()
    assert r["status"] == "ok"
    p = tg.of("getUpdates")[-1]
    assert "offset" not in p
    assert "message" in json.loads(p["allowed_updates"])
    assert store.state["tg_offset"] == 50
