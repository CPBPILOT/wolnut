import logging
import os
import threading
import time

from wolnut import status
from wolnut.config import load_config, get_state_path
from wolnut.state import ClientStateTracker
from wolnut.monitor import get_ups_status, is_client_online


logger = logging.getLogger("wolnut")


def _battery(ups_status: dict) -> int:
    try:
        return int(float(ups_status.get("battery.charge", 100)))
    except (TypeError, ValueError):
        return 100


class Monitor:
    """UPS / client monitor. Event state survives config reloads."""

    def __init__(self):
        self.on_battery = False
        self.recorded_down_clients = set()
        self.recorded_up_clients = set()
        self.restoration_event = False
        self.restoration_event_start = None
        self.wol_being_sent = False
        self.first_start = True

    def run_forever(self):
        while True:
            status.reload_event.clear()
            config, error = None, None
            try:
                config = load_config()
            except Exception as e:
                error = str(e)
                logger.error("Cannot load config: %s", error)
            if config is None:
                status.update(
                    configured=False,
                    phase="unconfigured",
                    phase_detail="No valid config. Open the Setup tab to configure WOLNUT.",
                    config_error=error,
                )
                status.set_clients({})
                status.reload_event.wait()
                continue

            status.update(configured=True, config_error=None, ups_name=config.nut.ups,
                          phase="starting", phase_detail="Checking UPS and clients...")
            self.run(config)  # returns when the config is changed
            logger.info("Configuration changed, reloading...")

    def _publish(self, config, tracker, ups_status, power_status, battery_percent, phase, detail):
        states = tracker.snapshot()
        clients = {}
        for client in config.clients:
            s = states.get(client.name, {})
            clients[client.name] = {
                "type": client.type,
                "host": client.host,
                "target": getattr(client, "mac", None) or getattr(client, "ipmi_host", None),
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
        logger.setLevel(config.log_level)
        logger.info("WOLNUT monitoring UPS: %s", config.nut.ups)

        state_tracker = ClientStateTracker(config.clients, state_file=get_state_path())
        if self.first_start:
            self.first_start = False
            if state_tracker.was_ups_on_battery():
                if config.reset_state_on_resume:
                    # Upstream's historical behaviour: forget who was online.
                    logger.info("WOLNUT is resuming from a UPS battery event; "
                                "reset_state_on_resume is on, so saved client state is cleared")
                    state_tracker.reset()
                    self.restoration_event = True
                else:
                    # Resume as if still on battery. This keeps the saved
                    # "online before the outage" list (it is NOT re-snapshotted
                    # if the UPS is still on battery) and runs the normal
                    # restoration path once the UPS reports OL again.
                    logger.info("WOLNUT restarted during a UPS battery event; will wake clients "
                                "that were online before the outage once power is restored")
                    self.on_battery = True

        ups_status = get_ups_status(config.nut.ups)
        logger.info("UPS power status: %s, Battery: %s%%",
                    ups_status.get("ups.status", "OL"), _battery(ups_status))

        while not status.reload_event.is_set():
            ups_status = get_ups_status(config.nut.ups)
            battery_percent = _battery(ups_status)
            power_status = ups_status.get("ups.status", "OL")
            phase, detail = "normal", "Power normal. Watching UPS."

            logger.debug("UPS power status: %s, Battery: %s%%",
                         power_status, battery_percent)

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

            # Power Restoration Event
            elif ("OL" in power_status and self.on_battery) or self.restoration_event:
                self.on_battery = False
                self.restoration_event = True
                phase = "restoring"

                if not self.restoration_event_start:
                    self.restoration_event_start = time.time()

                if battery_percent < config.wake_on.min_battery_percent:
                    detail = (f"Power restored, waiting for battery to reach "
                              f"{config.wake_on.min_battery_percent}% (now {battery_percent}%).")
                    logger.info(
                        "Power restored, but battery still below minimum percentage (%s%%/%s%%). Waiting...",
                        battery_percent,
                        config.wake_on.min_battery_percent)

                elif time.time() - self.restoration_event_start < config.wake_on.restore_delay_sec:
                    remaining = int(config.wake_on.restore_delay_sec - (time.time() - self.restoration_event_start))
                    detail = f"Power restored, waking clients in {remaining}s."
                    logger.info("Power restored, waiting %s seconds before waking clients...", remaining)

                else:
                    detail = "Power restored, waking clients that were online before the outage."
                    if not self.wol_being_sent:
                        logger.info("Power restored and battery >= %s%%. Preparing to send WOL...",
                                    config.wake_on.min_battery_percent)
                        self.wol_being_sent = True

                    for client in config.clients:

                        if state_tracker.should_skip(client.name):
                            continue

                        if not state_tracker.was_online_before_shutdown(client.name):
                            logger.info(
                                "Skipping power on for %s: was not online before power loss", client.name)
                            state_tracker.mark_skip(client.name)
                            continue

                        if state_tracker.is_online(client.name):
                            if client.name not in self.recorded_up_clients:
                                logger.info("%s is online.", client.name)
                                self.recorded_down_clients.discard(client.name)
                                self.recorded_up_clients.update({client.name})
                            continue

                        else:
                            self.recorded_down_clients.update({client.name})
                            if state_tracker.should_attempt_wol(
                                client.name,
                                config.wake_on.reattempt_delay
                            ):
                                logger.info(
                                    "Attempting to power on %s via %s...", client.name, client.type)
                                if client.send_power_on_signal():
                                    state_tracker.mark_wol_sent(client.name)
                            else:
                                logger.debug(
                                    "Waiting to retry power on attempt for %s (delay not reached)", client.name)

                    if len(self.recorded_down_clients) == 0:
                        logger.info(
                            "Power Restored and all clients are back online!")
                        self.restoration_event = False
                        self.restoration_event_start = None
                        state_tracker.reset()
                        self.wol_being_sent = False
                    else:
                        if time.time() - self.restoration_event_start > config.wake_on.client_timeout_sec:
                            logger.warning(
                                "Some devices failed to come back online within the timeout period.")
                            for client in self.recorded_down_clients:
                                logger.warning(
                                    "%s failed to come back online within timeout period.", client)
                            self.restoration_event = False
                            self.restoration_event_start = None
                            self.wol_being_sent = False

            elif not self.on_battery and not self.restoration_event:
                state_tracker.reset()
                state_tracker.set_ups_on_battery(False)
                self.recorded_down_clients.clear()
                self.recorded_up_clients.clear()

            if self.on_battery:
                phase, detail = "on_battery", f"UPS on battery ({battery_percent}%). Tracking which clients were online."

            if not ups_status:
                detail = f"Cannot reach UPS '{config.nut.ups}'. Check the NUT settings. " + detail

            self._publish(config, state_tracker, ups_status, power_status, battery_percent, phase, detail)

            # Sleep, but wake immediately if the config is changed from the UI
            status.reload_event.wait(config.poll_interval if not self.on_battery else 2)


def _monitor_thread():
    try:
        Monitor().run_forever()
    except Exception:
        logger.exception("Monitor crashed; exiting so the container restarts")
        os._exit(1)


def main():
    threading.Thread(target=_monitor_thread, name="monitor", daemon=True).start()

    from wolnut.web import serve
    serve()


if __name__ == "__main__":
    main()
