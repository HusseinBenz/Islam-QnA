# The Arguments Engine

Turns raw sources into answers a sceptical reader will finish. Scripts do the mechanical work, and a swarm of Sonnet agents does the reading and writing.

```
raw sources -> ingest.py -> Miner -> evidence/ -> Synthesizer -> qa.py + Critic -> Polyglot -> publish.py -> site
```

| Stage | What runs | Writes |
|---|---|---|
| 0. Ingest | `ingest.py` | `chunks/` (not in git) |
| 1. Miner | `prompts/miner.md` | `evidence/NNN.json` |
| 2. Synthesizer | `prompts/synthesizer.md` | `master/NNN.json` |
| 3. QA gate | `qa.py`, then `prompts/critic.md` | `reviews/NNN.json` |
| 4. Polyglot | `prompts/polyglot.md`, `glossary.json` | `master/ar/NNN.json` |
| 5. Publish | `publish.py` | `content/`, `data/entries.json` |

The number is the answer's id on the site.

## Run it

```
python engine/ingest.py articles
```

Then, in Claude Code, run the saved workflow `arguments-engine` with the answers to work on:

```
{"ids": [25, 26, 92]}
```

It starts Sonnet agents at high effort: miners first, then a writer, a critic and a translator for each small batch. An answer the Critic fails is rewritten once (`"retries": 2` allows a second time). If it still fails it stops and waits for a person. `"stages": ["write", "translate"]` skips the mining.

If a run is cut short, start it again where each answer stood: `"stages": ["review", "translate"]` with `"at": {"failed": [ids], "passed": [ids]}`, taken from the verdicts in `reviews/`. Ids in neither list get their first review.

One run works with up to 14 agents at a time. To go faster, split the ids over several runs. Mine everything before you write anything, because thin answers borrow evidence from the others.

Then publish what passed:

```
python engine/publish.py build
python engine/publish.py pr
```

`build` leaves an answer's current text on the site until the new one has passed every check, and lists the rest in `human-review.md`. `pr` pushes the branch and opens a pull request.

## The five parts

Every answer follows the same arc, though the reader never sees the names: a fair statement of the opposing view (15%), a question that sets the test (5%), the case itself (55%), the critic's best comeback answered (20%), and a quiet close (5%). The case holds one claim, two to four cited pillars, the reasoning that joins them to the claim, and the limits of what they show.

Claims by named critics that the five parts do not settle follow under "Other claims, answered briefly", one short reply each. They do not count towards the proportions.

Answers 56 and 125 are directories of links and books. They keep the five parts but not the length and proportions.

## Evidence

The writer sees only the evidence bundle, never a raw source. Each item is marked:

- `strong`: a citation the reader can check, or a self-contained argument. Can carry a pillar.
- `background`: accepted but unsourced in the original. Context only.
- `weak`: overstated or contested. Kept on record and never used as proof.

```
python engine/evidence.py brief 25         allegations and leads for the Miner
python engine/evidence.py bundle 25        what the Synthesizer sees
python engine/evidence.py match "a claim"  is it in the store already?
python engine/lookup.py hadith bukhari:10  read a reference at its source
python engine/lookup.py check              check every Quran and hadith citation
```

An answer with little evidence of its own borrows the closest strong items from other answers.

## Allegations

`allegations.json` lists what critics claim, in our own words, with the page or address and the answer that meets it. The gate makes sure each one is answered on the page or set aside with a reason in the evidence file. New questions raised that way are listed in `questions.json`. `leads.json` holds arguments from supporting books in the same form, each with a page and an honest note on its strength; weak ones are never shown to the Miner. Critics are registered in `data/sources.json` with the kind `critic`, so the bookshelf shows them apart from the works the answers rest on.

To add a book, register it in `data/sources.json`, ingest it with `ingest.py file`, and have agents read it with `prompts/scout.md` (a critic) or `prompts/reader.md` (a supporting work). The text of books and websites stays out of git.

## Editing by hand

`content/` is generated for any answer that has a master file. Edit `master/NNN.json` and `master/ar/NNN.json`, then run `publish.py build NNN`. A direct edit in `content/` is lost at the next build.
