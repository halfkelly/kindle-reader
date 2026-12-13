"""kindle-reader: turn web pages, PDFs, HTML, markdown and text into clean EPUBs and email them to a Kindle."""

import warnings

# urllib3 warns about optional SOCKS support on import; it's noise for this tool.
warnings.filterwarnings("ignore", message=".*SOCKS support.*")
