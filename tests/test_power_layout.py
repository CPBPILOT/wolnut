"""Client config layouts, legacy names, and the power-on call path."""
import pytest

from wolnut import cli, status
from wolnut.client import (
    IdracClientConfig,
    IpmiClientConfig,
    WolClientConfig,
    create_client_config,
)
from wolnut.config import NutConfig, WakeOnConfig, WolnutConfig, validate_config


IDRAC_FLAT = {
    "name": "Dell",
    "type": "idrac",
    "host": "10.0.0.2",
    "ipmi_host": "10.0.0.3",
    "username": "root",
    "password": "calvin",
    "verify_ssl": False,
}


def test_power_block_equals_flat_layout():
    nested = {
        "name": "Dell",
        "host": "10.0.0.2",
        "power": {k: v for k, v in IDRAC_FLAT.items() if k not in ("name", "host")},
    }
    assert create_client_config(nested) == create_client_config(IDRAC_FLAT)
    assert isinstance(create_client_config(nested), IdracClientConfig)


def test_power_block_wol_defaults():
    client = create_client_config(
        {"name": "NAS", "host": "10.0.0.5", "power": {"mac": "aa:bb:cc:dd:ee:ff"}}
    )
    assert isinstance(client, WolClientConfig)


def test_power_block_rejects_duplicate_keys():
    raw = {"name": "x", "host": "h", "mac": "aa:bb:cc:dd:ee:ff",
           "power": {"type": "wol", "mac": "aa:bb:cc:dd:ee:00"}}
    with pytest.raises(ValueError, match="both under 'power' and at the top level"):
        validate_config({"nut": {"ups": "u"}, "clients": [raw]})


def test_power_block_validation_reports_missing_fields():
    raw = {"name": "Dell", "host": "h", "power": {"type": "idrac", "ipmi_host": "b"}}
    with pytest.raises(ValueError, match="Client 'Dell' is missing required field: 'username'"):
        validate_config({"nut": {"ups": "u"}, "clients": [raw]})


def test_legacy_sm_ipmi_type_still_accepted():
    raw = dict(IDRAC_FLAT, type="sm_ipmi")
    raw.pop("verify_ssl")
    validate_config({"nut": {"ups": "u"}, "clients": [raw]})
    assert isinstance(create_client_config(raw), IpmiClientConfig)


def test_invalid_mac_rejected():
    with pytest.raises(ValueError, match="invalid MAC address format"):
        validate_config({"nut": {"ups": "u"}, "clients": [
            {"name": "c", "host": "h", "type": "wol", "mac": "zz"}]})


def test_wol_broadcasts(mocker):
    send = mocker.patch("wolnut.client.send_wol_packet", return_value=True)
    WolClientConfig(name="n", host="10.0.0.9", mac="aa:bb:cc:dd:ee:ff").send_power_on_signal()
    send.assert_called_once_with("aa:bb:cc:dd:ee:ff")


class _StopAfter:
    """Stands in for status.reload_event so the monitor loop runs `n` polls."""

    def __init__(self, n):
        self.remaining = n

    def is_set(self):
        return self.remaining <= 0

    def wait(self, timeout=None):
        self.remaining -= 1
        return self.is_set()


def test_outage_powers_on_bmc_client(mocker, tmp_path):
    """A full outage through the monitor loop must call send_power_on_signal."""
    client = create_client_config(IDRAC_FLAT)
    power_on = mocker.patch.object(IdracClientConfig, "send_power_on_signal", return_value=True)

    config = WolnutConfig(
        nut=NutConfig(ups="ups@localhost"),
        status_file=str(tmp_path / "state.json"),
        poll_interval=1,
        wake_on=WakeOnConfig(restore_delay_sec=0, min_battery_percent=0,
                             client_timeout_sec=600, reattempt_delay=0),
        clients=[client],
    )

    # online -> UPS on battery -> server shuts down -> power back
    ups = iter(["OL", "OL", "OB", "OB", "OL", "OL", "OL"])
    online = iter([True, True, False, False, False])
    mocker.patch("wolnut.cli.get_ups_status",
                 side_effect=lambda _n: {"ups.status": next(ups, "OL"), "battery.charge": "90"})
    mocker.patch("wolnut.cli.is_client_online", side_effect=lambda _h: next(online, False))
    mocker.patch.object(status, "reload_event", _StopAfter(6))

    cli.Monitor().run(config)

    power_on.assert_called()
