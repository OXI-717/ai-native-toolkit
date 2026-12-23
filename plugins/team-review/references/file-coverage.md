# Match review rules and account for files

Start with the complete path inventory for the selected scope and revision, before
reading patches or splitting work. For local diffs use the same diff arguments
with `--name-status -z`; for a remote PR use the paginated changed-files list.
Keep a rename as one entry with both paths. Include deletions, tests, generated
files and binaries, even when the patch viewer omits their contents. For explicit
paths or full project review, use the files in the selected scope. If listing was
capped or incomplete, identify the limit and report the total as unknown.

## Choose rules for each path

Apply mandatory repository-wide instructions and the system-impact checklist.
For each file, walk its directory ancestry for applicable local instructions.
Consult the repository's rule index and path globs (or “when to read” table);
load a linked checklist when its path or stated condition matches the change.
For a rename, check both locations. A deleted file uses its former location.
Resolve rules from the relevant revision, including the base for removed rules.
Group files sharing rules and give each reviewer the applicable rule references
and paths. If no specific checklist matches, use the common rules.

For example, a workflow change can select the repository's CI checklist, a
manifest change its packaging rules, and a migration its storage checklist.
These are examples: use the project's actual rules. Read tests and unchanged
callers where needed to verify behavior; count only in-scope files in coverage.

## Reviewer response

Include this contract in every role assignment, including full-project and
re-review passes. Always return three fields, even when there are zero findings:

- `findings`: actionable findings meeting the confidence threshold, or an empty list.
- `examined`: in-scope paths actually reviewed at the current revision.
- `gaps`: partially reviewed or unread assigned paths, each with a reason.

For an assignment of A and B, both responses below have zero findings:

```json
[
  {"findings": [], "examined": ["A", "B"], "gaps": []},
  {"findings": [], "examined": ["A"], "gaps": [{"path": "B", "reason": "Patch unavailable"}]}
]
```

The first covers 2/2; the second covers 1/2 with B remaining. A response
without examined paths contributes zero reviewed files. Keep every path without
evidence in Remaining, even if the reviewer omitted it from gaps. Other roles
may supply evidence for the same path. On re-review discard earlier coverage
for changed files before aggregating the new responses.

## Report coverage

Collect the paths actually examined by each reviewer, including local passes.
Count a file as reviewed only after examining the in-scope change against the
applicable rules. Assignment, a filename listing or a green test alone does
not establish review. Reconcile results against the original inventory, counting
each entry once across roles. Record partially inspected files as remaining,
with what still needs examination.

In the final report show **File coverage: reviewed R / total T**, followed by:

- **Reviewed** — paths (group by common rule or checklist and name it).
- **Remaining** — each other path and its reason, including intentional exclusions.

For large reports a complete attached path table plus inline counts and gaps
is sufficient. Keep the inventory through fix loops; recheck entries changed
again and include files added by fixes. Report each repository separately.
With remaining files or an unknown inventory, qualify findings as applying to
the inspected subset and use NEEDS MANUAL REVIEW if there are no known issues.
