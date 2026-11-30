# WOLNUT

**WOLNUT** is a lightweight Python service designed to work alongside [NUT (Network UPS Tools)](https://networkupstools.org/) to automatically send Wake-on-LAN (WOL) packets to client systems after a power outage.

wolnut... get it?


>[!IMPORTANT]
>Help Wanted
>
>This project is no longer actively maintained by me. As a non-developer that stays very busy with content creation, I'm just not equipped to stay on top of this and make it a very useful project. So, I'm looking for someone interested in taking over its ongoing development and maintenance. I'm open to bringing on a new maintainer for this repository or having someone continue the project through an independent fork. 
>
>If you're interested, send an email to info@hardwarehaven.media with the subject line "WOLNUT".

## What It Does

When a UPS (connected to NUT) switches to battery power, WOLNUT:

1. Detects the power event via `upsc`
2. Tracks which clients were online before the outage
3. Waits for power to be restored and the battery to reach a safe threshold
4. Sends WOL packets to bring back any systems that powered down

This helps reboot systems automatically after a controlled shutdown caused by a power loss — especially useful for homelabs, small servers, and media boxes.

---

## Features

- Auto-detect MAC addresses with ARP
- Tracks online status of clients via ping
- Supports NUT with or without authentication
- Persistent state file for post-reboot recovery
- Runs as a standalone Python service or Docker container
- Powers on servers through Wake-on-LAN, Dell iDRAC, HPE iLO, or IPMI (Supermicro, ASUS, and other BMCs)
- Web UI for setup and monitoring. No YAML editing required
- Notifications by email and/or [ntfy](https://ntfy.sh) when power is lost, machines shut down, and when they're powered back on

---

## Web UI

WOLNUT serves a web interface on port **8080** (`http://<host>:8080`):

- **Dashboard**: UPS power and battery, each client's online status, and a manual "Power on" button
- **Setup**: NUT server (with a *Test* button), wake timings, notifications (with *Send test*), and clients (with *Ping*, *Find MAC*, and a read-only *Test login* for iDRAC / iLO / IPMI)
- **Log**: live activity

Saving in the UI writes `/config/config.yaml` (the previous file is kept as `config.yaml.bak`), and WOLNUT picks up the change right away, without a restart. Comments in the file are not preserved. Stored passwords are never sent to the browser.

If there is no config yet, WOLNUT starts in setup mode, so you can skip creating the YAML by hand.

| Environment variable   | Default                | Purpose                                                    |
|------------------------|------------------------|------------------------------------------------------------|
| `WOLNUT_WEB_PORT`      | `8080`                 | Web UI port (`0` disables the web UI)                      |
| `WOLNUT_WEB_HOST`      | `0.0.0.0`              | Address to listen on                                       |
| `WOLNUT_WEB_PASSWORD`  | *(none)*               | Require HTTP basic auth (any username, this password)      |
| `WOLNUT_CONFIG_FILE`   | `/config/config.yaml`  | Config file path                                           |
| `WOLNUT_STATUS_FILE`   | `/config/wolnut_state.json` | State file path                                       |

> The config holds BMC credentials. Set `WOLNUT_WEB_PASSWORD` unless the network is trusted.

---

## Quickstart

See the [Quickstart](docs/quickstart.md) guide and the [configuration reference](docs/configuration.md).

WOLNUT looks for `/config/config.yaml` on startup. If it isn't there, open the web UI and fill in **Setup**, or copy `config.example.yaml` there as a starting point.

### Docker Compose

See [docker-compose.yml](docker-compose.yml) for a minimal example. With the web UI:

```yaml
services:
  wolnut:
    image: hardwarehaven/wolnut:latest
    container_name: wolnut
    restart: unless-stopped
    network_mode: host         # needed for WOL broadcasts and ARP; web UI on :8080
    environment:
      - WOLNUT_WEB_PASSWORD=change-me
    volumes:
      - ./config:/config
```
