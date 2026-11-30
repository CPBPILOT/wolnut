"""The web UI's read-only BMC "Test login" check."""
import subprocess
from unittest import mock

import pytest
import requests
import yaml

from wolnut.client import probe


def _resp(status, payload=None):
    r = mock.Mock(status_code=status)
    r.json.return_value = payload or {}
    return r


@pytest.mark.parametrize("status,payload,ok,text", [
    (200, {"PowerState": "On"}, True, "power is ON"),
    (401, None, False, "Login failed"),
    (404, None, False, "not like an iDRAC"),
    (500, None, False, "HTTP 500"),
])
def test_redfish_responses(status, payload, ok, text):
    with mock.patch.object(probe.requests, "get", return_value=_resp(status, payload)):
        result_ok, message = probe.probe_bmc("idrac", "10.0.0.9", "root", "pw")
    assert result_ok is ok and text in message


def test_redfish_tls_error_suggests_unticking_verify():
    with mock.patch.object(probe.requests, "get",
                           side_effect=requests.exceptions.SSLError("bad cert")):
        ok, message = probe.probe_bmc("ilo", "10.0.0.9", "a", "b", verify_ssl=True)
    assert not ok and "Verify TLS certificate" in message


def _ipmitool(returncode, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


@pytest.mark.parametrize("result,ok,text", [
    (_ipmitool(0, "Chassis Power is off\n"), True, "power is OFF"),
    (_ipmitool(1, stderr="RAKP 2 message indicates an error : unauthorized name\n"
                         "Error: Unable to establish IPMI v2 / RMCP+ session"), False, "Login failed"),
    (_ipmitool(1, stderr="Error: Unable to establish IPMI v2 / RMCP+ session"), False, "IPMI over LAN"),
    (_ipmitool(1, stderr="Insufficient privilege level"), False, "Operator or Administrator"),
])
def test_ipmi_responses(result, ok, text):
    with mock.patch.object(probe.subprocess, "run", return_value=result) as run:
        result_ok, message = probe.probe_bmc("ipmi", "10.0.0.8", "admin", "s3cret")
    assert result_ok is ok and text in message
    args, kwargs = run.call_args
    assert "s3cret" not in args[0], "password must not be on the command line"
    assert kwargs["env"]["IPMI_PASSWORD"] == "s3cret"
    assert "power" in args[0] and "status" in args[0] and "on" not in args[0][-1:]


def test_ipmi_timeout():
    with mock.patch.object(probe.subprocess, "run",
                           side_effect=subprocess.TimeoutExpired("ipmitool", 20)):
        ok, message = probe.probe_bmc("ipmi", "10.0.0.8", "a", "b")
    assert not ok and "No answer" in message


# --- endpoint -------------------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({
        "nut": {"ups": "ups@localhost"},
        "clients": [{"name": "asus", "type": "ipmi", "host": "10.0.0.7",
                     "ipmi_host": "10.0.0.8", "username": "admin", "password": "saved-pw"}],
    }))
    from wolnut import config, web
    config.set_active_config_path(str(cfg))
    yield web.app.test_client()
    config.set_active_config_path(None)


def test_endpoint_uses_saved_password_for_same_bmc(client):
    with mock.patch("wolnut.web.probe_bmc", return_value=(True, "ok")) as p:
        r = client.post("/api/test/bmc", json={
            "type": "ipmi", "ipmi_host": "10.0.0.8", "username": "admin",
            "password": "********", "_orig_name": "asus"})
    assert r.status_code == 200
    assert p.call_args.args[3] == "saved-pw"


def test_endpoint_never_sends_saved_password_to_other_host(client):
    with mock.patch("wolnut.web.probe_bmc") as p:
        r = client.post("/api/test/bmc", json={
            "type": "ipmi", "ipmi_host": "203.0.113.5", "username": "admin",
            "password": "********", "_orig_name": "asus"})
    assert r.status_code == 400 and "Re-enter the password" in r.get_json()["error"]
    p.assert_not_called()


def test_endpoint_requires_json(client):
    r = client.post("/api/test/bmc", data="type=ipmi")
    assert r.status_code == 400
