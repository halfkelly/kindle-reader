"""Build an EPUB 3 file (with an EPUB 2 table of contents for older readers) from book.html."""

from __future__ import annotations

import datetime as dt
import hashlib
import html
import io
import re
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urlparse

from lxml import etree

from .book import E, byline, clean, norm, remove, tidy, to_xhtml, wrap_inline_runs

CSS = """\
h1 { font-size: 1.6em; line-height: 1.25; margin: 0 0 0.8em 0; text-align: left; }
h2 { font-size: 1.3em; line-height: 1.25; margin: 1.6em 0 0.5em 0; page-break-after: avoid; }
h3 { font-size: 1.12em; margin: 1.4em 0 0.4em 0; page-break-after: avoid; }
h4, h5, h6 { font-size: 1em; margin: 1.2em 0 0.3em 0; page-break-after: avoid; }
p { margin: 0 0 0.75em 0; text-indent: 0; }
p.byline { font-style: italic; font-size: 0.9em; margin: -0.3em 0 1.8em 0; }
p.figure { text-align: center; margin: 1em 0; }
p.caption { font-size: 0.85em; font-style: italic; text-align: center; margin: -0.4em 0 1.2em 0; }
img { max-width: 100%; height: auto; }
blockquote { margin: 1em 0 1em 0.6em; padding-left: 0.8em; border-left: 3px solid #999; }
pre { white-space: pre-wrap; font-family: monospace; font-size: 0.8em; margin: 1em 0; }
code, kbd, samp { font-family: monospace; font-size: 0.9em; }
pre code { font-size: 1em; }
ul, ol { margin: 0.4em 0 0.8em 0; padding-left: 1.6em; }
li { margin-bottom: 0.3em; }
li p { margin-bottom: 0.3em; }
table { border-collapse: collapse; margin: 1em 0; font-size: 0.85em; }
th, td { border: 1px solid #888; padding: 0.2em 0.4em; vertical-align: top; text-align: left; }
th { font-weight: bold; }
hr { border: 0; border-top: 1px solid #888; margin: 1.5em 25%; }
a { color: inherit; text-decoration: none; }
.titlepage { text-align: center; margin-top: 25%; }
.titlepage h1 { text-align: center; font-size: 2em; margin-bottom: 0.6em; }
.titlepage p.byline { margin: 0 0 3em 0; }
nav ol { list-style-type: none; padding-left: 0; }
nav ol ol { padding-left: 1.2em; }
nav li { margin-bottom: 0.4em; }
nav#landmarks { display: none; }
"""

XHTML = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="{lang}" xml:lang="{lang}">
<head>
<meta charset="utf-8"/>
<title>{title}</title>
<link rel="stylesheet" type="text/css" href="{css}"/>
</head>
<body>
{body}
</body>
</html>
"""

MEDIA_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif"}


class BuildError(Exception):
    pass


def esc(s: str) -> str:
    return html.escape(s or "", quote=True)


# Send to Kindle turns a book labelled Hindi (dc:language "hi") into fixed pages that look like a
# PDF: no font size, no reflow. The same text labelled English at the book level, with each chapter
# still tagged Hindi, arrives as a normal ebook and the Kindle shows it in its own Hindi font
# (tested December 2026). Other Indic languages are assumed to behave the same way.
FIXED_PAGE_LANGS = {"hi", "mr", "ne", "sa", "bn", "as", "gu", "pa", "or", "ta", "te", "kn", "ml", "ur"}


def valid_lang(value, default: str = "en") -> str:
    value = (value or "").strip()
    return value if re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*", value) else default


def page(title: str, body: str, lang: str, css: str = "../style.css") -> str:
    return XHTML.format(lang=lang, title=esc(title), css=css, body=body)


def split_chapters(body):
    pre, chapters = [], []
    for el in list(body):
        if el.tag == "h1":
            chapters.append([el])
        elif chapters:
            chapters[-1].append(el)
        else:
            pre.append(el)
    return pre, chapters


def build(
    folder: Path,
    meta: dict,
    body,
    out: Path,
    *,
    start_at_last: bool = False,
    number_chapters: bool = False,
    cover: bytes | None = None,
    title_page: bool = False,
) -> dict:
    """Write the EPUB to `out`. `body` is book.html's <body>; images live in folder/images.

    start_at_last: open the book at its newest (last) chapter, for magazine issues.
    number_chapters: number the chapters in the table of contents ("3. Title"), for magazine issues.
    cover: JPEG bytes to use instead of the generated title cover.
    title_page: add a title page even when there is only one chapter.
    """
    title = meta.get("title") or "Untitled"
    text_lang = valid_lang(meta.get("lang"))
    # A magazine mixes languages: each chapter (article) can carry its own.
    chapter_langs = [valid_lang(x, text_lang) for x in meta.get("chapter_langs") or []]
    # The book as a whole is labelled English when its language would make Amazon deliver fixed
    # pages; the chapters keep their real language (see FIXED_PAGE_LANGS).
    lang = "en" if text_lang.split("-")[0].lower() in FIXED_PAGE_LANGS else text_lang

    # The body may have been edited by hand: clean it again and keep only images that exist.
    clean(body)
    wrap_inline_runs(body)
    for img in list(body.iter("img")):
        src = img.get("src", "")
        if not (src.startswith("images/") and (folder / src).is_file()):
            remove(img)
    tidy(body)

    pre, chapters = split_chapters(body)
    if not chapters:
        chapters, pre = [[E("h1", title)] + pre], []
    single = len(chapters) == 1 and not title_page
    line = byline(meta)
    if meta.get("subtitle"):  # e.g. "12 articles · updated 13 December 2026" on an issue's title page
        line = E("p", meta["subtitle"])
        line.set("class", "byline")

    files: list[tuple[str, str]] = []  # (href inside OEBPS, xhtml)
    toc: list[tuple[str, str, list]] = []  # (href, label, [(anchor, label)])
    if not single:
        head = f'<div class="titlepage">\n<h1>{esc(title)}</h1>\n' + (to_xhtml(line) if line is not None else "") + "</div>\n"
        files.append(("text/title.xhtml", page(title, head + "".join(to_xhtml(e) for e in pre), lang)))
        toc.append(("text/title.xhtml", title, []))
    images: set[str] = set()
    for n, els in enumerate(chapters, 1):
        if single:
            els = els[:1] + ([line] if line is not None else []) + pre + els[1:]
        href = f"text/c{n:03d}.xhtml"
        subs = []
        for el in els:
            for h2 in el.iter("h2"):
                anchor = f"s{len(subs) + 1}"
                h2.set("id", anchor)
                subs.append((anchor, norm(h2.text_content())[:120]))
            for img in el.iter("img"):
                images.add(img.get("src"))
                img.set("src", "../" + img.get("src"))
        label = norm(els[0].text_content())[:120] or f"Chapter {n}"
        chapter_lang = chapter_langs[n - 1] if n <= len(chapter_langs) else text_lang
        files.append((href, page(label, "".join(to_xhtml(e) for e in els), chapter_lang)))
        toc.append((href, f"{n}. {label}" if number_chapters else label, subs))
    first_chapter = f"text/c{len(chapters) if start_at_last else 1:03d}.xhtml"

    book_id = "urn:uuid:" + str(uuid.uuid5(uuid.NAMESPACE_URL, meta.get("key") or title))
    cover = cover or make_cover(title, meta)
    (folder / "cover.jpg").write_bytes(cover)

    nav = nav_page(title, toc, lang, first_chapter)
    ncx = ncx_doc(title, toc, book_id)
    opf = opf_doc(meta, title, lang, book_id, files, sorted(images), first_chapter, show_toc=len(chapters) >= 3)

    for name, text in [("nav.xhtml", nav), ("toc.ncx", ncx), ("content.opf", opf), *files]:
        try:
            etree.fromstring(text.encode("utf-8"))
        except etree.XMLSyntaxError as e:
            raise BuildError(f"{name} is not well-formed XML: {e}") from e

    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    with zipfile.ZipFile(tmp, "w") as z:
        info = zipfile.ZipInfo("mimetype")
        info.compress_type = zipfile.ZIP_STORED
        z.writestr(info, "application/epub+zip")
        put = lambda name, data: z.writestr("OEBPS/" + name, data, compress_type=zipfile.ZIP_DEFLATED)  # noqa: E731
        z.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>\n'
            "</container>\n",
            compress_type=zipfile.ZIP_DEFLATED,
        )
        put("content.opf", opf)
        put("nav.xhtml", nav)
        put("toc.ncx", ncx)
        put("style.css", CSS)
        put("cover.jpg", cover)
        for href, text in files:
            put(href, text)
        for src in sorted(images):
            put(src, (folder / src).read_bytes())
    tmp.replace(out)
    return {
        "chapters": len(chapters),
        "words": len(body.text_content().split()),
        "images": len(images),
        "bytes": out.stat().st_size,
    }


def nav_page(title, toc, lang, first_chapter) -> str:
    items = []
    for href, label, subs in toc:
        inner = "".join(f'<li><a href="{href}#{a}">{esc(t)}</a></li>' for a, t in subs)
        items.append(f'<li><a href="{href}">{esc(label)}</a>' + (f"<ol>{inner}</ol>" if inner else "") + "</li>")
    body = (
        '<nav epub:type="toc" id="toc">\n<h1>Contents</h1>\n<ol>\n' + "\n".join(items) + "\n</ol>\n</nav>\n"
        '<nav epub:type="landmarks" id="landmarks" hidden="hidden">\n<ol>\n'
        '<li><a epub:type="toc" href="nav.xhtml#toc">Contents</a></li>\n'
        f'<li><a epub:type="bodymatter" href="{first_chapter}">Start</a></li>\n'
        "</ol>\n</nav>"
    )
    return page("Contents", body, lang, css="style.css")


def ncx_doc(title, toc, book_id) -> str:
    order = 0
    points = []
    for href, label, subs in toc:
        order += 1
        point = f'<navPoint id="np{order}" playOrder="{order}"><navLabel><text>{esc(label)}</text></navLabel><content src="{href}"/>'
        for anchor, sub in subs:
            order += 1
            point += f'<navPoint id="np{order}" playOrder="{order}"><navLabel><text>{esc(sub)}</text></navLabel><content src="{href}#{anchor}"/></navPoint>'
        points.append(point + "</navPoint>")
    depth = 2 if any(subs for _, _, subs in toc) else 1
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        f'<head><meta name="dtb:uid" content="{book_id}"/><meta name="dtb:depth" content="{depth}"/>'
        '<meta name="dtb:totalPageCount" content="0"/><meta name="dtb:maxPageNumber" content="0"/></head>\n'
        f"<docTitle><text>{esc(title)}</text></docTitle>\n<navMap>\n" + "\n".join(points) + "\n</navMap>\n</ncx>\n"
    )


def opf_doc(meta, title, lang, book_id, files, images, first_chapter, show_toc) -> str:
    modified = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    md = [
        f'<dc:identifier id="bookid">{book_id}</dc:identifier>',
        f"<dc:title>{esc(title)}</dc:title>",
        f"<dc:language>{lang}</dc:language>",
        f'<meta property="dcterms:modified">{modified}</meta>',
        '<meta name="cover" content="cover-image"/>',
    ]
    if meta.get("author"):
        md.append(f"<dc:creator>{esc(meta['author'])}</dc:creator>")
    if re.fullmatch(r"\d{4}(-\d{2}(-\d{2})?)?", meta.get("date") or ""):
        md.append(f"<dc:date>{meta['date']}</dc:date>")
    if (meta.get("source") or "").startswith("http"):
        md.append(f"<dc:source>{esc(meta['source'])}</dc:source>")
    if meta.get("site"):
        md.append(f"<dc:publisher>{esc(meta['site'])}</dc:publisher>")
    manifest = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '<item id="css" href="style.css" media-type="text/css"/>',
        '<item id="cover-image" href="cover.jpg" media-type="image/jpeg" properties="cover-image"/>',
    ]
    spine = []
    for i, (href, _) in enumerate(files, 1):
        manifest.append(f'<item id="x{i:03d}" href="{href}" media-type="application/xhtml+xml"/>')
        spine.append(f'<itemref idref="x{i:03d}"/>')
        if show_toc and href.endswith("title.xhtml"):
            spine.append('<itemref idref="nav"/>')  # a contents page right after the title page
    for i, src in enumerate(images, 1):
        manifest.append(f'<item id="i{i:03d}" href="{src}" media-type="{MEDIA_TYPES[Path(src).suffix.lower()]}"/>')
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="{lang}">\n'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n' + "\n".join(md) + "\n</metadata>\n"
        "<manifest>\n" + "\n".join(manifest) + "\n</manifest>\n"
        '<spine toc="ncx">\n' + "\n".join(spine) + "\n</spine>\n"
        '<guide>\n<reference type="toc" title="Contents" href="nav.xhtml"/>\n'
        f'<reference type="text" title="Start" href="{first_chapter}"/>\n</guide>\n'
        "</package>\n"
    )


# ---------------------------------------------------------------- cover

FONT_DIRS = [
    Path("/mnt/c/Windows/Fonts"),
    Path("/usr/share/fonts/truetype/dejavu"),
    Path("/usr/share/fonts/truetype/noto"),
    Path("/usr/share/fonts/opentype/noto"),
    Path("/usr/share/fonts/truetype/lohit-devanagari"),
]
SERIF = ["georgia.ttf", "DejaVuSerif.ttf"]
SERIF_BOLD = ["georgiab.ttf", "DejaVuSerif-Bold.ttf"]
# Hindi and the other scripts of India: Georgia and DejaVu have none of their letters (they'd show as
# boxes). "name#n" picks face n of a font collection: Windows' Nirmala UI covers all of them, plus Latin.
INDIC_TEXT = re.compile(r"[ऀ-෿]")
INDIC = ["Nirmala.ttc#0", "NotoSansDevanagari-Regular.ttf", "NotoSerifDevanagari-Regular.ttf", "Lohit-Devanagari.ttf"]
INDIC_BOLD = ["Nirmala.ttc#1", "NotoSansDevanagari-Bold.ttf", "NotoSerifDevanagari-Bold.ttf", "Lohit-Devanagari.ttf"]
PALETTE = [(38, 50, 56), (58, 44, 64), (36, 58, 48), (72, 44, 40), (34, 46, 72), (64, 58, 38)]


def font(names, size, text=""):
    from PIL import ImageFont

    if INDIC_TEXT.search(text):
        names = INDIC_BOLD if names == SERIF_BOLD else INDIC
    elif re.search(r"[^\u0000-ɏ -⁯]", text):
        names = [n for n in names if n.startswith("DejaVu")]  # Georgia only covers Latin scripts
    for name in names:  # first choice first, wherever it is installed
        file, _, index = name.partition("#")
        for folder in FONT_DIRS:
            if (folder / file).is_file():
                return ImageFont.truetype(str(folder / file), size, index=int(index or 0))
    return ImageFont.load_default(size=size)


def wrap(text: str, f, width: int) -> list[str]:
    lines, line = [], ""
    for word in text.split():
        while f.getlength(word) > width:  # a single word wider than the page: break it
            cut = max(1, int(len(word) * width / f.getlength(word)) - 1)
            if line:
                lines.append(line)
                line = ""
            lines.append(word[:cut])
            word = word[cut:]
        trial = f"{line} {word}".strip()
        if f.getlength(trial) <= width:
            line = trial
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


def make_cover(title: str, meta: dict) -> bytes:
    """A plain typographic cover, so the document is easy to spot in the Kindle library."""
    from PIL import Image, ImageDraw

    W, H, margin = 1600, 2560, 150
    bg = PALETTE[int(hashlib.md5(title.encode()).hexdigest(), 16) % len(PALETTE)]
    im = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(im)
    source = meta.get("source") or ""
    top = (meta.get("site") or (urlparse(source).netloc if source.startswith("http") else "")).upper()
    if top:
        f = font(SERIF, 64, top)
        while f.getlength(top) > W - 2 * margin and len(top) > 4:
            top = top[:-2].rstrip() + "…"
        d.text((margin, 260), top, font=f, fill=(225, 218, 200))
    d.rectangle([margin, 390, margin + 240, 404], fill=(235, 225, 200))
    box_w, box_h = W - 2 * margin, H - 520 - 460
    for size in range(200, 56, -8):
        f = font(SERIF_BOLD, size, title)
        lines = wrap(title, f, box_w)
        step = int(size * 1.2)
        if len(lines) * step <= box_h:
            break
    y = 520
    for line in lines:
        if y + step > 520 + box_h:
            break
        d.text((margin, y), line, font=f, fill=(250, 248, 240))
        y += step
    from .book import nice_date

    bottom = " · ".join(x for x in (meta.get("author"), nice_date(meta.get("date") or "")) if x)
    if bottom:
        f = font(SERIF, 60, bottom)
        lines = wrap(bottom, f, box_w)[:2]
        for i, line in enumerate(lines):
            d.text((margin, H - 300 + i * 76 - (len(lines) - 1) * 76), line, font=f, fill=(215, 208, 190))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=88)
    return buf.getvalue()


def make_magazine_cover(name: str, month: str, year: str, version: int, updated: str, count: int) -> bytes:
    """An issue cover: magazine name, the month in big type, this edition's version and date (so the
    copies Amazon keeps can be told apart in the Kindle library) and how many articles it has."""
    from PIL import Image, ImageDraw

    W, H, margin = 1600, 2560, 150
    bg = PALETTE[(int(year) * 12 + len(month)) % len(PALETTE)]
    im = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(im)
    ink, soft, accent = (250, 248, 240), (215, 208, 190), (235, 225, 200)

    def fit(names, size, text):  # largest font up to `size` that fits the width
        f = font(names, size, text)
        while f.getlength(text) > W - 2 * margin and f.size > 40:
            f = font(names, f.size - 6, text)
        return f

    kicker = name.upper()
    d.text((margin, 220), kicker, font=fit(SERIF_BOLD, 96, kicker), fill=accent)
    d.rectangle([margin, 370, W - margin, 380], fill=accent)
    d.text((margin, 440), month, font=fit(SERIF_BOLD, 250, month), fill=ink)
    d.text((margin, 720), year, font=font(SERIF, 150, year), fill=soft)

    d.rectangle([margin, H - 820, W - margin, H - 810], fill=accent)
    label = f"Version {version}"
    d.text((margin, H - 740), label, font=fit(SERIF_BOLD, 200, label), fill=ink)
    d.text((margin, H - 480), updated, font=fit(SERIF, 110, updated), fill=soft)
    articles = f"{count} article{'s' if count != 1 else ''}"
    d.text((margin, H - 330), articles, font=fit(SERIF, 110, articles), fill=soft)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=88)
    return buf.getvalue()
