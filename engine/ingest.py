#!/usr/bin/env python3
"""Stage 0 - Ingest. Turn raw sources into clean chunks. No model calls.

  python engine/ingest.py articles [--rev COMMIT]   the site's own answers
  python engine/ingest.py file book.pdf --key ibn-kathir-tafsir
  python engine/ingest.py file https://example.org/essay --key some-key
  python engine/ingest.py file lecture.mp3 --key some-key
  python engine/ingest.py site https://example.org/ --key some-key --under articles/

Chunks are written to engine/chunks/<name>.json, which git ignores: they are
raw material, and may be copyrighted. Only the Miner reads them.

PDF needs PyMuPDF and audio needs openai-whisper. Each is imported only when
that kind of source is ingested. Web pages are cleaned with Trafilatura when it
is installed, and with a plain tag stripper when it is not. `site` obeys
robots.txt, waits a second between pages and stays under the paths it is given.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import unicodedata
import urllib.request
import urllib.robotparser
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from build_entries import parse_front_matter, slugify  # noqa: E402

CHUNKS = ROOT / "engine" / "chunks"
CHUNK_WORDS = 900
CLIENT = "site-reader/1.0"
AUDIO = {".mp3", ".m4a", ".wav", ".ogg", ".opus", ".mp4", ".webm"}
# The last commit before the engine rewrote the answers.
ORIGINAL_ANSWERS = "0013c74"


def split_words(text: str, size: int = CHUNK_WORDS) -> list[str]:
    """Group paragraphs into chunks of about `size` words, never mid-paragraph."""
    chunks: list[str] = []
    current: list[str] = []
    count = 0
    for paragraph in re.split(r"\n\s*\n", text):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        words = len(paragraph.split())
        if current and count + words > size:
            chunks.append("\n\n".join(current))
            current, count = [], 0
        current.append(paragraph)
        count += words
    if current:
        chunks.append("\n\n".join(current))
    return chunks


def write_chunks(name: str, meta: dict, chunks: list[dict]) -> Path:
    CHUNKS.mkdir(parents=True, exist_ok=True)
    path = CHUNKS / f"{name}.json"
    payload = {"source": name, "meta": meta, "chunks": chunks}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return path


def git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, check=True, encoding="utf-8"
    )
    return result.stdout


def ingest_articles(rev: str) -> int:
    """Read the answers as they stood at `rev`, so re-running is repeatable."""
    listing = git("ls-tree", "-r", "--name-only", rev, "content/articles", "content/translations")
    articles: dict[int, dict] = {}
    for name in listing.splitlines():
        if not name.endswith(".md") or name.lower().endswith("readme.md"):
            continue
        meta, body = parse_front_matter(git("show", f"{rev}:{name}"), Path(name))
        lang = "en" if name.startswith("content/articles/") else name.split("/")[2]
        articles.setdefault(int(meta["id"]), {})[lang] = (meta, body)

    for article_id, versions in sorted(articles.items()):
        meta, _ = versions["en"]
        chunks = []
        for lang, (lang_meta, body) in versions.items():
            summary = lang_meta.get("summary") or ""
            chunks.append({
                "id": f"article-{article_id:03d}/{lang}",
                "lang": lang,
                "question": lang_meta["question"],
                "text": f"{summary}\n\n{body}".strip(),
            })
        write_chunks(
            f"article-{article_id:03d}",
            {"question": meta["question"], "sources": meta.get("sources") or [], "rev": rev},
            chunks,
        )
    return len(articles)


class PageText(HTMLParser):
    """Visible text and links of a page, without menus, scripts or footers."""

    SKIP = {"script", "style", "nav", "header", "footer", "noscript", "svg", "form", "button"}
    BREAK = {"p", "div", "li", "h1", "h2", "h3", "h4", "tr", "blockquote", "br", "section"}

    def __init__(self) -> None:
        super().__init__()
        self.skipping = 0
        self.text: list[str] = []
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in self.SKIP:
            self.skipping += 1
        if tag in self.BREAK:
            self.text.append("\n\n")
        if tag == "a":
            self.links += [value for name, value in attrs if name == "href" and value]

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self.skipping:
            self.skipping -= 1

    def handle_data(self, data: str) -> None:
        if not self.skipping:
            self.text.append(data)


def parse_page(raw: str) -> tuple[str, list[str]]:
    page = PageText()
    page.feed(raw)
    try:
        import trafilatura

        text = trafilatura.extract(raw) or ""
    except ImportError:
        lines = (re.sub(r"\s+", " ", part).strip() for part in "".join(page.text).split("\n\n"))
        text = "\n\n".join(line for line in lines if line)
    return text, page.links


def fetch_page(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": CLIENT})
    with urllib.request.urlopen(request, timeout=30) as reply:
        if "html" not in reply.headers.get("Content-Type", ""):
            return ""
        return reply.read().decode("utf-8", errors="replace")


def ingest_site(start: str, key: str, under: list[str], limit: int) -> Path:
    """Read the pages below the given paths, following links between them."""
    host = urlsplit(start).netloc
    under = [f"/{path.strip('/')}/" for path in under]
    robots = urllib.robotparser.RobotFileParser()
    request = urllib.request.Request(urljoin(start, "/robots.txt"), headers={"User-Agent": CLIENT})
    with urllib.request.urlopen(request, timeout=30) as reply:
        robots.parse(reply.read().decode("utf-8").splitlines())
    queue = [start] + [urljoin(start, path) for path in under]
    seen, chunks = set(queue), []
    pages = 0
    while queue and pages < limit:
        url = queue.pop(0)
        if not robots.can_fetch("*", url):
            continue
        try:
            text, links = parse_page(fetch_page(url))
        except OSError as error:
            print(f"skipped {url}: {error}")
            continue
        pages += 1
        if text and url != start:
            chunks += [{"id": f"{url}#{n}", "url": url, "lang": "en", "text": part}
                       for n, part in enumerate(split_words(text), start=1)]
        for link in links:
            target = urljoin(url, link).split("#")[0].split("?")[0]
            parts = urlsplit(target)
            if parts.netloc == host and target not in seen and any(parts.path.startswith(u) for u in under):
                seen.add(target)
                queue.append(target)
        time.sleep(1)
    print(f"{len({c['url'] for c in chunks})} pages read, {len(queue)} left unread.")
    return write_chunks(slugify(key), {"key": key, "site": start}, chunks)


def tidy(text: str) -> str:
    """Undo what PDFs do to text: Arabic presentation forms and stray blank lines."""
    text = unicodedata.normalize("NFKC", text)
    lines = (re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines())
    return "\n".join(line for line in lines if line)


def read_source(source: str) -> str:
    suffix = Path(source).suffix.lower()
    if source.startswith(("http://", "https://")) or suffix in {".html", ".htm"}:
        raw = fetch_page(source) if source.startswith("http") else Path(source).read_text(encoding="utf-8")
        text, _ = parse_page(raw)
        if not text:
            raise SystemExit(f"No readable text found in {source}")
        return text
    if suffix == ".pdf":
        import pymupdf

        with pymupdf.open(source) as document:
            pages = [
                f"[p. {number}]\n{tidy(page.get_text())}"
                for number, page in enumerate(document, start=1)
                if page.get_text().strip()
            ]
        if not pages:
            raise SystemExit(f"{source} has no text layer. Run OCR on it first.")
        return "\n\n".join(pages)
    if suffix in AUDIO:
        import whisper

        result = whisper.load_model("small").transcribe(source)
        return "\n\n".join(segment["text"].strip() for segment in result["segments"])
    return Path(source).read_text(encoding="utf-8")


def ingest_file(source: str, key: str) -> Path:
    known = json.loads((ROOT / "data" / "sources.json").read_text(encoding="utf-8"))
    if key not in known:
        raise SystemExit(f"Unknown source '{key}'. Add the book to data/sources.json first.")
    name = slugify(key)
    chunks = [
        {"id": f"{name}/{number}", "lang": "", "text": text}
        for number, text in enumerate(split_words(read_source(source)), start=1)
    ]
    return write_chunks(name, {"key": key}, chunks)


def main() -> int:
    parser = argparse.ArgumentParser(description="Clean and chunk raw sources.")
    commands = parser.add_subparsers(dest="command", required=True)
    articles = commands.add_parser("articles", help="chunk the site's own answers")
    articles.add_argument("--rev", default=ORIGINAL_ANSWERS, help="git revision to read them from")
    file = commands.add_parser("file", help="chunk a PDF, web page, recording or text file")
    file.add_argument("source")
    file.add_argument("--key", required=True, help="key of the work in data/sources.json")
    site = commands.add_parser("site", help="chunk the pages of a website")
    site.add_argument("start")
    site.add_argument("--key", required=True, help="key of the site in data/sources.json")
    site.add_argument("--under", nargs="+", required=True, help="paths to stay below, e.g. articles/")
    site.add_argument("--limit", type=int, default=80, help="most pages to read")
    args = parser.parse_args()

    if args.command == "site":
        print(ingest_site(args.start, args.key, args.under, args.limit))
    elif args.command == "articles":
        print(f"Chunked {ingest_articles(args.rev)} answers from {args.rev}.")
    else:
        print(ingest_file(args.source, args.key))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
