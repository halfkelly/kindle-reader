# kindle-reader

The user reads things on their Kindle through this tool. Usage and design are in README.md.

- "Put X on my Kindle" or "send this to my Kindle": run `./kindle <url-or-file>`. By default it
  adds X as an article to this month's issue of a monthly magazine and resends the issue.
  There is one digest per person, so pass `--digest <id>`: the user's own unless they say
  otherwise (`./kindle --check` lists them). Use `--book` only when the user asks for a separate book. Add `-n` to build
  without sending.
- Things Claude writes for the user to read go in `writing/<slug>.md`, with front matter
  (`title`, `author`, `date`). Use `#` for the title and `##` for sections. Then run
  `./kindle writing/<slug>.md`.
- Check quality before sending anything unusual: `./kindle -n --preview 6 <source>`, then look at
  the preview PNGs next to the EPUB, and at `cover.jpg`.
- Fixing a bad conversion:
  - Magazine article: edit `library/<magazine-slug>/<YYYY-MM>/items/NNN-*/part.html` and run
    `./kindle --issue` (add `--digest <id>` for another person's digest).
  - Standalone book: edit `library/<book>/book.html` and run `./kindle library/<book>`.
- Digests (one per person, all alike) share one inbox; the sender's address picks the digest. Each is
  `~/.config/kindle-reader/digests/<id>.env`; `config.env` holds only the shared mailbox, inbox and
  Kindle. Issues live in `library/<magazine-slug>/`.
- Email-in: `./kindle --watch` runs in the background under `kindle-watcher` (restarts it a minute after
  it stops), started at Windows sign-in by a shortcut in the user's Startup folder ("Kindle inbox").
  Log: `library/watch.log`. Check: `pgrep -af "kindle_reader --watch"`. To load new code, kill only the
  python watcher process; the wrapper starts a fresh one within a minute.
- Pending mail (watcher/PC was down) is handled on restart: up to 90 days back, each email into the
  issue for the month it was sent, batched so each issue is sent once.
- X/Twitter threads can't be fetched as a whole. Get the tweets (fxtwitter API, or a
  screenshot from the user), write them up as markdown in `writing/`, then send that.
- Email settings: `~/.config/kindle-reader/config.env`. Never print or log SMTP_PASSWORD.
- Python environment: `.venv` (trafilatura, pymupdf + pymupdf4llm, pillow, markdown, requests).
  Lint with `.venv/bin/python -m pyflakes kindle_reader/`.
