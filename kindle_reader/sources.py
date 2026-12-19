"""Read a source (web page, PDF, HTML file, markdown, plain text) into a Draft.

A Draft is the source's metadata plus an HTML fragment of its main content. Cleaning,
images and chapters are handled later, in book.py.
"""

from __future__ import annotations

import copy
import html
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import lxml.html
import requests

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
# Some sites block anything that isn't a browser; others (Wikimedia) block fake browsers.
BOT_UA = "kindle-reader/0.1 (personal e-reader converter)"


class SourceError(Exception):
    """A source could not be read. The message is shown to the user as-is."""


@dataclass
class Draft:
    title: str
    html: str  # main content as an HTML fragment (or a whole document)
    author: str = ""
    date: str = ""
    source: str = ""  # shown in the byline: a URL or a file name
    site: str = ""
    lang: str = ""
    base: str = ""  # URL or directory that relative image paths are resolved against
    url: str = ""  # the web address, if known; used for links and as an image fallback
    all_images_content: bool = False  # True for PDFs: thin images are equations, not page decoration
    notes: list[str] = field(default_factory=list)


def load(src: str, tmpdir: Path) -> Draft:
    if re.match(r"(?i)https?://", src):
        return load_url(src, tmpdir)
    path = Path(src).expanduser()
    if not path.is_file():
        raise SourceError(f"File not found: {src}")
    ext = path.suffix.lower()
    if ext == ".pdf":
        return load_pdf(path, tmpdir)
    if ext in (".html", ".htm", ".xhtml", ".shtml"):
        return load_html_file(path)
    if ext in (".md", ".markdown"):
        return load_markdown(path)
    if ext == ".txt":
        return load_text(path)
    raise SourceError(f"Don't know how to read {ext or 'extension-less'} files: {src}")


# ---------------------------------------------------------------- web pages


def http_get(url: str, *, uas=(UA, BOT_UA), timeout: int = 40, stream: bool = False, session=None):
    """GET, retrying with the other User-Agent if refused and waiting out a short rate limit."""
    get = (session or requests).get
    r = None
    for ua in uas:
        headers = {"User-Agent": ua, "Accept-Language": "en,*;q=0.5"}
        r = get(url, headers=headers, timeout=timeout, stream=stream)
        wait = r.headers.get("retry-after", "")
        if r.status_code == 429 and wait.isdigit() and int(wait) <= 5:
            time.sleep(int(wait))
            r = get(url, headers=headers, timeout=timeout, stream=stream)
        if r.status_code not in (403, 429):
            return r
    return r


def fetch(url: str, timeout=(15, 75)) -> requests.Response:
    """Download a page. Some sites take a minute to answer, so wait (connect, read) seconds and retry once."""
    try:
        try:
            r = http_get(url, timeout=timeout)
        except (requests.Timeout, requests.ConnectionError):
            time.sleep(3)
            r = http_get(url, timeout=timeout)
    except requests.Timeout as e:
        raise SourceError(f"{urlparse(url).netloc} took too long to respond. Try again later.") from e
    except requests.ConnectionError as e:
        raise SourceError(
            f"Couldn't reach {urlparse(url).netloc}. The address may be mistyped, or the site is down."
        ) from e
    except requests.RequestException as e:
        raise SourceError(f"Couldn't download {url}: {type(e).__name__}") from e
    if r.status_code in (401, 402, 403, 429):
        raise SourceError(
            f"{url} refused the download (HTTP {r.status_code}). If it needs a login or "
            "blocks bots, save the page in your browser (Ctrl+S) and use the .html file."
        )
    if r.status_code >= 400:
        raise SourceError(f"Couldn't download {url}: HTTP {r.status_code}")
    return r


def decode_html(data: bytes, declared: str | None = None) -> str:
    m = re.search(rb"""<meta[^>]+charset=["']?([\w-]+)""", data[:4096], re.I)
    for enc in (declared, m.group(1).decode("ascii", "ignore") if m else None, "utf-8"):
        if enc:
            try:
                return data.decode(enc)
            except (LookupError, UnicodeDecodeError):
                pass
    return data.decode("utf-8", errors="replace")


def load_url(url: str, tmpdir: Path) -> Draft:
    r = fetch(url)
    ctype = r.headers.get("content-type", "").lower()
    if "application/pdf" in ctype or r.content[:5] == b"%PDF-":
        folder = Path(tempfile.mkdtemp(prefix="dl-", dir=tmpdir))
        path = folder / "download.pdf"
        path.write_bytes(r.content)
        draft = load_pdf(path, tmpdir)
        draft.source = draft.url = url
        if draft.title == "download":
            draft.title = Path(urlparse(url).path).stem or urlparse(url).netloc
        return draft
    if ctype and "html" not in ctype and "xml" not in ctype:
        raise SourceError(f"{url} isn't a web page or a PDF (it's {ctype.split(';')[0]}).")
    m = re.search(r"charset=([\w-]+)", ctype)
    raw = decode_html(r.content, m.group(1) if m else None)
    return article_from_html(raw, url=r.url, base=r.url, source=url)


LAZY_ATTRS = ("data-src", "data-lazy-src", "data-original", "data-orig-file", "data-full-src", "data-hi-res-src")


def best_from_srcset(srcset: str) -> str | None:
    """Pick the largest candidate up to 1600px wide (URLs may contain bare commas)."""
    best, best_w, fallback = None, -1.0, None
    for part in re.split(r",\s+", srcset.strip()):
        bits = part.split()
        if not bits:
            continue
        fallback = fallback or bits[0]
        w = 0.0
        if len(bits) > 1:
            m = re.match(r"([\d.]+)([wx])$", bits[1])
            if m:
                w = float(m.group(1)) * (800 if m.group(2) == "x" else 1)
        if best_w < w <= 1600:
            best, best_w = bits[0], w
    return best or fallback


def unlazy_images(tree) -> None:
    """Point each img's src at the real, sharpest suitable image.

    Many sites load images with JavaScript (src is a placeholder) or offer bigger
    versions in srcset than the small default in src.
    """
    for img in tree.iter("img"):
        src = (img.get("src") or "").strip()
        if not src or src.startswith("data:") or re.search(r"(?i)placeholder|blank\.|spacer|lazy", src):
            for attr in LAZY_ATTRS:
                if img.get(attr):
                    img.set("src", img.get(attr).strip())
                    break
        srcset = img.get("srcset") or img.get("data-srcset") or img.get("data-lazy-srcset")
        best = best_from_srcset(srcset) if srcset else None
        if best:
            img.set("src", best)


# Page furniture that article extraction tends to keep: edit links, citation markers, nav boxes.
JUNK_CLASSES = (
    "mw-editsection", "reference", "noprint", "navbox", "mw-jump-link", "ambox", "hatnote",
    "infobox", "sidebar", "share-buttons", "sharedaddy", "post-share", "subscription-widget", "related-posts",
)
JUNK_XPATH = " | ".join(f"//*[contains(concat(' ', normalize-space(@class), ' '), ' {c} ')]" for c in JUNK_CLASSES)

# Lines that news sites leave in the article text: buttons, ad labels, "also read" links, end markers.
# A paragraph is dropped only when its whole text matches.
BOILERPLATE = re.compile(
    r"(sign in|log ?in|sign up|subscribe( now)?|advertisement|advertisment|ad|x|close|share( this)?( article)?"
    r"|follow us( on)?.*|topics:?|tags:?|read more|also read\b.*|recommended( for you)?|trending( now)?"
    r"|.{0,80}\bclick here to (join|subscribe|follow)\b.*"  # "For more news, click here to join our WhatsApp channel"
    r"|-+\s*(समाप्त|the end|end)\s*-+"  # "---- समाप्त ----" (Hindi: "the end")
    # Hindi "also read/see: <other article>". No \b here: Python doesn't count Hindi vowel signs as
    # word characters, so a word boundary never matches after a word like "पढ़ें".
    r"|(यह|ये) भी (पढ़ें|पढ़िए|देखें)\s*[:|–-].*)",
    re.I,
)


def drop_boilerplate(body_html: str) -> str:
    """Remove paragraphs and list items that are only site furniture (see BOILERPLATE)."""
    root = lxml.html.fragment_fromstring(body_html, create_parent="div")
    for el in list(root.iter("p", "div", "li", "h2", "h3", "h4", "h5", "h6", "span")):
        if el.getparent() is None or el.find(".//img") is not None:
            continue
        text = re.sub(r"\s+", " ", el.text_content()).strip()
        if text and BOILERPLATE.fullmatch(text):
            el.drop_tree()
    return "".join(lxml.html.tostring(child, encoding="unicode") for child in root)


def article_from_html(raw: str, url: str = "", base: str = "", source: str = "") -> Draft:
    import trafilatura

    raw = re.sub(r"^\s*<\?xml[^>]*\?>", "", raw)
    try:
        tree = lxml.html.document_fromstring(raw)
    except (lxml.etree.ParserError, ValueError) as e:
        raise SourceError(f"Couldn't parse the page: {e}") from e
    unlazy_images(tree)
    for el in tree.xpath(JUNK_XPATH):
        if el.getparent() is not None:
            el.drop_tree()
    meta = trafilatura.extract_metadata(copy.deepcopy(tree), default_url=url or None)
    body = trafilatura.extract(
        tree,
        url=url or None,
        output_format="html",
        include_images=True,
        include_links=True,
        include_formatting=True,
        include_tables=True,
        favor_recall=True,
    )
    if body:
        body = drop_boilerplate(body)
    text_len = len(lxml.html.fromstring(body).text_content().strip()) if body else 0
    if text_len < 150:
        raise SourceError(
            "Couldn't find the article text on that page. It may be built by JavaScript or "
            "need a login. Save the page in your browser (Ctrl+S, 'Webpage, Complete') and "
            "use the .html file, or print the page to PDF."
        )
    page_title = (tree.findtext(".//title") or "").strip()
    page_url = (meta.url if meta and meta.url else "") or url
    return Draft(
        title=((meta.title if meta else "") or page_title or "Untitled").strip(),
        html=body,
        author=(meta.author if meta else "") or "",
        date=(meta.date if meta else "") or "",
        source=source or page_url,
        site=(meta.sitename if meta else "") or (urlparse(page_url).netloc if page_url else ""),
        lang=tree.get("lang") or "",
        base=base,
        url=page_url if page_url.startswith("http") else "",
    )


def load_html_file(path: Path) -> Draft:
    draft = article_from_html(decode_html(path.read_bytes()), base=str(path.parent))
    if not draft.source:
        draft.source = path.name
    return draft


# ---------------------------------------------------------------- markdown and text


def front_matter(text: str) -> tuple[dict, str]:
    m = re.match(r"\A---\s*\n(.*?)\n---\s*\n", text, re.S)
    if not m:
        return {}, text
    meta = {}
    for line in m.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep:
            meta[key.strip().lower()] = value.strip().strip("\"'")
    return meta, text[m.end():]


def first_heading(body_html: str) -> str:
    m = re.search(r"<h1[^>]*>(.*?)</h1>", body_html, re.S | re.I)
    return " ".join(html.unescape(re.sub(r"<[^>]+>", "", m.group(1))).split()) if m else ""


def nice_stem(path: Path) -> str:
    return re.sub(r"[_-]+", " ", path.stem).strip() or path.name


def markdown_to_html(text: str, smart_quotes: bool = True) -> str:
    import markdown

    extensions = ["extra", "sane_lists"] + (["smarty"] if smart_quotes else [])
    return markdown.markdown(text, extensions=extensions)


def load_markdown(path: Path) -> Draft:
    meta, text = front_matter(path.read_text(encoding="utf-8", errors="replace"))
    body = markdown_to_html(text)
    return Draft(
        title=meta.get("title") or first_heading(body) or nice_stem(path),
        html=body,
        author=meta.get("author", ""),
        date=meta.get("date", ""),
        source=meta.get("source", ""),
        site=meta.get("site", ""),
        lang=meta.get("lang", ""),
        base=str(path.parent),
    )


def load_text(path: Path) -> Draft:
    text = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
    paras = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    body = "\n".join(f"<p>{html.escape(' '.join(p.split()))}</p>" for p in paras)
    return Draft(title=nice_stem(path), html=body, source=path.name, base=str(path.parent))


# ---------------------------------------------------------------- PDF

BAD_PDF_TITLE = re.compile(
    r"(?i)(\.(docx?|pdf|indd|tex|dvi|pptx?)$|^microsoft (word|powerpoint)|^untitled|^document\d*$|^slide \d)"
)


def load_pdf(path: Path, tmpdir: Path) -> Draft:
    import pymupdf
    import pymupdf4llm

    # Work on a copy with a plain name: image file names are derived from it, and
    # spaces in them would break the markdown image syntax.
    folder = Path(tempfile.mkdtemp(prefix="pdf-", dir=tmpdir))
    safe = folder / "source.pdf"
    shutil.copyfile(path, safe)
    try:
        doc = pymupdf.open(safe)
    except Exception as e:  # pymupdf raises a variety of errors for broken files
        raise SourceError(f"Couldn't open the PDF: {e}") from e
    if doc.needs_pass:
        raise SourceError("That PDF is password-protected.")
    chars = sum(len(page.get_text("text").strip()) for page in doc)
    if chars < 50 * doc.page_count:
        raise SourceError(
            "This PDF seems to be scanned page images with no text in it. Reading it needs "
            "OCR (text recognition), which isn't set up yet."
        )
    md = pymupdf4llm.to_markdown(
        doc,
        header=False,  # drop running headers and footers
        footer=False,
        write_images=True,
        image_path=str(folder),
        dpi=150,
        table_output="html",
        use_ocr=False,
        show_progress=doc.page_count > 40,
    )
    # The layout engine repeats the text found inside pictures; the picture already shows it.
    md = re.sub(r"<!-- Start of picture text -->.*?<!-- End of picture text -->", "", md, flags=re.S)
    # "Strikethrough" in PDFs is nearly always a misread line, such as the bar of a square root.
    md = re.sub(r"~~(.*?)~~", r"\1", md)
    # Image paths come out relative to the current directory; point them into `folder` instead.
    md = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", lambda m: f"![{m.group(1)}]({Path(m.group(2)).name})", md)
    body = markdown_to_html(md, smart_quotes=False)
    meta = doc.metadata or {}
    meta_title = (meta.get("title") or "").strip()
    if len(meta_title) < 4 or BAD_PDF_TITLE.search(meta_title):
        meta_title = ""
    return Draft(
        title=meta_title or first_heading(body) or nice_stem(path),
        html=body,
        author=(meta.get("author") or "").strip(),
        source=path.name,
        base=str(folder),
        all_images_content=True,
    )
