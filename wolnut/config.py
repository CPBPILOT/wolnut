from dataclasses import dataclass, field
import copy
import logging
import os
import shutil

import yaml

from wolnut.client import (
    BaseClientConfig,
    ClientConfig,
    create_client_config,
)

logger = logging.getLogger("wolnut")

CLIENT_TYPES = ["wol", "idrac", "ilo", "ipmi"]
LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


@dataclass
class NutConfig:
    ups: str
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
    poll_interval: int = 10
    wake_on: WakeOnConfig = field(default_factory=WakeOnConfig)
    clients: list[ClientConfig] = field(default_factory=list)
    log_level: str = "INFO"
    # If WOLNUT restarts mid-outage, False keeps the saved list of clients that
    # were online before power was lost so they still get woken (see upstream #47/#54).
    reset_state_on_resume: bool = False


def get_config_path(path: str | None = None) -> str:
    """Resolve the config file path.

    Order: explicit arg, WOLNUT_CONFIG env var, /config/config.yaml when the
    /config directory exists (Docker volume), else ./config.yaml.
    """
    if path:
        return path
    env_path = os.environ.get("WOLNUT_CONFIG")
    if env_path:
        return env_path
    if os.path.isdir("/config"):
        return "/config/config.yaml"
    return "config.yaml"


def get_state_path(config_path: str | None = None) -> str:
    """Keep the state file next to the config so it survives container rebuilds."""
    directory = os.path.dirname(os.path.abspath(get_config_path(config_path)))
    return os.path.join(directory, "wolnut_state.json")


def load_raw_config(path: str | None = None) -> dict | None:
    """Return the raw config dict, or None if the file does not exist."""
    path = get_config_path(path)
    if not os.path.exists(path):
        return None
    with open(path, "r") as f:
        return yaml.safe_load(f) or {}


def save_raw_config(raw: dict, path: str | None = None) -> str:
    """Validate and write the raw config dict, keeping a .bak of the old file."""
    validate_config(raw)
    path = get_config_path(path)
    if os.path.exists(path):
        shutil.copy2(path, path + ".bak")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write("# Managed by the WOLNUT web UI. Manual edits are fine, but comments are not preserved.\n")
        yaml.safe_dump(raw, f, sort_keys=False, default_flow_style=False)
    os.replace(tmp, path)
    logger.info("Config saved to %s", path)
    return path


def parse_config(raw: dict) -> WolnutConfig:
    """Build a WolnutConfig from a raw dict. Raises ValueError if invalid."""
    validate_config(raw)
    raw = copy.deepcopy(raw)

    nut = NutConfig(**raw["nut"])
    wake_on = WakeOnConfig(**(raw.get("wake_on") or {}))

    clients: list[ClientConfig] = []
    for raw_client in raw["clients"]:
        try:
            client = create_client_config(raw_client)
            client.post_process()  # e.g. resolve mac: auto
            clients.append(client)
        except Exception as e:
            logger.error("Failed to load client %s: %s", raw_client.get("name", "?"), e)

    wolnut_config = WolnutConfig(
        nut=nut,
        poll_interval=int(raw.get("poll_interval", 10)),
        wake_on=wake_on,
        clients=clients,
        log_level=str(raw.get("log_level", "INFO")).upper(),
        reset_state_on_resume=raw.get("reset_state_on_resume", False),
    )

    logger.info("Config Imported Successfully")
    for client in wolnut_config.clients:
        logger.info(client.description())

    return wolnut_config


def load_config(path: str | None = None) -> WolnutConfig:
    """Load and parse the config file.

    Raises FileNotFoundError if it does not exist and ValueError if it is invalid.
    """
    path = get_config_path(path)
    raw = load_raw_config(path)
    if raw is None:
        raise FileNotFoundError(f"Config file not found at '{path}'")
    return parse_config(raw)


def _check_int(value, name: str, minimum: int):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"'{name}' must be a whole number >= {minimum}")


def validate_config(raw: dict):
    if not isinstance(raw, dict):
        raise ValueError("Config must be a mapping")

    if "clients" not in raw or not isinstance(raw["clients"], list):
        raise ValueError("Missing or invalid 'clients' list")

    if not isinstance(raw.get("nut"), dict) or not raw["nut"].get("ups"):
        raise ValueError("Missing required field: 'nut.ups'")

    if raw.get("log_level") and str(raw["log_level"]).upper() not in LOG_LEVELS:
        raise ValueError(f"Invalid log_level: {raw['log_level']}")

    if not isinstance(raw.get("reset_state_on_resume", False), bool):
        raise ValueError("'reset_state_on_resume' must be true or false")

    if "poll_interval" in raw:
        _check_int(raw["poll_interval"], "poll_interval", 1)

    for key, value in (raw.get("wake_on") or {}).items():
        if key not in WakeOnConfig.__dataclass_fields__:
            raise ValueError(f"Unknown wake_on setting: '{key}'")
        _check_int(value, f"wake_on.{key}", 0)

    names = set()
    for i, client in enumerate(raw["clients"]):
        if not isinstance(client, dict):
            raise ValueError(f"Client #{i + 1} must be a mapping")
        BaseClientConfig.validate_raw(client, i + 1)
        try:
            create_client_config(client)  # catches unknown/misspelled fields
        except TypeError as e:
            raise ValueError(f"Client '{client['name']}' has an invalid field: {e}") from None
        if client["name"] in names:
            raise ValueError(f"Duplicate client name: '{client['name']}'")
        names.add(client["name"])
