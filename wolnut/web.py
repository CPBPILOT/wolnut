"""Web UI / JSON API for configuring and monitoring WOLNUT."""
import copy
import logging
import os
import re
import secrets

from flask import Flask, Response, jsonify, request, send_from_directory

from wolnut import status
from wolnut.client import create_client_config, flatten_power_block
from wolnut.client.probe import probe_bmc
from wolnut.config import (
    CLIENT_TYPES,
    LOG_LEVELS,
    get_config_path,
    load_raw_config,
    save_raw_config,
    validate_config_strict,
)
from wolnut.monitor import get_ups_status, is_client_online
from wolnut.notify import parse_notifications, send_test
from wolnut.utils import resolve_mac_from_host

logger = logging.getLogger("wolnut")

STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")
MASK = "********"
# (channel, key) of secrets inside `notifications:`
NOTIFY_SECRETS = [("email", "password"), ("ntfy", "token"), ("ntfy", "password")]
# what identifies where a channel's secret is sent
NOTIFY_DESTINATION = {"email": "host", "ntfy": "server"}  # stands in for a stored password; never sent to the browser
SAFE_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]*$")
SAFE_UPS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@:\-]*$")

app = Flask(__name__, static_folder=None)
WEB_PASSWORD = os.environ.get("WOLNUT_WEB_PASSWORD", "")


@app.before_request
def _require_auth():
    if not WEB_PASSWORD:
        return None
    auth = request.authorization
    if auth and auth.password and secrets.compare_digest(auth.password, WEB_PASSWORD):
        return None
    return Response("Authentication required", 401,
                    {"WWW-Authenticate": 'Basic realm="WOLNUT"'})


def _json_body() -> dict:
    # get_json() requires Content-Type: application/json, which browsers cannot
    # send cross-site without a CORS preflight, so this also blocks CSRF.
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


def _err(message: str, code: int = 400):
    return jsonify({"ok": False, "error": message}), code


def _masked(raw: dict) -> dict:
    raw = copy.deepcopy(raw)
    nut = raw.get("nut") or {}
    if nut.get("password"):
        nut["password"] = MASK
    clients = []
    for client in raw.get("clients") or []:
        client = flatten_power_block(client)  # `power:` layout -> flat, so nothing nested escapes masking
        client["_orig_name"] = client.get("name")
        if client.get("password"):
            client["password"] = MASK
        clients.append(client)
    raw["clients"] = clients
    for channel, key in NOTIFY_SECRETS:
        block = (raw.get("notifications") or {}).get(channel) or {}
        if block.get(key):
            block[key] = MASK
    return raw


def _unmask(new: dict, old: dict | None) -> dict:
    """
    Swap MASK placeholders back to the stored secrets.

    A stored secret is only reused if it would still go to the same place
    (same NUT server, BMC address, mail server or ntfy server). Otherwise
    saving could redirect a saved password to a different machine.
    """
    old = old or {}
    old_nut = old.get("nut") or {}
    old_clients = {c.get("name"): flatten_power_block(c)
                   for c in old.get("clients") or [] if isinstance(c, dict)}

    nut = new.get("nut") or {}
    if nut.get("password") == MASK:
        if _host_of(nut.get("ups")) != _host_of(old_nut.get("ups")):
            raise ValueError("The NUT server changed. Re-enter the NUT password.")
        nut["password"] = old_nut.get("password")

    for channel, key in NOTIFY_SECRETS:
        block = (new.get("notifications") or {}).get(channel) or {}
        if block.get(key) == MASK:
            old_block = (old.get("notifications") or {}).get(channel) or {}
            dest = NOTIFY_DESTINATION[channel]
            if (block.get(dest) or None) != (old_block.get(dest) or None):
                raise ValueError(f"The {channel} server changed. Re-enter the {channel} {key}.")
            block[key] = old_block.get(key)

    for client in new.get("clients") or []:
        orig = client.pop("_orig_name", None)
        if client.get("password") == MASK:
            saved = old_clients.get(orig) or {}
            if client.get("ipmi_host") != saved.get("ipmi_host"):
                raise ValueError(f"The BMC address of '{client.get('name')}' changed. "
                                 "Re-enter its BMC password.")
            client["password"] = saved.get("password")
    return new


def _host_of(ups: str | None) -> str:
    """'ups@host:port' -> 'host:port' (NUT's default host is localhost)."""
    return (ups or "").partition("@")[2] or "localhost"


def _clean(raw: dict) -> dict:
    """Drop empty optional values so the YAML stays tidy."""
    nut = raw.get("nut") or {}
    for key in ["username", "password"]:
        if not nut.get(key):
            nut.pop(key, None)
    notes = raw.get("notifications")
    if isinstance(notes, dict):
        for channel in list(notes):
            block = notes[channel]
            if isinstance(block, dict):
                for key in list(block):
                    if block[key] in (None, "", []):
                        block.pop(key)
            if not block or block == {"server": "https://ntfy.sh"}:
                notes.pop(channel)
        if not notes:
            raw.pop("notifications")
    for client in raw.get("clients") or []:
        for key in list(client):
            if client[key] in (None, "") and key != "name":
                client.pop(key)
        if client.get("type") in ("wol", None):
            for key in ["ipmi_host", "username", "password", "verify_ssl"]:
                client.pop(key, None)
        elif client.get("type") == "ipmi":
            client.pop("mac", None)
            client.pop("verify_ssl", None)
        else:
            client.pop("mac", None)
    return raw


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/api/status")
def api_status():
    return jsonify(status.snapshot())


@app.get("/api/logs")
def api_logs():
    after = request.args.get("after", default=0, type=int)
    return jsonify(status.log_buffer.since(after))


@app.get("/api/config")
def api_get_config():
    path = get_config_path()
    try:
        raw = load_raw_config(path)
    except Exception as e:
        return _err(f"Could not read {path}: {e}", 500)
    return jsonify({
        "path": path,
        "exists": raw is not None,
        "config": _masked(raw) if raw else None,
        "client_types": CLIENT_TYPES,
        "log_levels": LOG_LEVELS,
        "auth_enabled": bool(WEB_PASSWORD),
    })


@app.put("/api/config")
def api_put_config():
    try:
        new = _json_body()
        old = load_raw_config()
        new = _clean(_unmask(new, old))
        validate_config_strict(new)
        path = save_raw_config(new)
    except Exception as e:
        return _err(str(e))
    status.reload_event.set()
    return jsonify({"ok": True, "path": path})


@app.post("/api/validate")
def api_validate():
    try:
        new = _clean(_unmask(_json_body(), load_raw_config()))
        validate_config_strict(new)
    except Exception as e:
        return _err(str(e))
    return jsonify({"ok": True})


@app.post("/api/test/nut")
def api_test_nut():
    try:
        ups = str(_json_body().get("ups", "")).strip()
    except ValueError as e:
        return _err(str(e))
    if not SAFE_UPS.match(ups):
        return _err("Enter the UPS as <name>@<host>, e.g. ups@localhost")
    result = get_ups_status(ups)
    if not result:
        return _err(f"No response from '{ups}'. Check the name and that upsd allows this host.")
    return jsonify({
        "ok": True,
        "status": result.get("ups.status"),
        "battery": result.get("battery.charge"),
        "model": result.get("ups.model") or result.get("device.model"),
        "runtime": result.get("battery.runtime"),
    })


@app.post("/api/test/ping")
def api_test_ping():
    try:
        host = str(_json_body().get("host", "")).strip()
    except ValueError as e:
        return _err(str(e))
    if not SAFE_HOST.match(host):
        return _err("Invalid host")
    return jsonify({"ok": True, "online": is_client_online(host)})


@app.post("/api/test/mac")
def api_test_mac():
    try:
        host = str(_json_body().get("host", "")).strip()
    except ValueError as e:
        return _err(str(e))
    if not SAFE_HOST.match(host):
        return _err("Invalid host")
    mac = resolve_mac_from_host(host)
    if not mac:
        return _err(f"Could not find a MAC for {host}. It must be online and on the same subnet.")
    return jsonify({"ok": True, "mac": mac})


@app.post("/api/test/bmc")
def api_test_bmc():
    """Log in to a client's BMC and read (never change) its power state."""
    try:
        body = _json_body()
    except ValueError as e:
        return _err(str(e))
    kind = body.get("type")
    bmc = str(body.get("ipmi_host", "")).strip()
    username = str(body.get("username", "")).strip()
    password = body.get("password") or ""
    if kind not in ("idrac", "ilo", "ipmi"):
        return _err("Pick iDRAC, iLO or IPMI to test a BMC login")
    if not SAFE_HOST.match(bmc):
        return _err("Enter the BMC address")
    if not username:
        return _err("Enter the BMC username")
    if password == MASK:
        # Use the saved password, but only toward the BMC it was saved for,
        # so it can't be sent to some other address.
        saved = next((flatten_power_block(c) for c in (load_raw_config() or {}).get("clients", [])
                      if c.get("name") == body.get("_orig_name")), None) or {}
        if saved.get("ipmi_host") != bmc:
            return _err("The BMC address changed. Re-enter the password to test it.")
        password = saved.get("password") or ""
    if not password:
        return _err("Enter the BMC password")

    ok, message = probe_bmc(kind, bmc, username, password, bool(body.get("verify_ssl")))
    logger.info("BMC login test for %s (%s): %s", bmc, kind, message)
    if not ok:
        return _err(message)
    return jsonify({"ok": True, "message": message})


@app.post("/api/test/notify")
def api_test_notify():
    """Send a test message on each configured channel, using the form's settings."""
    try:
        notes = _json_body().get("notifications") or {}
        saved = (load_raw_config() or {}).get("notifications") or {}
        for channel, key in NOTIFY_SECRETS:
            block = notes.get(channel) or {}
            if block.get(key) == MASK:
                saved_block = saved.get(channel) or {}
                dest = NOTIFY_DESTINATION[channel]
                # Only send a saved secret to the server it was saved for.
                if (block.get(dest) or None) != (saved_block.get(dest) or None):
                    raise ValueError(f"The {channel} server changed. Re-enter the {key} to test it.")
                block[key] = saved_block.get(key)
        cfg = parse_notifications(_clean({"notifications": notes, "clients": []}).get("notifications"))
    except ValueError as e:
        return _err(str(e))
    if not cfg.enabled:
        return _err("Fill in email or ntfy settings first")
    results = send_test(cfg)
    for name, ok, detail in results:
        logger.info("Test notification by %s: %s", name, detail)
    return jsonify({"ok": all(ok for _, ok, _ in results),
                    "results": [{"channel": n, "ok": ok, "detail": d} for n, ok, d in results]})


@app.post("/api/wake")
def api_wake():
    """Manually send the power-on signal to a saved client."""
    try:
        name = _json_body().get("name")
        raw = load_raw_config() or {}
        raw_client = next((c for c in raw.get("clients", []) if c.get("name") == name), None)
        if raw_client is None:
            return _err(f"No saved client named '{name}'", 404)
        client = create_client_config(raw_client)
        client.post_process()
    except Exception as e:
        return _err(str(e))
    logger.info("Manual power-on requested from web UI for %s", name)
    if client.send_power_on_signal():
        return jsonify({"ok": True})
    return _err(f"Power-on signal to {name} failed. See the log for details.", 502)


def serve():
    host = os.environ.get("WOLNUT_WEB_HOST", "0.0.0.0")
    port = int(os.environ.get("WOLNUT_WEB_PORT", "8080"))
    if not WEB_PASSWORD:
        logger.warning("Web UI has no password. Set WOLNUT_WEB_PASSWORD to require one.")
    logger.info("Web UI listening on http://%s:%s", host, port)
    from waitress import serve as waitress_serve
    waitress_serve(app, host=host, port=port, threads=8, _quiet=True)
