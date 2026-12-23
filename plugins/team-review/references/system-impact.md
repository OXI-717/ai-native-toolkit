# Review changed behavior in its system context

A small diff can change a system invariant. Review scope limits what may become
an actionable finding; it must not limit which relevant code the reviewer reads.
Use two views in the same bounded review pass: local correctness, then system
impact. This protocol adds no agents, model switches, automatic retries or new
review budget. Follow the session's delegation and acceptance rules.

## 1. Establish the boundary before judging the implementation

Identify the reviewed revision, intended outcome, triggering user/job action,
and observable success condition. Read the applicable project instructions and
search relevant callers, consumers and shared state with targeted searches.
Trace the changed path at least to its entry point and the next consequential
side effect or handoff. Follow a second implementation/import of the same API
when it may share state or obey a different contract. Stop at a verified
boundary; do not audit the whole repository or invent inaccessible context.

Distinguish **reading context** from **finding attribution**:

- Read unchanged code, configuration, dependency source and adjacent components
  when needed to understand consequences of the change.
- Report a finding only if the diff introduces or enables the reachable failure,
  or demonstrably fails the PR's stated required outcome. Anchor it to a changed
  line and show the path to the affected unchanged consumer.
- An unrelated pre-existing defect is not a blocker for this PR. Record a
  material separate observation as such; do not fix it to inflate this PR.

## 2. Challenge the outcome, not only the changed function

State the safety invariant in terms of external effects, independently of the
implementation and existing test assertions. Examples: one requested operation
must not become two charges/jobs/messages; a failed authentication must not
leave access granted; a cancelled job must not leave a worker spending forever.
"Loading stopped", "HTTP 200", "callback called" or "test passed" alone do not
establish these outcomes.

For each changed contract or relevant state transition, check:

- Who produces the value/state and who consumes it? Is the operation synchronous,
  asynchronous, idempotent, cancellable, or shared across instances?
- What is allowed after success, failure, cancellation and an unknown/unfinished
  outcome? What does the **next action** do: repeat/retry, refresh/re-entry,
  navigation, concurrent action, or a different account/permission context?
- Which resources and state outlive the changed component/process? Check relevant
  initialization, cleanup, persistence, callbacks and ownership at that boundary.
- Is an old invariant being weakened to make the visible symptom disappear?
  Does a test assert that weakened behavior rather than the required outcome?

Choose the applicable transitions; do not require every listed scenario for a
text correction or unrelated change. Timeouts and unknown outcomes are not
proof of failure and must not silently authorize another irreversible action.

## 3. Verify premises and use the right evidence

Before proposing a fix, check the installed version's actual source/types or an
applicable primary contract. Similar-looking neighboring code and a reviewer's
confident wording are not evidence. Mark each material claim as **verified**,
**refuted**, or **unverified**, with source location or a bounded reproduction.
Do not add awaits, retries or initialization calls based on an assumed contract.

Use the cheapest check capable of disproving the claimed safety invariant:

- A focused test must fail on the faulty behavior and exercise the next relevant
  action, asserting external effects (counts/identity/permissions), not only UI flags.
- If a defect depends on a real boundary (bundled library state, transport, storage,
  callback, lifecycle), include evidence at that boundary. A mock of the same
  boundary cannot prove that contract; record what was substituted.
- Separate "dependency method works", "application is wired correctly", and
  "live external operation succeeded". Never promote one into evidence for another.

Unavailable context or an untested important path remains a stated limitation,
not a fabricated pass. Apply the existing severity and stopping rules; a missing
assertion alone is not automatically a blocker, while a credible uncontained
high-impact path is not dismissed because the local diff looks correct.

## 4. Consolidate findings and keep evidence tied to the revision

The review record should be brief but traceable:

1. Revision, intended outcome and the invariant being protected.
2. Relevant entry point → changed behavior → consumers/side effects, with paths.
3. Material claims and the evidence that verified/refuted them.
4. Applicable next-action scenarios checked, effects observed, mocks/limits.
5. Findings tied to the diff, separate observations, and the justified verdict.

Keep existing machine-readable first/last lines and finding formats unchanged.
If a meaningful part of the path is unavailable, say so. Correct the material
findings in one package, then recheck the changed path and its consumers. A
changed HEAD or edited report does not reset review budgets or justify more
rounds without a new material risk. A local pass by the author is not an
independent review; report who performed it and leave required acceptance intact.
