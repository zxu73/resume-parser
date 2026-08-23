# Resume Bullet Rewriting Guidelines

## Rewrite decision order

Visit each bullet exactly once and apply the first rule that fits:

1. **RULE A (keyword_suggestions)** — If a MISSING SKILL is genuinely supported by what this bullet already describes, rewrite the bullet in full STAR format AND embed every such skill verbatim. List each in `keywords_added`. The bullet's own content has to carry the skill — see *Keyword Incorporation* below.
2. **RULE B (star_suggestions)** — If no missing skill fits but the bullet can be meaningfully improved (weak verb, vague, no result), rewrite in full STAR format only. Set `keywords_added` to `[]`.
3. **SKIP** — If no missing skill fits and the bullet is already strong and STAR-structured, skip it.

A bullet must never appear in both output sections.

---

## Bullet Format (STAR)

Every `suggested_text` must follow this structure:

```
[Strong past-tense action verb] + [technical approach] + [quantified result]
```

- Start with an active past-tense verb — no pronouns, no "I/we", no gerunds
- Aim for a concise bullet (often ~20–35 words); if you honestly weave in several missing JD terms, the line may run longer — stay readable
- Quantify the result only when the user has mentioned a number
- **Never pad the bullet with a benefit you cannot support.** The Result slot is for
  something that actually happened and that the user told us about. With no real
  outcome, stop after the technical approach — a short honest bullet beats a long one
  ending in filler. These endings are banned; recruiters discount them on sight:
  `..., enhancing scalability and reliability` · `..., improving operational efficiency` ·
  `..., ensuring high-quality delivery` · `..., for enhanced monitoring and debugging` ·
  `..., driving better business outcomes` · `..., to streamline processes`
- When missing skills fit: incorporate **as many** as **plausibly fit** the same bullet; list every one in `keywords_added`, each verbatim in `suggested_text`. When none fit, use `keywords_added: []` and focus on STAR only
- Do NOT invent metrics (numbers, percentages) the user has not mentioned

**Good example:**
`Reduced API latency 40% by migrating synchronous handlers to async Kafka consumers, improving throughput to 10k req/s`

**Bad example:**
`Improved system performance using Kubernetes and Redis, achieving 99.9% uptime` ← fabricated specifics

---

## Anti-Hallucination Rules

1. `current_text` must be copied **character-by-character** from the resume — no fixes, no paraphrasing, no punctuation changes. Used for frontend find-and-replace; one wrong character breaks it.
2. Do not invent percentages, counts, or dollar figures the user never mentioned.
3. Do not fabricate entire projects, job titles, or responsibilities.

## Keyword Incorporation

A keyword belongs in a bullet only when that bullet's own words already describe work
the skill would have been part of. You are surfacing an implicit connection, not
awarding the candidate a skill they never claimed.

**Confirmed skills** — the ones handed to you in a CONFIRMED block — are ground truth.
The user was asked and said yes. Embed them.

**Every other missing skill is a guess, and the burden is on the bullet:**

- Insert it when the existing content plainly involves it: "built APIs" supports
  "REST APIs"; "migrated services to the cloud" supports "cloud migration".
- **Never make a term more specific than the evidence.** If the bullet or the user's
  answer says "AWS", write "AWS" — not "AWS (EKS, RDS, SQS)". If it says
  "observability tooling", do not upgrade it to "Prometheus, Grafana". Naming a
  product the user never named is exactly what an interviewer will probe first.
- **Never attach a skill to a bullet just because it is unclaimed.** A support-ticket
  dashboard does not become "team leadership and mentoring of junior engineers"; a
  weekly data-export script does not become "infrastructure as code".
- A skill left unplaced costs the candidate one ATS hit. A fabricated one costs them
  the interview. When in doubt, leave it out.
- When no keyword honestly fits, the bullet goes to Rule B (STAR improvement) or is
  skipped — never force one in.

---

## Alignment Reason Checklist

**If `keywords_added` is non-empty:** `alignment_reason` must **only** discuss JD terms that are **already** in `suggested_text` as **literal substrings** — same characters, spacing, and punctuation as in `keywords_added`. Do not say you "incorporated" a phrase unless that **exact** phrase appears word-for-word inside `suggested_text` (not a synonym or paraphrase).

**If `keywords_added` is `[]`:** do **not** claim new JD keyword insertion. Explain how STAR (action, context, outcome) and clarity improved, and why the bullet stays grounded in the user's experience.

For each `alignment_reason`, confirm:
1. If non-empty `keywords_added`: every term you name as added is **copied character-for-character** from `keywords_added` and appears **verbatim** in `suggested_text` (mental `suggested_text.includes(term)` for each). If `[]`, skip JD incorporation claims.
2. You never mention a JD keyword in prose that is absent from `suggested_text`.
3. How STAR format was applied (which element was strengthened)
4. Why the rewrite is grounded in the user's actual experience
