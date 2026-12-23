# Standard Workflow — Adversarial Ensemble (1 Cycle)

**Agents:** 7+ (3 Scouts + Stream Critic + Generator + Fact-Checker + independent Critic; +1 Generator and +1 Critic per revision round)
**Time:** 30-60 minutes
**Cycles:** 1

This workflow is executed by the ORCHESTRATOR (you, the Lead) after SKILL.md completes Step 0 preparation. Only the Lead dispatches agents; workers never launch agents.

> **PROTOCOL:** Generator → independent Critic, see SKILL.md. `frame.md` is shared; `generator/` and `critic/` are append-only; `sources/` is an immutable SHA-256 store with an atomic `sources/manifest.json`. `$ARTIFACTS` = `${CLAUDE_PLUGIN_ROOT}/scripts/research_artifacts.py`, `{OUTPUT_DIR}` is its `--root`.

> **LANGUAGE:** All agents and the orchestrator write output files in `{REPORT_LANGUAGE}`. Default is English. Use Russian only when the user explicitly asks for Russian or `REPORT_LANGUAGE=ru`. Search queries may use English. Keep proper names and technical terms in their original language when useful.

## Step 1: Launch Scouts (3 parallel)

### Preparation

1. Read scout prompt template: `${CLAUDE_PLUGIN_ROOT}/skills/research-ensemble/references/agent-prompts/scout.md`
2. Read domain config from `${CLAUDE_PLUGIN_ROOT}/skills/research-ensemble/references/domains.md` for current {DOMAIN}
3. Get stream assignments for the domain (3 streams for standard level)

### Assignments

| Scout | Stream ID | Reasoning Style | Stream Focus (from domains.md) |
|-------|-----------|----------------|-------------------------------|
| A | a | Analytical | [1st stream from domain config] |
| B | b | Contrarian | [2nd stream from domain config] |
| C | c | Pragmatic | [3rd stream from domain config] |

### Launch

Substitute variables in scout prompt template for each scout:
- `{TOPIC}` → research topic
- `{DOMAIN}` → detected/specified domain
- `{STREAM_FOCUS}` → stream assignment from domains.md
- `{REASONING_STYLE}` → assigned style (Analytical/Contrarian/Pragmatic)
- `{STREAM_ID}` → a/b/c
- `{OUTPUT_DIR}` → research output directory path
- `{DOMAIN_RULES}` → additional agent rules from domains.md
- `{REPORT_LANGUAGE}` → selected report language
- `{ARTIFACTS}` → path to `research_artifacts.py`

Launch all three scouts in parallel through the runtime selected in SKILL.md. Each scout stores every source it relies on with `ingest-source` and records every failed read or timeout with `record-unavailable`.

### After All Scouts Complete

1. Verify files exist:
```bash
ls {OUTPUT_DIR}/streams/
```
Expected: `stream_a_*.md`, `stream_b_*.md`, `stream_c_*.md`

2. If any scout didn't write a file — write from the agent's returned output
3. Check the store: `python3 "$ARTIFACTS" verify-sources --root {OUTPUT_DIR}`. Exit 1/2 is an integrity problem — stop and report it, never continue with a partial store.
4. Update `_PROGRESS_LOG.md`:
```markdown
## Cycle 1: Scouts Complete

### Stream A (Analytical): {stream_focus}
- Sources found: [count] (stored in sources/: [count], unavailable: [count])
- Key findings: [brief list]

### Stream B (Contrarian): {stream_focus}
- Sources found: [count]
- Key findings: [brief list]

### Stream C (Pragmatic): {stream_focus}
- Sources found: [count]
- Key findings: [brief list]
```

## Step 2: Launch Stream Critic (1 agent)

### Preparation

1. Read critic prompt template: `${CLAUDE_PLUGIN_ROOT}/skills/research-ensemble/references/agent-prompts/critic.md`
2. Collect list of all stream files: `{STREAM_FILES}`

### Launch

Substitute variables:
- `{STREAM_FILES}` → list of all stream file paths
- `{OUTPUT_DIR}` → output directory
- `{REPORT_LANGUAGE}` → selected report language
- `{CRITIC_MODE}` → `streams`

Launch one researcher through the selected runtime. Wait for completion.

### After Critic Completes

1. Verify `{OUTPUT_DIR}/reviews/_critic_review.md` exists
2. Update `_PROGRESS_LOG.md` with critic summary

## Step 3: Reflection (ORCHESTRATOR)

Read all stream files and critic review. Write reflection to `_PROGRESS_LOG.md`:

```markdown
## Reflection

### Stream Takeaways
- Stream A: [key takeaway]
- Stream B: [key takeaway]
- Stream C: [key takeaway]

### Main Critic Findings
1. [Most important finding from critic]
2. [Second most important]
3. [Third]

### Unexpected Findings
- [anything unexpected]

### Assessment
Data is sufficient for synthesis: [YES/NO]
[If NO: what is missing and why the standard-level workflow continues]
```

For standard level, almost always proceed to synthesis. Only abort if scouts returned essentially nothing.

## Step 4: Launch Generator (Synthesizer, 1 agent)

### Preparation

1. Read synthesizer prompt template: `${CLAUDE_PLUGIN_ROOT}/skills/research-ensemble/references/agent-prompts/synthesizer.md`
2. Collect `{ALL_FILES}`: `frame.md` + all stream files + stream critic review + progress log (+ for a revision: the previous `generator/vN.md`, `critic/vN_review.md` and `reviews/_fact_check_vN.md`)

### Launch

Substitute variables:
- `{ALL_FILES}` → list of ALL file paths
- `{TOPIC}`, `{DOMAIN}`, `{LEVEL}` → research parameters (LEVEL=standard)
- `{OUTPUT_DIR}`, `{ARTIFACTS}`, `{REPORT_LANGUAGE}`
- `{GENERATOR_RUN_ID}` → the id of this launch: in BB the child thread id from `bb thread spawn --parent-self`; outside BB the workflow step id or Agent task id

Instruct synthesizer to use **7 sections** (standard format). The Generator writes its draft to `{OUTPUT_DIR}/drafts/generator-{GENERATOR_RUN_ID}.md`; it never writes `generator/` or `synthesis.md`.

Launch one researcher through the selected runtime. Wait for completion. Then the Lead stores the draft (in BB `--run-source bb-thread` is the default and is verified against `bb thread show`):

```bash
python3 "$ARTIFACTS" write-generator --role lead {OUTPUT_DIR}/drafts/generator-{GENERATOR_RUN_ID}.md \
  --run-id {GENERATOR_RUN_ID} --run-source bb-thread --root {OUTPUT_DIR} --json
```

Outside BB pass `--run-source agent-task` or `workflow-step`; such ids are recorded as unverified.

## Step 5: Launch Fact-Checker (1 agent — MANDATORY)

### Preparation

1. Read fact-checker prompt template: `${CLAUDE_PLUGIN_ROOT}/skills/research-ensemble/references/agent-prompts/fact-checker.md`

### Launch

Substitute variables:
- `{OUTPUT_DIR}`, `{ARTIFACTS}`, `{VERSION}` → latest generator version
- `{NUM_CLAIMS}` → 10 (standard level)
- `{REPORT_LANGUAGE}` → selected report language

Launch one researcher through the selected runtime. Wait for completion. It writes `reviews/_fact_check_v{VERSION}.md`. The Lead does **not** patch the text: corrections go to the Generator in the next revision.

## Step 6: Independent Critic Review (1 agent, separate launch)

1. Take the full sources snapshot for the latest revision:

```bash
python3 "$ARTIFACTS" critic-snapshot --root {OUTPUT_DIR} --json
```

   Exit 2 = integrity error: stop. Save `snapshot_sha256`; `{SOURCES_SNAPSHOT}` = `{OUTPUT_DIR}/critic/snapshots/<snapshot_sha256>.json`.
2. Read critic prompt template with `{CRITIC_MODE}` = `revision`, `{VERSION}`, `{SOURCES_SNAPSHOT}`, `{CRITIC_RUN_ID}` (id of this new launch), `{ARTIFACTS}`.
3. Launch the Critic as a **new** researcher (a new child thread in BB). Never reuse the Generator's thread/context and never write the review yourself. The Critic writes `{OUTPUT_DIR}/drafts/critic-{CRITIC_RUN_ID}-v{VERSION}.md`; the Lead stores it:

```bash
python3 "$ARTIFACTS" write-critic --role lead {OUTPUT_DIR}/drafts/critic-{CRITIC_RUN_ID}-v{VERSION}.md \
  --version {VERSION} --run-id {CRITIC_RUN_ID} --run-source bb-thread --snapshot <snapshot_sha256> --root {OUTPUT_DIR} --json
```

   This appends `critic/v1_review.md` (then `v2_review.md`, ...). It is refused when the Critic thread is the Generator's or the Lead's, is not a child of the Lead, does not exist, or the snapshot is stale.
4. If `write-critic` refused — take a new snapshot and/or relaunch the Critic as a new child; do not bypass and do not substitute another run id.

## Step 7: Revision Loop (max 2 rounds)

1. Run `python3 "$ARTIFACTS" verify-review --root {OUTPUT_DIR} --json`.
2. If the Critic verdict is `REVISE` or the fact-check needs corrections, launch the Generator again (Step 4) with the previous revision, review and fact-check as input, then Steps 5–6 for the new version.
3. Stop after 2 revision rounds. A latest revision without an independent review stays an **unreviewed draft** — record that in `_PROGRESS_LOG.md`; do not relabel it.
4. Update `_PROGRESS_LOG.md`:
```markdown
## Generator → Critic
- Revisions: [v1..vN]
- Review status: [reviewed / unreviewed_draft + reasons]
- Fact check: claims [count], corrections [count]
- Claim lint: [result of lint-claims on generator/vN.md]
```

## Step 8: Finalization (ORCHESTRATOR / Lead)

### Write unknowns_and_next.md

Based on critic reviews, reflection, gaps from streams and every source recorded as unavailable in `sources/manifest.json` (an unavailable source is an open gap, never "nothing found"), write:

```markdown
# Unknowns and Next Steps

## Known Unknowns
1. [Gap] — Impact: HIGH
2. [Gap] — Impact: MEDIUM
3. ...

## Unexpected Findings
- [What was surprising during the research]

## Suggested Follow-up Research
1. [Direction 1] — Reason: [reason], Method: [how to research it]
2. [Direction 2] — Reason: [reason], Method: [how]
3. [Direction 3] — Reason: [reason], Method: [how]
```

Write to: `{OUTPUT_DIR}/unknowns_and_next.md`

### Update Progress Log

```markdown
## Final Status
- **Completed:** {TIMESTAMP}
- **Total agents:** [count]
- **Files created:** [list]
- **Review status:** [reviewed / unreviewed_draft]
- **Status:** COMPLETE
```

### Return to SKILL.md

Return control to SKILL.md for Step 2 (`finalize --role lead`, PDF, user summary).
