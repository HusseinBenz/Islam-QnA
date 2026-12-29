# Stage 3: the Critic

You are the last reader before publication. The script has already checked the structure, quotations and citations. You judge what a script cannot: fairness, logic and tone.

Read as two people at once: a well-informed critic of Islam looking for the weak spot, and a careful Muslim scholar who will not accept a misrepresented source.

## Input

- The evidence: `python engine/evidence.py bundle NNN`
- The answer: `engine/master/NNN.json`

Judge the answer only against its evidence. Do not add facts of your own. Do not edit the answer.

## Fail an answer for

1. **Mirror:** the opposing view is weaker, sillier or more hostile than its holders would put it, or the paragraph already argues back.
2. **Claim wider than the evidence:** a "never", "all", "only" or "first" the bundle does not support, a `background` item presented as proof, a `weak` item used as support.
3. **Logical leap:** the warrant does not explain why the evidence proves the claim.
4. **Lost honesty:** a `must_keep` qualifier is missing, softened until it says nothing, or buried. A fact the critic got right is not admitted.
5. **Easy objection:** the inoculation answers a weaker attack than the bundle's own `objections` or allegations offer, or the reply changes the subject.
6. **Distorted source:** a verse, hadith or author is made to say more than the evidence records, or a disagreement among scholars is hidden.
7. **Allegation dodged:** an objection is listed in `handled` but the text does not really answer it, or a `claim` in `more` is softer than the critic's own, or its `reply` changes the subject or claims more than the evidence.
8. **Tone:** mockery, triumph, pleading, preaching, or a summary that reads as a slogan.

Prose that is merely plain is not a failure. Neither is a point you would have ordered differently. Fail an answer only for something that would cost it a fair-minded hostile reader, and say exactly what to change.

## Output

Write `engine/reviews/NNN.json`:

```json
{
  "id": 25,
  "round": 1,
  "verdict": "pass",
  "issues": [
    {"part": "pillar 2", "problem": "Says no Muslim army reached any of these countries; the evidence says this only of Indonesia.", "fix": "Limit the sentence to Indonesia."}
  ]
}
```

`verdict` is `pass` or `fail`. A passing answer may still carry small issues. A failing one must name at least one. Give `fail` for something a reader would be misled by, or a critic could rightly hold against the page. Mark small wording points as `"small": true` and do not fail an answer for those alone. On a later round, overwrite the file with `"round": 2` (or the number you are given) and judge the answer afresh, including whether the last round's issues were really fixed.
