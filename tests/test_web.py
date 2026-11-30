"""Web UI config round-trip: secrets stay on the server, nothing is lost on save."""
import json

import pytest
import yaml

from wolnut import config, web

SECRET = "idrac-secret-pw"


@pytest.fixture
def cfg_file(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump({
        "status_file": "/config/custom_state.json",
        "nut": {"ups": "ups@localhost", "port": 3494, "timeout": 7,
                "username": "mon", "password": "nut-pw"},
        "clients": [
            {"name": "dell", "host": "10.0.0.2",
             "power": {"type": "idrac", "ipmi_host": "10.0.0.3",
                       "username": "root", "password": SECRET}},
            {"name": "nas", "host": "10.0.0.5", "mac": "aa:bb:cc:dd:ee:ff"},
        ],
    }))
    config.set_active_config_path(str(path))
    yield path
    config.set_active_config_path(None)


@pytest.fixture
def http():
    return web.app.test_client()


def test_get_config_never_returns_passwords(cfg_file, http):
    body = http.get("/api/config").get_data(as_text=True)
    assert SECRET not in body and "nut-pw" not in body
    dell = json.loads(body)["config"]["clients"][0]
    assert dell["password"] == web.MASK and dell["type"] == "idrac"


def test_round_trip_keeps_passwords_and_unshown_settings(cfg_file, http):
    cfg = http.get("/api/config").get_json()["config"]
    # what the page sends back: base settings kept, clients from the form
    r = http.put("/api/config", json=cfg)
    assert r.status_code == 200, r.get_json()

    saved = yaml.safe_load(cfg_file.read_text())
    assert saved["status_file"] == "/config/custom_state.json"
    assert saved["nut"]["port"] == 3494 and saved["nut"]["timeout"] == 7
    assert saved["nut"]["password"] == "nut-pw"
    dell = saved["clients"][0]
    assert dell["password"] == SECRET and dell["ipmi_host"] == "10.0.0.3"
    assert (cfg_file.parent / "config.yaml.bak").exists()


def test_rejects_bad_values(cfg_file, http):
    cfg = http.get("/api/config").get_json()["config"]
    cfg["poll_interval"] = 0
    r = http.put("/api/config", json=cfg)
    assert r.status_code == 400 and "poll_interval" in r.get_json()["error"]
