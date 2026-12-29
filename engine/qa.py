#!/usr/bin/env python3
"""Stage 3 - the script half of the QA gate. No model calls.

  python engine/qa.py evidence 25 26   the Miner's Evidence JSON
  python engine/qa.py en 25 26         the Synthesizer's English master
  python engine/qa.py ar 25 26         the Polyglot's translation
  python engine/qa.py en               everything written so far

A master passes only if it follows the five-part blueprint, quotes and cites
nothing outside its evidence bundle, and uses none of the banned phrases.
What a script cannot judge (fairness, logic, tone) is left to the Critic.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from functools import lru_cache

from evidence import (
    CHUNKS, EVIDENCE, MASTER, ROOT, allegations, article_ids, bundle_items, citable, fold, load, store,
)

KINDS = {"quran", "hadith", "scholar", "history", "logic", "science", "scripture", "language"}
STRENGTHS = {"strong", "background", "weak"}

# Share of the words each part should take, from the blueprint, with some give.
SHARES = {
    "mirror": (0.15, 0.09, 0.21), "pivot": (0.05, 0.02, 0.10), "core": (0.55, 0.45, 0.68),
    "inoculation": (0.20, 0.13, 0.28), "close": (0.05, 0.02, 0.10),
}
LENGTH = (420, 950)
# These two are directories of links and books, so length and shares do not apply.
DIRECTORIES = {56, 125}
BLOCK_WORDS = 75
SUMMARY_WORDS = 55

BANNED = {
    r"many scholars (say|believe|agree|argue)": "name the scholars",
    r"(history|science) proves": "name the evidence",
    r"it is (well[- ]known|widely known|common knowledge)": "cite it or drop it",
    r"everyone knows": "cite it or drop it",
    r"\b(checkmate|debunk\w*|refut\w+ once and for all)\b": "no triumphalism",
    r"\b(undeniabl\w+|irrefutabl\w+|indisputabl\w+|absolutely|obviously|of course)\b": "overclaims",
    r"\b(ridiculous|absurd|laughable|ignorant|bigot\w*|islamophob\w*|propaganda)\b": "loaded word",
    r"intellectually dishonest": "loaded phrase",
    r"^actually,": "talks down to the reader",
    r"\b(steelman\w*|toulmin|rogerian|inoculat\w+)\b": "blueprint jargon must not show",
    r"rather than scoring points": "copied from the blueprint's example",
}


class Report:
    def __init__(self, name: str) -> None:
        self.name = name
        self.errors: list[str] = []

    def need(self, ok: object, message: str) -> bool:
        if not ok:
            self.errors.append(message)
        return bool(ok)


def shape(value: object, spec: object, where: str, report: Report) -> bool:
    """A small schema check: dict = exact keys ('?' marks optional), [x] = list."""
    if isinstance(spec, dict):
        if not report.need(isinstance(value, dict), f"{where}: expected an object"):
            return False
        keys = {k.rstrip("?"): (v, k.endswith("?")) for k, v in spec.items()}
        extra = set(value) - set(keys)
        report.need(not extra, f"{where}: unknown fields {sorted(extra)}")
        ok = not extra
        for key, (inner, optional) in keys.items():
            if key not in value:
                ok &= report.need(optional, f"{where}: missing '{key}'")
            else:
                ok &= shape(value[key], inner, f"{where}.{key}", report)
        return ok
    if isinstance(spec, list):
        if not report.need(isinstance(value, list), f"{where}: expected a list"):
            return False
        return all([shape(v, spec[0], f"{where}[{n}]", report) for n, v in enumerate(value)])
    return report.need(isinstance(value, spec), f"{where}: expected {spec.__name__}")


CITE = {"en": str, "ar": str, "url?": str, "source?": str}
EVIDENCE_SHAPE = {
    "id": int, "question": str, "question_ar": str,
    "opposing_view": {"claim": str, "fair_concern": str, "cite?": [CITE], "allegations?": [str]},
    "items": [{
        "id": str, "kind": str, "strength": str, "claim": str, "quote?": str, "quote_ar?": str,
        "cite": [CITE], "note?": str, "checked?": str,
    }],
    "objections": [{"id": str, "objection": str, "answer": str, "evidence": [str], "cite?": [CITE],
                    "allegations?": [str]}],
    "set_aside?": [{"allegation": str, "why": str}],
    "qualifiers": [{"id": str, "text": str, "must_keep": bool}],
    "links": [{"article": int, "why": str}],
    "further_reading": [CITE],
}
MASTER_SHAPE = {
    "id": int, "question": str, "summary": str, "mirror": [str], "pivot": str,
    "core": {
        "heading": str, "claim": str,
        "pillars": [{"lead": str, "body": [str], "evidence": [str]}],
        "warrant": {"lead": str, "body": [str]},
        "qualifier": {"lead": str, "body": [str], "keeps": [str]},
    },
    "inoculation": {"heading": str, "objection": str, "response": [str], "evidence": [str]},
    "close": str,
    "handled?": [str],
    "more?": [{"objection": str, "claim": str, "reply": str, "evidence": [str]}],
}


# ---------------------------------------------------------------- text helpers

def plain(text: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    return re.sub(r"[*_>#|`]", " ", text)


def count(text: str) -> int:
    return len(re.findall(r"[^\W_]+(?:['’ʿ-][^\W_]+)*", plain(text)))


def parts(master: dict) -> dict[str, list[str]]:
    """The text blocks of each of the five parts, headings left out."""
    core = master["core"]
    body = [core["claim"]]
    for pillar in core["pillars"]:
        body += pillar["body"]
    body += core["warrant"]["body"] + core["qualifier"]["body"]
    rebuttal = master["inoculation"]
    return {
        "mirror": master["mirror"], "pivot": [master["pivot"]], "core": body,
        "inoculation": [rebuttal["objection"], *rebuttal["response"]], "close": [master["close"]],
    }


def brief_replies(master: dict) -> list[str]:
    """The short claim-and-reply pairs printed after the main answer."""
    return [text for entry in master.get("more", []) for text in (entry["claim"], entry["reply"])]


def headings(master: dict) -> list[str]:
    core = master["core"]
    return [core["heading"], *(p["lead"] for p in core["pillars"]), core["warrant"]["lead"],
            core["qualifier"]["lead"], master["inoculation"]["heading"]]


def references(text: str) -> set[tuple[int, int, int]]:
    """Every chapter:verse style reference, as (chapter, first, last)."""
    text = re.sub(r"\(https?://[^)]*\)", "", text)
    found = set()
    for a, b, c in re.findall(r"(?<![\d:])(\d{1,3}):(\d{1,3})(?:\s*[–-]\s*(\d{1,3}))?(?![\d:])", text):
        found.add((int(a), int(b), int(c or b)))
    return found


def numbers(text: str) -> set[str]:
    text = re.sub(r"\(https?://[^)]*\)|article\.html\?id=\d+", "", text)
    text = re.sub(r"(?<=\d),(?=\d{3})", "", text)
    text = re.sub(r"\d{1,3}:\d{1,3}(?:\s*[–-]\s*\d{1,3})?", " ", text)
    return {n for n in re.findall(r"\d+", text) if len(n) > 1}


def quotations(text: str) -> list[str]:
    """Quoted wording of four words or more, in either language's marks."""
    text = re.sub(r"[“”]", '"', text)
    found = re.findall(r'"([^"\n]+)"', text) + re.findall(r"«([^»\n]+)»", text)
    found += re.findall(r"﴿([^﴾\n]+)﴾", text)
    return [q for q in found if len(fold(plain(q)).split()) >= 4]


def pieces(quote: str) -> list[str]:
    split = re.split(r"\.\.\.|…|\[[^\]]*\]", quote)
    return [p for p in (fold(plain(s)) for s in split) if len(p.split()) > 1]


def evidence_text(article_id: int) -> str:
    """Everything the writer was allowed to use, as one searchable string."""
    record = store()[article_id]
    view = record["opposing_view"]
    lines = [record["question"], record["question_ar"], view["claim"], view["fair_concern"]]
    cites = list(record["opposing_view"].get("cite", [])) + record["further_reading"]
    for item in bundle_items(article_id):
        lines += [item["claim"], item.get("quote", ""), item.get("quote_ar", ""), item.get("note", "")]
        cites += item["cite"]
    for objection in record["objections"]:
        lines += [objection["objection"], objection["answer"]]
        cites += objection.get("cite", [])
    lines += [q["text"] for q in record["qualifiers"]] + [link["why"] for link in record["links"]]
    lines += [c[lang] for c in cites for lang in ("en", "ar")]
    return "\n".join(lines)


def covered(reference: tuple[int, int, int], allowed: set[tuple[int, int, int]]) -> bool:
    chapter, first, last = reference
    verses = {v for c, a, b in allowed if c == chapter for v in range(a, b + 1)}
    return set(range(first, last + 1)) <= verses


@lru_cache(maxsize=1)
def known_sources() -> set[str]:
    return set(load(ROOT / "data" / "sources.json"))


@lru_cache(maxsize=1)
def new_questions() -> dict[int, dict]:
    path = ROOT / "engine" / "questions.json"
    return {q["id"]: q for q in load(path)} if path.exists() else {}


@lru_cache(maxsize=1)
def all_ids() -> set[int]:
    return set(article_ids()) | set(new_questions())


# ---------------------------------------------------------------------- gates

def check_evidence(article_id: int) -> Report:
    report = Report(f"evidence {article_id:03d}")
    path = EVIDENCE / f"{article_id:03d}.json"
    if not report.need(path.exists(), "file is missing"):
        return report
    try:
        record = load(path)
    except json.JSONDecodeError as error:
        report.errors.append(f"invalid JSON: {error}")
        return report
    if not shape(record, EVIDENCE_SHAPE, "evidence", report):
        return report
    report.need(record["id"] == article_id, "id does not match the file name")

    chunk = CHUNKS / f"article-{article_id:03d}.json"
    raw = load(chunk) if chunk.exists() else {"chunks": [], "meta": {}}
    source_text = "\n".join(c["text"] for c in raw["chunks"])
    source_fold = fold(plain(source_text))
    if raw["chunks"]:
        report.need(record["question"] == raw["meta"]["question"], "question differs from the original")

    ids = Counter(i["id"] for i in record["items"])
    report.need(max(ids.values(), default=0) == 1, "item ids must be unique")
    for item in record["items"]:
        where = item["id"]
        report.need(re.fullmatch(rf"{article_id:03d}-e\d+", where), f"{where}: id must look like {article_id:03d}-e1")
        report.need(item["kind"] in KINDS, f"{where}: kind must be one of {sorted(KINDS)}")
        report.need(item["strength"] in STRENGTHS, f"{where}: strength must be one of {sorted(STRENGTHS)}")
        if item["strength"] == "strong" and item["kind"] != "logic":
            report.need(item["cite"], f"{where}: a strong item needs a citation; otherwise mark it background")
        if item["strength"] == "weak":
            report.need(item.get("note"), f"{where}: say in 'note' why it is weak")
        for field in ("quote", "quote_ar"):
            for piece in pieces(item.get(field, "")):
                if piece not in source_fold:
                    report.need(item.get("checked"), f"{where}: {field} is not in the original answer, so 'checked' "
                                f"must say where you verified it: {piece[:60]}...")
                    break
        if source_text and not item.get("checked"):
            for cite in item["cite"]:
                for ref in references(cite["en"]):
                    report.need(covered(ref, references(source_text)) or f"{ref[1]}" in source_text,
                                f"{where}: {cite['en']} is not in the original answer; look it up and fill 'checked'")
                for number in numbers(cite["en"]):
                    report.need(number in source_text, f"{where}: {number} in '{cite['en']}' is not in the original "
                                "answer; look it up and fill 'checked'")

    cites = [c for i in record["items"] for c in i["cite"]] + record["further_reading"]
    cites += record["opposing_view"].get("cite", [])
    cites += [c for o in record["objections"] for c in o.get("cite", [])]
    for cite in cites:
        report.need(cite["en"] and cite["ar"], f"citation needs both languages: {cite}")
        key = cite.get("source")
        report.need(not key or key in known_sources(), f"unknown source key '{key}'")
        report.need(not cite.get("url") or cite["url"].startswith("https://"), f"bad url in {cite['en']}")
    if article_id not in DIRECTORIES:
        lost = set(raw["meta"].get("sources", [])) - {c.get("source") for c in cites}
        report.need(not lost, f"these works were cited by the original answer and are lost: {sorted(lost)}")
        report.need(any(citable(i) for i in record["items"]) or article_id <= 10, "no strong evidence")
    for objection in record["objections"]:
        for ref in objection["evidence"]:
            report.need(ref in ids, f"{objection['id']}: unknown evidence {ref}")
    known = {a["id"] for a in allegations().get(article_id, [])}
    placed = set(record["opposing_view"].get("allegations", []))
    placed |= {a for o in record["objections"] for a in o.get("allegations", [])}
    placed |= {a["allegation"] for a in record.get("set_aside", [])}
    report.need(known <= placed, f"these allegations are not dealt with: {sorted(known - placed)}")
    report.need(placed <= known, f"unknown allegations: {sorted(placed - known)}")
    report.need(record["objections"], "at least one objection is needed")
    report.need(record["qualifiers"], "at least one qualifier is needed")
    for link in record["links"]:
        report.need(link["article"] in all_ids(), f"link to missing answer {link['article']}")
    original = {int(n) for n in re.findall(r"article\.html\?id=(\d+)", source_text)}
    lost_links = original - {link["article"] for link in record["links"]}
    report.need(not lost_links, f"links in the original are missing: {sorted(lost_links)}")
    return report


def check_blocks(master: dict, report: Report) -> None:
    for name, blocks in parts(master).items():
        for block in blocks:
            report.need(block.strip(), f"{name}: empty block")
            report.need(not re.match(r"\s*#", block), f"{name}: headings belong in the heading fields")
            if "|---" in block.replace(" ", ""):
                continue
            if re.match(r"\s*([-*]|\d+\.) ", block):
                for line in block.splitlines():
                    report.need(count(line) <= 45, f"{name}: list item over 45 words: {line[:50]}...")
            else:
                limit = BLOCK_WORDS + 15 if block.lstrip().startswith(">") else BLOCK_WORDS
                report.need(count(block) <= limit,
                            f"{name}: paragraph has {count(block)} words, limit {limit}: {block[:50]}...")


def check_grounding(master: dict, article_id: int, report: Report) -> None:
    allowed = evidence_text(article_id)
    allowed_refs, allowed_numbers, allowed_fold = references(allowed), numbers(allowed), fold(plain(allowed))
    text = "\n".join([master["summary"], *(b for blocks in parts(master).values() for b in blocks),
                      *headings(master), *brief_replies(master)])
    for ref in sorted(references(text)):
        report.need(covered(ref, allowed_refs), f"reference {ref[0]}:{ref[1]} is not in the evidence bundle")
    bare = {n.lstrip("0") for n in allowed_numbers} | {str(n) for ref in allowed_refs for n in ref}
    for number in sorted(numbers(text)):
        report.need(number.lstrip("0") in bare, f"the number {number} is not in the evidence bundle")
    # The reader's own voice may be imagined in the mirror and the objection. Nowhere else.
    sections = parts(master)
    voiced = sections["core"] + master["inoculation"]["response"] + sections["close"]
    voiced += [entry["reply"] for entry in master.get("more", [])]
    for quote in quotations("\n".join(voiced)):
        for piece in pieces(quote):
            report.need(piece in allowed_fold, f"quoted wording is not in the evidence: \"{piece[:70]}\"")


def check_evidence_use(master: dict, article_id: int, report: Report, lang: str) -> None:
    items = {i["id"]: i for i in bundle_items(article_id)}
    record = store()[article_id]
    pillars = master["core"]["pillars"]
    report.need(2 <= len(pillars) <= 4, f"{len(pillars)} pillars; the blueprint asks for 2 to 4")
    for number, pillar in enumerate(pillars, start=1):
        where = f"pillar {number}"
        text = "\n".join(pillar["body"])
        report.need(pillar["evidence"], f"{where}: names no evidence")
        known = [items[e] for e in pillar["evidence"] if e in items]
        for missing in set(pillar["evidence"]) - set(items):
            report.errors.append(f"{where}: {missing} is not in this answer's bundle")
        for item in known:
            report.need(item["strength"] != "weak", f"{where}: rests on {item['id']}, which is marked weak")
            if item["cite"] and item["strength"] == "strong":
                shown = any(cite_shown(c[lang], text) for c in item["cite"])
                report.need(shown, f"{where}: lists {item['id']} but never cites it "
                            f"({' / '.join(c[lang] for c in item['cite'])})")
        if article_id not in DIRECTORIES:
            report.need(any(citable(i) for i in known), f"{where}: needs at least one strong item")
    for ref in master["inoculation"]["evidence"]:
        report.need(ref in items, f"inoculation: {ref} is not in this answer's bundle")
    must = {q["id"] for q in record["qualifiers"] if q["must_keep"]}
    lost = must - set(master["core"]["qualifier"]["keeps"])
    report.need(not lost, f"these limits must be kept: {sorted(lost)}")
    unknown = set(master["core"]["qualifier"]["keeps"]) - {q["id"] for q in record["qualifiers"]}
    report.need(not unknown, f"unknown qualifiers {sorted(unknown)}")


def check_replies(master: dict, article_id: int, report: Report) -> None:
    """Every allegation the Miner recorded gets an answer somewhere on the page."""
    objections = {o["id"]: o for o in store()[article_id]["objections"]}
    items = {i["id"]: i for i in bundle_items(article_id)}
    handled = set(master.get("handled", []))
    brief = [entry["objection"] for entry in master.get("more", [])]
    report.need(len(brief) == len(set(brief)), "more: an objection appears twice")
    unknown = (handled | set(brief)) - set(objections)
    report.need(not unknown, f"unknown objections {sorted(unknown)}")
    due = {k for k, o in objections.items() if o.get("allegations")}
    missing = due - handled - set(brief)
    report.need(not missing, f"these objections carry allegations and get no reply: {sorted(missing)}. "
                "List them in 'handled' if the main text answers them, or add them to 'more'")
    for entry in master.get("more", []):
        where = f"more, {entry['objection']}"
        report.need(8 <= count(entry["claim"]) <= 50, f"{where}: the claim has {count(entry['claim'])} words; aim for 8 to 50")
        report.need(20 <= count(entry["reply"]) <= 100, f"{where}: the reply has {count(entry['reply'])} words; aim for 20 to 100")
        for ref in entry["evidence"]:
            if report.need(ref in items, f"{where}: {ref} is not in this answer's bundle"):
                report.need(items[ref]["strength"] != "weak", f"{where}: rests on {ref}, which is marked weak")


def cite_shown(label: str, text: str) -> bool:
    """Is this citation visible in the text? By its numbers, else by its names."""
    refs = references(label)
    if refs:
        shown = references(text)
        return any(c == a and first <= z and y <= last for a, first, last in refs for c, y, z in shown)
    digits = numbers(label) or set(re.findall(r"\d+", label))
    if digits and digits & (numbers(text) | set(re.findall(r"\d+", text))):
        return True
    names = [w for w in fold(plain(label)).split() if len(w) > 3]
    body = set(fold(plain(text)).split())
    return any(w in body for w in names)


def check_links(master: dict, article_id: int, report: Report) -> None:
    text = json.dumps(master, ensure_ascii=False)
    found = {int(n) for n in re.findall(r"article\.html\?id=(\d+)", text)}
    offered = {link["article"] for link in store()[article_id]["links"]}
    for target in found - all_ids():
        report.errors.append(f"links to missing answer {target}")
    if article_id in DIRECTORIES:
        report.need(offered <= found, f"directory page lost links to {sorted(offered - found)}")
    elif offered:
        report.need(found, f"link to at least one related answer: {sorted(offered)}")


def check_variety(master: dict, article_id: int, report: Report) -> None:
    """A hundred answers that open the same way read as a machine."""
    mine = signature(master)
    seen = Counter()
    for path in MASTER.glob("[0-9]*.json"):
        if int(path.stem) == article_id:
            continue
        try:
            seen.update(signature(load(path)).items())
        except (json.JSONDecodeError, KeyError, TypeError, IndexError):
            continue
    for part, opening in mine.items():
        used = seen[(part, opening)]
        report.need(used < 3, f"{used} other answers already use this {part}: '{opening}'. Reword it")


def signature(master: dict) -> dict[str, str]:
    def start(text: str, size: int) -> str:
        return " ".join(fold(plain(text)).split()[:size])

    return {
        "opening": start(master["mirror"][0], 3), "pivot opening": start(master["pivot"], 4),
        "closing": start(master["close"], 4), "warrant lead": fold(master["core"]["warrant"]["lead"]),
        "qualifier lead": fold(master["core"]["qualifier"]["lead"]),
        "rebuttal heading": fold(master["inoculation"]["heading"]),
    }


def read_master(path, report: Report) -> dict | None:
    if not report.need(path.exists(), "file is missing"):
        return None
    try:
        master = load(path)
    except json.JSONDecodeError as error:
        report.errors.append(f"invalid JSON: {error}")
        return None
    return master if shape(master, MASTER_SHAPE, "master", report) else None


def check_english(article_id: int) -> Report:
    report = Report(f"en {article_id:03d}")
    if not report.need(article_id in store(), "no evidence file yet"):
        return report
    master = read_master(MASTER / f"{article_id:03d}.json", report)
    if master is None:
        return report
    report.need(master["id"] == article_id, "id does not match the file name")
    report.need(master["question"] == store()[article_id]["question"], "question must not change")
    report.need(count(master["summary"]) <= SUMMARY_WORDS, f"summary over {SUMMARY_WORDS} words")
    report.need("\n" not in master["summary"], "summary must be one line")
    report.need(1 <= master["pivot"].count("?") <= 2, "the pivot needs one or two questions")
    claim = re.sub(r"\([^)]*\)", "", plain(master["core"]["claim"])).strip()
    report.need(len(re.findall(r"[.!?](?:\s|$)", claim)) == 1, "the core claim must be a single sentence")
    report.need(count(master["close"]) <= 60 and len(re.findall(r"[.!?](?:[\s\"*)]|$)", master["close"])) <= 3,
                "the close is one or two sentences")

    if article_id not in DIRECTORIES:
        sizes = {name: sum(map(count, blocks)) for name, blocks in parts(master).items()}
        total = sum(sizes.values())
        report.need(LENGTH[0] <= total <= LENGTH[1], f"{total} words; aim for {LENGTH[0]} to {LENGTH[1]}")
        for name, (target, low, high) in SHARES.items():
            share = sizes[name] / max(total, 1)
            report.need(low <= share <= high, f"{name} is {share:.0%} of the text ({sizes[name]} words); aim for {target:.0%}")

    own_voice = "\n".join([master["summary"], master["pivot"], *headings(master), *master["mirror"],
                           *parts(master)["core"], *master["inoculation"]["response"], master["close"],
                           *(entry["reply"] for entry in master.get("more", []))])
    own_voice = re.sub(r'"[^"\n]*"', '""', re.sub(r"[“”]", '"', own_voice))
    for pattern, reason in BANNED.items():
        for hit in re.finditer(pattern, own_voice, re.IGNORECASE | re.MULTILINE):
            report.errors.append(f"'{hit.group(0)}': {reason}")
    check_blocks(master, report)
    check_grounding(master, article_id, report)
    check_evidence_use(master, article_id, report, "en")
    check_replies(master, article_id, report)
    check_links(master, article_id, report)
    check_variety(master, article_id, report)
    return report


def check_arabic(article_id: int) -> Report:
    report = Report(f"ar {article_id:03d}")
    english = read_master(MASTER / f"{article_id:03d}.json", report)
    arabic = read_master(MASTER / "ar" / f"{article_id:03d}.json", report)
    if english is None or arabic is None:
        return report
    report.need(arabic["id"] == article_id, "id does not match the file name")
    report.need(len(arabic["core"]["pillars"]) == len(english["core"]["pillars"]), "pillar count differs")
    for a, b in zip(arabic["core"]["pillars"], english["core"]["pillars"]):
        report.need(a["evidence"] == b["evidence"], "pillar evidence ids differ from the English")
    report.need(arabic["core"]["qualifier"]["keeps"] == english["core"]["qualifier"]["keeps"], "'keeps' differs")
    theirs, ours = parts(english), parts(arabic)
    for name in theirs:
        report.need(len(theirs[name]) == len(ours[name]),
                    f"{name}: {len(ours[name])} blocks in Arabic, {len(theirs[name])} in English")
        ratio = sum(map(count, ours[name])) / max(sum(map(count, theirs[name])), 1)
        report.need(0.45 <= ratio <= 1.25, f"{name}: Arabic is {ratio:.0%} the length of the English")

    keys = lambda m: [(entry["objection"], entry["evidence"]) for entry in m.get("more", [])]
    report.need(keys(arabic) == keys(english), "'more' does not match the English entry for entry")
    report.need(arabic.get("handled", []) == english.get("handled", []), "'handled' differs")

    text = "\n".join([arabic["question"], arabic["summary"], *(b for v in ours.values() for b in v),
                      *headings(arabic), *brief_replies(arabic)])
    report.need(not re.search(r"[٠-٩]", text), "use Western digits, as the rest of the site does")
    links = lambda m: sorted(re.findall(r"article\.html\?id=(\d+)", json.dumps(m)))
    report.need(links(arabic) == links(english), "cross-links differ from the English")
    english_text = "\n".join([*(b for v in theirs.values() for b in v), *brief_replies(english)])
    missing = {n for n in numbers(english_text) if len(n) > 2} - numbers(text) - set(re.findall(r"\d+", text))
    report.need(not missing, f"numbers lost in translation: {sorted(missing)}")
    allowed = fold(plain(evidence_text(article_id)))
    for quote in re.findall(r"﴿([^﴾]+)﴾", text):
        for piece in pieces(quote):
            report.need(piece in allowed, f"verse wording is not in the evidence: {piece[:60]}")
    latin = re.findall(r"[A-Za-z]{3,}", re.sub(r"\]\([^)]*\)", "", text))
    report.need(len(latin) <= 25, f"{len(latin)} Latin words left: {latin[:8]}")
    for wrong, right in glossary_slips(text):
        report.errors.append(f"glossary: write '{right}', not '{wrong}'")
    return report


def glossary_slips(text: str) -> list[tuple[str, str]]:
    glossary = load(ROOT / "engine" / "glossary.json")
    folded = f" {fold(text)} "
    return [(wrong, term["ar"]) for term in glossary["terms"] for wrong in term.get("avoid", [])
            if f" {fold(wrong)} " in folded]


GATES = {"evidence": check_evidence, "en": check_english, "ar": check_arabic}


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Script half of the QA gate.")
    parser.add_argument("gate", choices=GATES)
    parser.add_argument("ids", type=int, nargs="*")
    args = parser.parse_args()
    folder = {"evidence": EVIDENCE, "en": MASTER, "ar": MASTER / "ar"}[args.gate]
    ids = args.ids or sorted(int(p.stem) for p in folder.glob("[0-9]*.json"))
    failed = 0
    for article_id in ids:
        report = GATES[args.gate](article_id)
        failed += bool(report.errors)
        print(f"{'FAIL' if report.errors else 'pass'}  {report.name}")
        for error in report.errors:
            print(f"      - {error}")
    print(f"{len(ids) - failed} of {len(ids)} passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
