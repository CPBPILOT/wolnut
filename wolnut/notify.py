"""
Power-event notifications by email and/or ntfy.

Messages are sent from a background thread so a slow or unreachable server
never delays powering clients back on. Failed sends are retried, because
during an outage the internet link may come back later than the UPS.
"""
import logging
import queue
import smtplib
import ssl
import threading
import time
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

import requests

logger = logging.getLogger("wolnut")

EMAIL_SECURITY = ("starttls", "ssl", "none")
RETRY_DELAYS = (15, 30, 60, 120, 300)  # seconds between attempts (about 9 min total)


@dataclass
class EmailConfig:
    host: str
    to: list[str]
    port: int = 587
    security: str = "starttls"  # starttls | ssl | none
    username: str | None = None
    password: str | None = None
    sender: str | None = None   # "from" in the YAML

    @property
    def from_address(self) -> str:
        return self.sender or self.username or f"wolnut@{self.host}"


@dataclass
class NtfyConfig:
    topic: str
    server: str = "https://ntfy.sh"
    token: str | None = None      # access token (Bearer)
    username: str | None = None   # or basic auth
    password: str | None = None


@dataclass
class NotificationsConfig:
    email: EmailConfig | None = None
    ntfy: NtfyConfig | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.email or self.ntfy)


@dataclass
class Notification:
    title: str
    message: str
    priority: int = 3              # ntfy priority, 1 (min) .. 5 (max)
    tags: list[str] = field(default_factory=list)  # ntfy tags / emoji shortcodes


# --- config ---------------------------------------------------------------

def parse_notifications(raw: dict | None) -> NotificationsConfig:
    """Build a NotificationsConfig from the `notifications:` block. Raises ValueError."""
    if not raw:
        return NotificationsConfig()
    if not isinstance(raw, dict):
        raise ValueError("'notifications' must be a mapping")
    unknown = set(raw) - {"email", "ntfy"}
    if unknown:
        raise ValueError(f"Unknown notifications setting: {', '.join(sorted(unknown))}")

    email = None
    if raw.get("email"):
        e = dict(raw["email"])
        to = e.get("to")
        if isinstance(to, str):
            to = [a.strip() for a in to.split(",") if a.strip()]
        if not e.get("host"):
            raise ValueError("notifications.email needs 'host' (the SMTP server)")
        if not to:
            raise ValueError("notifications.email needs 'to' (one or more addresses)")
        security = e.get("security", "starttls")
        if security not in EMAIL_SECURITY:
            raise ValueError(f"notifications.email.security must be one of {', '.join(EMAIL_SECURITY)}")
        port = e.get("port", 465 if security == "ssl" else 587)
        if isinstance(port, bool) or not isinstance(port, int) or not 0 < port < 65536:
            raise ValueError("notifications.email.port must be a port number")
        allowed = {"host", "port", "security", "username", "password", "from", "to"}
        if set(e) - allowed:
            raise ValueError(f"Unknown notifications.email setting: {', '.join(sorted(set(e) - allowed))}")
        email = EmailConfig(host=e["host"], to=to, port=port, security=security,
                            username=e.get("username") or None, password=e.get("password") or None,
                            sender=e.get("from") or None)

    ntfy = None
    if raw.get("ntfy"):
        n = dict(raw["ntfy"])
        if not n.get("topic"):
            raise ValueError("notifications.ntfy needs 'topic'")
        allowed = {"server", "topic", "token", "username", "password"}
        if set(n) - allowed:
            raise ValueError(f"Unknown notifications.ntfy setting: {', '.join(sorted(set(n) - allowed))}")
        server = (n.get("server") or "https://ntfy.sh").rstrip("/")
        if not server.startswith(("http://", "https://")):
            raise ValueError("notifications.ntfy.server must start with http:// or https://")
        ntfy = NtfyConfig(topic=str(n["topic"]), server=server, token=n.get("token") or None,
                          username=n.get("username") or None, password=n.get("password") or None)

    return NotificationsConfig(email=email, ntfy=ntfy)


# --- senders --------------------------------------------------------------

def send_email(cfg: EmailConfig, note: Notification) -> None:
    msg = EmailMessage()
    msg["Subject"] = f"[wolnut] {note.title}"
    msg["From"] = cfg.from_address
    msg["To"] = ", ".join(cfg.to)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain="wolnut")
    msg.set_content(f"{note.message}\n\n-- \nSent by wolnut")

    context = ssl.create_default_context()
    if cfg.security == "ssl":
        server = smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=20, context=context)
    else:
        server = smtplib.SMTP(cfg.host, cfg.port, timeout=20)
    with server:
        if cfg.security == "starttls":
            server.starttls(context=context)
        if cfg.username and cfg.password:
            server.login(cfg.username, cfg.password)
        server.send_message(msg)


def send_ntfy(cfg: NtfyConfig, note: Notification) -> None:
    # JSON publishing (POST to the server root) handles non-ASCII titles,
    # which HTTP headers can't carry.
    headers = {}
    auth = None
    if cfg.token:
        headers["Authorization"] = f"Bearer {cfg.token}"
    elif cfg.username and cfg.password:
        auth = (cfg.username, cfg.password)
    body = {"topic": cfg.topic, "title": note.title, "message": note.message,
            "priority": note.priority, "tags": note.tags}
    r = requests.post(cfg.server, json=body, headers=headers, auth=auth, timeout=15)
    if r.status_code in (401, 403):
        raise RuntimeError("ntfy refused the login (check the token or username/password)")
    r.raise_for_status()


def _describe(e: Exception) -> str:
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return "the mail server rejected the username/password"
    if isinstance(e, (smtplib.SMTPConnectError, ConnectionRefusedError)):
        return "could not connect to the mail server (check host and port)"
    if isinstance(e, (TimeoutError, requests.exceptions.Timeout)):
        return "timed out"
    if isinstance(e, ssl.SSLError):
        return f"TLS error ({e.reason or e}). Check the security setting for this port"
    if isinstance(e, requests.exceptions.ConnectionError):
        return "could not reach the ntfy server"
    if isinstance(e, requests.exceptions.HTTPError) and e.response is not None:
        return f"ntfy returned HTTP {e.response.status_code}"
    return str(e) or e.__class__.__name__


def send_test(cfg: NotificationsConfig) -> list[tuple[str, bool, str]]:
    """Send a test message right now on every configured channel."""
    note = Notification("Test notification",
                        "If you can read this, wolnut can reach you during a power event.",
                        tags=["white_check_mark"])
    results = []
    for name, channel, sender in (("Email", cfg.email, send_email), ("ntfy", cfg.ntfy, send_ntfy)):
        if not channel:
            continue
        try:
            sender(channel, note)
            results.append((name, True, "sent"))
        except Exception as e:
            results.append((name, False, _describe(e)))
    return results


# --- background delivery --------------------------------------------------

class Notifier:
    """Queues notifications and delivers them in a background thread, with retries."""

    def __init__(self):
        self._config = NotificationsConfig()
        self._queue: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def configure(self, cfg: NotificationsConfig):
        with self._lock:
            self._config = cfg

    def notify(self, title: str, message: str, priority: int = 3, tags: list[str] | None = None):
        with self._lock:
            cfg = self._config
        if not cfg.enabled:
            return
        logger.debug("Queueing notification: %s", title)
        note = Notification(title, message, priority, tags or [])
        if cfg.email:
            self._queue.put(("email", cfg.email, note, 0))
        if cfg.ntfy:
            self._queue.put(("ntfy", cfg.ntfy, note, 0))
        self._ensure_worker()

    def _ensure_worker(self):
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="notifier", daemon=True)
            self._thread.start()

    def _run(self):
        pending: list[tuple[float, tuple]] = []  # (due time, job) waiting for a retry
        while True:
            timeout = None
            if pending:
                timeout = max(0.0, min(due for due, _ in pending) - time.time())
            try:
                pending.append((0.0, self._queue.get(timeout=timeout)))
            except queue.Empty:
                pass
            now = time.time()
            due_jobs = [job for due, job in pending if due <= now]
            pending = [(due, job) for due, job in pending if due > now]
            for kind, channel, note, attempt in due_jobs:
                try:
                    (send_email if kind == "email" else send_ntfy)(channel, note)
                    logger.info("Notification sent by %s: %s", kind, note.title)
                except Exception as e:
                    if attempt < len(RETRY_DELAYS):
                        delay = RETRY_DELAYS[attempt]
                        logger.warning("Could not send %s notification (%s); retrying in %ss",
                                       kind, _describe(e), delay)
                        pending.append((time.time() + delay, (kind, channel, note, attempt + 1)))
                    else:
                        logger.error("Giving up on %s notification '%s': %s",
                                     kind, note.title, _describe(e))


notifier = Notifier()
