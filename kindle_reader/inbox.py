"""Email-in: links and files mailed to the inbox address are added to this month's issue.

`./kindle --watch` keeps an IMAP connection to the sending account's mailbox and, every 30 seconds,
looks for new mail to INBOX_ADDRESS from a known sender (other mail is never opened). The sender's address picks the digest (see send.digests): each
email from a known sender becomes one or more articles in that digest's issue; the issue is rebuilt
and emailed to the Kindle; a reply in the same thread says how it went; and the email gets a Gmail
label (Kindle/Sent, Kindle/Failed or Kindle/Ignored) so it is handled only once.
"""

from __future__ import annotations

import datetime as dt
import email
import email.policy
import fcntl
import html
import imaplib
import logging
import logging.handlers
import re
import sys
import tempfile
import time
from dataclasses import dataclass, field
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

import lxml.html

from . import magazine
from . import send as mail
from .sources import Draft, SourceError, article_from_html

LABELS = {"sent": "Kindle/Sent", "failed": "Kindle/Failed", "ignored": "Kindle/Ignored"}
ARTICLE_EXT = {".pdf", ".html", ".htm", ".md", ".markdown", ".txt"}
URL_RE = re.compile(r"https?://[^\s<>\"'()\[\]]+")
POLL_SECONDS = 30
LOOKBACK_DAYS = 90  # mail that waited this long (e.g. while the PC was off) is still picked up
HEARTBEAT_SECONDS = 3600  # log "still watching" this often, so a stalled watcher shows in the log
SHORT_BODY_WORDS = 60  # a body this short is "here's a link"; longer ones are the content itself
FORWARD_RE = re.compile(r"-{5,}\s*Forwarded message\s*-{5,}(.*?)(?:\n\s*\n|$)", re.S | re.I)
log = logging.getLogger("kindle.inbox")


@dataclass
class Request:
    """What one email asks for."""

    sender: str
    subject: str
    message_id: str = ""
    references: str = ""
    ignore_reason: str = ""  # set when the email isn't trusted: it is dropped without a reply
    files: list[tuple[str, bytes]] = field(default_factory=list)  # (file name, data), added as articles
    epubs: list[tuple[str, bytes]] = field(default_factory=list)  # can't be merged: sent as their own books
    links: list[str] = field(default_factory=list)
    body: Draft | None = None  # the email itself as an article (e.g. a forwarded newsletter)
    digest: dict | None = None  # the digest the sender belongs to: whose magazine this goes into
    sent: dt.datetime | None = None  # when it was sent (sender's clock): picks the month's issue
    uid: bytes = b""


# ---------------------------------------------------------------- reading an email


def main_only(cfg: dict) -> list[dict]:
    from .book import slugify

    return [{**cfg, "DIGEST": "main", "LIBRARY_SLUG": slugify(mail.magazine_name(cfg))}]


def trust_problem(msg, sender: str, cfg: dict, all_digests: list[dict] | None = None) -> tuple[dict | None, str]:
    """(the sender's digest, "") if the email can be trusted, else (None, why not)."""
    digest = mail.digest_for(sender, all_digests or main_only(cfg))
    if digest is None:
        return None, f"sender {sender or '(none)'} isn't in any digest's ALLOWED_SENDERS"
    results = [str(h) for h in msg.get_all("Authentication-Results") or []]
    if not results:
        # Mail from outside always gets the receiving server's verdict; mail an account sends to
        # itself doesn't. So no verdict is only fine for the mailbox's own address.
        own = (cfg.get("SMTP_USER") or "").lower()
        return (digest, "") if sender == own else (None, "no Authentication-Results on mail from another account")
    top = " ".join(results[0].split())  # the receiving server adds its verdict on top; lower ones could be forged
    domain = re.escape(sender.rsplit("@", 1)[1])
    if re.search(rf"\bdmarc=pass\b[^;]*header\.from={domain}\b", top, re.I) or re.search(
        rf"\bdkim=pass\b[^;]*header\.i=@{domain}\b", top, re.I
    ):
        return digest, ""
    return None, f"sender authentication didn't pass ({top[:160]})"


def clean_url(url: str) -> str:
    url = url.rstrip(".,;:!?*>")
    return re.sub(r"#:~:text=.*$", "", url)  # Chrome's "link to highlight" suffix


def body_text(msg) -> str:
    """The message text the sender wrote: quoted replies and the signature are dropped."""
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    content = part.get_content()
    if part.get_content_type() == "text/html":
        if not content.strip():
            return ""
        tree = lxml.html.document_fromstring(content)
        for quote in tree.xpath("//blockquote[contains(@class,'gmail_quote')]"):
            quote.drop_tree()
        content = tree.text_content() + "\n" + " ".join(a.get("href", "") for a in tree.iter("a"))
    content = re.split(r"\n\s*On\b[^\n]{0,200}(?:\n[^\n]{0,200})?\bwrote:\s*\n", "\n" + content, maxsplit=1)[0]
    content = "\n".join(line for line in content.splitlines() if not line.lstrip().startswith(">"))
    return re.split(r"\n-- ?\n", content, maxsplit=1)[0]


def email_as_draft(msg, subject: str) -> Draft:
    """Turn the email itself into an article, e.g. a newsletter forwarded to the inbox address."""
    title = re.sub(r"^((fwd?|fw|re)\s*:\s*)+", "", subject, flags=re.I).strip() or "Email"
    part = msg.get_body(preferencelist=("html", "plain"))
    content = part.get_content() if part is not None else ""
    author = ""
    if part is not None and part.get_content_type() == "text/plain":
        m = FORWARD_RE.search(content)
        if m:
            who = re.search(r"From:\s*\**([^<\n*]+?)\**\s*<", m.group(1))
            author = who.group(1).strip(" \"'") if who else ""
            content = content[: m.start()] + content[m.end():]
        paras = [p for p in re.split(r"\n\s*\n", content) if p.strip()]
        content = "".join(f"<p>{html.escape(' '.join(p.split()))}</p>" for p in paras)
    tree = lxml.html.document_fromstring(content or "<p></p>")
    for block in tree.xpath("//*[contains(@class,'gmail_attr')]"):  # Gmail's "Forwarded message" header
        who = re.search(r"From:\s*([^<\n]+?)\s*<", block.text_content())
        author = author or (who.group(1).strip(" \"'*") if who else "")
        block.drop_tree()
    for junk in tree.xpath("//*[contains(@class,'gmail_signature')]"):
        junk.drop_tree()
    raw = lxml.html.tostring(tree, encoding="unicode")
    try:
        draft = article_from_html(raw)
    except SourceError:  # some newsletters trip the article extractor: use the email as it is
        draft = Draft(title=title, html=raw)
    draft.title, draft.author = title, author or draft.author
    if not draft.source.startswith("http"):
        draft.source = draft.site = ""
    return draft


def parse_email(raw: bytes, cfg: dict, all_digests: list[dict] | None = None) -> Request:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    sender = parseaddr(str(msg.get("From", "")))[1].lower()
    subject = " ".join(str(msg.get("Subject", "")).split())
    req = Request(
        sender,
        subject,
        str(msg.get("Message-ID", "")).strip(),
        " ".join(str(msg.get("References", "")).split()),
    )
    try:
        req.sent = parsedate_to_datetime(str(msg["Date"])) if msg.get("Date") else None
    except (TypeError, ValueError):
        req.sent = None
    req.digest, req.ignore_reason = trust_problem(msg, sender, cfg, all_digests)
    if req.ignore_reason:
        return req
    for part in msg.iter_attachments():
        name = part.get_filename() or ""
        ext = Path(name).suffix.lower()
        data = part.get_payload(decode=True) or b""
        if ext == ".epub":
            req.epubs.append((name, data))
        elif ext in ARTICLE_EXT:
            req.files.append((name, data))
    text = body_text(msg)
    links = list(dict.fromkeys(clean_url(u) for u in URL_RE.findall(text)))
    if len(URL_RE.sub(" ", text).split()) <= SHORT_BODY_WORDS:
        req.links = links
    elif not req.files and not req.epubs:
        req.body = email_as_draft(msg, subject)
    return req


# ---------------------------------------------------------------- acting on it


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def safe_name(name: str) -> str:
    return re.sub(r"[^\w.\- ]", "_", Path(name).name)[:100] or "attachment"


def month_of(req: Request) -> str:
    """The month the email was sent in (on the sender's clock), e.g. "2026-12"; "" if unknown."""
    return req.sent.strftime("%Y-%m") if req.sent else ""


def process(req: Request, cfg: dict, workdir: Path) -> tuple[str, str]:
    """One email: add what it asks for, send the issue, and return (label key, reply text)."""
    if req.ignore_reason:
        return "ignored", ""
    return process_batch([req], cfg, workdir)[0]


NOTHING_FOUND = (
    "✗ I couldn't find a link or a file in your email.\n\n"
    "Put a link in the message, or attach a PDF, a saved web page (.html), or a .md or .txt file."
)


def process_batch(reqs: list[Request], cfg: dict, workdir: Path) -> list[tuple[str, str]]:
    """Emails for the same digest and month (e.g. several that waited while the PC was off).

    Everything is added in one go and the issue is emailed to the Kindle once, however many
    emails there were. Returns (label key, reply text) for each email, in order.
    """
    d = reqs[0].digest or cfg  # this sender's digest: its magazine, its Kindle
    done: list[list[str]] = [[] for _ in reqs]
    problems: list[list[str]] = [[] for _ in reqs]
    sources: list[str | Draft] = []
    owner: list[int] = []  # for each source, which email it came from
    shown: dict[int, str] = {}  # source index -> the name the sender knows (attachments)
    for i, req in enumerate(reqs):
        for fname, data in req.epubs:
            path = workdir / f"{i}-{safe_name(fname)}"
            path.write_bytes(data)
            try:
                mail.send(path, Path(fname).stem, d)
                done[i].append(f'✓ Sent "{fname}" to your Kindle as its own book (EPUBs can\'t be merged into the issue).')
            except mail.SendError as e:
                problems[i].append(f"✗ {fname}: {e}")
        for fname, data in req.files:
            path = workdir / f"{i}-{safe_name(fname)}"
            path.write_bytes(data)
            shown[len(sources)] = fname
            sources.append(str(path))
            owner.append(i)
        for link in req.links:
            sources.append(link)
            owner.append(i)
        if req.body is not None:
            sources.append(req.body)
            owner.append(i)
        if not req.files and not req.links and req.body is None and not req.epubs:
            problems[i].append(NOTHING_FOUND)
    if sources:
        result = magazine.add(
            sources, mail.magazine_name(d), log=log.info, slug=d.get("LIBRARY_SLUG", ""), month=month_of(reqs[0])
        )
        got_article = set()
        for meta in result.added:
            i = owner[meta["input"]]
            got_article.add(i)
            done[i].append(f'✓ Added "{meta["title"]}" (article {meta["number"]}, {meta["words"]:,} words)')
        for (src, reason), index in zip(result.failed, result.failed_inputs):
            problems[owner[index]].append(f"✗ {shown.get(index, src)}: {reason}")
        if result.added:
            try:
                mail.send(result.epub, result.title, d)
                magazine.mark_sent(result.epub, result.stats["version"])
                note = (
                    f"\n{result.title} ({plural(result.stats['articles'], 'article')}) is on its way to your Kindle. "
                    "It opens at the newest article."
                )
                for i in got_article:
                    done[i].append(note)
            except mail.SendError as e:
                for i in got_article:
                    problems[i].append(f"✗ The issue was updated but couldn't be emailed to the Kindle: {e}")
    return [
        ("sent" if done[i] else "failed", "\n".join(done[i] + ([""] if done[i] and problems[i] else []) + problems[i]))
        for i in range(len(reqs))
    ]


# ---------------------------------------------------------------- the mailbox


def all_mail_folder(imap) -> str:
    """Gmail's All Mail folder, found by its \\All flag (its name depends on the interface language)."""
    typ, rows = imap.list()
    for row in rows or []:
        line = row.decode(errors="replace") if isinstance(row, bytes) else str(row)
        if "\\All" in line:
            m = re.search(r'"([^"]+)"\s*$', line)
            if m:
                return f'"{m.group(1)}"'
    return "INBOX"


def connect(cfg: dict):
    imap = imaplib.IMAP4_SSL(cfg.get("IMAP_HOST") or "imap.gmail.com", timeout=60)
    imap.login(cfg["SMTP_USER"], cfg["SMTP_PASSWORD"].replace(" ", ""))
    for label in LABELS.values():
        imap.create(f'"{label}"')  # answers NO when it already exists; that's fine
    imap.kindle_folder = all_mail_folder(imap)
    refresh(imap)
    return imap


def refresh(imap) -> None:
    """Re-open All Mail. A long-lived connection doesn't reliably see new mail otherwise."""
    typ, _ = imap.select(imap.kindle_folder)
    if typ != "OK":
        raise imaplib.IMAP4.error(f"couldn't open {imap.kindle_folder}")


def check(imap, cfg: dict, all_digests: list[dict] | None = None) -> int:
    """Handle every new email to the inbox address; return how many were handled.

    Mail that piled up (e.g. while the PC was off) is gathered first, then handled per digest and
    month, so each issue is rebuilt and sent once, and each email still gets its own reply.
    """
    refresh(imap)
    # Only mail from known senders is ever opened, so the rest of the mailbox is left alone.
    # -in:drafts: Gmail saves drafts while you type, and they are addressed to the inbox too.
    known = sorted({a for d in (all_digests or main_only(cfg)) for a in mail.senders(d)})
    if not known:
        return 0
    query = f"to:{cfg['INBOX_ADDRESS'].lower()} from:({' OR '.join(known)}) -in:drafts newer_than:{LOOKBACK_DAYS}d"
    typ, data = imap.uid("SEARCH", "X-GM-RAW", f'"{query}"')
    if typ != "OK":
        raise imaplib.IMAP4.error(f"search failed: {data}")
    batches: dict[tuple, list[Request]] = {}
    handled = 0
    for uid in (data[0] or b"").split():  # oldest first
        typ, got = imap.uid("FETCH", uid, "(X-GM-LABELS)")
        blob = b" ".join(x if isinstance(x, bytes) else b" ".join(x) for x in got or [] if x)
        if any(label.encode() in blob for label in LABELS.values()) or b"\\Draft" in blob:
            continue  # already handled, or still a draft being written
        handled += 1
        req = read(imap, uid, cfg, all_digests)
        if req.ignore_reason:
            log.info(f"  ignored: {req.ignore_reason}")
            finish(imap, req, "ignored")
            continue
        batches.setdefault((req.digest["DIGEST"] if req.digest else "", month_of(req)), []).append(req)
    for group in batches.values():
        with tempfile.TemporaryDirectory(prefix=".mail-", dir=magazine.LIBRARY) as tmp:
            try:
                results = process_batch(group, cfg, Path(tmp))
            except Exception as e:
                log.exception("Processing failed")
                results = [("failed", f"✗ Something went wrong while making the book: {e}")] * len(group)
        for req, (label, text) in zip(group, results):
            log.info(f"  For {req.sender} ({req.subject!r}):")
            for line in text.splitlines():
                if line.strip():
                    log.info(f"    {line.strip()}")
            try:
                mail.reply(
                    req.sender, req.subject or "Your Kindle request", text, req.digest or cfg, req.message_id, req.references
                )
            except mail.SendError as e:
                log.warning(f"  couldn't send the reply: {e}")
            finish(imap, req, label)
    return handled


def read(imap, uid: bytes, cfg: dict, all_digests: list[dict] | None) -> Request:
    typ, got = imap.uid("FETCH", uid, "(BODY.PEEK[])")
    raw = next(part[1] for part in got if isinstance(part, tuple))
    try:
        req = parse_email(raw, cfg, all_digests)
    except Exception as e:  # a malformed email must not stop the watcher
        log.exception("Couldn't read an email")
        req = Request("", "", ignore_reason=f"unreadable: {e}")
    req.uid = uid
    whose = f" → {mail.magazine_name(req.digest)}" if req.digest else ""
    when = f", sent {req.sent:%d %b %H:%M}" if req.sent else ""
    log.info(f"Email from {req.sender or '?'}: {req.subject!r}{when}{whose}")
    return req


def finish(imap, req: Request, label: str) -> None:
    imap.uid("STORE", req.uid, "+X-GM-LABELS", f'("{LABELS[label]}")')
    imap.uid("STORE", req.uid, "+FLAGS", "(\\Seen)")
    log.info(f"  labelled {LABELS[label]}")


def setup_logging() -> None:
    magazine.LIBRARY.mkdir(exist_ok=True)
    log.setLevel(logging.INFO)
    if log.handlers:
        return
    fmt = logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S")
    to_file = logging.handlers.RotatingFileHandler(
        magazine.LIBRARY / "watch.log", maxBytes=1_000_000, backupCount=1, encoding="utf-8"
    )
    to_file.setFormatter(fmt)
    log.addHandler(to_file)
    if sys.stdout.isatty():
        to_screen = logging.StreamHandler(sys.stdout)
        to_screen.setFormatter(fmt)
        log.addHandler(to_screen)


def load_settings(last=None):
    """(config, digests), read fresh so changes apply without a restart; on a bad digest file, keep `last`."""
    cfg = mail.load_config()
    try:
        return cfg, mail.digests(cfg)
    except mail.SendError as e:
        log.warning(f"Digest settings problem: {e}. Keeping the previous digests.")
        return (cfg, last[1]) if last else (cfg, main_only(cfg))


def account(cfg: dict) -> tuple:
    """What the mailbox connection depends on; when it changes, reconnect."""
    return (cfg.get("IMAP_HOST") or "imap.gmail.com", cfg.get("SMTP_USER"), cfg.get("SMTP_PASSWORD"))


def describe(settings) -> None:
    cfg, all_digests = settings
    log.info(f"Watching for mail to {cfg.get('INBOX_ADDRESS')} in {cfg.get('SMTP_USER')} (every {POLL_SECONDS}s)")
    for d in all_digests:
        who = ", ".join(sorted(mail.senders(d))) or "nobody yet"
        log.info(f"  {mail.magazine_name(d)}: mail from {who}")


def watch(cfg: dict, once: bool = False) -> int:
    setup_logging()
    lock = open(magazine.LIBRARY / ".watch.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another watcher is already running.")
        return 1
    waiting = False
    while True:  # an incomplete setup (e.g. mid-switch to a new mailbox) is waited out, not fatal
        gaps = [k for k in ("INBOX_ADDRESS", *mail.REQUIRED) if not mail.load_config().get(k)]
        if not gaps:
            break
        if once:
            print(f"✗ Email-in isn't set up: fill in {', '.join(gaps)} in {mail.CONFIG} (or run ./kindle --setup).")
            return 1
        if not waiting:
            log.info(f"Waiting for settings: {', '.join(gaps)} missing in {mail.CONFIG} (run ./kindle --setup).")
            waiting = True
        time.sleep(POLL_SECONDS)
    settings = load_settings()
    describe(settings)
    delay = POLL_SECONDS
    while True:
        try:
            imap = connect(settings[0])
            connected_as = account(settings[0])
            delay = POLL_SECONDS
            checks, last_beat = 0, time.monotonic()
            try:
                while True:
                    check(imap, *settings)
                    checks += 1
                    if once:
                        return 0
                    if time.monotonic() - last_beat >= HEARTBEAT_SECONDS:
                        log.info(f"Still watching ({checks} checks so far on this connection).")
                        last_beat = time.monotonic()
                    time.sleep(POLL_SECONDS)
                    fresh = load_settings(settings)
                    if fresh != settings:
                        describe(fresh)
                    settings = fresh
                    if account(settings[0]) != connected_as:
                        log.info("The mailbox account changed: reconnecting.")
                        break
            finally:
                try:
                    imap.logout()
                except Exception:  # the connection may already be gone
                    pass
        except KeyboardInterrupt:
            log.info("Stopped.")
            return 0
        except Exception as e:  # dropped connections, timeouts, login trouble: wait and try again
            log.warning(f"Mail connection problem: {type(e).__name__}: {e}")
            if once:
                return 1
            time.sleep(delay)
            delay = min(delay * 2, 600)
            settings = load_settings(settings)  # pick up fixed settings, e.g. a new password
