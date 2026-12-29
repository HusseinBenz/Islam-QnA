#!/usr/bin/env python3
"""The Evidence store: what the Miner writes and the Synthesizer reads.

  python engine/evidence.py brief 25             allegations and leads for the Miner
  python engine/evidence.py bundle 25            evidence for the Synthesizer
  python engine/evidence.py bundle 25 --lang ar  quotes and labels for the Polyglot
  python engine/evidence.py match "some claim"   is this claim already in the store?
  python engine/evidence.py duplicates           items several answers share

The Synthesizer never sees a raw source. It gets a bundle: the answer's own
evidence, topped up with the closest strong items from the rest of the store
when its own evidence is thin.

Closeness is cosine similarity over TF-IDF vectors, in plain Python.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import unicodedata
from collections import Counter
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHUNKS = ROOT / "engine" / "chunks"
EVIDENCE = ROOT / "engine" / "evidence"
MASTER = ROOT / "engine" / "master"

THIN = 7  # an answer with fewer citable items than this borrows from the store
BORROW = 8
RELATED = 0.12  # below this similarity an item is off topic
DUPLICATE = 0.80

ARABIC_MARKS = re.compile(r"[\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed\u0640]")
STOP = set(
    "the a an and or of to in is are was were be been that this it its for on with as by "
    "not from at his her their they he she who whom which what when if but no so than then "
    "one god islam islamic muslim muslims quran qur prophet muhammad says said".split()
)


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def fold(text: str) -> str:
    """Reduce text to comparable letters and digits, in English or Arabic."""
    text = ARABIC_MARKS.sub("", text or "")
    text = re.sub("[أإآٱ]", "ا", text).replace("ى", "ي").replace("ة", "ه")
    text = unicodedata.normalize("NFKD", text).lower()
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[ʿʾ'’‘`]", "", text)
    return " ".join(re.findall(r"\w+", text))


def article_ids() -> list[int]:
    return sorted(int(p.stem.split("-")[1]) for p in CHUNKS.glob("article-*.json"))


@lru_cache(maxsize=None)
def store() -> dict[int, dict]:
    return {int(p.stem): load(p) for p in sorted(EVIDENCE.glob("[0-9]*.json"))}


def words(text: str) -> list[str]:
    return [w for w in fold(text).split() if len(w) > 2 and w not in STOP]


def item_text(item: dict) -> str:
    return " ".join([item["claim"], item.get("quote", "")])


@lru_cache(maxsize=None)
def vectors() -> tuple[dict[str, tuple[int, dict, dict]], dict[str, float]]:
    """One TF-IDF vector per evidence item, keyed by item id."""
    bags = {}
    for article_id, record in store().items():
        for item in record["items"]:
            bags[item["id"]] = (article_id, item, Counter(words(item_text(item))))
    seen = Counter(w for _, _, bag in bags.values() for w in bag)
    idf = {w: math.log((1 + len(bags)) / (1 + n)) + 1 for w, n in seen.items()}
    return {k: (a, item, vector(bag, idf)) for k, (a, item, bag) in bags.items()}, idf


def vector(bag: Counter, idf: dict[str, float]) -> dict[str, float]:
    raw = {w: (1 + math.log(n)) * idf.get(w, 1.0) for w, n in bag.items()}
    norm = math.sqrt(sum(v * v for v in raw.values())) or 1.0
    return {w: v / norm for w, v in raw.items()}


def cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(v * b.get(w, 0.0) for w, v in a.items())


def match(text: str, limit: int = 5) -> list[tuple[float, dict]]:
    table, idf = vectors()
    query = vector(Counter(words(text)), idf)
    ranked = sorted(((cosine(query, v), item) for _, item, v in table.values()),
                    key=lambda pair: -pair[0])
    return ranked[:limit]


def citable(item: dict) -> bool:
    return item["strength"] == "strong"


def related_items(article_id: int) -> list[dict]:
    """Strong items from other answers, closest first, without repeats."""
    record = store()[article_id]
    own = record["items"]
    if sum(citable(i) for i in own) >= THIN:
        return []
    table, idf = vectors()
    own_vectors = [table[i["id"]][2] for i in own]
    topic = record["question"] + " " + " ".join(item_text(i) for i in own)
    topic += " " + record["opposing_view"]["claim"]
    query = vector(Counter(words(topic)), idf)
    ranked = sorted(
        ((cosine(query, v), item, v) for a, item, v in table.values()
         if a != article_id and citable(item)),
        key=lambda row: (-row[0], row[1]["id"]),
    )
    picked: list[dict] = []
    picked_vectors: list[dict] = []
    for score, item, v in ranked:
        if score < RELATED or len(picked) == BORROW:
            break
        if any(cosine(v, other) > 0.6 for other in own_vectors + picked_vectors):
            continue
        picked.append(item)
        picked_vectors.append(v)
    return picked


def bundle_items(article_id: int) -> list[dict]:
    return store()[article_id]["items"] + related_items(article_id)


def bundle(article_id: int) -> dict:
    """The compact, English-only view the Synthesizer works from."""
    record = store()[article_id]

    def compact(item: dict) -> dict:
        view = {"id": item["id"], "kind": item["kind"], "strength": item["strength"],
                "claim": item["claim"]}
        if item.get("quote"):
            view["quote"] = item["quote"]
        if item["cite"]:
            view["cite"] = [c["en"] for c in item["cite"]]
        if item.get("note"):
            view["note"] = item["note"]
        return view

    result = {
        "id": article_id,
        "question": record["question"],
        "opposing_view": record["opposing_view"],
        "evidence": [compact(i) for i in record["items"]],
        "objections": record["objections"],
        "qualifiers": record["qualifiers"],
        "links": record["links"],
    }
    borrowed = [compact(i) for i in related_items(article_id)]
    if borrowed:
        result["evidence_from_other_answers"] = borrowed
    return result


def arabic_bundle(article_id: int) -> dict:
    """What the Polyglot needs: the Arabic of every quote and citation."""
    record = store()[article_id]
    return {
        "id": article_id,
        "question_ar": record["question_ar"],
        "evidence": [
            {"id": i["id"], "quote": i.get("quote", ""), "quote_ar": i.get("quote_ar", ""),
             "cite": [{"en": c["en"], "ar": c["ar"]} for c in i["cite"]]}
            for i in bundle_items(article_id) if i["cite"] or i.get("quote")
        ],
    }


@lru_cache(maxsize=None)
def allegations() -> dict[int, list[dict]]:
    """What critics allege, grouped by the answer that deals with it."""
    path = ROOT / "engine" / "allegations.json"
    grouped: dict[int, list[dict]] = {}
    for row in load(path) if path.exists() else []:
        grouped.setdefault(row["answer_id"], []).append(row)
    return grouped


def brief(article_id: int) -> dict:
    """What the Miner needs besides the raw answer. The books are already read."""
    path = ROOT / "engine" / "leads.json"
    leads = [row for row in (load(path) if path.exists() else []) if article_id in row["answers"]]
    usable = [{k: row[k] for k in ("argument", "strength", "note", "cite")}
              for row in leads if row["strength"] != "weak"]
    questions = load(ROOT / "engine" / "questions.json")
    return {
        "id": article_id,
        "new_question": next((q for q in questions if q["id"] == article_id), None),
        "allegations": [{k: v for k, v in row.items() if k != "answer_id"}
                        for row in allegations().get(article_id, [])],
        "leads": usable,
        "weak_leads_left_out": len(leads) - len(usable),
    }


def duplicates() -> list[list[str]]:
    table, _ = vectors()
    ids = list(table)
    groups: list[list[str]] = []
    used: set[str] = set()
    for n, first in enumerate(ids):
        if first in used:
            continue
        group = [first] + [
            other for other in ids[n + 1:]
            if other not in used and cosine(table[first][2], table[other][2]) >= DUPLICATE
        ]
        if len(group) > 1:
            used.update(group)
            groups.append(group)
    return groups


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Query the Evidence store.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("brief").add_argument("ids", type=int, nargs="+")
    show = commands.add_parser("bundle")
    show.add_argument("ids", type=int, nargs="+")
    show.add_argument("--lang", default="en", choices=["en", "ar"])
    find = commands.add_parser("match")
    find.add_argument("text")
    commands.add_parser("duplicates")
    args = parser.parse_args()

    if args.command == "bundle":
        build = arabic_bundle if args.lang == "ar" else bundle
        for article_id in args.ids:
            print(json.dumps(build(article_id), ensure_ascii=False, indent=1))
    elif args.command == "brief":
        for article_id in args.ids:
            print(json.dumps(brief(article_id), ensure_ascii=False, indent=1))
    elif args.command == "match":
        for score, item in match(args.text):
            print(f"{score:.2f}  {item['id']}  {item['claim']}")
    else:
        groups = duplicates()
        for group in groups:
            print("  ".join(group))
        print(f"{len(groups)} shared items")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
