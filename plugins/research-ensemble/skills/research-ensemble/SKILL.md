---
name: research-ensemble
description: |
  Multi-agent adversarial research with Exa AI. Two levels: standard (3-5 agents,
  30-60 min) and deep (10-15 agents, full ensemble with 3 cycles).
  Triggers: "research X", "исследуй", "deep research", "find out about",
  "compare options for", "deep dive into", "gather information on",
  "write a report about", "проанализируй", "разберись в", "investigate",
  "analyze topic", "сравни варианты", "изучи тему"
---

# Deep Research — Adversarial Ensemble v2

Conduct autonomous multi-agent research on topic: **$ARGUMENTS**

## Argument Parsing

Format: `/research-ensemble [topic]` or `/research-ensemble [topic] [level] [domain]`

Examples:
- `/research-ensemble kubernetes vs nomad` → standard, auto-domain (tech)
- `/research-ensemble creatine safety deep` → deep, auto-domain (health)
- `/research-ensemble creatine safety deep health` → deep, health
- `/research-ensemble market analysis for SaaS standard business` → standard, business

**Defaults:** level=standard, domain=auto-detect, report_language=English

**Report language:** Use `REPORT_LANGUAGE` if set. Otherwise honor an explicit language request from the user. If neither is present, write reports, headings, progress logs, and user summaries in English. Russian output is only for an explicit Russian request or `REPORT_LANGUAGE=ru`.

### Level Definitions

| Level | Agents | Time | When to use |
|-------|--------|------|-------------|
| **standard** | 6 (3 Scouts + Critic + Synthesizer + Fact-Checker) | 30-60 min | Most research tasks |
| **deep** | 12-15 (full ensemble, 3 cycles with reflections) | 1-4 hours | Serious research with verification, health, architecture decisions |

### Domain Auto-Detection

If domain not specified, detect by keywords in topic:

| Keywords | Domain |
|----------|--------|
| framework, API, library, database, architecture, kubernetes, docker, code, deploy, CI/CD, microservice, react, python, rust | **tech** |
| market, competitors, pricing, startup, revenue, business model, ROI, SaaS, funding, GTM | **business** |
| supplement, dosage, biomarker, sleep, exercise, nutrition, health, vitamin, protocol, longevity, creatine, omega | **health** |
| firewall, SSH, vulnerability, CVE, hardening, pentest, encryption, TLS, WAF, security, DDoS | **security** |
| everything else | **general** |

## Execution

### Step 0: Preparation

1. Parse arguments: extract `{TOPIC}`, `{LEVEL}`, `{DOMAIN}`
2. Create slug from topic: lowercase, replace spaces with underscores, truncate to 50 chars
3. Determine `{REPORT_LANGUAGE}` from `REPORT_LANGUAGE`, then explicit user request, then default English
4. Create output directory structure:

```
research_output/{topic_slug}/
├── _PROGRESS_LOG.md
├── frame.md             # shared task frame, written once (write-frame)
├── frame.meta.json      # sha256 of frame.md + the Lead thread id (BB_THREAD_ID)
├── sources/             # immutable SHA-256 store + sources/manifest.json
├── generator/           # v1.md, v2.md, ... (append-only Generator revisions)
├── critic/              # v1_review.md, v2_review.md, ... + snapshots/
├── streams/
│   └── data/
├── deep_dives/          # deep level only
├── reviews/
├── figures/
```

5. Initialize `_PROGRESS_LOG.md`:

```markdown
# Research Log

**Topic:** {TOPIC}
**Level:** {LEVEL}
**Domain:** {DOMAIN}
**Report language:** {REPORT_LANGUAGE}
**Started:** {TIMESTAMP}
**Output:** research_output/{topic_slug}/
```

6. Set `ARTIFACTS="${CLAUDE_PLUGIN_ROOT}/scripts/research_artifacts.py"` and write the shared frame (topic, level, domain, language, research questions, out-of-scope) from stdin, so parallel research runs never share a temp file:

```bash
python3 "$ARTIFACTS" write-frame - --root "research_output/{topic_slug}" <<'FRAME'
# Frame: {TOPIC}
...
FRAME
```

7. Read domain configuration: `${CLAUDE_PLUGIN_ROOT}/skills/research-ensemble/references/domains.md`
8. Read Exa search guide: `${CLAUDE_PLUGIN_ROOT}/skills/research-ensemble/references/exa-search-guide.md`
9. If domain=health AND level=deep: check for user profile at `./research_profiles/my_profile.md`. If not found, research runs in universal mode without personalization.

### Step 1: Dispatch Workflow

Based on `{LEVEL}`:

- **standard** → Read and follow `${CLAUDE_PLUGIN_ROOT}/skills/research-ensemble/references/standard-workflow.md`
- **deep** → Read and follow `${CLAUDE_PLUGIN_ROOT}/skills/research-ensemble/references/deep-workflow.md`

### Step 2: Finalization (Lead only)

After workflow completes:

1. Verify all expected files exist (`ls` the output directory)
2. Write `synthesis.md` and `final_status.json` from the latest Generator revision — only the Lead runs this:

```bash
python3 "$ARTIFACTS" finalize --role lead --root "research_output/{topic_slug}" --json
```

Exit 0 = `reviewed`. Exit 1 = `unreviewed_draft`: `synthesis.md` starts with `> **UNREVIEWED DRAFT**` and the user summary must say "unreviewed draft" in its first line. Exit 2 = refusal or integrity error; stop and report it.

3. Read the TL;DR section from synthesis.md
4. Generate PDF report (same language as the report files; default English):

```bash
python3 "${CLAUDE_PLUGIN_ROOT}/skills/research-ensemble/references/generate-pdf-report.py" \
  "research_output/{topic_slug}" "{TOPIC}" "{LEVEL}" "{DOMAIN}" "{REPORT_LANGUAGE}"
```

The script outputs the absolute path to the generated PDF. Save it as `{PDF_PATH}`.

5. Show user summary:

```
## Research Complete

**Topic:** {TOPIC}
**Level:** {LEVEL} | **Domain:** {DOMAIN}
**Review status:** reviewed | unreviewed draft (from final_status.json)
**Report language:** {REPORT_LANGUAGE}
**Output:** research_output/{topic_slug}/

### Files
- synthesis.md — main report
- reviews/_fact_check.md — fact check
- reviews/_critic_review.md — critic review of the streams
- generator/vN.md + critic/vN_review.md — revision history (append-only)
- sources/manifest.json — every source used, by SHA-256
- unknowns_and_next.md — open questions and next steps
- **report.pdf** — final PDF report
[+ any additional files depending on level/domain]

### Key Takeaways
[TL;DR section from synthesis.md]

### PDF Report
{PDF_PATH}
```

## Critical Rules

1. **Output language follows `{REPORT_LANGUAGE}`.** All agents write files, reports, conclusions, headings, and comments in the selected report language. Default is English. Use Russian only when the user explicitly asks for Russian or `REPORT_LANGUAGE=ru`. Exa/WebSearch queries may use English for better coverage. Proper names and technical terms may remain in their original language when useful.
2. **Every agent writes to files.** Nothing is kept only in memory. If an agent fails to write, ORCHESTRATOR writes from the agent's output.
3. **Exa is primary search.** WebSearch is a fallback. See exa-search-guide.md for strategies.
4. When `BB_THREAD_ID` is set, launch every researcher in a visible child thread with `bb thread spawn --parent-self` or `bb_workflow_run`. Await completion with `bb thread wait` or the workflow notification. Outside BB, use the Agent tool with `subagent_type: "general-purpose"` and `run_in_background: true`.
5. **Parallel launches in ONE message.** Dispatch independent researchers together through the selected runtime.
6. **ORCHESTRATOR reads agent prompt templates** from `references/agent-prompts/`, substitutes variables, and passes as Agent prompt.
7. **Variable substitution:** Replace `{TOPIC}`, `{DOMAIN}`, `{OUTPUT_DIR}`, `{STREAM_FILES}`, `{REASONING_STYLE}`, `{USER_PROFILE}`, `{REPORT_LANGUAGE}`, `{ARTIFACTS}`, `{GENERATOR_RUN_ID}`, `{CRITIC_RUN_ID}`, `{VERSION}`, `{SOURCES_SNAPSHOT}`, `{CRITIC_MODE}`, `{SYNTHESIS_FILE}` in agent prompts before dispatching.
8. **Workers never launch agents.** Only the Lead (orchestrator) dispatches researchers. Every worker prompt forbids recursive agents; a worker that needs more work reports it back to the Lead.
9. **Only the Lead writes protocol artifacts.** Generator revisions, Critic reviews, `synthesis.md`, the PDF and `final_status.json` are written only by the Lead (`write-generator` / `write-critic` / `finalize` with `--role lead`). Workers run with `RESEARCH_ROLE=worker` when the runtime allows setting it; these commands refuse under that role.

## Generator → Independent Critic Protocol

The synthesis is produced by a Generator and judged by a Critic launched **separately**. Simulating both roles in the same context (one agent writing a draft and then "reviewing" it, or the Lead playing the Critic) is forbidden: such a result is an **unreviewed draft** and `finalize` marks it so.

All artifacts go through `scripts/research_artifacts.py` (deterministic, standard library only):

| Command | Who | Effect |
|---|---|---|
| `write-frame FILE` | Lead | writes `frame.md` once and binds it to the current Lead thread in `frame.meta.json`; a different frame is refused |
| `ingest-source FILE --source-id URL` | Scout, Deep Diver, Lead | stores the source in `sources/` by SHA-256; identical bytes deduplicate; same id with different bytes is refused; `sources/manifest.json` is replaced atomically |
| `record-unavailable --source-id URL --reason TEXT` | anyone reading a source | records a read error / timeout / paywall as unavailable |
| `write-generator --role lead FILE --run-id ID --run-source bb-thread` | Lead only | stores the Generator's draft as `generator/v1.md`, `v2.md`, ... (append-only, read-only files, never overwritten); refused when `frame.md` is missing or changed |
| `critic-snapshot` | Lead | verifies every blob hash and writes a full snapshot of `sources/` (verbatim manifest + every source path) |
| `write-critic --role lead FILE --version N --run-id ID --run-source bb-thread --snapshot SHA` | Lead only | stores the Critic's review as `critic/vN_review.md`; refused when the run id equals the Generator's or the Lead's, is not a real child thread of the Lead, or the snapshot/frame is stale |
| `verify-review` | Lead | `reviewed` only if the latest revision has an independent review against the current sources and both launches are verified (`run_verified: true`) child threads of the bound Lead; otherwise `unreviewed_draft` with reasons |
| `lint-claims FILE` | Lead, Fact-Checker | checks claim-status tags; a source fact must resolve to exactly one stored source |
| `finalize --role lead` | Lead only | writes `synthesis.md`, copies `reviews/_fact_check_vN.md` to `reviews/_fact_check.md`, writes `final_status.json` |

The Critic receives the full `{SOURCES_SNAPSHOT}` (manifest plus every immutable source file) — never the Generator's retelling or a selection of sources. Each run id is the id of a real launch; never invent one. In BB mode (`BB_THREAD_ID` set) it must be the child thread id returned by `bb thread spawn --parent-self`: `--run-source bb-thread` is the default there, and the CLI checks with `bb thread show` that the thread exists, is a child of the Lead and differs from the Lead and from the Generator. Outside BB, `--run-source agent-task` / `workflow-step` ids are recorded as unverified (`run_verified: false`). `frame.md` is bound to every revision by SHA-256: if it is deleted or changed, the revision becomes an unreviewed draft and cannot be rewritten after the fact.

**Reviewed means verified.** `reviewed` is issued only when both the Generator and the Critic launches have `run_verified: true`: real, distinct child threads of the Lead thread recorded in `frame.meta.json`, re-checked with `bb thread show` at every `verify-review` / `finalize`. Runs outside BB, unverified run ids, a different or missing `BB_THREAD_ID`, or a changed `lead_thread_id` always end as an unreviewed draft; `write-generator`, `write-critic` and `finalize` refuse to run from a Lead other than the bound one. Run the whole protocol, including `write-frame`, from the Lead thread.

**Trust boundary.** Workers never call `write-generator`, `write-critic` or `finalize` — they write drafts to `drafts/` and the Lead stores them (`--role lead`; refused under `RESEARCH_ROLE=worker`). This blocks self-forgery by workers, one context playing both roles and dropping `BB_THREAD_ID` to get unverified ids accepted. Residual risk: the CLI runs locally as the same OS user as the agents, so it cannot protect against a compromised Lead or any compromised process with direct file-system access, which can write the files themselves. Full isolation needs a broker on the BB side and is out of scope for this skill.

Legacy artifacts stay compatible: `synthesis.md`, `reviews/_critic_review.md` (stream critique), `reviews/_fact_check.md` and `generate-pdf-report.py` keep their names and formats.

## Epistemic Discipline

Every claim in streams, deep dives, Generator revisions and the final synthesis carries exactly one of four statuses:

| Status | Tag | Meaning |
|---|---|---|
| source fact | `[FACT src:<sha256 prefix, 12+ hex>]` | stated by a stored source; cite the blob from `sources/manifest.json` |
| stakeholder statement | `[STAKEHOLDER: <role>]` | said by the user or an interviewed person; not evidence of truth |
| hypothesis | `[HYPOTHESIS]` | inference, extrapolation or open question |
| verified result | `[VERIFIED: <check>]` | confirmed by a reproducible check (calculation, run, cross-source match) named in the tag |

Never upgrade a status silently: a hypothesis repeated by three agents is still a hypothesis; a stakeholder statement becomes a source fact only when a stored source says it.

**A read error or timeout is never zero.** A read error, timeout, paywall, empty response or unavailable source is recorded with `record-unavailable` and reported as unavailable. It never means "no data", "zero", "no risks" or "no counter-evidence".

## Agent Prompt Loading

To dispatch an agent:

1. Read the agent prompt template: `${CLAUDE_PLUGIN_ROOT}/skills/research-ensemble/references/agent-prompts/{role}.md`
2. Read domain-specific config from `domains.md` for the current `{DOMAIN}`
3. Substitute all `{VARIABLES}` in the template with actual values
4. Launch through the runtime selected in Critical Rules with the substituted prompt
5. After completion, verify output file exists — if not, write from agent's returned output
