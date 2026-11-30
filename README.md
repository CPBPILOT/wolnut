# WOLNUT

**WOLNUT** is a lightweight Python service designed to work alongside [NUT (Network UPS Tools)](https://networkupstools.org/) to automatically send Wake-on-LAN (WOL) packets to client systems after a power outage.

wolnut... get it?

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
- Powers on servers through Wake-on-LAN, Dell iDRAC, HPE iLO, or IPMI (Supermicro, etc.)
- Web UI for setup and monitoring. No YAML editing required

---

## Web UI

WOLNUT serves a web interface on port **8080** (`http://<host>:8080`):

- **Dashboard**: UPS power and battery, each client's online status, and a manual "Power on" button
- **Setup**: NUT server (with a *Test* button), wake timings, and clients (with *Ping* and *Find MAC* helpers)
- **Log**: live activity

Saving in the UI writes `/config/config.yaml` (the previous file is kept as `config.yaml.bak`), and WOLNUT picks up the change right away, without a restart. Comments in the file are not preserved. Stored passwords are never sent to the browser.

If there is no config yet, WOLNUT starts in setup mode, so you can skip creating the YAML by hand.

| Environment variable   | Default                | Purpose                                                    |
|------------------------|------------------------|------------------------------------------------------------|
| `WOLNUT_WEB_PORT`      | `8080`                 | Web UI port                                                |
| `WOLNUT_WEB_HOST`      | `0.0.0.0`              | Address to listen on                                       |
| `WOLNUT_WEB_PASSWORD`  | *(none)*               | Require HTTP basic auth (any username, this password)      |
| `WOLNUT_CONFIG`        | `/config/config.yaml`  | Config file path                                           |

> The config holds BMC credentials. Set `WOLNUT_WEB_PASSWORD` unless the network is trusted.

---

## Docker

WOLNUT looks for /config/config.yaml on startup. If it isn't there, open the web UI and fill in **Setup**. You can also copy `example.config.yaml` there as a starting point.

### Docker Compose
```yaml
services:
  wolnut:
    image: wolnut:latest       # build with: docker build -t wolnut:latest .
    container_name: wolnut
    restart: unless-stopped
    network_mode: host         # needed for WOL broadcasts and ARP; web UI on :8080
    environment:
      - WOLNUT_WEB_PASSWORD=change-me
    volumes:
      - ./config:/config
```

### Docker Run
```bash
docker run -d \
  --name wolnut \
  --restart unless-stopped \
  -v ~/wolnut:/config \
  -e WOLNUT_WEB_PASSWORD=change-me \
  --network host \
  hardwarehaven/wolnut:latest
```