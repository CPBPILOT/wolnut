import logging
import os
import shutil
import yaml

from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from wolnut.client import (
    BaseClientConfig,
    ClientConfig,
    create_client_config,
)
from wolnut.notify import NotificationsConfig, parse_notifications
from wolnut.state import DEFAULT_STATE_FILEPATH

logger = logging.getLogger("wolnut")

DEFAULT_CONFIG_FILEPATHS = ["/config/config.yaml", "./config.yaml"]
DEFAULT_LOG_LEVEL = "INFO"
CLIENT_TYPES = ["wol", "idrac", "ilo", "ipmi"]
LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

# The config file the running service uses; set by cli.main() so the web UI
# reads and writes the same file.
_active_config_path: str | None = None


@dataclass
class NutConfig:
    ups: str
    port: int = 3493
    timeout: int = 5
    username: str | None = None
    password: str | None = None


@dataclass
class WakeOnConfig:
    restore_delay_sec: int = 30
    min_battery_percent: int = 20
    client_timeout_sec: int = 360
    reattempt_delay: int = 30


@dataclass
class WolnutConfig:
    nut: NutConfig
    status_file: str
    poll_interval: int = 10
    wake_on: WakeOnConfig = field(default_factory=WakeOnConfig)
    clients: list[ClientConfig] = field(default_factory=list)
    log_level: str = "INFO"
    # If wolnut restarts mid-outage, False keeps the saved list of clients that
    # were online before power was lost, so they still get woken.
    reset_state_on_resume: bool = False
    notifications: NotificationsConfig = field(default_factory=NotificationsConfig)


def find_state_file(state_file: Optional[str] = None) -> str:
    """Find an existing state file or return a writable default path."""
    path = Path(state_file or DEFAULT_STATE_FILEPATH)
    if not state_file:
        logger.warning("No state file specified, using default: %s", path)

    # Ensure the parent directory exists
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.error("Could not create directory for state file '%s': %s", path, e)
        # Depending on desired behavior, you might want to exit or raise here.

    return str(path)


def load_config(
    config_path: str, status_path: str = None, verbose: bool = False
) -> Optional[WolnutConfig]:
    try:
        with open(config_path, "r") as f:
            raw = yaml.safe_load(f)
        validate_config(raw)
    except FileNotFoundError:
        logger.error("Config file not found at '%s'.", config_path)
        return None
    except Exception:
        logger.exception("Failed to load or parse config file: '%s'.\n", config_path)
        return None

    # LOGGING...
    nut = NutConfig(**raw["nut"])

    # get wake_on or use defaults
    wake_on = WakeOnConfig(**raw.get("wake_on", {}))

    # Determine status file path: CLI arg > config file > default
    final_status_path = status_path or raw.get("status_file")
    # find_state_file will handle None and also ensure the directory exists
    final_status_path = find_state_file(final_status_path)

    clients: list[ClientConfig] = []
    for raw_client in raw["clients"]:
        try:
            client = create_client_config(raw_client)
            client.post_process()  # e.g. resolve `mac: auto`
            clients.append(client)
        except ValueError as e:
            logger.error("Failed to load client %s: %s", raw_client.get("name", "?"), e)

    # A mistake here must never stop wolnut from waking clients:
    # log it and carry on without notifications.
    try:
        notifications = parse_notifications(raw.get("notifications"))
    except ValueError as e:
        logger.error("Notifications disabled, invalid settings: %s", e)
        notifications = NotificationsConfig()

    wolnut_config = WolnutConfig(
        nut=nut,
        poll_interval=raw.get("poll_interval", 10),
        wake_on=wake_on,
        clients=clients,
        log_level=raw.get("log_level", DEFAULT_LOG_LEVEL).upper(),
        status_file=final_status_path,
        reset_state_on_resume=raw.get("reset_state_on_resume", False),
        notifications=notifications,
    )
    logger.info("Config Imported Successfully")
    for client in wolnut_config.clients:
        logger.info(client.description())

    return wolnut_config


def validate_config(raw: dict):
    if "clients" not in raw or not isinstance(raw["clients"], list):
        raise ValueError("Missing or invalid 'clients' list")

    if "nut" not in raw or "ups" not in raw["nut"]:
        raise ValueError("Missing required field: 'nut.ups'")

    if "status_file" not in raw:
        logger.warning("No 'status_file' specified in config, using default.")

    for i, client in enumerate(raw["clients"]):
        BaseClientConfig.validate_raw(client, i)


def validate_config_strict(raw: dict):
    """
    validate_config() plus the checks the web UI applies before saving:
    types and ranges of the numeric settings, unknown or misspelled keys,
    and duplicate client names.
    """
    if not isinstance(raw, dict):
        raise ValueError("Config must be a mapping")
    if not isinstance(raw.get("nut"), dict) or not raw["nut"].get("ups"):
        raise ValueError("Missing required field: 'nut.ups'")
    validate_config(raw)

    if raw.get("log_level") and str(raw["log_level"]).upper() not in LOG_LEVELS:
        raise ValueError(f"Invalid log_level: {raw['log_level']}")
    if not isinstance(raw.get("reset_state_on_resume", False), bool):
        raise ValueError("'reset_state_on_resume' must be true or false")
    if "poll_interval" in raw:
        _check_int(raw["poll_interval"], "poll_interval", 1)
    for key in ("port", "timeout"):
        if key in raw["nut"]:
            _check_int(raw["nut"][key], f"nut.{key}", 1)
    for key, value in (raw.get("wake_on") or {}).items():
        if key not in WakeOnConfig.__dataclass_fields__:
            raise ValueError(f"Unknown wake_on setting: '{key}'")
        _check_int(value, f"wake_on.{key}", 0)

    parse_notifications(raw.get("notifications"))

    names = set()
    for client in raw["clients"]:
        try:
            create_client_config(client)  # catches unknown/misspelled fields
        except TypeError as e:
            raise ValueError(f"Client '{client['name']}' has an invalid field: {e}") from None
        if client["name"] in names:
            raise ValueError(f"Duplicate client name: '{client['name']}'")
        names.add(client["name"])


def _check_int(value, name: str, minimum: int):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"'{name}' must be a whole number >= {minimum}")


# --- web UI helpers -------------------------------------------------------

def set_active_config_path(path: str | None):
    global _active_config_path
    _active_config_path = path


def get_config_path() -> str:
    """The config file in use, or where a new one should be created."""
    if _active_config_path:
        return _active_config_path
    for path in DEFAULT_CONFIG_FILEPATHS:
        if os.path.exists(path):
            return path
    return DEFAULT_CONFIG_FILEPATHS[0]


def load_raw_config(path: str | None = None) -> dict | None:
    """The config file as a dict, or None if it does not exist yet."""
    path = path or get_config_path()
    if not os.path.exists(path):
        return None
    with open(path, "r") as f:
        return yaml.safe_load(f) or {}


def save_raw_config(raw: dict, path: str | None = None) -> str:
    """Validate and atomically write the config, keeping a .bak of the old one."""
    validate_config_strict(raw)
    path = path or get_config_path()
    if os.path.exists(path):
        shutil.copy2(path, path + ".bak")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write("# Managed by the wolnut web UI. Manual edits are fine, but comments are not preserved.\n")
        yaml.safe_dump(raw, f, sort_keys=False, default_flow_style=False)
    os.replace(tmp, path)
    logger.info("Config saved to %s", path)
    return path
