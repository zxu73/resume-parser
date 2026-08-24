import difflib
import logging
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, TypedDict
from pydantic import BaseModel, Field, field_validator, model_validator
from langchain_openai import ChatOpenAI
from langchain_core.messages import SystemMessage, HumanMessage
from langgraph.graph import StateGraph, START, END

_BULLET_GUIDELINES = (Path(__file__).parent / "guidelines.md").read_text(encoding="utf-8")

logger = logging.getLogger(__name__)



@lru_cache(maxsize=4)
def _llm_for(model: str) -> ChatOpenAI:
    # Cached so the underlying httpx client / connection pool is reused across
    # requests instead of being rebuilt on every node invocation.
    return ChatOpenAI(model=model)


def _llm() -> ChatOpenAI:
    # Read the env var each call (so REASONING_MODEL stays runtime-configurable)
    # but reuse the client per distinct model name.
    return _llm_for(os.getenv("REASONING_MODEL", "gpt-4o-mini"))


# ── Evaluation Agent schema ──────────────────────────────────────────────

class ClarifyingQuestion(BaseModel):
    id: str = Field(..., description="Stable identifier (snake_case), e.g. 'docker_prod_use'")
    question: str = Field(..., description="The question to show the user, answerable in <15 seconds")
    skill_targeted: str = Field(..., description="Which missing skill or vague experience this question clarifies")
    target_bullet: str = Field(
        default="",
        description=(
            "The ONE resume bullet this question is about, copied CHARACTER-FOR-CHARACTER from the "
            "resume (including any leading bullet symbol). If the user confirms, this exact bullet "
            "is the one that gets rewritten."
        ),
    )
    target_experience: str = Field(
        default="",
        description="The role/company heading that bullet sits under, e.g. 'Software Engineer | ABC Company'",
    )
    question_type: str = Field(..., pattern="^(multiple_choice|free_text)$")
    choices: List[str] = Field(
        default_factory=list,
        description="For multiple_choice: 3-4 concrete options. For free_text: must be [].",
    )


class EvaluationResponse(BaseModel):
    executive_summary: str
    overall_score: float = Field(..., ge=1, le=10)
    job_match_percentage: float = Field(..., ge=0, le=100)
    strengths: List[str]
    weaknesses: List[str]
    missing_skills: List[str]
    matching_skills: List[str]
    clarifying_questions: List[ClarifyingQuestion] = Field(
        default_factory=list,
        max_length=8,
        description="6-8 questions to ask the user before generating rewrites",
    )


# ── Rating Agent schema ──────────────────────────────────────────────────

class DetailedRating(BaseModel):
    score: float = Field(..., ge=1, le=10)
    justification: str


class DetailedRatings(BaseModel):
    content_quality: DetailedRating
    skills_match: DetailedRating
    experience_relevance: DetailedRating


class ParaphrasingSuggestion(BaseModel):
    current_text: str = Field(..., description="Current text from the resume")
    suggested_text: str = Field(
        ...,
        description=(
            "Improved bullet in STAR format. If keywords_added is non-empty, every entry must appear as a "
            "literal substring (exact spelling). If keywords_added is empty, STAR/impact improvement only — no forced JD terms"
        ),
    )
    keywords_added: List[str] = Field(
        ...,
        min_length=0,
        description=(
            "JD terms from MISSING SKILLS embedded in suggested_text (exact copy, each a literal substring). "
            "Use [] when no missing skill fits — STAR-only rewrite"
        ),
    )
    job_requirement_reference: str = Field(..., description="Specific job requirement this addresses")
    alignment_reason: str = Field(
        ...,
        description=(
            "Why this rewrite helps. If keywords_added is non-empty: any JD term you mention as incorporated "
            "MUST appear word-for-word in suggested_text and match keywords_added (no synonyms). "
            "If keywords_added is empty: explain STAR/impact improvements only — do not claim new JD keywords"
        ),
    )

    @field_validator("alignment_reason")
    @classmethod
    def tidy_alignment_reason(cls, v: str) -> str:
        # Cosmetic normalization of model prose: collapse doubled commas and
        # "and and", squeeze runs of whitespace, trim stray leading/trailing
        # commas and space.
        v = re.sub(r"\s*,\s*,", ",", v)
        v = re.sub(r"\s*and\s*and\s*", " and ", v)
        v = re.sub(r"\s{2,}", " ", v).strip()
        return re.sub(r"^[,\s]+|[,\s]+$", "", v)

    @model_validator(mode="after")
    def strip_missing_keywords(self) -> "ParaphrasingSuggestion":
        # LLMs sometimes claim keywords that aren't actually in suggested_text.
        # Silently drop those instead of raising — RatingResponse.normalize_sections
        # then moves any entry left with no keywords into star_suggestions.
        #
        # Before dropping, recover the common near-miss: the model wrote the keyword
        # with different capitalisation ("docker containerization"). ATS matching is
        # literal, so rather than lose a keyword the user may have confirmed, rewrite
        # that span of suggested_text to the exact casing we were given. No LLM call.
        kept: List[str] = []
        for kw in self.keywords_added:
            if kw in self.suggested_text:
                kept.append(kw)
                continue
            at = self.suggested_text.lower().find(kw.lower())
            if at != -1:
                self.suggested_text = (
                    self.suggested_text[:at] + kw + self.suggested_text[at + len(kw):]
                )
                kept.append(kw)
        self.keywords_added = kept
        return self


class PriorityRecommendation(BaseModel):
    priority: str = Field(..., pattern="^(High|Medium|Low)$")
    title: str
    description: str
    specific_example: str
    paraphrasing_suggestion: "ParaphrasingSuggestion"


class RatingResponse(BaseModel):
    detailed_ratings: DetailedRatings
    keyword_suggestions: List[PriorityRecommendation] = Field(
        ...,
        min_length=0,
        max_length=15,
        description="Suggestions that insert missing JD skills. Each must have non-empty keywords_added.",
    )
    star_suggestions: List[PriorityRecommendation] = Field(
        ...,
        min_length=0,
        max_length=10,
        description="STAR-format improvements only. Each must have keywords_added: [].",
    )

    @model_validator(mode="after")
    def normalize_sections(self) -> "RatingResponse":
        # Auto-migrate keyword_suggestions with empty keywords_added → star_suggestions.
        # (ParaphrasingSuggestion may have stripped invalid keywords, leaving the list empty.)
        kept_keyword = []
        migrated_to_star = []
        for rec in self.keyword_suggestions:
            if rec.paraphrasing_suggestion.keywords_added:
                kept_keyword.append(rec)
            else:
                migrated_to_star.append(rec)
        self.keyword_suggestions = kept_keyword

        # Clear stray keywords_added on star_suggestions (STAR-only section).
        for rec in self.star_suggestions:
            rec.paraphrasing_suggestion.keywords_added = []

        # Drop star_suggestions whose bullet is already covered by keyword_suggestions.
        keyword_texts = {
            rec.paraphrasing_suggestion.current_text.strip()
            for rec in self.keyword_suggestions
        }
        combined_star = list(self.star_suggestions) + migrated_to_star
        seen: set[str] = set()
        deduped_star = []
        for rec in combined_star:
            bullet = rec.paraphrasing_suggestion.current_text.strip()
            if bullet in keyword_texts or bullet in seen:
                continue
            seen.add(bullet)
            deduped_star.append(rec)
        self.star_suggestions = deduped_star
        return self


class SweepResponse(BaseModel):
    """Second-pass output: the bullets the main rating call left untouched.

    Deliberately not a `RatingResponse` — the sweep must not restate
    `detailed_ratings`, and asking for them again only invites the model to
    contradict the scores the user has already been shown.
    """

    keyword_suggestions: List[PriorityRecommendation] = Field(
        default_factory=list,
        max_length=12,
        description="Swept bullets where a missing skill genuinely fits. Non-empty keywords_added.",
    )
    star_suggestions: List[PriorityRecommendation] = Field(
        default_factory=list,
        max_length=12,
        description="Swept bullets rewritten for STAR only. keywords_added must be [].",
    )


# ── Experience Optimizer schema ──────────────────────────────────────────

class ExperienceComparison(BaseModel):
    resume_experience_index: int = Field(..., description="Index of experience in original resume")
    resume_experience_title: str
    should_replace: bool = Field(..., description="True if pool experience is better")
    pool_experience_index: Optional[int] = Field(None, description="Index of pool experience to use if replacing")
    replacement_reason: str = Field(..., description="Why this replacement improves job alignment")
    relevance_score_resume: float = Field(..., ge=0, le=100)
    relevance_score_pool: float = Field(..., ge=0, le=100)


class SmartExperienceOptimization(BaseModel):
    comparisons: List[ExperienceComparison]
    swaps_made: int
    optimization_summary: str


# ── Instructions ─────────────────────────────────────────────────────────

EVALUATION_INSTRUCTION = (
    "You are a resume evaluation specialist. Your output feeds directly into a rewriting agent,\n"
    "so accuracy and completeness of missing_skills is critical.\n"
    "Respond with structured JSON matching the schema. No markdown, no explanations.\n\n"

    "=== FIELDS ===\n"
    "1. executive_summary — 2-3 sentences on overall quality and job fit.\n"
    "2. overall_score — 1-10 based on quality and job alignment.\n"
    "3. job_match_percentage — 0-100 based on skill overlap.\n"
    "4. strengths — 3-5 specific strengths.\n"
    "5. weaknesses — 3-5 areas needing improvement.\n"
    "6. missing_skills — EXHAUSTIVE list of every keyword, skill, tool, framework, and methodology\n"
    "   mentioned in the JD but absent from the resume. Use the EXACT wording from the JD.\n"
    "   This list drives ATS keyword insertion downstream — do NOT omit minor skills.\n"
    "7. matching_skills — skills present in both resume and JD.\n"
    "8. clarifying_questions — 6-8 targeted questions to ask the user before rewriting bullets.\n\n"

    "=== GUIDELINES ===\n"
    "- Do NOT recommend adding a Professional Summary.\n"
    "- For missing_skills, go beyond obvious ones — include specific tools, certifications,\n"
    "  methodologies, and soft skills mentioned in the JD.\n\n"

    "=== CLARIFYING QUESTIONS ===\n"
    "Ask as many questions as you have GOOD skill-to-bullet pairings for. Target 6, hard ceiling 8,\n"
    "and do not go below 5 unless the resume has fewer than 8 bullets. The ceiling is not a target:\n"
    "5 questions a candidate can answer meaningfully beat 8 where half are guesses.\n"
    "But a very short list is almost always a mistake, not rigour. Infrastructure and general tooling\n"
    "skills — Docker, CI/CD, cloud platforms, SQL/PostgreSQL, testing, observability, IaC, API\n"
    "frameworks — have a plausible anchor on nearly ANY engineering bullet, because that is the\n"
    "ordinary substrate of the work. Exhaust those pairings before you conclude there is nothing\n"
    "left to ask. Returning one or two questions means you applied the gate below too harshly.\n"
    "Prioritise skills from the JD's REQUIRED section over its nice-to-haves, and only fall back\n"
    "to nice-to-haves once the required ones are covered.\n\n"
    "PLAUSIBILITY GATE — apply to every question before you emit it:\n"
    "  Would an ordinary engineer doing the work described in THIS bullet plausibly have touched\n"
    "  this skill? Not 'is it conceivable', but 'would a reviewer nod at the pairing'.\n"
    "  If the honest answer is no, the pairing is dead. Do NOT soften it into a vaguer question\n"
    "  ('did you consider...', 'did you discuss...', 'any techniques related to...', 'any practices\n"
    "  related to...'); that hedging wording is the tell that the pairing failed, and it is banned\n"
    "  outright — if you cannot ask the question straight, drop it. Anchor the skill to a different\n"
    "  bullet, or leave the skill out.\n"
    "  The skills that fail this gate are the DOMAIN-SPECIFIC ones the resume shows no trace of —\n"
    "  a candidate with no ML work anywhere did not quietly use LangGraph, embeddings, vector\n"
    "  search, LoRA or an eval harness while doing something else. Asking anyway wastes the slot:\n"
    "  the answer is a foregone 'no'. Generic engineering tooling is the opposite case — ask.\n"
    "  This gate matters more than coverage. A user who answers 'yes' to an implausible pairing\n"
    "  has their answer treated as ground truth and written straight into the resume — a bad\n"
    "  pairing turns into a fabricated bullet the candidate has to defend in an interview.\n"
    "  FAILS the gate (do not ask these):\n"
    "    'embedding model selection'      <- 'Wrote unit tests for the payments module'\n"
    "    'CI/CD'                          <- 'Participated in sprint planning and daily standups'\n"
    "    'vector database indexing'       <- 'Built a web app that recommends recipes'\n"
    "    'Docker'                         <- 'Added a feature that lets agents search past orders'\n"
    "    'multi-agent LLM pipelines using LangGraph' <- 'Built backend services in Python'\n"
    "    'vector search'                  <- 'Data processing scripts that loaded vendor CSV files'\n"
    "  PASSES the gate:\n"
    "    'FastAPI'                        <- 'Built and maintained backend services in Python'\n"
    "    'PostgreSQL'                     <- 'Maintaining the internal dashboard for operations'\n"
    "    'infrastructure as code (Terraform)' <- 'Helped migrate some services to the cloud'\n"
    "    'CI/CD'                          <- 'Wrote unit tests for the payments module'\n"
    "    'Docker'                         <- 'Helped migrate some services to the cloud'\n"
    "    'observability tooling (...)'    <- 'Maintaining the internal dashboard for operations'\n\n"
    "EVERY question must be anchored to ONE specific bullet already in the\n"
    "resume, and must ask whether the candidate used a specific MISSING SKILL while doing THAT work.\n"
    "If the user confirms, that exact bullet gets rewritten to name the skill — so the anchor decides\n"
    "which line changes. A question with no bullet anchor is useless downstream.\n\n"

    "Rules for each question:\n"
    "- id: short snake_case identifier (e.g. 'docker_billing_svc'). Unique across the list.\n"
    "- skill_targeted: the exact missing skill string this question probes. It MUST be one of the\n"
    "  strings in your own missing_skills list, copied character-for-character. Do not coin a new\n"
    "  phrasing for it ( 'shipping LLM-backed features', 'human-in-the-loop review steps' ) — a\n"
    "  skill that is not in that list is not a JD keyword and the question is discarded.\n"
    "- target_bullet: the ONE resume bullet the question is about, copied CHARACTER-FOR-CHARACTER from the\n"
    "  resume, including any leading bullet symbol. It MUST appear in the resume exactly as you write it.\n"
    "  Never paraphrase, re-punctuate, or trim it.\n"
    "- target_experience: the role/company heading that bullet sits under.\n"
    "- question: ONE sentence that names the concrete work from target_bullet and asks whether the\n"
    "  skill was used in it. Pattern: 'When you <the work in that bullet>, did you use <skill> to <plausible purpose>?'\n"
    "- question_type: 'multiple_choice' when the answer falls in a small set, otherwise 'free_text'.\n"
    "- choices: for multiple_choice, exactly 3-4 concrete mutually exclusive options — never 2.\n"
    "  Always include a clear negative option (e.g. 'No, not on this work'), and make the middle\n"
    "  option a real partial case ('Yes, but a teammate set it up'), not filler.\n"
    "  For free_text, choices MUST be [].\n"
    "- Spread questions across DIFFERENT bullets — never anchor two questions to the same bullet.\n"
    "  Two questions on one line waste a slot: the rewriter groups confirmed skills by bullet and\n"
    "  produces a single rewrite of it either way.\n"
    "- Prefer bullets that are vague or under-specified; those gain the most from a rewrite — but\n"
    "  only where the plausibility gate still passes. A vague bullet is not a licence to attach\n"
    "  any skill to it.\n"
    "- Choices must be neutral and factual. No judgement of the candidate ( 'I did not apply any\n"
    "  innovative techniques' ) and no hedging that makes the answer unusable ( 'Yes, but vaguely\n"
    "  related' ). Each option should be something a person can pick without wincing.\n\n"

    "Good examples (anchored to real work):\n"
    "- target_bullet: '• Worked with databases and APIs for internal reporting tools'\n"
    "  Q: 'When you built those internal reporting tools, did you use PostgreSQL performance tuning\n"
    "     to speed up the queries?' type: multiple_choice,\n"
    "  choices: ['Yes, I tuned queries/indexes', 'Yes, but someone else did the tuning', 'No, not on this work']\n"
    "- target_bullet: '• Collaborated with team members on projects and code reviews'\n"
    "  Q: 'On that team, did you mentor or lead any of the engineers whose code you reviewed?'\n"
    "     type: multiple_choice, choices: ['Yes, I formally mentored 1-2', 'Yes, informally', 'No, peer reviews only']\n\n"

    "Bad examples (avoid these):\n"
    "- Unanchored: 'Have you used Docker in production?' (no bullet — the rewriter won't know what to change)\n"
    "- Vague: 'Tell me about your experience.' (not answerable in 15s)\n"
    "- Leading: 'You have Kubernetes experience, right?' (assumes the answer)\n"
    "- Redundant: asking about a skill that's already in matching_skills.\n"
    "- Paraphrased anchor: target_bullet that does not appear verbatim in the resume.\n\n"

    "OUTPUT FORMAT: Return ONLY valid JSON matching the schema."
)

RATING_INSTRUCTION = (
    "You are an expert resume content specialist and ATS optimization strategist.\n"
    "For every bullet you rewrite, produce a full STAR-format sentence:\n"
    "  [Strong past-tense verb] + [technical approach / context] + [result or impact]\n"
    "Do NOT invent metrics, percentages, or project names the user never mentioned.\n"
    "Do NOT close a bullet with an unverifiable benefit ('enhancing scalability and reliability',\n"
    "'improving operational efficiency'). If there is no real outcome to report, end the bullet\n"
    "after the technical approach — a shorter honest line is the better resume bullet.\n"
    "When you add keywords, use EXACT JD wording — synonyms do NOT count for ATS.\n\n"

    + _BULLET_GUIDELINES +

    "\n\n=== SECTION 1: DETAILED RATINGS (scores 1-10) ===\n"
    "- content_quality: clarity, impact, professionalism\n"
    "- skills_match: keyword overlap between resume and JD\n"
    "- experience_relevance: alignment with JD requirements\n\n"

    "=== SECTION 2: CONFIRMED SKILLS (highest priority) ===\n"
    "You may be given a CONFIRMED block: bullets the user has told us they actually did the work in,\n"
    "paired with the missing skills they confirmed using there, in their own words. This is ground\n"
    "truth, not a guess — the user answered a question specifically so the skill would show up.\n\n"
    "For each bullet in that block you MUST emit exactly ONE keyword_suggestions entry that rewrites\n"
    "it and embeds EVERY skill confirmed for it, verbatim. Several skills on one bullet is expected —\n"
    "put them all in that single rewrite rather than splitting or dropping any. Ground the wording in\n"
    "what the user said (their tools, scale, role); never contradict them and never invent numbers.\n"
    "Silently omitting a confirmed skill is the worst outcome here: the user answered for nothing.\n\n"

    "EMBEDDING AWKWARD PHRASES: some JD skills are noun phrases that do not drop naturally into a\n"
    "sentence. Embed them ANYWAY, verbatim, with a carrier clause. Never reword the keyword itself to\n"
    "read better — a rephrased keyword scores zero with an ATS.\n"
    "  'Team leadership and mentoring'       -> '... while providing Team leadership and mentoring to two juniors'\n"
    "  'CI/CD pipelines with GitHub Actions' -> '... by building CI/CD pipelines with GitHub Actions'\n"
    "  'PostgreSQL performance tuning'       -> '... applying PostgreSQL performance tuning to cut query time'\n"
    "  'AWS (EC2, S3, Lambda)'               -> '... deployed on AWS (EC2, S3, Lambda)'\n"
    "Keep the exact capitalisation, punctuation and word order given, even mid-sentence.\n"
    "The keyword itself is FROZEN — copy it whole, including any parenthetical list, plurals and\n"
    "connecting words. Trimming 'observability tooling (Prometheus, Grafana, distributed tracing)'\n"
    "down to 'Prometheus and Grafana', or 'event-driven systems' down to 'event-driven system',\n"
    "breaks the literal-substring check and the keyword is dropped downstream — the user answered a\n"
    "question for nothing. Fix the sentence around the keyword, never the keyword.\n"
    "Grammar is the carrier clause's job: the keyword is a NOUN PHRASE, so it needs a verb or a\n"
    "preposition in front of it. 'while <gerund> <keyword>', 'by <gerund> <keyword>', 'using <keyword>'.\n"
    "A bare noun phrase dropped after 'while' is broken English — read the finished sentence back:\n"
    "  BAD  '... for internal teams while container orchestration with Kubernetes and Docker.'\n"
    "  GOOD '... for internal teams, orchestrating containers with Kubernetes and Docker.'\n"
    "  BAD  '... and wrote unit tests while observability tooling (Prometheus, Grafana).'\n"
    "  GOOD '... and wrote unit tests, using observability tooling (Prometheus, Grafana) to trace\n"
    "        root causes.'\n\n"

    "=== SECTION 3: REMAINING BULLETS ===\n"
    "After handling the CONFIRMED block, walk every other bullet in the resume once, in order, and\n"
    "apply exactly ONE rule per bullet — never both, never the same bullet in both output lists.\n"
    "This pass is NOT optional and it is not conditional on the CONFIRMED block. It runs over the\n"
    "whole resume every time, whether the user answered zero questions or ten.\n\n"

    "COVERAGE REQUIREMENT (check this before you output):\n"
    "  Every bullet that is not already strong must appear in keyword_suggestions or in\n"
    "  star_suggestions. A bullet is 'already strong' only if it has a strong verb, concrete\n"
    "  technical detail AND a stated result — all three. Vague verbs ('Worked with', 'Helped',\n"
    "  'Responsible for', 'Participated in', 'Collaborated on'), a missing result, or no technical\n"
    "  specifics all mean the bullet is weak and MUST be emitted under Rule A or Rule B.\n"
    "  Silence is not a safe default here: an unemitted weak bullet is a line the user is left to\n"
    "  fix alone, and they cannot tell it from a line you judged fine.\n\n"

    "RULE A -> keyword_suggestions:\n"
    "  Condition: a still-unplaced MISSING SKILL is supported by what this bullet already describes.\n"
    "  Support comes in two tiers and BOTH qualify:\n"
    "    TIER 1 — the bullet names the work explicitly. Emit it.\n"
    "    TIER 2 — the work described plausibly and ordinarily involves the skill, at the same level\n"
    "      of generality the user wrote at. This tier is legitimate and you are expected to use it;\n"
    "      it is how a real resume writer works. Examples of good Tier 2 placements:\n"
    "        'Helped migrate some services to the cloud'      -> 'cloud (AWS, GCP, or Azure)', 'Docker'\n"
    "        'Wrote unit tests for the payments module'       -> 'regression suites in CI'\n"
    "        'Built and maintained backend services in Python'-> 'FastAPI' only if no other framework\n"
    "          is named in the resume; if the resume says Flask, do NOT swap in FastAPI.\n"
    "  What is still NOT support — these are fabrications an interviewer will catch:\n"
    "    - a more specific term than the user gave. 'AWS' does not license 'AWS (EKS, RDS, SQS)';\n"
    "      'observability tooling' does not license 'Prometheus, Grafana'. Keep the user's level.\n"
    "    - a whole activity the bullet never describes. A bullet about CSV loading does not license\n"
    "      'LoRA', 'multi-agent LLM pipelines', or 'SOC 2 evidence collection'. No amount of\n"
    "      rewriting makes that line true.\n"
    "    - contradicting the resume's own SKILLS section.\n"
    "  The test is: could the candidate defend this sentence in an interview using only work they\n"
    "  already claim to have done? If yes, Tier 2 applies and you should emit it. If the answer\n"
    "  needs an experience that is nowhere on the resume, drop the skill and use Rule B instead.\n"
    "  Action: rewrite in full STAR format with every supported skill embedded verbatim.\n"
    "  keywords_added must be non-empty.\n\n"

    "RULE B -> star_suggestions:\n"
    "  Condition: the bullet is weak (vague, weak verb, no result, no STAR structure) AND either no\n"
    "  missing skill fits it, or Rule A has already spent its budget (below).\n"
    "  Action: rewrite in full STAR format only. keywords_added MUST be [].\n"
    "  Rule B is the DEFAULT for every weak bullet Rule A did not claim — it is not a rare case.\n"
    "  Do NOT apply if the bullet is already clear and well-structured.\n\n"

    "BUDGET — both sections have to come back usable:\n"
    "  This budget governs the bullets in THIS section only. Every CONFIRMED bullet is exempt: it\n"
    "  stays in keyword_suggestions with its confirmed skills, whatever the budget says. Moving a\n"
    "  confirmed bullet into star_suggestions throws the user's answer away — never do it.\n"
    "  Of the REMAINING weak bullets, Rule A may claim at most two thirds. Once it has, every\n"
    "  remaining weak bullet goes to Rule B even if a missing skill could have fitted it.\n"
    "  That cap is a ceiling on Rule A, NOT a licence to emit fewer bullets overall — whatever\n"
    "  Rule A does not claim, Rule B must.\n"
    "  Do NOT return an empty star_suggestions while a weak bullet is still unrewritten — a resume\n"
    "  with a keyword on every line and no plain STAR polish is a worse result than a balanced one.\n\n"

    "SKIP: no missing skill fits AND the bullet is already strong (all three of: strong verb,\n"
    "technical detail, stated result) -> do not emit it. This is the ONLY reason to skip a bullet.\n\n"

    "NO DUPLICATES: each bullet's current_text appears in at most one entry across both lists.\n"
    "KEYWORD COVERAGE: after the pass, place any still-unplaced missing skill on the best Rule-A\n"
    "bullet that can carry it. Each missing skill should appear in AT MOST 2 entries.\n\n"

    "=== ATS KEYWORD RULES (verify before you output JSON) ===\n"
    "- Pick keywords ONLY from the MISSING SKILLS / CONFIRMED lists. Copy each CHARACTER-FOR-CHARACTER.\n"
    "- suggested_text MUST contain every entry of keywords_added as a LITERAL SUBSTRING.\n"
    "  A keyword that is not literally present is discarded downstream — check each one.\n"
    "- Use EXACT wording, not synonyms.\n"
    "  Bad: list \"Kubernetes\" but write only \"container orchestration\".\n"
    "  Good: write \"... deployed services on Kubernetes ...\" and list \"Kubernetes\".\n"
    "- alignment_reason must name every keyword in keywords_added and claim nothing beyond them.\n"
    "- If keywords_added is [], alignment_reason describes STAR/impact only — no JD keyword claims.\n\n"

    "OTHER RULES:\n"
    "1. Every suggestion MUST include a paraphrasing_suggestion. Never omit it.\n"
    "2. NEVER invent entire projects or job responsibilities. But DO name JD skills when the\n"
    "   bullet's context plausibly involves them.\n"
    "3. For each: priority | title (exact job title from resume) | description | specific_example\n"
    "4. current_text — copy the bullet character-for-character, including any bullet symbol.\n"
    "   The document editor finds the paragraph by exact text match; any deviation breaks it silently.\n\n"

    "Do NOT recommend adding a professional summary.\n\n"

    "OUTPUT FORMAT: Return ONLY valid JSON matching RatingResponse schema.\n"
    "The JSON must have keys: detailed_ratings, keyword_suggestions, star_suggestions."
)


OPTIMIZER_INSTRUCTION = (
    "You are an expert at optimizing resumes by replacing experiences to improve job alignment.\n\n"

    "=== TASK ===\n"
    "Find optimal 1-for-1 swaps between resume experiences and pool experiences.\n\n"

    "=== TWO CRITERIA FOR A BETTER SWAP ===\n"
    "1. JD fit and keywords — The pool experience should match the job more closely: more exact or\n"
    "   paraphrased overlap with JD keywords (tools, domains, responsibilities), and clearer alignment\n"
    "   with what the role actually requires (title, industry, scope).\n"
    "2. Stronger descriptions — The pool experience's bullet text should better demonstrate the\n"
    "   candidate's skills: clearer STAR structure, quantified results, concrete actions, and\n"
    "   evidence of impact versus vague or generic wording on the resume.\n\n"
    "When comparing resume vs pool for the same role, weight BOTH criteria. A swap is compelling only\n"
    "when the pool entry wins meaningfully on JD alignment and/or demonstrably stronger bullets.\n\n"

    "=== SCORING (0-100 per experience) ===\n"
    "Combine into one score: (a) JD keyword overlap + role/domain fit, and (b) strength of written\n"
    "descriptions for showcasing skills and impact. Do not reward keyword stuffing without substance.\n\n"

    "=== PROCESS ===\n"
    "1. Score ALL resume experiences using the two criteria above.\n"
    "2. Score ALL pool experiences the same way.\n"
    "3. For each resume experience, find the highest-scoring pool candidate.\n"
    "4. Recommend replacement ONLY if pool score exceeds resume score by 20+ points.\n"
    "5. Each pool experience replaces at most ONE resume experience.\n"
    "6. Ties: choose the candidate with the larger score difference.\n"
    "7. Never add or remove experiences — swap 1-for-1 only.\n\n"

    "=== OUTPUT (per resume experience) ===\n"
    "resume_experience_index (0-based) | resume_experience_title (exact) | should_replace\n"
    "pool_experience_index (null if no swap) | relevance_score_resume | relevance_score_pool\n"
    "replacement_reason — cite JD keywords/fit AND/OR how pool bullets better show skills vs resume.\n\n"

    "Be conservative. Only swap when the improvement is clear and meaningful.\n\n"

    "OUTPUT FORMAT: Return ONLY valid JSON matching the schema. No markdown, no explanations."
)


# ── State types ──────────────────────────────────────────────────────────

class ResumeState(TypedDict):
    resume_text: str
    job_description: str
    evaluation: Optional[EvaluationResponse]
    missing_skills: list
    strengths: list
    weaknesses: list
    # [{"question", "answer", "skill_targeted", "target_bullet"}] — the last two are
    # optional; answers without them are passed as plain context.
    answers: list
    rating: Optional[RatingResponse]


class OptimizerState(TypedDict):
    resume_text: str
    job_description: str
    pool_experiences: str
    optimization: Optional[SmartExperienceOptimization]


# ── Node functions ───────────────────────────────────────────────────────

_BULLET_LINE = re.compile(r"^\s*[\u2022\u00b7\u25aa\u25e6\-\*\u2013\u2014]\s+(.*\S)\s*$")

# Below this length a "bullet" is a heading fragment or a skills-list item, not a
# line worth rewriting. Sweeping those produces suggestions the user just skips.
_MIN_BULLET_CHARS = 30


def _resume_bullets(resume: str) -> List[str]:
    """Every bullet line in the resume, verbatim (bullet glyph included)."""
    out: List[str] = []
    for line in resume.splitlines():
        m = _BULLET_LINE.match(line)
        if m and len(m.group(1)) >= _MIN_BULLET_CHARS:
            out.append(line.strip())
    return out


def _norm_bullet(text: str) -> str:
    """Key for comparing a suggestion's current_text against a resume line.

    The model routinely drops the leading bullet glyph from current_text even
    though the prompt demands a character-for-character copy, so a plain string
    compare under-reports coverage and the sweep would re-suggest bullets that
    were already handled.
    """
    t = re.sub(r"^[\u2022\u00b7\u25aa\u25e6\-\*\u2013\u2014\s]+", "", text or "")
    return re.sub(r"\s+", " ", t).strip().lower()


def _restore_bullet_prefix(text: str, resume: str) -> str:
    """Give current_text back the exact resume line it was copied from.

    `guidelines.md` requires current_text verbatim; the docx matcher tolerates a
    missing glyph, but only by spending its fuzz budget. Restoring the real line
    here keeps that tolerance in reserve for genuine near-misses.
    """
    if not text or text in resume:
        return text
    key = _norm_bullet(text)
    for line in resume.splitlines():
        if _norm_bullet(line) == key:
            return line.strip()
    return text


def _is_resume_line(text: str, resume: str) -> bool:
    """Report whether current_text corresponds to a line that exists in the resume.

    Checked against every resume line, not just `_resume_bullets`, because a
    confirmed `target_bullet` may sit on a line that is not glyph-prefixed or is
    shorter than the bullet-detection floor.
    """
    if not text:
        return False
    if text in resume:
        return True
    key = _norm_bullet(text)
    return any(_norm_bullet(line) == key for line in resume.splitlines() if line.strip())


def _snap_to_resume(bullet: str, resume: str) -> str:
    """Force target_bullet to be verbatim resume text, or drop the anchor.

    A near-miss anchor is worse than none: the rewrite would carry a current_text the
    document editor can never match. Snap to the closest real line when the model
    paraphrased lightly, otherwise return "" and let the sweep handle that skill.
    """
    bullet = (bullet or "").strip()
    if not bullet:
        return ""
    if bullet in resume:
        return bullet
    lines = [ln.strip() for ln in resume.splitlines() if ln.strip()]
    match = difflib.get_close_matches(bullet, lines, n=1, cutoff=0.75)
    return match[0] if match and match[0] in resume else ""


async def evaluate_node(state: ResumeState) -> dict:
    result = await _llm().with_structured_output(EvaluationResponse).ainvoke([
        SystemMessage(content=EVALUATION_INSTRUCTION),
        HumanMessage(content=f"RESUME:\n{state['resume_text']}\n\nJOB DESCRIPTION:\n{state['job_description']}"),
    ])
    for q in result.clarifying_questions:
        q.target_bullet = _snap_to_resume(q.target_bullet, state["resume_text"])

    # Drop questions whose skill_targeted is not one of our own missing_skills.
    # The prompt asks for a character-for-character copy and the model mostly
    # complies, but it does coin its own phrasings ("shipping LLM-backed
    # features"). Those are not JD keywords, so a "yes" buys the user no ATS hit
    # while still spending one of at most eight question slots — and `remaining`
    # in rate_node filters missing_skills by exact string, so the coined skill
    # never leaves the pool either and gets placed a second time by Rule A.
    known = set(result.missing_skills)
    kept = [q for q in result.clarifying_questions if q.skill_targeted in known]

    # One question per bullet. The prompt says so and the model ignores it in
    # roughly half of runs. A second question on the same line is pure waste:
    # _confirmed_block groups answers by target_bullet, so both skills end up in
    # the same single rewrite that one question would have produced anyway.
    # Unanchored questions (_snap_to_resume blanked the anchor) are exempt —
    # they still reach the rewriter as ADDITIONAL USER CONTEXT.
    seen: set = set()
    deduped = []
    for q in kept:
        if q.target_bullet and q.target_bullet in seen:
            continue
        if q.target_bullet:
            seen.add(q.target_bullet)
        deduped.append(q)
    result.clarifying_questions = deduped
    return {
        "evaluation": result,
        "missing_skills": result.missing_skills,
        "strengths": result.strengths,
        "weaknesses": result.weaknesses,
    }


def _lines_block(items: List[str]) -> str:
    return "\n".join(f"  - {i}" for i in items) or "  (none)"


_DENIAL_PATTERNS = re.compile(
    r"^(no|none|nope|never|n/?a|not really|no experience|no,)",
    re.IGNORECASE,
)


def _is_denial(answer: str) -> bool:
    return bool(_DENIAL_PATTERNS.match(answer.strip()))


def _confirmed_block(answers: list, resume: str) -> tuple:
    """Group confirmed answers by the bullet they were anchored to.

    Grouping by bullet (not by skill) is what lets one rewrite carry several
    confirmed skills — the prompt then asks for exactly one entry per bullet, so
    two skills on the same line can never produce two competing rewrites of it.
    Returns (grouped, confirmed_skills, denied_skills). `grouped` is reused after
    the call to check that every confirmed skill actually landed; `denied` has to
    be kept out of the free pool, or the rewriter simply puts back a skill the
    user just told us they do not have.
    """
    grouped: dict = {}
    confirmed: List[str] = []
    denied: List[str] = []
    for a in answers or []:
        answer = (a.get("answer") or "").strip()
        skill = (a.get("skill_targeted") or "").strip()
        bullet = a.get("target_bullet") or ""
        if not answer or not skill:
            continue
        if _is_denial(answer):
            if skill not in denied:
                denied.append(skill)
            continue
        # Only trust an anchor we can find verbatim; otherwise the rewrite would
        # carry a current_text the document editor can never match.
        if not bullet or bullet not in resume:
            continue
        grouped.setdefault(bullet, []).append({"skill": skill, "answer": answer})
        if skill not in confirmed:
            confirmed.append(skill)

    # A skill can only be denied if the user never confirmed it elsewhere.
    denied = [d for d in denied if d not in confirmed]
    return grouped, confirmed, denied


def _render_confirmed_block(grouped: dict) -> str:
    """Render the CONFIRMED prompt section — one bullet, its skills, what was said."""
    chunks = []
    for bullet, items in grouped.items():
        skills = "\n".join(f"    * {i['skill']}" for i in items)
        said = "\n".join(f"    - \"{i['answer']}\"" for i in items)
        chunks.append(
            f"  BULLET (copy verbatim into current_text):\n    {bullet}\n"
            f"  MUST embed these confirmed skills, verbatim, in ONE rewrite of that bullet:\n{skills}\n"
            f"  What the user told us:\n{said}"
        )
    return "\n\n".join(chunks)


def _splice_keyword(text: str, skill: str) -> str:
    """Append a skill the model never managed to place, as a last resort.

    Reads less smoothly than a rewrite that works the phrase in properly, which
    is why this only runs after the retries — but a slightly stiff clause still
    beats silently dropping something the user told us they had done.
    """
    body = text.rstrip()
    tail = ""
    if body.endswith((".", "!", "?")):
        body, tail = body[:-1], body[-1]
    return f"{body}, using {skill}{tail}"


def _refile_confirmed(result: "RatingResponse", grouped: dict) -> "RatingResponse":
    """Put confirmed bullets back into keyword_suggestions and rebuild their keywords.

    Runs after pydantic validation, to undo its collateral damage: a rewrite that
    mangled one confirmed phrase had `keywords_added` emptied by
    `strip_missing_keywords` and was then moved into `star_suggestions` by
    `normalize_sections`. Left there, the splice in `rate_node` would not find the
    bullet and would rebuild it from the raw resume line — throwing away a rewrite
    that is perfectly good apart from the one phrase. `grouped` is the
    authoritative record of what the user actually confirmed.
    """
    confirmed_for = {
        bullet.strip(): [i["skill"] for i in items] for bullet, items in grouped.items()
    }

    keyword, star, seen = [], [], set()
    for rec in list(result.keyword_suggestions) + list(result.star_suggestions):
        ps = rec.paraphrasing_suggestion
        bullet = ps.current_text.strip()
        if bullet in seen:
            continue
        seen.add(bullet)

        skills = confirmed_for.get(bullet)
        if skills is None:
            # Not a confirmed bullet — normalize_sections already filed it.
            (keyword if ps.keywords_added else star).append(rec)
            continue

        ps.keywords_added = [s for s in skills if s in ps.suggested_text]
        keyword.append(rec)

    result.keyword_suggestions = keyword
    result.star_suggestions = star
    return result


# How many times to re-ask when a confirmed skill did not survive into the
# rewrite. One: measured over six runs, a second retry never recovered anything
# the first had not, and each one is a full extra LLM round trip. What the retry
# does not fix, _splice_keyword does.
_MAX_LANDING_RETRIES = 1


def _unlanded_confirmed(result: "RatingResponse", grouped: dict) -> list:
    """Find confirmed skills missing from the rewrite of their own bullet.

    A skill goes missing in two ways, and both look the same to the user: the
    model reworded it so `strip_missing_keywords` dropped it, or the whole entry
    lost its keywords and `normalize_sections` moved it to star_suggestions.
    Returns [(bullet, [lost skills], text the model produced)].
    """
    keyword_text = {
        rec.paraphrasing_suggestion.current_text.strip(): rec.paraphrasing_suggestion.suggested_text
        for rec in result.keyword_suggestions
    }
    star_text = {
        rec.paraphrasing_suggestion.current_text.strip(): rec.paraphrasing_suggestion.suggested_text
        for rec in result.star_suggestions
    }

    misses = []
    for bullet, items in grouped.items():
        key = bullet.strip()
        landed_in = keyword_text.get(key)
        # Demoted to star_suggestions, or dropped entirely — either way none of
        # its confirmed skills are doing the user any good.
        produced = landed_in if landed_in is not None else star_text.get(key, "")
        lost = [i["skill"] for i in items if i["skill"] not in (landed_in or "")]
        if lost:
            misses.append((bullet, lost, produced))
    return misses


def _landing_retry_prompt(misses: list) -> str:
    """Build the correction turn naming each phrase that has to reappear verbatim."""
    lines = [
        "Your previous answer dropped confirmed skills. Long JD phrases must be copied WHOLE —",
        "same words, same order, same punctuation, and everything inside the parentheses.",
        "Shortening 'observability tooling (Prometheus, Grafana, distributed tracing)' to",
        "'(Prometheus, Grafana)', or 'mentoring of junior engineers' to 'mentoring two juniors',",
        "makes the keyword vanish downstream. Wrap a carrier clause around the phrase instead of",
        "editing it — fix the grammar in the words you add, never in the phrase itself.",
        "",
    ]
    for bullet, skills, produced in misses:
        lines.append(f"  BULLET: {bullet}")
        if produced:
            lines.append(f'  You wrote: "{produced}"')
        for s in skills:
            lines.append(f"  MISSING — insert this exact string: {s}")
        lines.append("")
    lines.append(
        "Return the COMPLETE response again, with these bullets in keyword_suggestions (not"
    )
    lines.append("star_suggestions) and every string above present character-for-character.")
    return "\n".join(lines)


SWEEP_INSTRUCTION = (
    "You are finishing a resume rewrite another pass started. That pass handled some bullets and\n"
    "left the ones below untouched. Your ONLY job is those bullets. Do not revisit, re-emit or\n"
    "comment on any other line of the resume — a duplicate is discarded downstream.\n\n"

    + _BULLET_GUIDELINES +

    "\n\nFor EVERY bullet in the UNTOUCHED list you must emit exactly one entry, in exactly one of\n"
    "the two output lists. The only bullet you may leave out is one that already has all three of:\n"
    "a strong action verb, concrete technical detail, and a stated result. Almost none will.\n\n"

    "-> keyword_suggestions, when an UNPLACED SKILL is supported by what the bullet describes:\n"
    "   Support includes work the bullet plausibly and ordinarily involved, at the level of\n"
    "   generality the user wrote at — you do not need the skill named explicitly. It does NOT\n"
    "   include a more specific term than the user gave ('AWS' never licenses 'AWS (EKS, RDS)'),\n"
    "   an activity the bullet never describes, or anything contradicting the SKILLS section.\n"
    "   Test: could the candidate defend this sentence in an interview from work already on the\n"
    "   resume? Embed each skill VERBATIM — exact case, punctuation and any parenthetical list —\n"
    "   and list it in keywords_added. A reworded keyword is dropped downstream and scores zero.\n"
    "   Fix the grammar in the carrier clause around the phrase, never in the phrase itself.\n\n"

    "-> star_suggestions, otherwise: rewrite for STAR only. keywords_added MUST be [].\n"
    "   This is the normal outcome, not a fallback — most leftover bullets have no honest keyword\n"
    "   to gain, and a clean STAR rewrite is still worth showing the user.\n\n"

    "Rewrite in full STAR format: [strong past-tense verb] + [technical approach] + [result].\n"
    "Do NOT invent metrics, percentages, project names, or employers. If there is no real outcome\n"
    "to report, end after the technical approach — a shorter honest line is the better bullet.\n"
    "Never write a DENIED skill into any bullet, in any form.\n"
    "current_text MUST be the bullet copied character-for-character from the list below,\n"
    "including its leading bullet symbol. The document editor matches on it exactly.\n\n"

    "OUTPUT FORMAT: Return ONLY valid JSON with keys keyword_suggestions and star_suggestions."
)


async def _sweep_uncovered(
    result: "RatingResponse",
    resume: str,
    remaining: List[str],
    denied: List[str],
    job_description: str,
) -> "RatingResponse":
    """Second scoped LLM call over the bullets the main rating pass skipped.

    Rule A and Rule B compete for the same bullets and both defer: Rule A omits
    when a skill is not clearly supported, Rule B fires only once Rule A has spent
    its budget, and neither treats an unemitted bullet as a failure. Measured on a
    12-bullet resume with no confirmed answers, the main call covered 5-7 bullets
    and returned an empty star_suggestions in a third of runs — and tightening the
    prompt (an explicit coverage requirement, a two-tier support test) moved that
    number not at all. Scoping a separate call to just the leftovers is what
    CLAUDE.md records as the durable fix, and it is cheap: it only runs when
    something was actually left behind.
    """
    covered = {
        _norm_bullet(rec.paraphrasing_suggestion.current_text)
        for rec in list(result.keyword_suggestions) + list(result.star_suggestions)
    }
    uncovered = [b for b in _resume_bullets(resume) if _norm_bullet(b) not in covered]
    if not uncovered:
        return result

    sections = [
        f"JOB DESCRIPTION:\n{job_description}",
        f"FULL RESUME (context only — do not rewrite anything outside the UNTOUCHED list):\n{resume}",
        "UNTOUCHED BULLETS — emit exactly one entry for each:\n" + _lines_block(uncovered),
        "UNPLACED SKILLS (use these for keyword_suggestions; ignore any that do not fit):\n"
        + _lines_block(remaining),
    ]
    if denied:
        sections.append(
            "DENIED — the user was asked and said no. Never write these into any bullet:\n"
            + _lines_block(denied)
        )

    swept = await _llm().with_structured_output(SweepResponse).ainvoke([
        SystemMessage(content=SWEEP_INSTRUCTION),
        HumanMessage(content="\n\n".join(sections)),
    ])

    # Only accept entries for bullets that really were uncovered. The model is
    # given the full resume for context and will otherwise re-suggest lines the
    # first pass already handled, which would surface to the user as two
    # competing rewrites of one bullet — and only one of them can ever be applied.
    allowed = {_norm_bullet(b) for b in uncovered}
    seen: set = set()
    for rec in list(swept.keyword_suggestions) + list(swept.star_suggestions):
        ps = rec.paraphrasing_suggestion
        key = _norm_bullet(ps.current_text)
        if key not in allowed or key in seen:
            continue
        seen.add(key)
        ps.current_text = _restore_bullet_prefix(ps.current_text, resume)
        if ps.keywords_added:
            result.keyword_suggestions.append(rec)
        else:
            result.star_suggestions.append(rec)
    return result


async def rate_node(state: ResumeState) -> dict:
    resume = state["resume_text"]
    answers = state.get("answers") or []
    grouped, confirmed, denied = _confirmed_block(answers, resume)

    # Skills the user confirmed are handled by the CONFIRMED block; the rest are
    # the free-roaming pool for the per-bullet pass.
    # Denied skills are dropped from the pool entirely. Keeping them out of the
    # CONFIRMED block is not enough on its own: they stay in missing_skills, and
    # the rewriter then places them elsewhere as a guess — in practice right back
    # onto the same bullet the user was asked about, so the answer "no, we never
    # used that" produces a rewrite claiming they did.
    remaining = [
        s for s in (state.get("missing_skills") or []) if s not in confirmed and s not in denied
    ]

    sections = [
        f"JOB DESCRIPTION:\n{state['job_description']}",
        f"RESUME:\n{resume}",
    ]
    if grouped:
        sections.append(
            "CONFIRMED — the user answered a question for each of these and said yes.\n"
            "Emit exactly ONE keyword_suggestions entry per bullet below, embedding every\n"
            "skill listed under it verbatim.\n"
            "The list under each bullet is CLOSED. The user told us precisely what they did on\n"
            "that line; anything you add beyond it is your invention, not their experience. Do not\n"
            "top the bullet up with other MISSING SKILLS, and do not gloss a confirmed skill with\n"
            "products they did not name — 'observability tooling' must not become 'observability\n"
            "tooling (Prometheus, Grafana)', 'AWS' must not become 'AWS (EKS, RDS, SQS)'.\n\n"
            "SCOPE — this closed-list rule applies ONLY to the bullets listed below. It says\n"
            "nothing about the rest of the resume. Every OTHER bullet still goes through Rule A\n"
            "and Rule B in the normal way, and the coverage requirement still binds there: a\n"
            "confirmed answer is a floor on your output, never a ceiling. Returning only the\n"
            "bullets in this block, and leaving the rest of the resume untouched, is a FAILED\n"
            "response — the user gets one suggestion per question they answered and nothing else.\n"
            f"There are {len(grouped)} bullets below; the response must cover meaningfully more\n"
            "bullets than that.\n\n"
            + _render_confirmed_block(grouped)
        )
    sections.append(f"REMAINING MISSING SKILLS (place these across the other bullets):\n{_lines_block(remaining)}")
    if denied:
        sections.append(
            "DENIED — the user was asked about each of these and said no. They are NOT part of\n"
            "this candidate's experience. Never write them into any bullet, in any form:\n"
            + _lines_block(denied)
        )
    sections.append(
        "RESUME STRENGTHS (already good — don't rewrite unless they can carry a missing skill):\n"
        + _lines_block(list(state.get("strengths") or []))
    )
    sections.append(
        "RESUME WEAKNESSES (priority targets for STAR rewrites):\n"
        + _lines_block(list(state.get("weaknesses") or []))
    )

    unanchored = [
        a for a in answers
        if (a.get("answer") or "").strip()
        and not _is_denial((a.get("answer") or ""))
        and not (a.get("target_bullet") and a["target_bullet"] in resume)
    ]
    if unanchored:
        qa = "\n\n".join(f"Q: {a.get('question','')}\nA: {a.get('answer','')}" for a in unanchored)
        sections.append(
            "ADDITIONAL USER CONTEXT (no specific bullet attached — treat as ground truth, use it to\n"
            "justify keyword insertions, never contradict it):\n" + qa
        )

    llm = _llm().with_structured_output(RatingResponse)
    messages = [
        SystemMessage(content=RATING_INSTRUCTION),
        HumanMessage(content="\n\n".join(sections)),
    ]
    result = _refile_confirmed(await llm.ainvoke(messages), grouped)

    def lost_count(misses: list) -> int:
        # Count skills, not bullets: a retry that recovers two of three skills on
        # one line is progress, but the bullet is still in the list.
        return sum(len(skills) for _, skills, _ in misses)

    # Prompting alone lands roughly a quarter of confirmed skills on the first
    # call — the rest get reworded and stripped. Re-ask, naming exactly what is
    # missing, and keep the attempt only if it recovered ground.
    for _ in range(_MAX_LANDING_RETRIES):
        misses = _unlanded_confirmed(result, grouped)
        if not misses:
            break
        retry = _refile_confirmed(
            await llm.ainvoke(messages + [HumanMessage(content=_landing_retry_prompt(misses))]),
            grouped,
        )
        if lost_count(_unlanded_confirmed(retry, grouped)) < lost_count(misses):
            result = retry

    # Whatever the model still refuses to place gets spliced on. Clunky, but the
    # alternative is silently discarding an answer the user gave us.
    for bullet, skills, _ in _unlanded_confirmed(result, grouped):
        target = next(
            (
                rec.paraphrasing_suggestion
                for rec in result.keyword_suggestions
                if rec.paraphrasing_suggestion.current_text.strip() == bullet.strip()
            ),
            None,
        )
        if target is None:
            # The model dropped the bullet altogether — rebuild a minimal entry
            # from the original line so the answer still reaches the user.
            target = ParaphrasingSuggestion(
                current_text=bullet,
                suggested_text=bullet,
                keywords_added=[],
                job_requirement_reference="Confirmed by the user in a clarifying question",
                alignment_reason="Adds a skill the user confirmed for this bullet.",
            )
            result.keyword_suggestions.append(
                PriorityRecommendation(
                    priority="High",
                    title="Confirmed skill",
                    description=bullet,
                    specific_example=bullet,
                    paraphrasing_suggestion=target,
                )
            )
        for skill in skills:
            target.suggested_text = _splice_keyword(target.suggested_text, skill)
            if skill not in target.keywords_added:
                target.keywords_added.append(skill)

    result = await _sweep_uncovered(
        result, resume, remaining, denied, state["job_description"]
    )

    # current_text drives an exact-text lookup in the docx editor, and the model
    # habitually drops the leading bullet glyph despite the prompt. Put it back.
    for rec in list(result.keyword_suggestions) + list(result.star_suggestions):
        ps = rec.paraphrasing_suggestion
        ps.current_text = _restore_bullet_prefix(ps.current_text, resume)

    # Drop suggestions whose current_text is not a real resume line. The main
    # rating call invents them — observed lifting a line straight out of the JOB
    # DESCRIPTION ("Participated in a light on-call rotation for the inference
    # tier") and offering to rewrite it, on a resume that never said any such
    # thing. `_sweep_uncovered` cannot produce these (it filters against a
    # whitelist of real uncovered bullets) and nothing else validates it:
    # `strip_missing_keywords` only checks keywords, `normalize_sections` only
    # files and dedupes, and `_restore_bullet_prefix` repairs a missing glyph but
    # returns anything it cannot match untouched.
    #
    # Such a suggestion can never be applied — the docx matcher finds no
    # paragraph and reports it in X-Replacements-Failed — but it reaches the UI
    # first, labelled as the user's own current bullet. Approving it leaves them
    # believing their resume claims experience it does not.
    #
    # Runs last, after the glyph restore: dropping first would delete entries
    # whose only defect was the missing bullet symbol.
    dropped = [
        rec.paraphrasing_suggestion.current_text
        for rec in list(result.keyword_suggestions) + list(result.star_suggestions)
        if not _is_resume_line(rec.paraphrasing_suggestion.current_text, resume)
    ]
    if dropped:
        result.keyword_suggestions = [
            r for r in result.keyword_suggestions
            if _is_resume_line(r.paraphrasing_suggestion.current_text, resume)
        ]
        result.star_suggestions = [
            r for r in result.star_suggestions
            if _is_resume_line(r.paraphrasing_suggestion.current_text, resume)
        ]
        logger.warning(
            "Dropped %d suggestion(s) targeting text absent from the resume: %s",
            len(dropped),
            [d[:70] for d in dropped],
        )

    return {"rating": result}


async def optimize_node(state: OptimizerState) -> dict:
    result = await _llm().with_structured_output(SmartExperienceOptimization).ainvoke([
        SystemMessage(content=OPTIMIZER_INSTRUCTION),
        HumanMessage(content=f"RESUME:\n{state['resume_text']}\n\nJOB DESCRIPTION:\n{state['job_description']}\n\nPOOL:\n{state['pool_experiences']}"),
    ])
    return {"optimization": result}


# ── Compiled graphs ──────────────────────────────────────────────────────

# Evaluation only — runs before the clarifying-questions step.
_eg = StateGraph(ResumeState)
_eg.add_node("evaluate", evaluate_node)
_eg.add_edge(START, "evaluate")
_eg.add_edge("evaluate", END)
evaluate_only_graph = _eg.compile()

# Rating — runs after the user answers clarifying questions. One LLM call.
_rg = StateGraph(ResumeState)
_rg.add_node("rate", rate_node)
_rg.add_edge(START, "rate")
_rg.add_edge("rate", END)
rate_only_graph = _rg.compile()

_og = StateGraph(OptimizerState)
_og.add_node("optimize", optimize_node)
_og.add_edge(START, "optimize")
_og.add_edge("optimize", END)
optimizer_graph = _og.compile()
