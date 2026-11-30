# Configuration Guide

The `wolnut` service is configured using a single YAML file, typically named `config.yaml`. This guide details all the available configuration options.

## Top-Level Options

These options are at the root of the configuration file.

### `log_level`

Sets the verbosity of the application's logs.

-   **Type**: `string`
-   **Default**: `"INFO"`
-   **Options**: `DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`

### `poll_interval`

The interval in seconds at which `wolnut` checks the status of the UPS and clients during normal operation (when not on battery power). This should generally be shorter than the shutdown delay configured on your NUT clients.

-   **Type**: `integer`
-   **Default**: `15`

### `status_file`

The file path where `wolnut` will store its state. This allows the service to resume its logic after a restart. It's highly recommended to map this file to a persistent writeable volume when using Docker.

-   **Type**: `string`
-   **Default**: `"/config/wolnut_state.json"`

---

## `nut`

Configuration for connecting to your NUT (Network UPS Tools) server.

-   `ups`: **(Required)** The name and address of the UPS to monitor.
    -   **Format**: `<ups-name>`, supports deprecated `<ups-name>@<hostname>` for backward compatibilty.
-   `hostname`: The hostname of the NUT server. Defaults to `localhost`.
-   `port`: The port of the NUT server. Defaults to `3493`.
-   `username`: The username for authenticating with the NUT server (optional).
-   `password`: The password for authenticating with the NUT server (optional).

---

## `wake_on`

Parameters that control the Wake-on-LAN behavior after power is restored.

-   `restore_delay_sec`: The number of seconds to wait after AC power is restored before attempting to wake clients. This prevents sending WOL packets during brief power flickers.
    -   **Default**: `30`
-   `min_battery_percent`: `wolnut` will wait for the UPS battery to reach this percentage before sending WOL packets.
    -   **Default**: `25`
-   `client_timeout_sec`: The total time in seconds to wait for a client to come back online after a WOL packet has been sent. If the client doesn't appear online within this period, a warning is logged.
    -   **Default**: `600`
-   `reattempt_delay`: The minimum time in seconds between sending WOL packets to the same client if it doesn't come online.
    -   **Default**: `30`

---

## `notifications`

Optional. Sends a message when the UPS goes on battery, when a client that was running shuts down, when power is restored, when a power-on is sent (or fails), when clients are back, and if some don't come back within `client_timeout_sec`. Configure `ntfy`, `email`, or both. Messages are sent in the background and retried for about 9 minutes, so they still arrive if the internet link comes back after the UPS does. An invalid `notifications` block is logged and ignored; it never stops wolnut from waking clients.

### `ntfy`

-   `topic`: **(Required)** The topic to publish to. Subscribe to it in the [ntfy](https://ntfy.sh) app. On the public server, pick something hard to guess.
-   `server`: Defaults to `https://ntfy.sh`. Set it to your own server if you self-host.
-   `token`: Access token, if the topic requires a login. Alternatively `username` and `password`.

### `email`

-   `host`: **(Required)** SMTP server.
-   `to`: **(Required)** One address, a comma-separated list, or a YAML list.
-   `port`: Defaults to `587`, or `465` with `security: ssl`.
-   `security`: `starttls` (default), `ssl`, or `none` (only for a trusted local relay).
-   `username`, `password`: SMTP login. For Gmail or Microsoft 365, use an app password.
-   `from`: Sender address. Defaults to `username`.

```yaml
notifications:
  ntfy:
    topic: my-wolnut-alerts
  email:
    host: smtp.gmail.com
    username: you@gmail.com
    password: "app-password"
    to: you@gmail.com
```

---

## `clients`

A list of client machines to monitor and wake.

Each item in the list is an object with the following properties:

-   `name`: **(Required)** A human-readable name for the client. Used for logging.
-   `host`: **(Required)** The IP address or hostname of the client. This is used to check if the client is online via ping.
-   `type`: How to power the client on. One of `wol` (default), `idrac`, `ilo` or `ipmi`. The remaining fields depend on the type.

**`wol`**: Wake-on-LAN

-   `mac`: **(Required)** The MAC address of the client's network interface.
    -   **Value**: Can be a standard MAC address string (e.g., `"DE:AD:BE:EF:00:01"`) or `"auto"`.
    -   If set to `"auto"`, `wolnut` will attempt to resolve the MAC address at startup using an ARP lookup based on the `host`.

**`idrac`** (Dell) and **`ilo`** (HPE): power on through the BMC's Redfish API

-   `ipmi_host`: **(Required)** IP address or hostname of the iDRAC / iLO.
-   `username`, `password`: **(Required)** BMC credentials.
-   `verify_ssl`: Verify the BMC's TLS certificate. Defaults to `false`, since most BMCs use self-signed certificates.

**`ipmi`**: generic IPMI over LAN via `ipmitool` (Supermicro and most other BMCs; iDRAC too if "IPMI over LAN" is enabled)

-   `ipmi_host`, `username`, `password`: **(Required)** as above.
-   `sm_ipmi`, the name used by earlier versions, is accepted as an alias.

The power-on settings can also be grouped under a `power:` key. Both layouts are equivalent and can be mixed in one file, but a key may not appear in both places for the same client:

```yaml
  - name: "Dell Server"
    host: 192.168.1.102
    power:
      type: idrac
      ipmi_host: 192.168.1.202
      username: root
      password: "your-idrac-password"
```


### Example `clients` block:

```yaml
clients:
  - name: "desktop-pc"
    host: "192.168.1.100"
    mac: "38:f7:cd:c5:87:6b"

  - name: "media-server"
    host: "mediaserver.local"
    mac: "auto" # wolnut will find the MAC address for you

  - name: "proxmox"
    type: idrac
    host: "192.168.1.10"
    ipmi_host: "192.168.1.9"
    username: "root"
    password: "your-idrac-password"
```