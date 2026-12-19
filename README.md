# kindle-reader

Turns web pages, PDFs, saved HTML, markdown and text into clean EPUBs, with chapters, a table
of contents, a cover and images sized for e-ink, then emails them to a Kindle with Amazon's
Send to Kindle service.

By default everything goes into a **monthly magazine**: each item becomes an article in this
month's issue (e.g. "Sam's Digest — December 2026"), and the updated issue is resent. You can add
items from any device by **emailing** a link or file to an inbox address. Several people can share
one inbox and one Kindle, each with their own magazine.

## Install

Needs Python 3.10 or newer.

```sh
git clone https://github.com/halfkelly/kindle-reader.git
cd kindle-reader
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./kindle --setup                # the shared mailbox and Kindle, once (see below)
./kindle --setup --digest sam   # a digest (monthly magazine) for each person
```

## Use

```sh
./kindle https://example.com/some-long-post    # add a web page to this month's issue and resend it
./kindle report.pdf                            # a PDF (needs real text, not scans)
./kindle saved-page.html                       # a page saved from the browser (Ctrl+S)
./kindle writing/notes.md                      # markdown, e.g. something Claude wrote
./kindle URL1 URL2 URL3                        # several sources: one article each
./kindle --book report.pdf                     # a standalone book instead of an article
./kindle --book URL1 URL2 -t "Reading pack"    # standalone book, a chapter per source
./kindle --issue                               # rebuild and resend this month's issue
./kindle book.epub                             # send an existing EPUB as it is
```

Options: `-n` builds without sending, `--preview N` renders the first N pages to PNGs,
`-t`/`-a` set the title and author, `--chapters auto|split|single` controls chapter splitting
for `--book`, and `--check` tests the email settings.

## The monthly magazine

Each issue lives in `library/<magazine>/<YYYY-MM>/`:

- `items/007-some-title/part.html` holds article 7: its title, a byline and the content. Edit it
  to fix a conversion by hand, then run `./kindle --issue` to rebuild and resend.
- `images/` holds every article's images, prefixed by article number (`a007-img001.jpg`).
- `book.html`, `cover.jpg` and the `.epub` are regenerated on every change.

The cover shows the digest's name, the month and year, the version and date of that edition, and how many articles it has. The book opens at the newest article, so a
resent issue starts where the new reading is. If an issue grows past about 18 MB, its images
are made smaller. If it would still be too big to email (about 23 MB), new articles continue
in a "Part 2" of the month. The magazine's name comes from `MAGAZINE_NAME` in its digest file.

Resending an issue doesn't edit the copy already on the Kindle: Amazon keeps every emailed
copy as a separate document. So each edition's title carries a version and the date, such as
"Sam's Digest — December 2026 (v3 · 13 Dec)" (also shown on the cover, and used as the file
name, since Amazon may name the document after the file), and older copies
are easy to spot and delete. The version only goes up when an edition is actually sent; the
last one sent is recorded in the issue's `sent.json`.

## Email it in (from your phone or any computer)

Email a link or a file to the inbox address, and it's added to this month's issue and sent to
the Kindle. A reply in the same thread says what was added, or why something failed.

- **Link from an Android app:** Share → Gmail → the inbox address → Send. Save the address as
  a contact named "Kindle" so it autocompletes.
- **PDF, saved page (.html), .md or .txt:** attach it, or Share it to Gmail from the Files app.
- **Newsletter:** forward the email itself. A long email with no link or attachment becomes the
  article.
- **Several links or attachments in one email:** each becomes its own article. An `.epub`
  attachment is sent as its own book.

This runs on your own computer: `./kindle --watch` checks the mailbox over IMAP every 30
seconds, so it only works while that computer is on.

**If the computer or the watcher is down,** nothing is lost: email waits in the mailbox and is
handled when the watcher starts again (anything from the last 90 days). Each email goes into the
issue for the **month it was sent in**, so a link sent on 31 December lands in December's issue
even if it's processed on 2 January. Several emails that piled up are added together, and each
affected issue is sent to the Kindle once, while every email still gets its own reply. Each handled email gets a Gmail label: `Kindle/Sent`, `Kindle/Failed`
or `Kindle/Ignored`. The log is `library/watch.log`.

Settings:

- `INBOX_ADDRESS` (asked by `./kindle --setup`): where everyone sends things. It must arrive in the `SMTP_USER` mailbox; on Gmail,
  use a plus address such as `you+kindle@gmail.com`.
- `ALLOWED_SENDERS` (in each digest file): the addresses that person sends from. Mail from anyone else, or mail
  that fails the mail server's sender authentication (DMARC/DKIM), is ignored without a reply.

**Starting it automatically on Windows (WSL):** put a shortcut in your Startup folder that runs

```
C:\Windows\System32\conhost.exe --headless wsl.exe -d <your distro> --exec /path/to/kindle-reader/kindle-watcher
```

It starts at sign-in with no window. `kindle-watcher` restarts the watcher a minute after it
stops for any reason. Turn it off under Task Manager → Startup apps. Only one watcher runs at a
time.

## Several people, one inbox

Each person has a digest: their own monthly magazine. Everyone emails the same `INBOX_ADDRESS`;
**the sender's address decides which magazine it goes into**, and the reply goes back to whoever
sent it. All digests are set up the same way: one small file per person,
`~/.config/kindle-reader/digests/<id>.env`, with their addresses and their magazine's name.
`config.env` holds only what everyone shares: the mailbox, the inbox address and the Kindle.

```sh
./kindle --setup --digest sam         # asks: Sam's addresses, the magazine name, which Kindle
./kindle --check                      # lists every digest and who sends to it
./kindle --digest sam <link>          # add something to Sam's digest yourself
./kindle --issue --digest sam         # rebuild and resend Sam's current issue
```

With several digests, commands that add or rebuild ask you to say whose (`--digest`); with
one, it's used automatically.

An address can belong to only one digest, and magazine names must differ (they share the Kindle
library). Issues live in `library/<magazine>/`. A digest goes to the main Kindle unless its file
sets `KINDLE_EMAIL` (that Amazon account must then approve `SMTP_USER`). The watcher picks up new
or changed digest files without a restart.

**Use a mailbox that's only for this.** A Gmail app password gives full access to its whole
mailbox, and Gmail can't limit it to some emails. So make `SMTP_USER` a Gmail account created just
for Kindle requests, not anyone's personal mailbox. People keep sending from their own addresses.

## How it works

1. **Read** (`kindle_reader/sources.py`). Web pages go through trafilatura, which pulls out the
   article. PDFs go through pymupdf4llm's layout engine, which drops running headers and
   footers and keeps headings, tables and figures. Markdown can start with front matter
   (`title:`, `author:`, `date:`, `source:`, `site:`).
2. **Clean** (`kindle_reader/book.py`). Keeps only safe HTML, downloads and re-encodes images,
   and arranges headings: one `<h1>` per article or chapter.
3. **Assemble** (`kindle_reader/magazine.py`, or `__main__.py` for `--book`). Articles are
   appended to the month's issue. Standalone books split into chapters at their top headings
   when long (4,000+ words), and are saved as an editable `library/<book>/book.html`.
4. **Build** (`kindle_reader/epub.py`). Writes an EPUB 3 with a cover, a nested table of
   contents and a stylesheet that respects the reader's font settings.
5. **Send** (`kindle_reader/send.py`). Emails it over SMTP. The inbox watcher is
   `kindle_reader/inbox.py`.

Everything is plain, deterministic code. No AI service is called at run time.

## Email setup (once)

Run `./kindle --setup` in a terminal. It asks for the values below, keeps the password
hidden, saves them to `~/.config/kindle-reader/config.env` (outside the project,
permissions 600), and tests the login.

- `KINDLE_EMAIL`: from Amazon > Manage Your Content and Devices > Preferences > Personal
  Document Settings.
- `SMTP_USER`: the mailbox that receives requests and sends the books: ideally a Gmail account
  used only for this (see above). Add it to the **Approved Personal Document E-mail List** on
  that same Amazon page.
- `SMTP_PASSWORD`: an app password from that provider (for Gmail,
  https://myaccount.google.com/apppasswords, which needs 2-Step Verification), not your normal
  password. The inbox watcher uses it for IMAP too.

Run `./kindle --check` to test again later. If Amazon emails asking you to confirm a document,
click the link in that email.

## Limits

Pages behind logins or paywalls can't be downloaded, so save them from the browser instead.
X/Twitter pages need JavaScript and don't convert. Scanned PDFs need OCR, which isn't set up.
SVG images are skipped. Email carries about 24 MB. Covers use Georgia from Windows when run
under WSL, otherwise DejaVu Serif if installed; titles in Hindi and other Indian scripts use
Windows' Nirmala UI, otherwise Noto Sans Devanagari if installed.

Hindi and other Indian languages: Send to Kindle turns a book labelled Hindi into fixed, PDF-like
pages. So each article keeps its own language tag, but the book as a whole is labelled English,
and the Kindle shows the Hindi text in its own Hindi font as a normal, resizable ebook.

News sites leave buttons and links in the article text ("Sign In", "Advertisement", "Also read: …").
Paragraphs that consist only of such lines are dropped (`BOILERPLATE` in `sources.py`).
