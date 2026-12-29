#!/usr/bin/env python3
"""Stage 5 - Publish. Approved master JSON -> Markdown -> data/entries.json.

  python engine/publish.py status        where every answer stands
  python engine/publish.py build         publish every approved answer
  python engine/publish.py build 25 26   only these
  python engine/publish.py pr            push the branch and open a pull request

An answer is published only when the script gate passes in both languages and
the Critic's verdict is a pass. Anything else keeps its current text on the
site and is listed in engine/human-review.md.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys

from evidence import MASTER, ROOT, allegations, bundle_items, fold, load, store
from qa import brief_replies, check_arabic, check_english, check_evidence, cite_shown, new_questions, parts, references

sys.path.insert(0, str(ROOT / "scripts"))

from build_entries import (  # noqa: E402
    ARTICLES_DIR, ENTRIES_JSON, TRANSLATIONS_DIR, build_entries, format_json, parse_front_matter, slugify,
)

REVIEWS = ROOT / "engine" / "reviews"
HUMAN_REVIEW = ROOT / "engine" / "human-review.md"
WORDS = {
    "en": {"references": "References", "quran": "Quran", "reading": "Further reading", "more": "Other claims, answered briefly",
           "discussed": "discussed in"},
    "ar": {"references": "المراجع", "quran": "القرآن", "reading": "للاستزادة", "more": "دعاوى أخرى وردود موجزة",
           "discussed": "تناولها"},
}


def status(article_id: int) -> tuple[str, list[str]]:
    """'approved', or the stage that stopped the answer and why."""
    for stage, gate in (("evidence", check_evidence), ("english", check_english)):
        found = gate(article_id)
        if found.errors:
            return stage, found.errors
    review = REVIEWS / f"{article_id:03d}.json"
    if not review.exists():
        return "critic", ["not reviewed yet"]
    verdict = load(review)
    if verdict["verdict"] != "pass":
        return "critic", [f"{i['part']}: {i['problem']}" for i in verdict["issues"]]
    arabic = check_arabic(article_id)
    if arabic.errors:
        return "arabic", arabic.errors
    return "approved", []


def used_items(article_id: int, master: dict) -> list[dict]:
    """The evidence the finished text really leans on."""
    named = {e for p in master["core"]["pillars"] for e in p["evidence"]}
    named |= set(master["inoculation"]["evidence"])
    named |= {e for entry in master.get("more", []) for e in entry["evidence"]}
    text = "\n".join([*(b for blocks in parts(master).values() for b in blocks), *brief_replies(master)])
    return [i for i in bundle_items(article_id)
            if i["id"] in named
            or (references(text) and any(references(c["en"]) and cite_shown(c["en"], text) for c in i["cite"]))]


def kind_of(cite: dict) -> str:
    return load(ROOT / "data" / "sources.json").get(cite.get("source"), {}).get("kind", "")


def claim_cites(article_id: int, objection: dict) -> list[dict]:
    """The objection's citations, plus who made the claim if the Miner left that out."""
    cites = list(objection.get("cite", []))
    if not any(kind_of(c) in ("critic", "modern") for c in cites):
        wanted = objection.get("allegations", [])
        cites += [c for a in allegations().get(article_id, []) if a["id"] in wanted for c in a["cite"][:2]][:3]
    return cites


def critic_cites(article_id: int, master: dict) -> list[dict]:
    """Works by critics whose claims the text states."""
    record = store()[article_id]
    text = "\n".join([*master["mirror"], master["inoculation"]["objection"], *master["inoculation"]["response"]])
    answered = set(master.get("handled", [])) | {entry["objection"] for entry in master.get("more", [])}
    cites = list(record["opposing_view"].get("cite", []))
    cites += [c for o in record["objections"] if o["id"] not in answered for c in o.get("cite", [])]
    cites = [c for c in cites if cite_shown(c["en"], text)]
    return cites + [c for o in record["objections"] if o["id"] in answered for c in claim_cites(article_id, o)]


def claimant(article_id: int, objection_id: str, lang: str) -> str:
    """Who makes the claim, or which book discusses it, as a short note after it."""
    objection = next(o for o in store()[article_id]["objections"] if o["id"] == objection_id)
    # Verses, hadith and studies on file for the claim belong in the references, not here.
    by_kind = {kind: [linked(c, lang) for c in claim_cites(article_id, objection) if kind_of(c) == kind]
               for kind in ("critic", "modern")}
    labels = by_kind["critic"][:2]
    if not labels and by_kind["modern"]:  # he quotes the claim to answer it, so it is not his
        labels = [f"{WORDS[lang]['discussed']} {by_kind['modern'][0]}"]
    return f" ({('؛ ' if lang == 'ar' else '; ').join(labels)})" if labels else ""


def label_key(label: str) -> str:
    return fold(label.replace("*", ""))


HADITH_PAGES = {
    "Sahih al-Bukhari": "bukhari", "Sunan Abi Dawud": "abudawud", "Jami' al-Tirmidhi": "tirmidhi",
    "Sunan Ibn Majah": "ibnmajah", "Sunan al-Nasa'i": "nasai",
}


def address(cite: dict) -> str:
    """The citation's link. A single hadith number has a page of its own."""
    found = re.fullmatch(r"(.+?) (\d+)", cite["en"])
    if cite.get("url") or not found or found[1] not in HADITH_PAGES:
        return cite.get("url", "")
    return f"https://sunnah.com/{HADITH_PAGES[found[1]]}:{found[2]}"


def linked(cite: dict, lang: str) -> str:
    return f"[{cite[lang]}]({address(cite)})" if address(cite) else cite[lang]


def page_ranges(pages: set[str]) -> str:
    """'38–39', '42–44', '43' and '45' read as '38–39, 42–45'."""
    numbers = set()
    for page in pages:
        first, *rest = re.findall(r"\d+", page)
        last = rest[-1] if rest else first
        last = first[:len(first) - len(last)] + last  # "267–8" means 267–268
        numbers |= set(range(int(first), int(last) + 1))
    runs: list[list[int]] = []
    for number in sorted(numbers):
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ", ".join(f"{a}" if a == b else f"{a}–{b}" for a, b in runs)


def merge_pages(cites: list[dict]) -> list[dict]:
    """One line per book: 'Spencer, pp. 38–39; 42; 53', not one line per page."""
    page = {"en": re.compile(r"^(.*), (PDF )?pp?\. (\d[\d–, -]*)$"), "ar": re.compile(r"^(.*)، ص (\d[\d–, -]*?)( \(.*\)| من ملف PDF)?$")}
    merged: list[dict] = []
    books: dict[str, tuple[dict, set[str]]] = {}
    for cite in cites:
        en, ar = page["en"].match(cite["en"]), page["ar"].match(cite["ar"])
        if not en or not ar or cite.get("url"):
            merged.append(cite)
            continue
        if en[1] not in books:
            books[en[1]] = ({**cite, "names": (en[1], en[2] or "", ar[1], ar[3] or "")}, set())
            merged.append(books[en[1]][0])
        books[en[1]][1].update(p.strip() for p in en[3].split(","))
    for book, pages in books.values():
        name_en, scan, name_ar, tail = book.pop("names")
        ordered = page_ranges(pages)
        many = re.search("[,–]", ordered)
        book["en"] = f"{name_en}, {scan}{'pp.' if many else 'p.'} {ordered}"
        book["ar"] = f"{name_ar}، ص {ordered.replace(', ', '، ')}{tail}"
    return merged


def reference_list(article_id: int, lang: str) -> str:
    master = load(MASTER / f"{article_id:03d}.json")  # both languages list what the English uses
    words = WORDS[lang]
    record = store()[article_id]
    verses, others, seen = [], [], set()
    cites = [c for item in used_items(article_id, master) for c in item["cite"]]
    cites = merge_pages(cites + critic_cites(article_id, master))
    keys = {label_key(c["en"]) for c in cites}
    for cite in cites:
        label, key = cite[lang], label_key(cite["en"])
        # "Arnold, The Preaching of Islam" adds nothing next to "..., ch. 9".
        if key in seen or any(other != key and other.startswith(key + " ") for other in keys):
            continue
        seen.update({key, label})
        if re.match(r"qur'?an ", cite["en"], re.IGNORECASE):
            verses.append((min(references(cite["en"]), default=(999, 0, 0)), label))
        else:
            others.append(f"- {linked(cite, lang)}.")
    lines = []
    if verses:
        labels = [re.sub(r"^(Qur'?an|القرآن:?|سورة)\s*", "", label) for _, label in sorted(verses)]
        lines.append(f"- {words['quran']}{':' if lang == 'ar' else ''} {'؛ ' .join(labels) if lang == 'ar' else ', '.join(labels)}.")
    lines += others
    works = {c.get("source") for c in cites} - {None, ""}
    for cite in record["further_reading"]:
        if cite[lang] not in seen and cite.get("source") not in works:
            lines.append(f"- {words['reading']}: {linked(cite, lang)}.")
    return "\n".join(re.sub(r"\.+$", ".", line) for line in lines)


def markdown(article_id: int, master: dict, lang: str) -> str:
    core, rebuttal = master["core"], master["inoculation"]

    def lead_in(section: dict) -> list[str]:
        lead = section["lead"].rstrip(".:؟?")
        first, *rest = section["body"]
        if re.match(r"\s*([-*>|]|\d+\.) ?", first) and not first.startswith("*\"") and not first.startswith("**"):
            return [f"**{lead}.**", first, *rest]
        return [f"**{lead}.** {first}", *rest]

    blocks = [*master["mirror"], master["pivot"], f"## {core['heading']}", f"**{core['claim'].strip('*')}**"]
    for number, pillar in enumerate(core["pillars"], start=1):
        blocks += [f"### {number}. {pillar['lead']}", *pillar["body"]]
    blocks += lead_in(core["warrant"]) + lead_in(core["qualifier"])
    objection = rebuttal["objection"].strip().strip("\"“”«»*").strip()
    quoted = f"«{objection}»" if lang == "ar" else f"\"{objection}\""
    blocks += [f"## {rebuttal['heading']}", f"**{quoted}**", *rebuttal["response"], "---", master["close"]]
    if master.get("more"):
        blocks.append(f"## {WORDS[lang]['more']}")
    for entry in master.get("more", []):
        claim = entry["claim"].strip().strip("\"“”«»*").strip()
        blocks += [f"**{f'«{claim}»' if lang == 'ar' else f'\"{claim}\"'}**{claimant(article_id, entry['objection'], lang)}",
                   entry["reply"]]
    listing = reference_list(article_id, lang)
    if listing:
        blocks += [f"## {WORDS[lang]['references']}", listing]
    return "\n\n".join(block.strip() for block in blocks)


def front_matter(fields: list[tuple[str, object]]) -> str:
    lines = ["---"]
    for key, value in fields:
        if isinstance(value, list):
            if value:
                lines += [f"{key}:", *(f"  - {v}" for v in value)]
        elif value not in ("", None):
            lines.append(f"{key}: {value}")
    return "\n".join([*lines, "---"])


def find(folder, article_id: int):
    return next(iter(folder.glob(f"{article_id:03d}-*.md")), None)


def publish(article_id: int) -> None:
    english = load(MASTER / f"{article_id:03d}.json")
    arabic = load(MASTER / "ar" / f"{article_id:03d}.json")
    path = find(ARTICLES_DIR, article_id)
    if path:
        meta, _ = parse_front_matter(path.read_text(encoding="utf-8"), path)
    else:
        meta = {"order": article_id, **new_questions()[article_id]}
        path = ARTICLES_DIR / f"{article_id:03d}-{slugify(meta['question'])}.md"
    record = store()[article_id]
    cites = [c for i in used_items(article_id, english) for c in i["cite"]]
    cites += critic_cites(article_id, english) + record["further_reading"]
    cited = [c["source"] for c in cites if c.get("source")]
    before = [k for k in meta.get("sources") or [] if k in cited]
    sources = list(dict.fromkeys(before + cited))

    head = front_matter([
        ("id", article_id), ("order", meta.get("order", article_id)), ("question", english["question"]),
        ("summary", english["summary"].strip()), ("created_at", meta["created_at"]),
        ("tags", meta["tags"]), ("sources", sources),
    ])
    path.write_text(f"{head}\n\n{markdown(article_id, english, 'en')}\n", encoding="utf-8", newline="\n")

    folder = TRANSLATIONS_DIR / "ar"
    target = find(folder, article_id) or folder / path.name
    head = front_matter([("id", article_id), ("question", arabic["question"]), ("summary", arabic["summary"].strip())])
    target.write_text(f"{head}\n\n{markdown(article_id, arabic, 'ar')}\n", encoding="utf-8", newline="\n")


def report(ids: list[int]) -> dict[int, tuple[str, list[str]]]:
    results = {article_id: status(article_id) for article_id in ids}
    stuck = {k: v for k, v in results.items() if v[0] != "approved"}
    lines = ["# Waiting for a person", ""]
    if not stuck:
        lines.append("Nothing. Every answer passed the gate.")
    for article_id, (stage, reasons) in stuck.items():
        question = store()[article_id]["question"] if article_id in store() else ""
        lines += [f"## {article_id:03d} {question}", "", f"Stopped at: {stage}", ""]
        lines += [f"- {reason}" for reason in reasons] + [""]
    HUMAN_REVIEW.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8", newline="\n")
    return results


def build(ids: list[int]) -> int:
    results = report(ids)
    approved = [k for k, (stage, _) in results.items() if stage == "approved"]
    for article_id in approved:
        publish(article_id)
    ENTRIES_JSON.write_text(format_json(build_entries()), encoding="utf-8", newline="\n")
    print(f"Published {len(approved)} of {len(ids)}. The rest are in {HUMAN_REVIEW.relative_to(ROOT)}.")
    return 0 if len(approved) == len(ids) else 1


def open_pull_request() -> int:
    branch = subprocess.run(["git", "branch", "--show-current"], cwd=ROOT, capture_output=True,
                            text=True, check=True).stdout.strip()
    if branch in ("main", "master"):
        raise SystemExit("Publish from a branch, not from main.")
    subprocess.run(["git", "push", "-u", "origin", branch], cwd=ROOT, check=True)
    return subprocess.run(["gh", "pr", "create", "--fill"], cwd=ROOT).returncode


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Publish approved answers to the static site.")
    parser.add_argument("command", choices=["status", "build", "pr"])
    parser.add_argument("ids", type=int, nargs="*")
    args = parser.parse_args()
    if args.command == "pr":
        return open_pull_request()
    ids = args.ids or sorted(store())
    if args.command == "build":
        return build(ids)
    for article_id, (stage, reasons) in report(ids).items():
        print(f"{article_id:03d}  {stage}{'  ' + reasons[0] if reasons else ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
