"""Command line: ./kindle SOURCE... [options]"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import tempfile
import unicodedata
from pathlib import Path

from . import send as mail
from .book import is_book_html, make_book, read_book_html, write_book_html
from .epub import BuildError, build
from .sources import SourceError, load

ROOT = Path(__file__).resolve().parent.parent
LIBRARY = ROOT / "library"


def slugify(s: str, maxlen: int = 60) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()
    return s[:maxlen].rstrip("-") or "document"


def pick_folder(slug: str, key: str) -> Path:
    """library/<slug>, reused when it holds the same source, otherwise a numbered variant."""
    for i in range(1, 1000):
        folder = LIBRARY / (slug if i == 1 else f"{slug}-{i}")
        book = folder / "book.html"
        if not folder.exists() or (book.exists() and read_book_html(book)[0].get("key") == key):
            return folder
    raise SystemExit("Too many books with the same name.")


def rebuild_target(src: str) -> Path | None:
    p = Path(src).expanduser()
    if p.is_dir() and (p / "book.html").is_file():
        return p / "book.html"
    if p.is_file() and p.suffix.lower() in (".html", ".htm") and is_book_html(p):
        return p
    return None


def rel(p: Path) -> str:
    try:
        return str(p.relative_to(Path.cwd()))
    except ValueError:
        return str(p)


def preview(epub: Path, pages: int) -> list[Path]:
    """Render the first pages roughly as a Kindle would, to check the result by eye."""
    import pymupdf

    out_dir = epub.parent / "preview"
    shutil.rmtree(out_dir, ignore_errors=True)
    out_dir.mkdir()
    doc = pymupdf.open(epub)
    doc.layout(width=340, height=500, fontsize=11)
    written = []
    for i in range(min(pages, doc.page_count)):
        path = out_dir / f"page-{i + 1:02d}.png"
        doc[i].get_pixmap(dpi=150).save(path)
        written.append(path)
    return written


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="kindle",
        description="Turn web pages, PDFs, HTML, markdown or text into a clean EPUB and email it to your Kindle.",
    )
    ap.add_argument(
        "sources",
        nargs="*",
        help="URLs or files (.pdf .html .md .txt). Several make one book, a chapter each. "
        "A library folder (or its book.html) is rebuilt after edits. An .epub is sent as it is.",
    )
    ap.add_argument("-t", "--title", default="", help="book title (default: the source's own)")
    ap.add_argument("-a", "--author", default="", help="author (default: the source's own)")
    ap.add_argument(
        "--chapters",
        choices=["auto", "split", "single"],
        default="auto",
        help="split at the top headings: auto (long documents only), always, or never",
    )
    ap.add_argument("-n", "--no-send", action="store_true", help="build the EPUB but don't email it")
    ap.add_argument("--preview", type=int, metavar="N", default=0, help="also render the first N pages as PNGs")
    ap.add_argument("--check", action="store_true", help="test the email settings without sending anything")
    ap.add_argument("--setup", action="store_true", help="enter the email settings (asks; the password stays hidden)")
    args = ap.parse_args(argv)

    cfg = mail.load_config()
    if args.setup:
        return setup(cfg)
    if args.check:
        if missing(cfg):
            return 1
        try:
            mail.check(cfg)
        except mail.SendError as e:
            print(f"✗ {e}")
            return 1
        print(f"✓ Email settings work. Books will go from {cfg['SMTP_USER']} to {cfg['KINDLE_EMAIL']}.")
        return 0
    if not args.sources:
        ap.print_help()
        return 2

    try:
        if len(args.sources) == 1 and args.sources[0].lower().endswith(".epub"):
            epub = Path(args.sources[0]).expanduser()
            if not epub.is_file():
                raise SourceError(f"File not found: {epub}")
            title = args.title or epub.stem
        else:
            epub, title = convert(args)
    except (SourceError, BuildError) as e:
        print(f"✗ {e}")
        return 2

    if args.preview:
        pages = preview(epub, args.preview)
        print(f"  Preview: {rel(pages[0].parent)}/ ({len(pages)} pages)")

    if args.no_send:
        print("  Not sent (--no-send).")
        return 0
    if missing(cfg):
        return 1
    try:
        mail.send(epub, title, cfg)
    except mail.SendError as e:
        print(f"✗ Not sent: {e}")
        return 1
    print(f"✓ Emailed to {cfg['KINDLE_EMAIL']}. It usually shows up on the Kindle within a few minutes.")
    return 0


def setup(cfg: dict) -> int:
    """Ask for the email settings in the terminal, save them, then test the login."""
    import getpass

    if not sys.stdin.isatty():
        print(f"Run this in your own terminal: cd {ROOT} && ./kindle --setup")
        return 2
    print("Kindle email setup. Press Enter to keep the value in [brackets].\n")

    def ask(prompt: str, key: str, check) -> str:
        while True:
            value = input(f"{prompt} [{cfg.get(key, '')}]: ").strip() or cfg.get(key, "")
            problem = check(value)
            if not problem:
                return value
            print(f"  {problem}")

    kindle = ask(
        "Your Kindle's email address",
        "KINDLE_EMAIL",
        lambda v: None if re.fullmatch(r"[^@\s]+@(free\.)?kindle\.com", v) else "That should look like name@kindle.com.",
    )
    sender = ask(
        "Email address that sends the books",
        "SMTP_USER",
        lambda v: None if re.fullmatch(r"[^@\s]+@[^@\s]+\.[a-z]{2,}", v, re.I) else "That isn't an email address.",
    )
    domain = sender.rsplit("@", 1)[1].lower()
    provider = mail.PROVIDERS.get(domain)
    if provider and provider.host is None:
        print(f"\n  ⚠ {provider.help}")
        if input("  Try it anyway? [y/N]: ").strip().lower() != "y":
            print("Nothing saved.")
            return 1
        provider = None
    if provider:
        host, port, help_text = provider.host, provider.port, provider.help
    else:  # own domain or an unlisted provider: ask for its outgoing (SMTP) server
        print(f"\n{domain} isn't a provider I know. Its outgoing mail (SMTP) settings are in its help pages.")
        cfg.setdefault("SMTP_HOST", "smtp.gmail.com")
        host = ask("SMTP server (Google Workspace uses smtp.gmail.com)", "SMTP_HOST", lambda v: None if v else "Required.")
        port = ask("SMTP port (465 or 587)", "SMTP_PORT", lambda v: None if v in ("465", "587") else "Use 465 or 587.")
        help_text = "Use an app password if your provider offers them, otherwise your normal password."
    print(f"\nPassword for {sender}: {help_text}")
    print("Typing is hidden.")
    same_account = sender == cfg.get("SMTP_USER") and cfg.get("SMTP_PASSWORD")
    prompt = "Password (Enter keeps the current one): " if same_account else "Password: "
    password = getpass.getpass(prompt).replace(" ", "") or (cfg["SMTP_PASSWORD"] if same_account else "")
    if not password:
        print("✗ No password entered; nothing saved.")
        return 1
    mail.save_config(
        {"KINDLE_EMAIL": kindle, "SMTP_USER": sender, "SMTP_PASSWORD": password, "SMTP_HOST": host, "SMTP_PORT": str(port)}
    )
    print(f"\nSaved to {mail.CONFIG} (only your account can read it). Testing the login…")
    cfg = mail.load_config()
    try:
        mail.check(cfg)
    except mail.SendError as e:
        print(f"✗ {e}")
        return 1
    print(f"✓ Login works. Books will go from {sender} to {kindle}.")
    print(f"  Make sure {sender} is on Amazon's Approved Personal Document E-mail List.")
    return 0


def missing(cfg: dict) -> bool:
    gaps = mail.missing(cfg)
    if gaps:
        print(f"  Not sent: email isn't set up yet. Fill in {', '.join(gaps)} in {mail.CONFIG}")
    return bool(gaps)


def convert(args) -> tuple[Path, str]:
    target = rebuild_target(args.sources[0]) if len(args.sources) == 1 else None
    if target:
        meta, body = read_book_html(target)
        meta["title"] = args.title or meta["title"]
        meta["author"] = args.author or meta.get("author", "")
        folder = target.parent
        note = "rebuilt from your edited book.html"
    else:
        LIBRARY.mkdir(exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=LIBRARY))
        try:
            drafts = []
            for src in args.sources:
                print(f"  Reading {src}")
                drafts.append(load(src, tmp))
            key = " ".join(
                s if re.match(r"(?i)https?://", s) else str(Path(s).expanduser().resolve()) for s in args.sources
            )
            title = args.title or (drafts[0].title if len(drafts) == 1 else "")
            folder = pick_folder(slugify(title or drafts[0].title), key)
            shutil.rmtree(folder / "images", ignore_errors=True)
            folder.mkdir(parents=True, exist_ok=True)
            meta, body = make_book(drafts, folder, args.chapters, args.title, args.author)
            meta["key"] = key
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        dropped = int(meta.get("images_dropped", 0))
        note = f"skipped {dropped} image(s): decorations or unreadable" if dropped else ""
        write_book_html(folder / "book.html", meta, body)
    for old in folder.glob("*.epub"):
        old.unlink()
    epub = folder / f"{slugify(meta['title'])}.epub"
    stats = build(folder, meta, body, epub)
    print(f"✓ Built {rel(epub)}")
    print(
        f"  \"{meta['title']}\": {stats['chapters']} chapter(s), {stats['words']:,} words, "
        f"{stats['images']} image(s), {stats['bytes'] / 1024:,.0f} KB" + (f" ({note})" if note else "")
    )
    return epub, meta["title"]


if __name__ == "__main__":
    sys.exit(main())
