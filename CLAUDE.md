# kindle-reader

The user reads things on their Kindle through this tool. Usage and design are in README.md.

- "Put X on my Kindle" or "send this to my Kindle": run `./kindle <url-or-file>`. It builds the
  EPUB and emails it. Add `-n` to build without sending.
- Things Claude writes for the user to read go in `writing/<slug>.md`, with front matter
  (`title`, `author`, `date`). Use `#` for the title and `##` for sections. Then run
  `./kindle writing/<slug>.md`.
- Check quality before sending anything unusual: `./kindle -n --preview 6 <source>`, then look at
  `library/<book>/preview/*.png` and `library/<book>/cover.jpg`. If the conversion is rough
  (bad chapters, junk text, broken tables), edit `library/<book>/book.html` (one `<h1>` per
  chapter) and run `./kindle library/<book>`.
- X/Twitter threads can't be fetched as a whole. Get the tweets (fxtwitter API, or a
  screenshot from the user), write them up as markdown in `writing/`, then send that.
- Email settings: `~/.config/kindle-reader/config.env`. Never print or log SMTP_PASSWORD.
- Python environment: `.venv` (trafilatura, pymupdf + pymupdf4llm, pillow, markdown, requests).
  Lint with `.venv/bin/python -m pyflakes kindle_reader/`.
