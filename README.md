# kindle-reader

Turns web pages, PDFs, saved HTML, markdown and text into clean EPUBs, with chapters, a table
of contents, a cover and images sized for e-ink, then emails them to a Kindle with Amazon's
Send to Kindle service.

## Install

Needs Python 3.10 or newer.

```sh
git clone https://github.com/halfkelly/kindle-reader.git
cd kindle-reader
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./kindle --setup    # email settings, once (see below)
```

## Use

```sh
./kindle https://example.com/some-long-post    # a web page
./kindle report.pdf                            # a PDF (needs real text, not scans)
./kindle saved-page.html                       # a page saved from the browser (Ctrl+S)
./kindle writing/notes.md                      # markdown, e.g. something Claude wrote
./kindle URL1 URL2 URL3 -t "Reading pack"      # several sources: one book, a chapter each
./kindle library/<book>                        # rebuild after editing its book.html
./kindle book.epub                             # send an existing EPUB as it is
```

Options: `-n` builds without sending, `--preview N` renders the first N pages to PNGs,
`-t`/`-a` set the title and author, `--chapters auto|split|single` controls chapter splitting,
and `--check` tests the email settings.

## How it works

1. **Read** (`kindle_reader/sources.py`). Web pages go through trafilatura, which pulls out the
   article. PDFs go through pymupdf4llm's layout engine, which drops running headers and
   footers and keeps headings, tables and figures. Markdown can start with front matter
   (`title:`, `author:`, `date:`, `source:`, `site:`).
2. **Clean** (`kindle_reader/book.py`). Keeps only safe HTML, downloads and re-encodes images,
   and decides chapters. Long documents (4,000+ words) split at their top headings. The
   result is saved as `library/<book>/book.html`, which is plain HTML with one `<h1>` per
   chapter. Edit it and rebuild to fix anything by hand.
3. **Build** (`kindle_reader/epub.py`). Writes an EPUB 3 with a typographic cover, a nested
   table of contents and a stylesheet that respects the reader's font settings.
4. **Send** (`kindle_reader/send.py`). Emails it over SMTP.

## Email setup (once)

Run `./kindle --setup` in a terminal. It asks for the values below, keeps the password
hidden, saves them to `~/.config/kindle-reader/config.env` (outside the project,
permissions 600), and tests the login.

- `KINDLE_EMAIL`: from Amazon > Manage Your Content and Devices > Preferences > Personal
  Document Settings.
- `SMTP_USER`: the address that sends (Gmail, Yahoo, iCloud, or your own domain). Add it to the **Approved Personal Document E-mail
  List** on that same Amazon page.
- `SMTP_PASSWORD`: an app password from that provider; for Gmail, https://myaccount.google.com/apppasswords
  (needs 2-Step Verification), not your normal password.

Run `./kindle --check` to test again later. If Amazon emails asking you to confirm a document, click
the link in that email.

## Limits

Pages behind logins or paywalls can't be downloaded, so save them from the browser instead.
Scanned PDFs need OCR, which isn't set up. SVG images are skipped. Email carries about 24 MB.
Covers use Georgia from Windows when run under WSL, otherwise DejaVu Serif if installed.
