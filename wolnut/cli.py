import click
import logging
import os
import threading
import time

from wolnut import status
from wolnut.config import (
    DEFAULT_CONFIG_FILEPATHS,
    load_config,
    set_active_config_path,
)
from wolnut.state import ClientStateTracker
from wolnut.monitor import get_ups_status, is_client_online
from wolnut.notify import notifier


logger = logging.getLogger("wolnut")

# Set once the web UI is serving; main() then waits for a config instead of exiting.
_web_ui_running = False


def configure_logger(level: str):
    """
    Configures the root logger's level.
    Needed for unit testing since logging.basicConfig is a no-op if the root logger already has handlers.
    """
    logger.setLevel(level)


def get_battery_percent(ups_status):
    try:
        return round(float(ups_status.get("battery.charge", 100)))
    except (TypeError, ValueError):
        return 100


class Monitor:
    """
    The UPS / client monitoring loop.

    Event state (on battery, restoring, ...) lives on the instance so it
    survives a config reload from the web UI.
    """

    def __init__(self):
        self.on_battery = False
        self.recorded_down_clients = set()
        self.recorded_up_clients = set()
        self.restoration_event = False
        self.restoration_event_start = None
        self.wol_being_sent = False
        self.first_start = True
        # notification bookkeeping for the current outage
        self.notified_down = set()   # clients we reported as shut down
        self.powered_on = set()      # clients we sent a power-on to
        self.notified_fail = set()   # clients whose power-on failed (reported once)

    def _end_event(self):
        self.notified_down.clear()
        self.powered_on.clear()
        self.notified_fail.clear()

    def run_forever(self, config_file: str, status_file: str | None, verbose: bool) -> int:
        """Load the config and monitor; reload whenever the web UI saves it."""
        while True:
            status.reload_event.clear()
            config = load_config(config_file, status_path=status_file, verbose=verbose)
            if not config:
                if not _web_ui_running:
                    return 1
                status.update(
                    configured=False,
                    phase="unconfigured",
                    phase_detail="No valid config. Open the Setup tab to configure wolnut.",
                    config_error=f"No valid config at {config_file}. See the Log tab for details.",
                )
                status.set_clients({})
                status.reload_event.wait()
                continue

            configure_logger(config.log_level)
            status.update(configured=True, config_error=None, ups_name=config.nut.ups,
                          phase="starting", phase_detail="Checking UPS and clients...")
            self.run(config)  # returns when the config changes
            logger.info("Configuration changed, reloading...")

    def _publish(self, config, tracker, ups_status, power_status, battery_percent, phase, detail):
        states = tracker.snapshot()
        clients = {}
        for client in config.clients:
            s = states.get(client.name, {})
            clients[client.name] = {
                "type": client.type,
                "host": client.host,
                "is_online": s.get("is_online", False),
                "was_online_before_battery": s.get("was_online_before_battery", False),
                "wol_sent": s.get("wol_sent", False),
                "wol_sent_at": s.get("wol_sent_at", 0),
                "skip": s.get("skip", False),
            }
        status.set_clients(clients)
        status.update(
            ups_reachable=bool(ups_status),
            ups_status=power_status if ups_status else None,
            battery_percent=battery_percent if ups_status else None,
            phase=phase,
            phase_detail=detail,
            last_poll=time.time(),
        )

    def run(self, config):
        logger.info("WOLNUT started. Monitoring UPS: %s", config.nut.ups)
        notifier.configure(config.notifications)

        state_tracker = ClientStateTracker(config.clients, status_file=config.status_file)
        if self.first_start:
            self.first_start = False
            if state_tracker.was_ups_on_battery():
                if config.reset_state_on_resume:
                    # The original behaviour: forget who was online.
                    logger.info("WOLNUT is resuming from a UPS battery event; "
                                "reset_state_on_resume is on, so saved client state is cleared")
                    state_tracker.reset()
                    self.restoration_event = True
                else:
                    # Resume as if still on battery. This keeps the saved
                    # "online before the outage" list (it is NOT re-snapshotted
                    # while the UPS is still on battery) and takes the normal
                    # restoration path once the UPS reports OL again.
                    logger.info("WOLNUT restarted during a UPS battery event; will wake clients "
                                "that were online before the outage once power is restored")
                    self.on_battery = True

        ups_status = get_ups_status(config.nut.ups)
        logger.info("UPS power status: %s, Battery: %s%%",
                    ups_status.get("ups.status", "OL"), get_battery_percent(ups_status))

        while not status.reload_event.is_set():
            ups_status = get_ups_status(config.nut.ups)
            battery_percent = get_battery_percent(ups_status)
            power_status = ups_status.get("ups.status", "OL")
            phase, detail = "normal", "Power normal. Watching UPS."

            logger.debug(
                "UPS power status: %s, Battery: %s%%", power_status, battery_percent
            )

            # Check each client
            for client in config.clients:
                online = is_client_online(client.host)
                state_tracker.update(client.name, online)

            # Power Loss Event
            if "OB" in power_status and not self.on_battery:
                state_tracker.mark_all_online_clients()
                state_tracker.set_ups_on_battery(True, battery_percent)
                self.on_battery = True
                logger.warning("UPS switched to battery power.")
                self._end_event()
                up = [c.name for c in config.clients if state_tracker.is_online(c.name)]
                notifier.notify(
                    f"Power lost: UPS on battery ({battery_percent}%)",
                    "The UPS switched to battery power.\n\n"
                    + (f"Running now, and will be powered back on afterwards: {', '.join(up)}."
                       if up else "No clients were running."),
                    priority=4, tags=["zap"])

            # Power Restoration Event
            elif ("OL" in power_status and self.on_battery) or self.restoration_event:
                self.on_battery = False
                self.restoration_event = True
                phase = "restoring"

                if not self.restoration_event_start:
                    self.restoration_event_start = time.time()
                    to_wake = [c.name for c in config.clients
                               if state_tracker.was_online_before_shutdown(c.name)
                               and not state_tracker.is_online(c.name)]
                    notifier.notify(
                        f"Power restored ({battery_percent}% battery)",
                        "The UPS is back on mains power.\n\n"
                        + (f"Will power on {', '.join(to_wake)} once the battery is at least "
                           f"{config.wake_on.min_battery_percent}% and after "
                           f"{config.wake_on.restore_delay_sec}s."
                           if to_wake else "No clients need powering on."),
                        tags=["electric_plug"])

                if battery_percent < config.wake_on.min_battery_percent:
                    detail = (f"Power restored, waiting for battery to reach "
                              f"{config.wake_on.min_battery_percent}% (now {battery_percent}%).")
                    logger.info(
                        "Power restored, but battery still below minimum percentage (%s%%/%s%%). Waiting...",
                        battery_percent,
                        config.wake_on.min_battery_percent,
                    )

                elif (
                    time.time() - self.restoration_event_start < config.wake_on.restore_delay_sec
                ):
                    remaining = int(config.wake_on.restore_delay_sec
                                    - (time.time() - self.restoration_event_start))
                    detail = f"Power restored, waking clients in {remaining}s."
                    logger.info(
                        "Power restored, waiting %s seconds before waking clients...", remaining
                    )

                else:
                    detail = "Power restored, waking clients that were online before the outage."
                    if not self.wol_being_sent:
                        logger.info(
                            "Power restored and battery >= %s%%. Preparing to send WOL...",
                            config.wake_on.min_battery_percent,
                        )
                        self.wol_being_sent = True

                    for client in config.clients:

                        if state_tracker.should_skip(client.name):
                            continue

                        if not state_tracker.was_online_before_shutdown(client.name):
                            logger.info(
                                "Skipping power on for %s: was not online before power loss",
                                client.name,
                            )
                            state_tracker.mark_skip(client.name)
                            continue

                        if state_tracker.is_online(client.name):
                            if client.name not in self.recorded_up_clients:
                                logger.info("%s is online.", client.name)
                                if client.name in self.powered_on or client.name in self.notified_down:
                                    notifier.notify(f"{client.name} is back online",
                                                    f"{client.name} ({client.host}) is responding again.",
                                                    tags=["white_check_mark"])
                                self.recorded_down_clients.discard(client.name)
                                self.recorded_up_clients.update({client.name})
                            continue

                        else:
                            self.recorded_down_clients.update({client.name})
                            if state_tracker.should_attempt_wol(
                                client.name, config.wake_on.reattempt_delay
                            ):
                                logger.info(
                                    "Attempting to power on %s via %s...",
                                    client.name,
                                    client.type,
                                )
                                if client.send_power_on_signal():
                                    state_tracker.mark_wol_sent(client.name)
                                    if client.name not in self.powered_on:
                                        self.powered_on.add(client.name)
                                        notifier.notify(f"Powering on {client.name}",
                                                        f"Sent a power-on to {client.name} via {client.type}.",
                                                        tags=["arrow_forward"])
                                elif client.name not in self.notified_fail:
                                    self.notified_fail.add(client.name)
                                    notifier.notify(f"Power-on failed for {client.name}",
                                                    f"Could not send a power-on to {client.name} via "
                                                    f"{client.type}. wolnut will keep retrying; "
                                                    "check the log for details.",
                                                    priority=4, tags=["x"])
                            else:
                                logger.debug(
                                    "Waiting to retry power on attempt for %s (delay not reached)",
                                    client.name,
                                )

                    if len(self.recorded_down_clients) == 0:
                        logger.info("Power Restored and all clients are back online!")
                        if self.powered_on or self.notified_down:
                            notifier.notify("All clients are back online",
                                            "Every client that was running before the outage is back.",
                                            tags=["tada"])
                        self._end_event()
                        self.restoration_event = False
                        self.restoration_event_start = None
                        state_tracker.reset()
                        self.wol_being_sent = False
                    else:
                        if (
                            time.time() - self.restoration_event_start
                            > config.wake_on.client_timeout_sec
                        ):
                            logger.warning(
                                "Some devices failed to come back online within the timeout period."
                            )
                            for client in self.recorded_down_clients:
                                logger.warning(
                                    "%s failed to come back online within timeout period.",
                                    client,
                                )
                            missing = sorted(self.recorded_down_clients)
                            notifier.notify(
                                "Clients did not come back online",
                                f"Still offline after {config.wake_on.client_timeout_sec}s: "
                                f"{', '.join(missing)}. wolnut has stopped trying; check these machines.",
                                priority=4, tags=["warning"])
                            self._end_event()
                            self.restoration_event = False
                            self.restoration_event_start = None
                            self.wol_being_sent = False

            elif not self.on_battery and not self.restoration_event:
                state_tracker.reset()
                state_tracker.set_ups_on_battery(False)
                self.recorded_down_clients.clear()
                self.recorded_up_clients.clear()

            if self.on_battery:
                for client in config.clients:
                    if (client.name not in self.notified_down
                            and state_tracker.was_online_before_shutdown(client.name)
                            and not state_tracker.is_online(client.name)):
                        self.notified_down.add(client.name)
                        notifier.notify(f"{client.name} shut down",
                                        f"{client.name} ({client.host}) went offline during the outage. "
                                        "wolnut will power it back on when power returns.",
                                        tags=["small_red_triangle_down"])

            state_tracker.save_state()

            if self.on_battery:
                phase = "on_battery"
                detail = f"UPS on battery ({battery_percent}%). Tracking which clients were online."
            if not ups_status:
                detail = f"Cannot reach UPS '{config.nut.ups}'. Check the NUT settings. " + detail
            self._publish(config, state_tracker, ups_status, power_status,
                          battery_percent, phase, detail)

            # Sleep, but wake straight away if the web UI changes the config
            status.reload_event.wait(config.poll_interval if not self.on_battery else 2)

        state_tracker.save_state()


def main(config_file: str, status_file: str, verbose: bool = False) -> int:
    """MAIN LOOP"""
    set_active_config_path(config_file)
    return Monitor().run_forever(config_file, status_file, verbose)


def start_web_ui():
    """Serve the web UI in a background thread (set WOLNUT_WEB_PORT=0 to disable)."""
    global _web_ui_running
    if os.environ.get("WOLNUT_WEB_PORT", "8080") == "0":
        logger.info("Web UI disabled (WOLNUT_WEB_PORT=0)")
        return
    from wolnut.web import serve

    def _serve():
        try:
            serve()
        except Exception:
            logger.exception("Web UI failed to start")

    threading.Thread(target=_serve, name="web-ui", daemon=True).start()
    _web_ui_running = True


@click.command()
@click.option(
    "--config-file",
    envvar="WOLNUT_CONFIG_FILE",
    help="The configuration filepath to load. Can also be set with WOLNUT_CONFIG_FILE env var.",
)
@click.option(
    "--status-file",
    envvar="WOLNUT_STATUS_FILE",
    help="The status filepath to load. Can also be set with WOLNUT_STATUS_FILE env var.",
)
@click.option("--verbose", is_flag=True, help="Enable verbose logging")
def wolnut(config_file: str | None, status_file: str | None, verbose: bool) -> int:
    """A service to send Wake-on-LAN packets to clients after a power outage."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    if verbose:
        configure_logger("DEBUG")

    if config_file is None:
        for path in DEFAULT_CONFIG_FILEPATHS:
            if os.path.exists(path):
                config_file = path
                break
        if config_file is None:
            if os.path.isdir(os.path.dirname(DEFAULT_CONFIG_FILEPATHS[0])):
                # Docker volume mounted but empty: start so the web UI can create it.
                config_file = DEFAULT_CONFIG_FILEPATHS[0]
                logger.warning("No config file yet. Open the web UI to create %s", config_file)
            else:
                click.echo(
                    "No config file found. Checked default paths and WOLNUT_CONFIG_FILE env var."
                )
                raise click.Abort()

    start_web_ui()
    exit_code = main(config_file, status_file, verbose)
    if exit_code != 0:
        # main() will log the specific error, so we just abort.
        raise click.Abort()
