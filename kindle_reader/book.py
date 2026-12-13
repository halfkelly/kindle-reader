"""Turn drafts into book.html: safe tags only, local images, one <h1> per chapter.

book.html is the editable middle step. Every conversion writes library/<slug>/book.html;
editing it and running `./kindle library/<slug>` rebuilds the EPUB from the edited copy.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import html
import io
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import lxml.html
import requests
from lxml import etree

from .sources import BOT_UA, UA, Draft, http_get

HEADINGS = ("h1", "h2", "h3", "h4", "h5", "h6")
# Removed together with everything inside them.
DROP = {
    "script", "style", "noscript", "iframe", "frame", "frameset", "form", "input", "button",
    "select", "textarea", "label", "svg", "math", "video", "audio", "canvas", "object", "embed",
    "nav", "template", "link", "meta", "head", "title", "source", "track", "map", "area",
    "dialog", "menu", "param", "base",
}
# Kept (with only whitelisted attributes).
KEEP = {
    "p", "br", "hr", *HEADINGS, "ul", "ol", "li", "dl", "dt", "dd", "blockquote", "pre", "code",
    "kbd", "samp", "var", "em", "i", "strong", "b", "u", "s", "del", "ins", "sub", "sup",
    "small", "mark", "q", "cite", "abbr", "dfn", "a", "img", "table", "thead", "tbody", "tfoot",
    "tr", "th", "td", "caption",
}
# Wrapper elements: unwrapped if they hold blocks, turned into <p> if they hold only text.
CONTAINERS = {
    "div", "section", "article", "main", "header", "footer", "figure", "center", "details",
    "summary", "address", "aside", "hgroup", "fieldset", "body", "html", "picture",
}
BLOCK = {
    "p", *HEADINGS, "ul", "ol", "dl", "li", "dt", "dd", "blockquote", "pre", "table", "hr",
    "caption", "thead", "tbody", "tfoot", "tr", "th", "td", *CONTAINERS, "figcaption",
}
CLASSES = {"byline", "caption", "figure"}
MAX_IMAGES = 150
BAD_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")


def slugify(s: str, maxlen: int = 60) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()
    return s[:maxlen].rstrip("-") or "document"


def norm(s: str | None) -> str:
    return " ".join((s or "").split())


def E(tag: str, text: str | None = None, **attrs):
    el = lxml.html.Element(tag, **attrs)
    el.text = text
    return el


def remove(node) -> None:
    """Remove an element but keep the text that follows it."""
    parent = node.getparent()
    if parent is None:
        return
    if node.tail:
        prev = node.getprevious()
        if prev is not None:
            prev.tail = (prev.tail or "") + node.tail
        else:
            parent.text = (parent.text or "") + node.tail
    parent.remove(node)


def parse_body(fragment: str):
    """Parse an HTML fragment or document and return its <body> element."""
    fragment = BAD_XML_CHARS.sub("", fragment or "")
    if not fragment.strip():
        return E("body")
    doc = lxml.html.document_fromstring(fragment)
    body = doc.find("body")
    if body is None:
        body = E("body")
        for child in list(doc):
            body.append(child)
    return body


# ---------------------------------------------------------------- cleaning


def clean(el, base_url: str = "") -> None:
    """Strip everything a Kindle doesn't need: scripts, styling, wrappers, attributes."""
    for child in list(el):
        tag = child.tag
        if not isinstance(tag, str):  # comments and processing instructions
            remove(child)
            continue
        tag = tag.lower()
        if tag in DROP:
            remove(child)
            continue
        clean(child, base_url)
        if tag == "figcaption":
            child.tag = "p"
            child.attrib.clear()
            child.set("class", "caption")
        elif tag in CONTAINERS:
            if any(isinstance(c.tag, str) and c.tag in BLOCK for c in child):
                child.drop_tag()
            elif norm(child.text_content()) or child.find(".//img") is not None:
                child.tag = "p"
                child.attrib.clear()
            else:
                remove(child)
        elif tag not in KEEP:
            child.drop_tag()
        else:
            fix_attrs(child, tag, base_url)


def fix_attrs(el, tag: str, base_url: str) -> None:
    keep = {}
    if tag == "a":
        href = (el.get("href") or "").strip()
        if base_url and href and not href.startswith(("#", "javascript:", "mailto:")):
            href = urljoin(base_url, href)
        if not href.startswith(("http://", "https://", "mailto:")):
            el.drop_tag()  # in-page anchors and script links go nowhere on a Kindle
            return
        keep["href"] = href
    elif tag == "img":
        keep["src"] = (el.get("src") or "").strip()
        keep["alt"] = el.get("alt") or ""
    elif tag in ("td", "th"):
        for k in ("colspan", "rowspan"):
            if (el.get(k) or "").isdigit():
                keep[k] = el.get(k)
    elif tag == "ol" and (el.get("start") or "").isdigit():
        keep["start"] = el.get("start")
    if tag == "p" and el.get("class") in CLASSES:
        keep["class"] = el.get("class")
    el.attrib.clear()
    el.attrib.update(keep)


def wrap_inline_runs(body) -> None:
    """Put loose text and inline elements at the top level into paragraphs."""
    out, run = [], None
    if body.text and body.text.strip():
        run = E("p", body.text)
    body.text = None
    for child in list(body):
        body.remove(child)
        if isinstance(child.tag, str) and child.tag not in BLOCK:
            if run is None:
                run = E("p")
            run.append(child)
            continue
        if run is not None:
            out.append(run)
            run = None
        tail, child.tail = child.tail, None
        out.append(child)
        if tail and tail.strip():
            run = E("p", tail)
    if run is not None:
        out.append(run)
    for child in out:
        child.tail = "\n"
        body.append(child)


def tidy(body) -> None:
    for h in list(body.iter(*HEADINGS)):
        for b in list(h.iter("strong", "b")):
            b.drop_tag()
        for br in list(h.iter("br")):
            br.tail = " " + (br.tail or "")
            br.drop_tree()
        if len(h) == 0 and h.text:
            h.text = re.sub(r"\s*[¶§#🔗]+\s*$", "", h.text).strip()
        if not norm(h.text_content()):
            if h.find(".//img") is not None:
                h.tag = "p"
            else:
                remove(h)
    for a in list(body.iter("a")):
        if not norm(a.text_content()) and a.find(".//img") is None:
            a.drop_tag()
    for p in list(body.iter("p", "li", "blockquote")):
        if p.getparent() is not None and not norm(p.text_content()) and p.find(".//img") is None:
            remove(p)
    for p in body.iter("p"):
        if p.get("class") is None and p.find(".//img") is not None and not norm(p.text_content()):
            p.set("class", "figure")
    for br in list(body.findall("br")):
        remove(br)


# ---------------------------------------------------------------- images


def resolve(src: str, base: str, url: str):
    """Where to get an image from: ('data'|'file'|'url', value), or None."""
    src = (src or "").strip()
    if not src:
        return None
    if src.startswith("data:"):
        return ("data", src)
    if src.startswith("//"):
        return ("url", "https:" + src)
    if re.match(r"(?i)https?://", src):
        return ("url", src)
    if base and not re.match(r"(?i)https?://", base):
        p = Path(unquote(src.split("?")[0].split("#")[0]))
        if not p.is_absolute():
            p = Path(base) / p
        if p.is_file():
            return ("file", str(p))
    web = base if re.match(r"(?i)https?://", base or "") else url
    return ("url", urljoin(web, src)) if web else None


def encode_image(data: bytes, max_px: int = 1400, quality: int = 82, drop_strips: bool = True) -> tuple[bytes, str] | None:
    """Re-encode an image for e-ink: JPEG or PNG, no transparency, at most max_px wide."""
    from PIL import Image, ImageOps

    try:
        im = Image.open(io.BytesIO(data))
        im.seek(0)
        im.load()
        src_format = (im.format or "").upper()
        short, long = sorted(im.size)
        if im.width * im.height < 48 * 48 or short < 10:
            return None  # tracking pixels, spacers, icons
        if drop_strips and short < 100 and long >= 4 * short:
            return None  # thin strips on web pages: banners, rules, titles drawn as images
        im = ImageOps.exif_transpose(im)
        if im.mode in ("P", "PA", "LA", "La"):
            im = im.convert("RGBA")
        if im.mode in ("RGBA", "RGBa"):
            flat = Image.new("RGB", im.size, "white")
            flat.paste(im, mask=im.getchannel("A"))
            im = flat
        elif im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        im.thumbnail((max_px, int(max_px * 9 / 7)), Image.LANCZOS)
        if src_format in ("PNG", "GIF", "BMP"):  # usually diagrams or screenshots: keep edges sharp
            buf = io.BytesIO()
            im.save(buf, "PNG", optimize=True)
            if buf.tell() <= 700_000:
                return buf.getvalue(), "png"
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=quality, optimize=True)
        return buf.getvalue(), "jpg"
    except Exception:  # Pillow raises many kinds of errors for unreadable images (SVG, AVIF, ...)
        return None


def shrink_images(folder: Path, max_px: int = 1000, quality: int = 70) -> None:
    """Re-encode the images in a folder smaller, keeping their names (used to fit email size limits)."""
    from PIL import Image

    for path in sorted(folder.glob("*")):
        try:
            im = Image.open(path)
            im.load()
            if max(im.size) <= max_px:
                continue  # already small: re-encoding again would only lose quality
            im.thumbnail((max_px, int(max_px * 9 / 7)), Image.LANCZOS)
            if path.suffix == ".png":
                im.save(path, "PNG", optimize=True)
            else:
                im.convert("RGB").save(path, "JPEG", quality=quality, optimize=True)
        except Exception:  # leave an image alone rather than lose it
            continue


class ImageStore:
    """Downloads or reads each image once, re-encodes it and saves it in the book folder."""

    def __init__(self, folder: Path, prefix: str = ""):
        self.folder = folder
        self.prefix = prefix  # keeps names unique when several articles share one images/ folder
        self.session = requests.Session()
        self.cache: dict = {}  # resolved source -> "images/name" or None
        self.by_hash: dict[str, str] = {}
        self.dropped = 0

    def _load(self, key) -> bytes | None:
        kind, value = key
        try:
            if kind == "data":
                header, _, payload = value.partition(",")
                return base64.b64decode(payload) if ";base64" in header else unquote(payload).encode()
            if kind == "file":
                return Path(value).read_bytes()
            r = http_get(value, uas=(BOT_UA, UA), timeout=25, stream=True, session=self.session)
            if r.status_code >= 400:
                return None
            data = b""
            for chunk in r.iter_content(65536):
                data += chunk
                if len(data) > 15_000_000:
                    return None
            return data
        except Exception:  # network errors, bad base64, unreadable files: skip the image
            return None

    def _store(self, data: bytes | None, drop_strips: bool = True) -> str | None:
        if not data or len(self.by_hash) >= MAX_IMAGES:
            return None
        encoded = encode_image(data, drop_strips=drop_strips)
        if not encoded:
            return None
        blob, ext = encoded
        digest = hashlib.sha1(blob).hexdigest()
        if digest not in self.by_hash:
            self.folder.mkdir(parents=True, exist_ok=True)
            name = f"{self.prefix}img{len(self.by_hash) + 1:03d}.{ext}"
            (self.folder / name).write_bytes(blob)
            self.by_hash[digest] = f"images/{name}"
        return self.by_hash[digest]

    def localize(self, body, base: str, url: str, drop_strips: bool = True) -> None:
        imgs = list(body.iter("img"))
        keys = {img: resolve(img.get("src", ""), base, url) for img in imgs}
        todo = list({k for k in keys.values() if k and k not in self.cache})
        with ThreadPoolExecutor(4) as pool:
            for key, data in zip(todo, pool.map(self._load, todo)):
                self.cache[key] = self._store(data, drop_strips)
        for img in imgs:
            rel = self.cache.get(keys[img]) if keys[img] else None
            if rel:
                img.set("src", rel)
            else:
                self.dropped += 1
                remove(img)

    @property
    def count(self) -> int:
        return len(self.by_hash)


# ---------------------------------------------------------------- chapters


def title_key(s: str) -> str:
    return re.sub(r"\W+", " ", (s or "").lower()).strip()


def drop_title_heading(body, title: str) -> None:
    """Remove the document's own title if it is repeated as a heading near the top."""
    want, seen = title_key(title), 0
    for el in body:
        if el.tag in HEADINGS:
            got = title_key(el.text_content())
            prefix = (want.startswith(got) or got.startswith(want)) and min(len(got), len(want)) >= 0.6 * max(len(got), len(want))
            if got and want and (got == want or prefix):
                remove(el)
            return
        seen += len(el.text_content())
        if seen > 600:
            return


def shift_headings(body, delta: int, lo: int) -> None:
    for h in list(body.iter(*HEADINGS)):
        level = int(h.tag[1]) - delta
        if h.getparent() is not body:
            level = max(level, 2)  # headings inside lists or quotes never start chapters
        h.tag = f"h{min(6, max(lo, level))}"


def arrange_single(body, title: str, mode: str) -> None:
    """One source. Split it into chapters at its top headings if it is long enough."""
    drop_title_heading(body, title)
    levels = [int(h.tag[1]) for h in body if h.tag in HEADINGS]
    top = min(levels, default=0)
    n = levels.count(top)
    words = len(body.text_content().split())
    split = (mode == "split" and n >= 1) or (
        mode == "auto" and n >= 2 and words >= 4000 and words / n >= 700
    )
    if split:
        shift_headings(body, top - 1, lo=1)
    else:
        if top:
            shift_headings(body, top - 2, lo=2)
        h1 = E("h1", title)
        h1.tail = "\n"
        body.insert(0, h1)


def arrange_part(body, draft: Draft, title: str = "") -> None:
    """One of several sources (or a magazine article): a single chapter with its own byline."""
    title = title or draft.title
    drop_title_heading(body, title)
    levels = [int(h.tag[1]) for h in body.iter(*HEADINGS)]
    if levels:
        shift_headings(body, min(levels) - 2, lo=2)
    line = byline(
        {"author": draft.author, "site": draft.site, "date": draft.date, "source": draft.source}
    )
    if line is not None:
        body.insert(0, line)
    h1 = E("h1", title)
    h1.tail = "\n"
    body.insert(0, h1)


def nice_date(s: str) -> str:
    try:
        d = dt.date.fromisoformat(s[:10])
        return f"{d.day} {d.strftime('%B')} {d.year}"
    except ValueError:
        return s


def byline(meta: dict):
    """A <p class="byline"> with author, site (linked) and date, or None if there's nothing to say."""
    bits = []
    if meta.get("author"):
        bits.append(html.escape(meta["author"]))
    src = meta.get("source") or ""
    is_web = src.startswith(("http://", "https://"))
    label = meta.get("site") or (urlparse(src).netloc if is_web else src)
    if label:
        bits.append(
            f'<a href="{html.escape(src)}">{html.escape(label)}</a>' if is_web else html.escape(label)
        )
    if meta.get("date"):
        bits.append(html.escape(nice_date(meta["date"])))
    if not bits:
        return None
    p = lxml.html.fragment_fromstring('<p class="byline">' + " · ".join(bits) + "</p>")
    p.tail = "\n"
    return p


def prepare(draft: Draft, images: ImageStore):
    body = parse_body(draft.html)
    link_base = draft.url or (draft.base if draft.base.startswith("http") else "")
    clean(body, link_base)
    wrap_inline_runs(body)
    images.localize(body, draft.base, draft.url, drop_strips=not draft.all_images_content)
    tidy(body)
    return body


def make_book(drafts: list[Draft], folder: Path, mode: str = "auto", title: str = "", author: str = ""):
    """Clean the drafts, save their images under folder/images, and return (meta, body)."""
    images = ImageStore(folder / "images")
    bodies = [prepare(d, images) for d in drafts]
    first = drafts[0]
    if len(drafts) == 1:
        body = bodies[0]
        meta = {
            "title": title or first.title,
            "author": author or first.author,
            "date": first.date,
            "source": first.source,
            "site": first.site,
            "lang": first.lang,
        }
        arrange_single(body, meta["title"], mode)
    else:
        body = E("body")
        for d, part in zip(drafts, bodies):
            arrange_part(part, d)
            for child in list(part):
                body.append(child)
        sites = {d.site for d in drafts}
        meta = {
            "title": title or f"{first.title} and {len(drafts) - 1} more",
            "author": author or "",
            "site": sites.pop() if len(sites) == 1 else "",
            "lang": first.lang,
        }
    meta["images"] = str(images.count)
    meta["images_dropped"] = str(images.dropped)
    return meta, body


def make_article(draft: Draft, folder: Path, image_prefix: str, title: str = "", author: str = ""):
    """One magazine article: <h1> title, byline, then the content with headings from <h2> down.

    Images go into folder/images with image_prefix so articles sharing the folder never collide.
    """
    images = ImageStore(folder / "images", prefix=image_prefix)
    body = prepare(draft, images)
    if author:
        draft.author = author
    arrange_part(body, draft, title)
    meta = {
        "title": title or draft.title,
        "author": draft.author,
        "date": draft.date,
        "source": draft.source,
        "site": draft.site,
        "lang": draft.lang,
        "words": len(body.text_content().split()),
        "images": images.count,
        "images_dropped": images.dropped,
    }
    return meta, body


# ---------------------------------------------------------------- book.html


def to_xhtml(el) -> str:
    return etree.tostring(el, method="xml", encoding="unicode", with_tail=True)


def inner_xhtml(body) -> str:
    lead = html.escape(body.text) if body.text and body.text.strip() else ""
    return lead + "".join(to_xhtml(c) for c in body)


META_KEYS = ("author", "date", "source", "site", "key")
PREVIEW_CSS = (
    "body{max-width:38em;margin:2em auto;padding:0 1em;font-family:Georgia,serif;line-height:1.5}"
    "img{max-width:100%}.byline{color:#666;font-style:italic}"
    "h1{border-top:1px solid #ccc;padding-top:1em}td,th{border:1px solid #ccc;padding:.2em .4em}"
)


def write_book_html(path: Path, meta: dict, body) -> None:
    lang = html.escape(meta.get("lang") or "en")
    metas = "\n".join(
        f'<meta name="{k}" content="{html.escape(meta[k])}"/>' for k in META_KEYS if meta.get(k)
    )
    path.write_text(
        f"""<!DOCTYPE html>
<html lang="{lang}">
<head>
<meta charset="utf-8"/>
<meta name="generator" content="kindle-reader"/>
<title>{html.escape(meta["title"])}</title>
{metas}
<style>{PREVIEW_CSS}</style>
</head>
<body>
{inner_xhtml(body)}
</body>
</html>
""",
        encoding="utf-8",
    )


def is_book_html(path: Path) -> bool:
    try:
        head = path.read_bytes()[:3000]
    except OSError:
        return False
    return b'name="generator" content="kindle-reader"' in head


def read_book_html(path: Path):
    doc = lxml.html.document_fromstring(path.read_bytes())
    meta = {m.get("name"): m.get("content") or "" for m in doc.iter("meta") if m.get("name")}
    meta["title"] = norm(doc.findtext(".//title")) or path.parent.name
    meta["lang"] = doc.get("lang") or "en"
    return meta, doc.find("body") if doc.find("body") is not None else E("body")
