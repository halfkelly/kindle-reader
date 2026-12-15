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
# Digests, one per person: digests/<id>.env holds that person's ALLOWED_SENDERS and MAGAZINE_NAME
# (and optionally KINDLE_EMAIL). Everyone emails the same INBOX_ADDRESS; the sender's address
# decides which digest an email goes into. Everything else is shared, from CONFIG.
DIGESTS_DIR = CONFIG.parent / "digests"
DIGEST_KEYS = ("ALLOWED_SENDERS", "MAGAZINE_NAME", "KINDLE_EMAIL")
DIGEST_TEMPLATE = """\
# A digest for kindle-reader. Everyone emails the same inbox address (INBOX_ADDRESS in
# ../config.env); mail from the addresses below goes into this digest.

# Who this digest is for: the addresses they send from (comma-separated). An address can
# belong to only one digest.
ALLOWED_SENDERS=

# The magazine's name, e.g. "Sam's Digest". Must differ from your other digests.
MAGAZINE_NAME=

# Uncomment to deliver this digest to a different Kindle (that Amazon account must approve
# SMTP_USER from ../config.env as a sender). Default: KINDLE_EMAIL from ../config.env.
# KINDLE_EMAIL=
"""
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

# Email-in (./kindle --watch): links and files sent to INBOX_ADDRESS are added to this month's
# issue of the sender's digest. INBOX_ADDRESS must arrive in SMTP_USER's mailbox; on Gmail,
# name+kindle@gmail.com does. Each person's digest (who sends, the magazine's name) is a file in
# digests/: create one with ./kindle --setup --digest <name>.
INBOX_ADDRESS=
IMAP_HOST=imap.gmail.com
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


def read_env(path: Path) -> dict:
    cfg = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition("=")
        if sep and not key.strip().startswith("#"):
            cfg[key.strip()] = value.strip().strip("\"'")
    return cfg


def load_config() -> dict:
    ensure_config()
    return read_env(CONFIG)


def senders(d: dict) -> set[str]:
    return {a.strip().lower() for a in (d.get("ALLOWED_SENDERS") or "").split(",") if a.strip()}


def digests(cfg: dict) -> list[dict]:
    """Every digest as a complete config: one per digests/<id>.env, in name order.

    A digest sets only its senders, magazine name and (optionally) Kindle; the mailbox, inbox
    address and sending account are shared. Each gets DIGEST (its id) and LIBRARY_SLUG (its folder
    under library/). Raises SendError if two digests share a sender or a magazine name.

    An older single-person setup, with ALLOWED_SENDERS in config.env itself, counts as a digest
    called "main".
    """
    from .book import slugify

    found = []
    if cfg.get("ALLOWED_SENDERS"):
        found.append({**cfg, "DIGEST": "main", "LIBRARY_SLUG": slugify(magazine_name(cfg))})
    for path in sorted(DIGESTS_DIR.glob("*.env")):
        own = {k: v for k, v in read_env(path).items() if k in DIGEST_KEYS and v}
        gaps = [k for k in ("ALLOWED_SENDERS", "MAGAZINE_NAME") if not own.get(k)]
        if gaps:
            raise SendError(f"Digest {path.stem!r} is missing {', '.join(gaps)} in {path}")
        found.append({**cfg, **own, "DIGEST": path.stem, "LIBRARY_SLUG": slugify(own["MAGAZINE_NAME"])})
    owner: dict[str, str] = {}
    for d in found:
        for address in senders(d):
            if address in owner:
                raise SendError(f"{address} is a sender in both the {owner[address]!r} and {d['DIGEST']!r} digests.")
            owner[address] = d["DIGEST"]
        if [x["LIBRARY_SLUG"] for x in found].count(d["LIBRARY_SLUG"]) > 1:
            raise SendError(f"Two digests are called {magazine_name(d)!r}; give each its own MAGAZINE_NAME.")
    return found


def digest_for(sender: str, all_digests: list[dict]) -> dict | None:
    """The digest whose ALLOWED_SENDERS includes this address, if any."""
    sender = sender.strip().lower()
    return next((d for d in all_digests if sender in senders(d)), None)


def default_digest(cfg: dict) -> dict:
    """The only digest; with several, the caller must say which (--digest)."""
    found = digests(cfg)
    if len(found) == 1:
        return found[0]
    if not found:
        raise SendError("No digest is set up yet. Create one: ./kindle --setup --digest <name>")
    names = " or ".join(f"--digest {d['DIGEST']}" for d in found)
    raise SendError(f"There are {len(found)} digests; say which one with {names}.")


def drop_config_keys(keys: tuple, path: Path = CONFIG) -> None:
    """Remove settings from a config file (e.g. ones that moved into a digest file)."""
    lines = path.read_text(encoding="utf-8").splitlines()
    kept = [line for line in lines if line.partition("=")[0].strip() not in keys or line.lstrip().startswith("#")]
    path.write_text("\n".join(kept) + "\n", encoding="utf-8")
    path.chmod(0o600)


def pick_digest(cfg: dict, name: str) -> dict:
    """The digest with this id (digests/<id>.env) or this magazine name."""
    for d in digests(cfg):
        if name.lower() in (d["DIGEST"].lower(), magazine_name(d).lower()):
            return d
    known = ", ".join(d["DIGEST"] for d in digests(cfg))
    raise SendError(f"No digest called {name!r}. Known digests: {known}.")


def save_config(updates: dict, path: Path = CONFIG, template: str = TEMPLATE) -> None:
    """Set keys in a config file, keeping its comments and other settings."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(template, encoding="utf-8")
    lines = path.read_text(encoding="utf-8").splitlines()
    done = set()
    for i, line in enumerate(lines):
        key = line.partition("=")[0].strip()
        if key in updates and "=" in line and not line.lstrip().startswith("#"):
            lines[i] = f"{key}={updates[key]}"
            done.add(key)
    lines += [f"{k}={v}" for k, v in updates.items() if k not in done]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(0o600)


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
