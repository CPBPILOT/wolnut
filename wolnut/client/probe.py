"""
Read-only BMC checks for the web UI's "Test login" button.

These only read the current power state. They never change it.
Each returns (ok, message) with a message meant for a person.
"""
import os
import subprocess

import requests
import urllib3
from requests.auth import HTTPBasicAuth

from wolnut.client import idrac, ilo

REDFISH_PATHS = {
    "idrac": idrac.POWER_STATE_URI,
    "ilo": ilo.POWER_STATE_URI,
}
LABELS = {"idrac": "iDRAC", "ilo": "iLO"}


def probe_redfish(kind: str, bmc: str, username: str, password: str,
                  verify_ssl: bool) -> tuple[bool, str]:
    label = LABELS[kind]
    url = f"https://{bmc}{REDFISH_PATHS[kind]}"
    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    try:
        r = requests.get(url, auth=HTTPBasicAuth(username, password),
                         verify=verify_ssl, timeout=10)
    except requests.exceptions.SSLError:
        return False, ("The BMC's TLS certificate isn't trusted. "
                       "Untick 'Verify TLS certificate' (normal for self-signed BMC certificates).")
    except requests.exceptions.ConnectTimeout:
        return False, f"No answer from {bmc} on HTTPS (port 443). Check the BMC address."
    except requests.exceptions.ConnectionError:
        return False, f"Could not connect to {bmc} on HTTPS (port 443). Check the BMC address."
    except requests.exceptions.RequestException as e:
        return False, f"Request failed: {e}"

    if r.status_code in (401, 403):
        return False, "Login failed. Check the username and password."
    if r.status_code == 404:
        return False, (f"{bmc} answered, but not like an {label} "
                       f"({REDFISH_PATHS[kind]} not found). Is the power-on method right?")
    if r.status_code != 200:
        return False, f"{label} returned HTTP {r.status_code}."
    try:
        state = r.json().get("PowerState")
    except ValueError:
        state = None
    if not state:
        return False, f"Logged in, but the {label} didn't report a power state."
    return True, f"Logged in to the {label}. Server power is {state.upper()}."


def probe_ipmi(bmc: str, username: str, password: str) -> tuple[bool, str]:
    # -E reads the password from IPMI_PASSWORD so it isn't visible in `ps`
    cmd = ["ipmitool", "-I", "lanplus", "-H", bmc, "-U", username, "-E",
           "chassis", "power", "status"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=20,
                                env={**os.environ, "IPMI_PASSWORD": password})
    except FileNotFoundError:
        return False, "ipmitool isn't installed where WOLNUT is running."
    except subprocess.TimeoutExpired:
        return False, f"No answer from {bmc}. Check the address and that IPMI over LAN is enabled."

    out = (result.stdout + result.stderr).strip()
    low = out.lower()
    if result.returncode == 0 and "chassis power is" in low:
        state = low.split("chassis power is", 1)[1].strip().split()[0]
        return True, f"Logged in over IPMI. Server power is {state.upper()}."
    if "unauthorized name" in low or "rakp" in low:
        return False, "Login failed. Check the username and password."
    if "insufficient privilege" in low:
        return False, "Logged in, but this user lacks privileges. Use an Operator or Administrator account."
    if "unable to establish" in low or "no response" in low or "timeout" in low:
        return False, (f"No IPMI answer from {bmc}. Check the address, and that "
                       "'IPMI over LAN' is enabled in the BMC settings.")
    return False, f"ipmitool failed: {out.splitlines()[-1] if out else 'unknown error'}"


def probe_bmc(kind: str, bmc: str, username: str, password: str,
              verify_ssl: bool = False) -> tuple[bool, str]:
    if kind in REDFISH_PATHS:
        return probe_redfish(kind, bmc, username, password, verify_ssl)
    if kind in ("ipmi", "sm_ipmi"):
        return probe_ipmi(bmc, username, password)
    return False, f"Nothing to test for power-on method '{kind}'."
