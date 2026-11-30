"""Power-event notifications (email / ntfy)."""
import time
from unittest import mock

import pytest
import yaml

from wolnut import cli, config, notify, status, web
from wolnut.client import create_client_config
from wolnut.config import NutConfig, WakeOnConfig, WolnutConfig
from wolnut.notify import Notification, NotificationsConfig, parse_notifications


# --- config ---------------------------------------------------------------

def test_parse_full():
    cfg = parse_notifications({
        "email": {"host": "smtp.example.com", "to": "a@x.com, b@x.com",
                  "username": "u", "password": "p", "from": "ups@x.com"},
        "ntfy": {"topic": "alerts", "server": "https://ntfy.example.com/", "token": "tk"},
    })
    assert cfg.email.to == ["a@x.com", "b@x.com"] and cfg.email.port == 587
    assert cfg.email.from_address == "ups@x.com"
    assert cfg.ntfy.server == "https://ntfy.example.com" and cfg.ntfy.topic == "alerts"


def test_parse_ssl_defaults_to_465():
    assert parse_notifications({"email": {"host": "h", "to": "a@x", "security": "ssl"}}).email.port == 465


@pytest.mark.parametrize("raw,error", [
    ({"email": {"to": "a@x"}}, "needs 'host'"),
    ({"email": {"host": "h"}}, "needs 'to'"),
    ({"email": {"host": "h", "to": "a@x", "security": "tls"}}, "security must be"),
    ({"email": {"host": "h", "to": "a@x", "pasword": "x"}}, "Unknown notifications.email"),
    ({"ntfy": {"server": "https://ntfy.sh"}}, "needs 'topic'"),
    ({"ntfy": {"topic": "t", "server": "ntfy.sh"}}, "must start with http"),
    ({"slack": {}}, "Unknown notifications setting"),
])
def test_parse_errors(raw, error):
    with pytest.raises(ValueError, match=error):
        parse_notifications(raw)


def test_bad_notifications_never_stop_monitoring(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "nut": {"ups": "ups@localhost"}, "status_file": str(tmp_path / "s.json"),
        "clients": [], "notifications": {"email": {"to": "a@x"}},
    }))
    cfg = config.load_config(str(path))
    assert cfg is not None and not cfg.notifications.enabled


# --- senders --------------------------------------------------------------

def test_ntfy_publishes_json_with_unicode_title():
    cfg = notify.NtfyConfig(topic="alerts", token="tk")
    with mock.patch.object(notify.requests, "post") as post:
        post.return_value.status_code = 200
        notify.send_ntfy(cfg, Notification("Power lost ⚡ (96%)", "msg", 4, ["zap"]))
    args, kwargs = post.call_args
    assert args[0] == "https://ntfy.sh"
    assert kwargs["json"] == {"topic": "alerts", "title": "Power lost ⚡ (96%)", "message": "msg",
                              "priority": 4, "tags": ["zap"]}
    assert kwargs["headers"]["Authorization"] == "Bearer tk"


def test_email_starttls_login_and_send():
    cfg = notify.EmailConfig(host="smtp.x", to=["a@x"], username="u", password="p")
    with mock.patch.object(notify.smtplib, "SMTP") as smtp:
        server = smtp.return_value.__enter__.return_value = smtp.return_value
        notify.send_email(cfg, Notification("Hello", "Body"))
    smtp.assert_called_once_with("smtp.x", 587, timeout=20)
    server.starttls.assert_called_once()
    server.login.assert_called_once_with("u", "p")
    msg = server.send_message.call_args.args[0]
    assert msg["Subject"] == "[wolnut] Hello" and msg["To"] == "a@x"


def test_notifier_retries_until_it_works(monkeypatch):
    monkeypatch.setattr(notify, "RETRY_DELAYS", (0.05, 0.05, 0.05))
    attempts = []

    def flaky(cfg, note):
        attempts.append(note.title)
        if len(attempts) < 3:
            raise ConnectionError("network down")

    monkeypatch.setattr(notify, "send_ntfy", flaky)
    n = notify.Notifier()
    n.configure(NotificationsConfig(ntfy=notify.NtfyConfig(topic="t")))
    n.notify("Power lost", "x")
    deadline = time.time() + 3
    while len(attempts) < 3 and time.time() < deadline:
        time.sleep(0.02)
    assert attempts == ["Power lost"] * 3


def test_notifier_disabled_sends_nothing(monkeypatch):
    sent = mock.Mock()
    monkeypatch.setattr(notify, "send_ntfy", sent)
    n = notify.Notifier()
    n.notify("x", "y")
    assert not sent.called


# --- events from the monitor loop -------------------------------------------

class _StopAfter:
    def __init__(self, n):
        self.remaining = n

    def is_set(self):
        return self.remaining <= 0

    def wait(self, timeout=None):
        self.remaining -= 1
        return self.is_set()


def test_outage_sends_the_expected_notifications(mocker, tmp_path):
    dell = create_client_config({"name": "dell", "type": "idrac", "host": "10.0.0.2",
                                 "ipmi_host": "10.0.0.3", "username": "u", "password": "p"})
    nas = create_client_config({"name": "nas", "host": "10.0.0.5", "mac": "aa:bb:cc:dd:ee:ff"})
    mocker.patch.object(type(dell), "send_power_on_signal", return_value=True)
    sent = mocker.patch.object(cli.notifier, "notify")
    mocker.patch.object(cli.notifier, "configure")

    cfg = WolnutConfig(nut=NutConfig(ups="u@h"), status_file=str(tmp_path / "s.json"),
                       wake_on=WakeOnConfig(0, 0, 600, 0), clients=[dell, nas])

    # startup read, then polls: 1 normal, 2-3 on battery (dell shuts down on 3),
    # 4+ power back (power-on sent), dell answers again on 6
    ups = iter(["OL", "OL", "OB", "OB", "OL", "OL", "OL", "OL"])
    dell_up = iter([True, True, False, False, False, True, True])
    mocker.patch("wolnut.cli.get_ups_status",
                 side_effect=lambda _n: {"ups.status": next(ups, "OL"), "battery.charge": "90"})
    mocker.patch("wolnut.cli.is_client_online",
                 side_effect=lambda h: next(dell_up, True) if h == "10.0.0.2" else False)
    mocker.patch.object(status, "reload_event", _StopAfter(7))

    cli.Monitor().run(cfg)

    titles = [c.args[0] for c in sent.call_args_list]
    assert titles == [
        "Power lost: UPS on battery (90%)",
        "dell shut down",
        "Power restored (90% battery)",
        "Powering on dell",
        "dell is back online",
        "All clients are back online",
    ]
    # nas was already off before the outage: never mentioned
    assert not any("nas" in t for t in titles)


def test_failed_power_on_reported_once(mocker, tmp_path):
    dell = create_client_config({"name": "dell", "type": "idrac", "host": "10.0.0.2",
                                 "ipmi_host": "10.0.0.3", "username": "u", "password": "p"})
    mocker.patch.object(type(dell), "send_power_on_signal", return_value=False)
    sent = mocker.patch.object(cli.notifier, "notify")
    mocker.patch.object(cli.notifier, "configure")
    cfg = WolnutConfig(nut=NutConfig(ups="u@h"), status_file=str(tmp_path / "s.json"),
                       wake_on=WakeOnConfig(0, 0, 600, 0), clients=[dell])
    ups = iter(["OL", "OB", "OB"])
    dell_up = iter([True, True, False])
    mocker.patch("wolnut.cli.get_ups_status",
                 side_effect=lambda _n: {"ups.status": next(ups, "OL"), "battery.charge": "90"})
    mocker.patch("wolnut.cli.is_client_online", side_effect=lambda h: next(dell_up, False))
    mocker.patch.object(status, "reload_event", _StopAfter(8))

    cli.Monitor().run(cfg)

    titles = [c.args[0] for c in sent.call_args_list]
    assert titles.count("Power-on failed for dell") == 1


# --- web UI ---------------------------------------------------------------

@pytest.fixture
def http(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "nut": {"ups": "ups@localhost"}, "clients": [],
        "notifications": {
            "email": {"host": "smtp.x", "to": "a@x", "username": "u", "password": "mail-secret"},
            "ntfy": {"topic": "t", "token": "ntfy-secret"},
        },
    }))
    config.set_active_config_path(str(path))
    yield web.app.test_client(), path
    config.set_active_config_path(None)


def test_notification_secrets_masked_and_kept(http):
    client, path = http
    body = client.get("/api/config").get_data(as_text=True)
    assert "mail-secret" not in body and "ntfy-secret" not in body
    cfg = client.get("/api/config").get_json()["config"]
    assert client.put("/api/config", json=cfg).status_code == 200
    saved = yaml.safe_load(path.read_text())["notifications"]
    assert saved["email"]["password"] == "mail-secret" and saved["ntfy"]["token"] == "ntfy-secret"


def test_saved_secret_not_redirected_to_new_server(http):
    client, path = http
    cfg = client.get("/api/config").get_json()["config"]
    cfg["notifications"]["email"]["host"] = "evil.example.com"
    r = client.put("/api/config", json=cfg)
    assert r.status_code == 400 and "Re-enter" in r.get_json()["error"]
    assert yaml.safe_load(path.read_text())["notifications"]["email"]["host"] == "smtp.x"


def test_saved_bmc_password_not_redirected(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({"nut": {"ups": "ups@localhost"}, "clients": [
        {"name": "dell", "type": "idrac", "host": "h", "ipmi_host": "10.0.0.3",
         "username": "root", "password": "bmc-secret"}]}))
    config.set_active_config_path(str(path))
    try:
        client = web.app.test_client()
        cfg = client.get("/api/config").get_json()["config"]
        cfg["clients"][0]["ipmi_host"] = "203.0.113.9"
        r = client.put("/api/config", json=cfg)
        assert r.status_code == 400 and "Re-enter its BMC password" in r.get_json()["error"]
    finally:
        config.set_active_config_path(None)


def test_send_test_endpoint(http, mocker):
    client, _ = http
    mocker.patch("wolnut.notify.send_ntfy")
    mocker.patch("wolnut.notify.send_email", side_effect=notify.smtplib.SMTPAuthenticationError(535, b"no"))
    cfg = client.get("/api/config").get_json()["config"]
    r = client.post("/api/test/notify", json={"notifications": cfg["notifications"]}).get_json()
    by_channel = {x["channel"]: x for x in r["results"]}
    assert by_channel["ntfy"]["ok"] is True
    assert by_channel["Email"]["ok"] is False and "username/password" in by_channel["Email"]["detail"]
    # the saved (masked) secrets were used for the test
    assert notify.send_ntfy.call_args.args[0].token == "ntfy-secret"


def test_send_test_refuses_saved_secret_for_other_server(http, mocker):
    client, _ = http
    send = mocker.patch("wolnut.notify.send_ntfy")
    cfg = client.get("/api/config").get_json()["config"]
    cfg["notifications"]["ntfy"]["server"] = "https://evil.example.com"
    r = client.post("/api/test/notify", json={"notifications": cfg["notifications"]})
    assert r.status_code == 400 and "Re-enter" in r.get_json()["error"]
    send.assert_not_called()
