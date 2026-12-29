#!/usr/bin/env python3
"""Look up a reference at its source, so no citation rests on memory.

  python engine/lookup.py quran 2:256 9:5-6
  python engine/lookup.py hadith bukhari:10 muslim:1695 abudawud:4377
  python engine/lookup.py check                 check every citation in the store
  python engine/lookup.py check 25 26           only these answers

Quran text comes from the Quran.com API: Arabic, and Saheeh International.
Hadith text comes from the open hadith-api project, whose numbering follows
sunnah.com. Replies are cached in engine/.cache, which git ignores.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from evidence import ROOT, fold, store

CACHE = ROOT / "engine" / ".cache"
QURAN = "https://api.quran.com/api/v4/verses/by_key/{}?translations=20&fields=text_imlaei"
HADITH = "https://cdn.jsdelivr.net/gh/fawazahmed0/hadith-api@1/editions/{}.min.json"
BOOKS = {
    "bukhari": "bukhari", "muslim": "muslim", "abudawud": "abudawud", "tirmidhi": "tirmidhi",
    "ibnmajah": "ibnmajah", "nasai": "nasai", "malik": "malik",
}
LABELS = {
    "bukhari": r"bukhari\D{0,6}(\d+)", "muslim": r"sahih muslim\D{0,4}(\d+)",
    "abudawud": r"abi dawud\D{0,4}(\d+)", "tirmidhi": r"tirmidhi\D{0,4}(\d+)",
    "ibnmajah": r"ibn majah\D{0,4}(\d+)", "nasai": r"nasa.?i\D{0,4}(\d+)",
}


class NotFound(LookupError):
    pass


def fetch(url: str) -> dict:
    name = re.sub(r"\W+", "_", url.split("://", 1)[1])[-150:] + ".json"
    path = CACHE / name
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    draft = path.with_suffix(f".{os.getpid()}-{threading.get_ident()}.tmp")  # many agents share this cache
    for attempt in range(4):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "reference-lookup/1.0"})
            with urllib.request.urlopen(request, timeout=30) as reply:
                data = json.loads(reply.read().decode("utf-8"))
            CACHE.mkdir(parents=True, exist_ok=True)
            draft.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            try:
                draft.replace(path)
            except PermissionError:  # another agent is reading the same reply
                draft.unlink(missing_ok=True)
            return data
        except urllib.error.HTTPError as error:
            if error.code in (403, 404):
                raise NotFound(url) from error
        except (urllib.error.URLError, TimeoutError):
            pass
        time.sleep(1.5 * (attempt + 1))
    raise ConnectionError(f"No reply from {url}")


def verse(key: str) -> tuple[str, str]:
    """Arabic text and Saheeh International translation of one verse."""
    data = fetch(QURAN.format(key))["verse"]
    english = re.sub(r"<sup.*?</sup>|<[^>]+>", "", data["translations"][0]["text"])
    return data["text_imlaei"], english


def verse_keys(reference: str) -> list[str]:
    surah, _, rest = reference.replace("–", "-").partition(":")
    first, _, last = rest.partition("-")
    return [f"{surah}:{n}" for n in range(int(first), int(last or first) + 1)]


def muslim_section(number: int, edition: str) -> list[dict]:
    """Sahih Muslim is numbered twice; sunnah.com's number is `arabicnumber`."""
    low, high = 1, 56
    while low <= high:
        middle = (low + high) // 2
        data = fetch(HADITH.format(f"{edition}/sections/{middle}"))
        detail = next(iter(data["metadata"]["section_detail"].values()))
        if number < int(detail["arabicnumber_first"]):
            high = middle - 1
        elif number > int(detail["arabicnumber_last"]):
            low = middle + 1
        else:
            return [h for h in data["hadiths"] if int(float(h["arabicnumber"])) == number]
    return []


def hadith(book: str, number: int) -> list[dict]:
    """Every narration under one number: English, Arabic and any gradings."""
    slug = BOOKS[book]
    results = []
    if book == "muslim":
        english = muslim_section(number, "eng-muslim")
        arabic = {h["hadithnumber"]: h for h in muslim_section(number, "ara-muslim")}
    else:
        english = fetch(HADITH.format(f"eng-{slug}/{number}"))["hadiths"]
        arabic = {h["hadithnumber"]: h
                  for h in fetch(HADITH.format(f"ara-{slug}/{number}"))["hadiths"]}
    for item in english:
        results.append({
            "en": item["text"],
            "ar": arabic.get(item["hadithnumber"], {}).get("text", ""),
            "grades": "; ".join(f"{g['name']}: {g['grade']}" for g in item.get("grades", [])),
        })
    if not results:
        raise NotFound(f"{book}:{number}")
    return results


def overlap(claim: str, text: str) -> float:
    """Share of the claim's distinct words that the source text contains."""
    mine, theirs = set(fold(claim).split()), set(fold(text).split())
    mine = {w for w in mine if len(w) > 2}
    return len(mine & theirs) / len(mine) if mine else 1.0


def check_item(item: dict) -> tuple[int, list[str]]:
    """Look up every Quran and hadith citation of one item: how many, and what is wrong."""
    checked, problems = 0, []
    quote_ar = item.get("quote_ar", "")
    for cite in item["cite"]:
        label = cite["en"].lower()
        where = f"{item['id']}  {cite['en']}:"
        try:
            if re.match(r"qur'?an \d", label):
                checked += 1
                keys = [k for ref in re.findall(r"\d+:\d+(?:[–-]\d+)?", label) for k in verse_keys(ref)]
                source = squash(" ".join(verse(k)[0] for k in keys))
                pieces = re.split(r"\.\.\.|…|﴿|﴾|\[.*?\]", quote_ar)
                for piece in pieces if item["kind"] == "quran" and len(item["cite"]) == 1 else []:
                    if len(fold(piece).split()) > 2 and squash(piece) not in source:
                        problems.append(f"{where} Arabic differs from the verse: {piece.strip()}")
                continue
            for book, pattern in LABELS.items():
                number = re.search(pattern, label)
                if not number:
                    continue
                checked += 1
                texts = hadith(book, int(number[1]))
                if quote_ar and len(item["cite"]) == 1:
                    best = max(overlap(quote_ar, t["ar"]) for t in texts)
                    if best < 0.6:
                        problems.append(f"{where} Arabic quote shares {best:.0%} of its words with the source")
        except NotFound:
            problems.append(f"{where} no such reference")
    return checked, problems


def check(ids: list[int]) -> int:
    items = [item for article_id in ids or sorted(store()) for item in store()[article_id]["items"]]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(check_item, items))
    problems = [line for _, lines in results for line in lines]
    print("\n".join(problems))
    print(f"{sum(n for n, _ in results)} Quran and hadith citations checked, {len(problems)} to look at.")
    return len(problems)


def squash(text: str) -> str:
    """Spelling-proof Arabic: letters only, with alef and hamza dropped."""
    return re.sub("[اءؤئ ]", "", fold(text)).replace("و", "")


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Look up a reference at its source.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("quran").add_argument("references", nargs="+")
    commands.add_parser("hadith").add_argument("references", nargs="+")
    commands.add_parser("check").add_argument("ids", type=int, nargs="*")
    args = parser.parse_args()

    if args.command == "check":
        return 1 if check(args.ids) else 0
    for reference in args.references:
        try:
            if args.command == "quran":
                for key in verse_keys(reference):
                    arabic, english = verse(key)
                    print(f"Quran {key}\n  {arabic}\n  {english}")
            else:
                book, _, number = reference.partition(":")
                for text in hadith(book, int(number)):
                    print(f"{reference}\n  {text['ar']}\n  {text['en']}\n  Grades: {text['grades'] or 'none listed'}")
        except NotFound:
            print(f"{reference}: not found")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
