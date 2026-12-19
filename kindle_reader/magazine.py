"""The monthly magazine, e.g. "Reading Digest — December 2026".

Every item becomes one article appended to the current month's issue, and the whole issue is
rebuilt so it can be resent. Layout on disk:

    library/<magazine>/<YYYY-MM>/
        items/007-some-title/part.html   article 7: <h1>, byline, content. Edit it, then `./kindle --issue`.
        items/007-some-title/meta.json
        images/a007-img001.jpg           article 7's images (the prefix keeps articles apart)
        book.html, cover.jpg, <magazine>-<YYYY-MM>.epub   regenerated on every change
        sent.json                         the last version emailed to the Kindle

Amazon keeps every emailed copy as a separate document, so each edition's title carries a version
and date, e.g. "Reading Digest — December 2026 (v3 · 13 Dec)", to tell old copies apart.

An issue that would get too big to email continues in a "<YYYY-MM>-part2" folder.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import re
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .book import E, inner_xhtml, make_article, nice_date, parse_body, shrink_images, slugify, write_book_html
from .epub import build, make_magazine_cover
from .sources import Draft, SourceError, load

ROOT = Path(__file__).resolve().parent.parent
LIBRARY = ROOT / "library"
SHRINK_AT = 18_000_000  # above this, re-encode the issue's images smaller
FULL_AT = 23_000_000  # above this (after shrinking), new articles start the next part


@dataclass
class AddResult:
    folder: Path
    epub: Path | None = None
    title: str = ""
    stats: dict = field(default_factory=dict)
    added: list[dict] = field(default_factory=list)  # meta.json of each new article (+ "input": its index in sources)
    failed: list[tuple[str, str]] = field(default_factory=list)  # (source, reason)
    failed_inputs: list[int] = field(default_factory=list)  # index in sources of each failure


@contextmanager
def library_lock():
    """Serialise changes to the library between the command line and the inbox watcher."""
    LIBRARY.mkdir(exist_ok=True)
    with open(LIBRARY / ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def part_number(folder: Path) -> int:
    m = re.search(r"-part(\d+)$", folder.name)
    return int(m.group(1)) if m else 1


def issue_folder(name: str, month: str = "", slug: str = "") -> Path:
    """The folder of a month's issue (its latest part). month is YYYY-MM; default: this month.

    slug is the magazine's folder under library/ (default: from its name).
    """
    month = month or dt.date.today().strftime("%Y-%m")
    if not re.fullmatch(r"\d{4}-\d{2}", month):
        raise SourceError(f"Issue months look like 2026-12, not {month!r}.")
    base = LIBRARY / (slug or slugify(name))
    parts = sorted(base.glob(f"{month}-part*"), key=part_number)
    return parts[-1] if parts else base / month


def items(folder: Path) -> list[Path]:
    return sorted(d for d in (folder / "items").glob("[0-9][0-9][0-9]-*") if (d / "part.html").is_file())


def next_number(folder: Path) -> int:
    """Article numbers continue across all parts of a month."""
    used = [
        int(d.name[:3])
        for part in folder.parent.glob(f"{folder.name[:7]}*")
        for d in (part / "items").glob("[0-9][0-9][0-9]-*")
    ]
    return max(used, default=0) + 1


def add(
    sources: list[str | Draft],
    name: str,
    title: str = "",
    author: str = "",
    log=print,
    slug: str = "",
    month: str = "",
) -> AddResult:
    """Append each source (URL, file path or ready Draft) as an article and rebuild the issue.

    month (YYYY-MM) picks the issue; by default this month's. Mail that waited while the watcher was
    down passes the month it was sent in, so it lands in that month's issue.
    """
    with library_lock():
        folder = issue_folder(name, month, slug)
        result = AddResult(folder)
        new: list[int] = []
        tmp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=LIBRARY))
        try:
            for index, src in enumerate(sources):
                label = src if isinstance(src, str) else (src.source or src.title)
                number = 0
                try:
                    log(f"  Reading {label}")
                    draft = load(src, tmp) if isinstance(src, str) else src
                    number = next_number(folder)
                    meta, body = make_article(
                        draft, folder, f"a{number:03d}-", title=title if len(sources) == 1 else "", author=author
                    )
                    if meta["words"] < 15 and not meta["images"]:
                        raise SourceError("Almost no text came out of it.")
                    item = folder / "items" / f"{number:03d}-{slugify(meta['title'], 40)}"
                    item.mkdir(parents=True)
                    (item / "part.html").write_text(inner_xhtml(body), encoding="utf-8")
                    meta.update(number=number, added=dt.datetime.now().isoformat(timespec="seconds"))
                    (item / "meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False), encoding="utf-8")
                    result.added.append({**meta, "input": index})
                    new.append(number)
                except Exception as e:  # one bad source must not stop the others (the watcher runs unattended)
                    reason = str(e) if isinstance(e, SourceError) else f"Unexpected error: {type(e).__name__}: {e}"
                    result.failed.append((label, reason))
                    result.failed_inputs.append(index)
                    if number:
                        for leftover in (folder / "images").glob(f"a{number:03d}-*"):
                            leftover.unlink()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if not new:
            return result
        _fill(result, folder, name)
        if result.stats["bytes"] > FULL_AT and len(items(folder)) > len(new):
            # The new articles would make the issue too big to email: they start the next part instead.
            nxt = folder.parent / f"{folder.name[:7]}-part{part_number(folder) + 1}"
            (nxt / "images").mkdir(parents=True, exist_ok=True)
            for number in new:
                for d in (folder / "items").glob(f"{number:03d}-*"):
                    (nxt / "items").mkdir(exist_ok=True)
                    shutil.move(str(d), nxt / "items" / d.name)
                for img in (folder / "images").glob(f"a{number:03d}-*"):
                    shutil.move(str(img), nxt / "images" / img.name)
            _rebuild(folder, name)  # the earlier, already-sent contents
            result.folder = nxt
            _fill(result, nxt, name)
        return result


def _fill(result: AddResult, folder: Path, name: str) -> None:
    result.epub, result.title, result.stats = _rebuild(folder, name)


def sent_version(folder: Path) -> int:
    try:
        return int(json.loads((folder / "sent.json").read_text(encoding="utf-8"))["version"])
    except (OSError, ValueError, KeyError):
        return 0


def mark_sent(epub: Path, version: int) -> None:
    """Record that this edition reached the Kindle, so the next one gets the next version number."""
    with library_lock():
        if version > sent_version(epub.parent):
            data = {"version": version, "sent": dt.datetime.now().isoformat(timespec="seconds")}
            (epub.parent / "sent.json").write_text(json.dumps(data), encoding="utf-8")


def rebuild_issue(name: str, month: str = "", slug: str = "") -> tuple[Path, str, dict]:
    """Rebuild a month's issue (its latest part) from its article files, e.g. after hand edits."""
    return rebuild_folder(issue_folder(name, month, slug), name)


def rebuild_folder(folder: Path, name: str) -> tuple[Path, str, dict]:
    with library_lock():
        if not items(folder):
            raise SourceError(f"There's no issue with articles in {folder}.")
        return _rebuild(folder.resolve(), name)


def main_language(metas: list[dict]) -> str:
    """The language most of the issue's words are in (the EPUB may still label it English)."""
    words: dict[str, int] = {}
    for m in metas:
        lang = m.get("lang") or "en"
        words[lang] = words.get(lang, 0) + int(m.get("words") or 0)
    return max(words, key=words.get) if words else "en"


def _rebuild(folder: Path, name: str, allow_shrink: bool = True) -> tuple[Path, str, dict]:
    articles = items(folder)
    metas = [json.loads((a / "meta.json").read_text(encoding="utf-8")) for a in articles]
    body = E("body")
    for a in articles:
        for child in list(parse_body((a / "part.html").read_text(encoding="utf-8"))):
            body.append(child)
    year, month = (int(x) for x in folder.name[:7].split("-"))
    month_name = dt.date(year, month, 1).strftime("%B")
    part = part_number(folder)
    label = f"{month_name} {year}" + (f", Part {part}" if part > 1 else "")
    n = len(articles)
    today = dt.date.today()
    version = sent_version(folder) + 1  # only an edition that is actually sent uses up a number
    edition = f"v{version} · {today.day} {today:%b}"
    meta = {
        "title": f"{name} — {label} ({edition})",
        "author": name,
        "lang": main_language(metas),
        "chapter_langs": [m.get("lang") or "en" for m in metas],
        "key": f"{folder.parent.name}-{folder.name}",
        "subtitle": f"Version {version} · {n} article{'s' if n != 1 else ''} · updated {nice_date(today.isoformat())}",
    }
    write_book_html(folder / "book.html", meta, body)
    cover = make_magazine_cover(
        name, month_name + (f" · Part {part}" if part > 1 else ""), str(year), version, nice_date(today.isoformat()), n
    )
    # Amazon may name the document after the file, so the file name is the full title too
    # (plain characters only: "Reading Digest - December 2026 (v4, 15 Dec).epub").
    file_title = re.sub(r"[^\w ,()'.-]+", "", meta["title"].replace("—", "-").replace(" · ", ", ").replace("·", ","))
    epub = folder / f"{' '.join(file_title.split())}.epub"
    for old in folder.glob("*.epub"):
        if old != epub:
            old.unlink()
    stats = build(folder, meta, body, epub, start_at_last=True, number_chapters=True, cover=cover, title_page=True)
    stats["articles"] = n
    stats["version"] = version
    if stats["bytes"] > SHRINK_AT and allow_shrink and (folder / "images").is_dir():
        shrink_images(folder / "images")
        return _rebuild(folder, name, allow_shrink=False)
    return epub, meta["title"], stats
