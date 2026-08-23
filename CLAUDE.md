# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

BetterCV — an AI-powered resume optimization platform. Users upload a `.docx` resume and paste a job description, then a multi-agent pipeline evaluates fit, rates bullets, suggests rewrites, and optionally recommends experience swaps from a pool.

## Architecture

- **Frontend**: React 19 + TypeScript + Vite, styled with Tailwind CSS and Radix UI components. Path alias `@/*` maps to `./src/*`.
- **Backend**: FastAPI + LangGraph for multi-agent orchestration. Agent nodes call OpenAI via `langchain_openai.ChatOpenAI` with `.with_structured_output(...)`; the `/chat` and `/job-search` endpoints instead call LiteLLM directly with `acompletion` for lightweight, non-graph completions (freeform chat, JD query extraction). Model is configurable via the `REASONING_MODEL` env var (defaults to `gpt-4o-mini`).
- **Document handling**: python-docx for `.docx` manipulation, PyPDF2/pymupdf for PDFs.

### Agent Pipeline (sequential)

1. **Evaluation** (`evaluate_only_graph`, single node) — exhaustive keyword extraction, STAR analysis, produces `EvaluationResponse` (scores, strengths, weaknesses, missing skills) plus **anchored clarifying questions**. Every `ClarifyingQuestion` carries a `target_bullet`: the verbatim resume line the question is about ("when you did X, did you use <missing skill>?"). `evaluate_node` runs each anchor through `_snap_to_resume`, which fuzzy-snaps a lightly-paraphrased anchor back to real resume text and blanks it otherwise — a near-miss anchor would produce a `current_text` the document editor can never match.
2. **Rating** (`rate_only_graph`, fanned out) — takes the user's answers and produces:
   - `keyword_suggestions`: rewrites that insert missing JD skills in STAR format. `keywords_added` must be non-empty, each keyword a literal substring of `suggested_text`.
   - `star_suggestions` (target 5-10): STAR-format improvements only. `keywords_added` must be `[]`.
   - Each bullet appears in at most one section. All section invariants are enforced in one place — `RatingResponse.normalize_sections` in `agent.py` — at pydantic validation time; `app.py` does no post-processing. Governed by anti-hallucination rules in `backend/src/agent/guidelines.md`.
3. **Experience Optimizer** (`optimizer_graph`, single node, optional) — scores resume vs pool experiences on JD fit, recommends 1-for-1 swaps only if pool score exceeds resume by 20+ points.

`/apply-swaps-docx` finds the end of an experience block via `starts_new_block`, which checks for a `Heading` style, bold text, a date range (`2021-2024`, `(2020)`, `Jan 2020 - Present`), or the transition out of a bullet list. The last two exist because job sub-headings are often plain text — with only the bold/Heading check the block ran on to the next real heading (`Skills`) and blanked every job in between. The date and list-transition signals are deliberately skipped for list paragraphs, so a bullet that mentions a year or bolds a word is not mistaken for a heading. The endpoint returns `swaps_applied` / `swaps_failed`.

Graphs are invoked from `app.py` with `await graph.ainvoke(state)`. Evaluation and rating are split into separate graphs (and separate endpoints) so the clarifying-questions step can run in between — that HTTP round-trip is the human-in-the-loop step, which is why no checkpointer is needed. Nothing persists across requests: all context must be passed in the state dict (`ResumeState` / `OptimizerState`).

### Job Search + Auto-Apply (backend-only, no frontend yet)

`/job-search` and `/auto-apply` in `app.py` are a separate, ungraphed feature: given a JD, LiteLLM extracts a short search query, JSearch (RapidAPI) returns matching listings, and `_parse_greenhouse_url` flags which ones are Greenhouse-hosted. `/auto-apply` submits the stored resume `.docx` straight to a Greenhouse job board's public Job Board API. Requires `JSEARCH_API_KEY`; `GREENHOUSE_API_KEY` is optional (only some boards require auth). There is currently no frontend consumer for these endpoints.

#### Rating prompt structure

All three graphs are **single-node** — one LLM call each, no fan-out, no `Send`, no reducers. `rate_node` does all the work in one `with_structured_output(RatingResponse)` call; the structure lives in the prompt (`RATING_INSTRUCTION`), not in the graph.

`rate_node` builds its prompt in sections:

- **CONFIRMED block** — answers grouped **by `target_bullet`**, one entry per bullet listing every skill confirmed for it. The prompt requires exactly one `keyword_suggestions` entry per confirmed bullet, embedding each skill verbatim. Grouping by bullet (not by skill) is what keeps two skills on one line from producing two competing rewrites — only one could ever be applied, since DOCX replacement matches on pre-edit text.
- **Answers denying experience** (`_is_denial`) are collected as `denied` and removed from `remaining` as well as from the CONFIRMED block. Dropping them from CONFIRMED alone is not enough: the skill stays in `missing_skills`, and Rule A then places it as a guess — observed landing right back on the same bullet the user was asked about, so "No, we never used that" produced a rewrite claiming they had. A skill confirmed on one bullet and denied on another counts as confirmed.
- **Unanchored answers** (missing `target_bullet`, or an anchor no longer in the resume) go into an "ADDITIONAL USER CONTEXT" section instead of being lost, keeping older clients working.
- **The must-add list, and how it is enforced.** `_confirmed_block` derives the authoritative list: every answer that is not a denial and whose `target_bullet` is still findable in the resume, grouped by bullet. Its skills come from `missing_skills` (the clarifying questions were generated per missing skill), and `remaining` is everything in `missing_skills` the user did not confirm. Telling the model "these MUST appear" is not enough on its own — roughly three quarters of confirmed skills are missing after the first call, because it reworks long JD phrases (`observability tooling (Prometheus, Grafana, distributed tracing)` → `(Prometheus, Grafana)`). `strip_missing_keywords` then drops the non-literal keyword and `normalize_sections` moves the emptied entry into `star_suggestions`, so the answer disappears with no error anywhere. Two mechanisms close that gap:
  1. **Retry** (`_MAX_LANDING_RETRIES`, currently 1) — re-asks naming the exact strings that must reappear. Accepted only if it recovers ground, counted **in skills, not bullets**, since fixing two of three skills on one line leaves that bullet in the miss list either way. A second retry recovered nothing the first had not over six runs, hence 1.
  2. **Splice** (`_splice_keyword`) — appends `, using <skill>` to whatever is still missing, synthesising an entry if the model dropped the bullet entirely. This is the tier that actually guarantees the skill survives; the retry exists to keep the prose readable so the splice runs less often. Measured: 0 skills lost, 17% spliced.
- `_refile_confirmed` runs after every LLM call to move confirmed bullets back out of `star_suggestions` and rebuild their `keywords_added` from `grouped`. Without it the splice would not find a demoted bullet in `keyword_suggestions` and would rebuild it from the raw resume line, discarding a rewrite that was fine apart from one mangled phrase.
- A placeholder-token scheme (ask for `[[SKILL_1]]`, substitute the real phrase back) was tried and removed: it cut first-call misses only from 15/20 to 11/20 — the model often ignores the token and writes the phrase anyway — and lowered the splice rate from 17% to about 12%, which did not justify ~50 lines. Do not re-add it without measuring against those numbers.
- None of this fires when there are no confirmed answers, so that path stays a single call (~7s). With answers it is 1-2 calls, median ~16s, max ~22s observed, inside `_GRAPH_TIMEOUT` (120s) — though one run did 504, so an upstream stall can still exceed it.

**Section balance is prompt-enforced only, and imperfectly.** Rule A (`keyword_suggestions`) and Rule B (`star_suggestions`) compete for the same bullets, and Rule A used to be told to be "GENEROUS" — so on a JD with many missing skills it absorbed every bullet and `star_suggestions` came back empty every time. `RATING_INSTRUCTION` now caps Rule A at two thirds of the non-confirmed bullets and forbids an empty `star_suggestions` while a weak bullet is unrewritten. This is a prompt constraint the model follows loosely, not a guarantee: measured 5 keyword / 1 star where it was 4 / 0. It cannot be enforced in `normalize_sections`, because moving a keyword entry into `star_suggestions` strips the very keywords that make it worth having. If `star_suggestions` matters more, the durable fix is a second LLM call scoped to the bullets Rule A did not claim.

**CONFIRMED bullets are exempt from that budget**, and must stay in `keyword_suggestions` — demoting one throws away the answer the user gave. Note the interaction with the verbatim-keyword rule: the prompt tells the model to keep each keyword frozen (parentheticals, plurals and all) and fix grammar in the carrier clause around it. Advice to "trim the JD's framing" is actively harmful here — it breaks the literal-substring check, `strip_missing_keywords` drops the keyword, and `normalize_sections` then migrates the whole entry to `star_suggestions`, silently losing the user's answer.

Confirmed-skill loss, measured on the same 4-skill fixture: prompt wording alone dropped 3 of 4 skills in **5/5** runs; adding the retry left 1 of 4 dropped in **1-3 of 5** runs; retry + splice drops **0 in 14/14** runs (17% of skills reaching the user via the splice rather than a natural rewrite). **Do not verify a change here with a single run** — an earlier single-run check of this exact code path looked clean and was not, which is how the loss survived a round of "fixed and tested".

### Key Backend Files

- `backend/src/agent/app.py` — FastAPI app, all API routes, graph invocation. `/upload-resume` keys off the filename extension and falls back to `content_type` only when there is no extension: many clients send `.docx` as `application/octet-stream`, and since the resolved type decides whether a `doc_id` is issued at all, trusting the header alone rejected valid uploads and broke the download flow downstream.
- `backend/src/agent/agent.py` — prompts, node functions, state TypedDicts, compiled graphs, pydantic output schemas (`RatingResponse` with `keyword_suggestions`/`star_suggestions`)
- `backend/src/agent/tools.py` — document extraction and AI analysis helpers
- `backend/src/agent/guidelines.md` — bullet rewriting rules, shared by all three rating prompts via `_STAR_AND_KEYWORD_BASE`

### Key Frontend Files

- `frontend/src/App.tsx` — main workflow state machine (upload → analyze → dashboard)
- `frontend/src/components/AnalysisDashboard.tsx` — scores, recommendations, preview; BetterCV Score = 40% keyword match + 35% overall quality + 25% experience relevance
- `frontend/src/components/ResumePreview.tsx` — three-pane change review UI (current bullet / suggestion / live doc preview), approve/skip per suggestion, docx download
- `frontend/src/components/ExperienceManager.tsx` — manage experience pool for swaps
- `frontend/src/components/SwapReview.tsx` — table of resume-vs-pool comparisons, accept/reject swaps
- `frontend/src/components/ClarifyingQuestions.tsx` — shows each question with the resume bullet it is anchored to; submits `{question, answer, skill_targeted, target_bullet}` so the rewriter knows which line to change
- `frontend/src/components/ChatBot.tsx` — floating assistant (bottom-right); sends message + history + resume + JD to `/chat`; returned suggestions join the ResumePreview queue
- `frontend/src/hooks/` — `useResumeUpload.ts`, `useResumeEvaluation.ts`, `useExperienceSwap.ts` encapsulate all API calls
- `frontend/src/types/analysis.ts` — shared TypeScript types (`StructuredRating` has `keyword_suggestions`/`star_suggestions`)

## Critical Implementation Invariant

`current_text` in every suggestion must be copied **character-for-character** from the resume (no typo fixes, no rewording). This constraint is enforced in `guidelines.md` and must be preserved in any agent prompt changes.

The matcher in `download-modified-docx` is somewhat more forgiving than that rule implies — it normalizes whitespace, strips bullet glyphs, and falls back to a 40-char prefix anchor, then walks forward deleting line-wrap continuation paragraphs. Anything beyond those tolerances still fails, and the response is a valid `.docx` either way, so misses are invisible in the file itself: the endpoint reports them in the `X-Replacements-Applied` / `X-Replacements-Failed` headers (listed in the CORS `expose_headers`, or the browser cannot read them), and `ResumePreview.tsx` warns the user when any failed.

## Development Commands

### Run both servers concurrently
```
make dev
```

### Frontend only (Vite dev server on :5173, proxies API to :8000)
```
cd frontend && npm run dev
```

### Backend only (Uvicorn on :8000)
```
cd backend && uvicorn src.agent.app:app --reload --port 8000
```

### Backend linting and formatting (from `backend/`)
```
make lint          # ruff check + ruff format --diff + mypy --strict
make format        # auto-fix formatting
make spell_check   # codespell check
make spell_fix     # codespell auto-fix
```

### Backend tests (from `backend/`)
```
make test                         # all unit tests
make test TEST_FILE=tests/unit_tests/test_foo.py  # single file
make test_watch                   # watch mode
make extended_tests               # extended test suite
```

Package manager: `uv` (backend), `npm` (frontend).

## Environment Variables

- `OPENAI_API_KEY` — required for AI model calls
- `REASONING_MODEL` — OpenAI model identifier used by both ChatOpenAI and LiteLLM (default: `gpt-4o-mini`)
- `JSEARCH_API_KEY` — RapidAPI key for `/job-search`; endpoint 500s without it
- `GREENHOUSE_API_KEY` — optional, used as basic-auth for `/auto-apply` against boards that require it

## Deployment

### Azure App Service (live)

`deploy/azure-deploy-code.sh` deploys the **source**, not the container: `az acr build` needs ACR Tasks, which Azure blocks on free and student subscriptions (`TasksOperationsNotAllowed`), and building locally would need Docker plus a cross-architecture build. `deploy/azure-deploy.sh` keeps the container path for a subscription that allows it. Dropping the registry also removes its cost.

Four things about the platform that each cost an hour to rediscover:

- **Oryx compresses the build output.** `wwwroot` ends up holding `output.tar.zst`, not the app; it is extracted to a fresh `/tmp/<hash>` on every start. An absolute `PYTHONPATH=/home/site/wwwroot/backend/src` therefore points at nothing. `$(pwd)` at start-up is the only reliable handle on the app root.
- **The startup command must `export` inside `sh -c`.** An inline `PYTHONPATH=... python -m uvicorn ...` prefix does not survive the wrapper script Oryx generates, and the app dies with `ModuleNotFoundError: No module named 'agent'`.
- **Deploy before setting the startup command.** Pointing a live app at code that is not there yet puts it in a crash loop, and a crash-looping site takes Kudu down with it — the deployment then fails with an opaque `502`. `az webapp config set --startup-file ""` also does not clear a bad command; only a REST `PATCH` of `properties.appCommandLine` does.
- **A brand-new subscription has no resource providers registered**, and restricted subscriptions carry an "Allowed resource deployment regions" policy that usually excludes `eastus`. The script registers the providers and defaults to `westus3`.

Secrets come from `backend/.env`, parsed the way python-dotenv does — a naive `cut -d= -f2-` also swallows a trailing `# comment`, which then travels to Azure as part of the key and fails much later as an `'ascii' codec can't encode` error on the `Authorization` header. `_llm_for` is `@lru_cache`d, so a bad key is baked into the cached client and every request fails in milliseconds without ever reaching OpenAI. The script validates that the key is ASCII before deploying.

Azure App Service via `deploy/azure-deploy-code.sh` — **this is what is actually deployed**. A `Dockerfile` (multi-stage, Node 20 → Python 3.11) is kept for container hosts; `deploy/azure-deploy.sh` is its Azure counterpart, unused because ACR Tasks is blocked on this subscription. The Vercel and Render descriptors have been removed. Production entry: `uvicorn src.agent.app:app` with `PYTHONPATH=backend/src`. Frontend dist is served as static files from the FastAPI app. The container's `CMD` is in shell form so it can expand `${PORT}`, which App Service injects.

**`.dockerignore` is load-bearing, not housekeeping.** The Dockerfile does `ADD backend/ /deps/backend`, which without it copies `backend/.env` — a live `OPENAI_API_KEY` — into a published image layer, along with a `.venv` full of host paths. It deliberately does *not* exclude markdown: `guidelines.md` is read at runtime and `backend/README.md` is referenced by `pyproject.toml`, so a blanket `*.md` rule breaks the build. `deploy/azure-deploy.sh` refuses to run if the file is missing.

**Uploaded-document storage decides whether the app works at all in the cloud.** `/upload-resume` writes a `.docx` and returns a `doc_id`; `/download-modified-docx` reads it back on a *later request*. Container-local disk cannot serve that: it is wiped on restart, and with more than one instance the second request can hit a replica that never saw the file, surfacing as "Document not found". `RESUME_STORE_DIR` must therefore point at storage shared across instances and outliving the container — on Azure App Service a path under `/home`, which additionally requires the app setting `WEBSITES_ENABLE_APP_SERVICE_STORAGE=true` (off by default for custom containers, and silently so). Files older than `RESUME_STORE_TTL_HOURS` (default 24) are purged at startup; before that they accumulated forever.
