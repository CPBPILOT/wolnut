"""
WOLNUT restarting during or after a power outage (upstream issues #47 / #54).

If WOLNUT's own host loses power, the saved state file is the only record of
which clients were online before the outage. Those clients must still be woken
when power comes back, and the record must not be overwritten if WOLNUT comes
back up while the UPS is still on battery.
"""
from dataclasses import dataclass, field
from unittest import mock

import pytest

from wolnut import cli as wmain
from wolnut import status
from wolnut.config import NutConfig, WakeOnConfig, WolnutConfig
from wolnut.state import ClientStateTracker


@dataclass
class FakeClient:
    name: str
    host: str
    type: str = "wol"
    mac: str = "aa:bb:cc:dd:ee:ff"
    calls: list = field(default_factory=list)

    def send_power_on_signal(self) -> bool:
        self.calls.append(self.name)
        return True


class StopAfter:
    """Stands in for status.reload_event: lets the loop run `n` polls."""

    def __init__(self, n):
        self.remaining = n

    def is_set(self):
        return self.remaining <= 0

    def wait(self, timeout=None):
        self.remaining -= 1
        return self.is_set()

    def set(self):
        self.remaining = 0

    def clear(self):
        pass


@pytest.fixture
def env(tmp_path):
    return tmp_path


def make_config(clients, status_dir, reset_state_on_resume=False):
    return WolnutConfig(
        nut=NutConfig(ups="ups@localhost"),
        status_file=str(status_dir / "wolnut_state.json"),
        poll_interval=1,
        wake_on=WakeOnConfig(restore_delay_sec=0, min_battery_percent=0,
                             client_timeout_sec=600, reattempt_delay=0),
        clients=clients,
        reset_state_on_resume=reset_state_on_resume,
    )


def write_outage_state(tmp_path, clients, online_before):
    """State file as left by a WOLNUT that died during an outage."""
    tracker = ClientStateTracker(clients, status_file=str(tmp_path / "wolnut_state.json"))
    for c in clients:
        tracker.update(c.name, c.name in online_before)
    tracker.mark_all_online_clients()
    tracker.set_ups_on_battery(True, 40)
    for c in clients:  # then everything shut down
        tracker.update(c.name, False)
    tracker.save_state()


def run_monitor(config, ups_statuses, polls, online=lambda host: False):
    """Run the monitor loop for `polls` polls with a scripted UPS status sequence."""
    seq = list(ups_statuses)

    def fake_ups(_name):
        value = seq.pop(0) if len(seq) > 1 else seq[0]
        return {"ups.status": value, "battery.charge": "90"}

    with mock.patch.object(wmain, "get_ups_status", side_effect=fake_ups), \
         mock.patch.object(wmain, "is_client_online", side_effect=online), \
         mock.patch.object(status, "reload_event", StopAfter(polls)):
        wmain.Monitor().run(config)


def test_restart_after_outage_wakes_clients_that_were_online(env):
    nas, pc = FakeClient("nas", "10.0.0.1"), FakeClient("pc", "10.0.0.2")
    write_outage_state(env, [nas, pc], online_before={"nas"})

    # WOLNUT boots after power is back: UPS already on line
    run_monitor(make_config([nas, pc], env), ["OL CHRG"], polls=3)

    assert nas.calls, "client online before the outage must be woken"
    assert not pc.calls, "client that was off before the outage must stay off"


def test_restart_while_still_on_battery_keeps_saved_list(env):
    nas = FakeClient("nas", "10.0.0.1")
    write_outage_state(env, [nas], online_before={"nas"})

    # WOLNUT boots while the UPS is still on battery (nas is already shut down),
    # then power returns.
    run_monitor(make_config([nas], env), ["OB DISCHRG", "OB DISCHRG", "OL CHRG"], polls=5)

    assert nas.calls, "saved list must not be re-snapshotted while still on battery"


def test_reset_state_on_resume_restores_old_behaviour(env):
    nas = FakeClient("nas", "10.0.0.1")
    write_outage_state(env, [nas], online_before={"nas"})

    run_monitor(make_config([nas], env, reset_state_on_resume=True), ["OL CHRG"], polls=3)

    assert not nas.calls


def test_normal_outage_without_restart(env):
    nas, pc = FakeClient("nas", "10.0.0.1"), FakeClient("pc", "10.0.0.2")
    up = {"10.0.0.1"}

    def online(host):
        return host in up

    seq = ["OL"] * 2 + ["OB DISCHRG"] * 2 + ["OL CHRG"] * 3

    def fake_ups(_name):
        value = seq.pop(0) if len(seq) > 1 else seq[0]
        if value.startswith("OB") and len(seq) <= 3:  # 2nd OB poll, after the snapshot
            up.clear()  # clients shut down during the outage
        return {"ups.status": value, "battery.charge": "90"}

    with mock.patch.object(wmain, "get_ups_status", side_effect=fake_ups), \
         mock.patch.object(wmain, "is_client_online", side_effect=online), \
         mock.patch.object(status, "reload_event", StopAfter(8)):
        wmain.Monitor().run(make_config([nas, pc], env))

    assert nas.calls and not pc.calls
