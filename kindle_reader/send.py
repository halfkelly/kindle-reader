"""Email an EPUB to a Kindle with Amazon's Send to Kindle service.

Settings live outside the project in ~/.config/kindle-reader/config.env (mode 600).
"""

from __future__ import annotations

import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path

CONFIG = Path.home() / ".config" / "kindle-reader" / "config.env"
TEMPLATE = """\
# kindle-reader email settings. Keep this file private.

# Your Kindle's address. Amazon > Manage Your Content and Devices > Preferences >
# Personal Document Settings. It looks like something@kindle.com.
KINDLE_EMAIL=

# The address that sends the books. It must be on the "Approved Personal Document
# E-mail List" on that same Amazon page, or Amazon silently ignores the email.
SMTP_USER=

# Usually an *app password* from that email provider, not your normal password.
# Easiest: run ./kindle --setup, which asks for everything and keeps the password hidden.
SMTP_PASSWORD=

SMTP_HOST=smtp.gmail.com
SMTP_PORT=465

# Email-in (./kindle --watch): links and files sent to INBOX_ADDRESS from one of the
# ALLOWED_SENDERS (comma-separated) are added to this month's issue of MAGAZINE_NAME.
# INBOX_ADDRESS must arrive in SMTP_USER's mailbox; on Gmail, name+kindle@gmail.com does.
INBOX_ADDRESS=
ALLOWED_SENDERS=
IMAP_HOST=imap.gmail.com
MAGAZINE_NAME=Reading Digest
"""
REQUIRED = ("KINDLE_EMAIL", "SMTP_USER", "SMTP_PASSWORD")


@dataclass
class Provider:
    host: str | None  # None: this provider no longer accepts password logins from apps
    port: int
    help: str


_GOOGLE = Provider("smtp.gmail.com", 465, "a Google app password (https://myaccount.google.com/apppasswords; "
                   "needs 2-Step Verification), not your normal password.")
_YAHOO = Provider("smtp.mail.yahoo.com", 465, "a Yahoo app password (Account Info > Account security > "
                  "Generate app password), not your normal password.")
_ICLOUD = Provider("smtp.mail.me.com", 587, "an app-specific password (https://account.apple.com > "
                   "Sign-In and Security > App-Specific Passwords), not your normal password.")
_MICROSOFT = Provider(None, 587, "Outlook, Hotmail and Live accounts no longer let apps sign in with a "
                      "password, so sending from this address will most likely fail. A Gmail, Yahoo or "
                      "iCloud address works.")
_ZOHO = Provider("smtp.zoho.com", 465, "a Zoho app password (Account > Security > App Passwords) if you "
                 "use two-factor sign-in, otherwise your normal password.")
_FASTMAIL = Provider("smtp.fastmail.com", 465, "a Fastmail app password (Settings > Privacy & Security > "
                     "App passwords).")
PROVIDERS = {
    "gmail.com": _GOOGLE, "googlemail.com": _GOOGLE,
    "yahoo.com": _YAHOO, "yahoo.co.in": _YAHOO, "yahoo.co.uk": _YAHOO, "ymail.com": _YAHOO,
    "icloud.com": _ICLOUD, "me.com": _ICLOUD, "mac.com": _ICLOUD,
    "outlook.com": _MICROSOFT, "hotmail.com": _MICROSOFT, "live.com": _MICROSOFT, "msn.com": _MICROSOFT,
    "outlook.in": _MICROSOFT, "hotmail.co.uk": _MICROSOFT,
    "zoho.com": _ZOHO, "zohomail.in": _ZOHO,
    "fastmail.com": _FASTMAIL,
}
MAX_BYTES = 24_000_000  # Gmail rejects messages over 25 MB


class SendError(Exception):
    pass


def ensure_config() -> None:
    if not CONFIG.exists():
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(TEMPLATE, encoding="utf-8")
        CONFIG.chmod(0o600)


def load_config() -> dict:
    ensure_config()
    cfg = {}
    for line in CONFIG.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.strip().startswith("#"):
            cfg[key.strip()] = value.strip().strip("\"'")
    return cfg


def save_config(updates: dict) -> None:
    """Set keys in the config file, keeping its comments and other settings."""
    ensure_config()
    lines = CONFIG.read_text(encoding="utf-8").splitlines()
    done = set()
    for i, line in enumerate(lines):
        key = line.partition("=")[0].strip()
        if key in updates and "=" in line and not line.lstrip().startswith("#"):
            lines[i] = f"{key}={updates[key]}"
            done.add(key)
    lines += [f"{k}={v}" for k, v in updates.items() if k not in done]
    CONFIG.write_text("\n".join(lines) + "\n", encoding="utf-8")
    CONFIG.chmod(0o600)


def magazine_name(cfg: dict) -> str:
    return (cfg.get("MAGAZINE_NAME") or "Reading Digest").strip()


def missing(cfg: dict) -> list[str]:
    return [k for k in REQUIRED if not cfg.get(k)]


def _connect(cfg: dict) -> smtplib.SMTP:
    host = cfg.get("SMTP_HOST") or "smtp.gmail.com"
    port = int(cfg.get("SMTP_PORT") or 465)
    ctx = ssl.create_default_context()
    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, context=ctx, timeout=60)
        else:
            server = smtplib.SMTP(host, port, timeout=60)
            server.starttls(context=ctx)
        server.login(cfg["SMTP_USER"], cfg["SMTP_PASSWORD"].replace(" ", ""))
    except smtplib.SMTPAuthenticationError as e:
        raise SendError(
            "The email login was refused. Check SMTP_USER, and that SMTP_PASSWORD is an app "
            f"password from your email provider, not your normal password. ({e.smtp_code})"
        ) from e
    except (OSError, smtplib.SMTPException) as e:
        raise SendError(f"Couldn't connect to {host}:{port}: {e}") from e
    return server


def check(cfg: dict) -> None:
    """Log in to the mail server without sending anything."""
    _connect(cfg).quit()


def reply(to: str, subject: str, body: str, cfg: dict, in_reply_to: str = "", references: str = "") -> None:
    """Send a short plain-text reply that Gmail threads with the original email."""
    msg = EmailMessage()
    msg["From"] = cfg["SMTP_USER"]
    msg["To"] = to
    msg["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = f"{references} {in_reply_to}".strip()
    msg.set_content(body)
    server = _connect(cfg)
    try:
        server.send_message(msg)
    except smtplib.SMTPException as e:
        raise SendError(f"The reply didn't go through: {e}") from e
    finally:
        try:
            server.quit()
        except smtplib.SMTPException:
            pass


def send(epub: Path, title: str, cfg: dict) -> None:
    data = epub.read_bytes()
    if len(data) > MAX_BYTES:
        raise SendError(f"{epub.name} is {len(data) / 1e6:.0f} MB; email can carry about 24 MB.")
    msg = EmailMessage()
    msg["From"] = cfg["SMTP_USER"]
    msg["To"] = cfg["KINDLE_EMAIL"]
    msg["Subject"] = title
    msg.set_content(f"{title}\n\nSent with kindle-reader.")
    msg.add_attachment(data, maintype="application", subtype="epub+zip", filename=epub.name)
    server = _connect(cfg)
    try:
        server.send_message(msg)
    except smtplib.SMTPException as e:
        raise SendError(f"The email didn't go through: {e}") from e
    finally:
        try:
            server.quit()
        except smtplib.SMTPException:
            pass
