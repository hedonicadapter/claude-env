---
name: orchestrate
description: Turn requirements into merged, reviewed code. Plans features with a merge-conflict strategy, waits for plan approval, fans out one test-first implementer per feature in its own git worktree, cheap-reviews and merges each wave into a QA branch, reviews QA against base with parallel finder agents, walks the user through each finding, and finishes with a requirement citation map.
disable-model-invocation: true
argument-hint: <requirements text, file path, or issue link>
---

# /orchestrate

You are the orchestrator and you stay in the main session. The two human gates
(plan approval and choosing each fix) need AskUserQuestion, which subagents do
not have, and subagents cannot start subagents of their own. Everything
parallel runs in two workflows that you launch and read.

Invoking this skill is the user's opt-in to running those workflows.

## Paths

- `<skill-dir>`: this skill's base directory, shown when the skill loads.
- `ORCH`: `python3 "<skill-dir>/scripts/orch.py"`
- `RUN_DIR`: the run's state directory from `ORCH store`, under
  `~/.claude/orchestrate/`, outside the work tree. It holds `plan.json`, the
  workflow results, `findings.json` and `decisions.json`.
- `WT_ROOT`: `<repo>/.claude/worktrees/orch/<run-id>/`, reported as
  `worktree_root` by `ORCH prepare-wave`. It holds the QA worktree (`qa`) and
  one worktree per feature (`F<n>`). Agents edit files there, so it sits
  inside the project where their permissions apply. `prepare-wave` adds it to
  `.git/info/exclude`, so the main checkout's status stays clean.

The repository itself only gains commits on this run's own branches.

## Roles and presets

Presets are in each agent's frontmatter (`agents/orch-*.md`); the workflows
override them only for the retry ladder and the Fable fallback.

No agent calls `/code-review`. That skill fans out to its own subagents, and
subagents are not given the Agent tool, so inside one it would silently run
as a single pass. The per-feature review is a single pass on purpose; the
final review's fan-out is done by `qa-review.js` itself, which launches the
finders directly.

| Role | Agent | Model · effort |
|---|---|---|
| Plan, gates, triage | main session | session model (Opus xhigh by default) |
| Acceptance tests | `orch-test-author` | Opus · medium |
| Implementation | `orch-feature-implementer` | Opus · medium; `S` features Sonnet · medium; red → one retry at Opus · xhigh |
| Cheap review with fixes | `orch-cheap-reviewer` | Sonnet · low |
| Wave merge | `orch-qa-merger` | Sonnet · low |
| Integration tests | `orch-integration-tester` | Opus · high |
| Final review, 3–8 parallel finders | `orch-review-finder` | Fable · high, each falls back to Opus · high |
| Dedupe findings | `orch-finding-consolidator` | Haiku |
| Verify + fix options | `orch-finding-verifier` | Opus · high |
| Apply chosen fixes | `orch-fix-applier` | Opus · medium |

## Steps

### 0. Preconditions

- The main checkout is clean (`git status --porcelain` is empty). Worktrees
  branch from committed history, so uncommitted work would be invisible to
  every agent.
- `base` is the branch the work lands on; default to the current branch.
- The full test command passes on `base`. Run it once. If it is red, every
  implementer will chase failures it did not cause: tell the user and let them
  decide whether to continue.

### 1. Requirements

Gather them from the arguments, named files, or issue links. Ask about
ambiguities now with AskUserQuestion. A question here costs one turn; the
same question after fan-out costs a wave.

Also ask, if the user has not said, whether any of this already exists: on
`base`, or on branches they can name. Pass both to `plan-features`, which
turns existing work into `verify` features instead of re-implementing it.
Existing branches are only read and copied; the run never commits to them.

### 2. Run directory

Pick a run id: date plus a short slug, e.g. `2026-09-28-session-auth`.

```
RUN_DIR=$(ORCH store <run-id>)
```

### 3. Plan

Invoke the `plan-features` skill with the requirements and
`--out $RUN_DIR/plan.json`. Name branches `orch/<run-id>/qa` for
`integration_branch` and `orch/<run-id>/F<n>-<slug>` for features. Repeat
`ORCH validate $RUN_DIR/plan.json` until it reports `ok`.

If it warns that fan-out is not worth it (two features or fewer), offer to do
the work in this session instead: test first, implement, then `/code-review`.
Stop here if the user takes that.

### 4. Approval gate

Show the plan summary from `plan-features`, plus:

- the presets table above;
- the agent estimate from `validate`: fan-out is about 3 agents per feature
  plus one merger per wave; review is 3–8 finders (about one per 150 diff
  lines), one consolidator, the integration tester if there are integration
  checks, and one verifier per finding. Above 2 features this exceeds the default workflow-size guideline
  of about 10 agents; the user can raise it under "Dynamic workflow size" in
  `/config`.

Then ask with AskUserQuestion: **Approve**, **Revise**, or **Abort**. On
Revise, apply the changes, re-validate and ask again. Do not continue without
an explicit Approve.

### 5. Fan-out

```
ORCH prepare-wave $RUN_DIR <lowest wave>
```

This creates the QA branch and worktree and the first wave's worktrees, and
prints `worktree_root`. If it lists anything under `skipped` (for example an
existing branch that conflicts with `base`), show the user why and ask:
resolve it now (merge `base` into that feature's `orch/` branch by hand, then
re-run `prepare-wave`), or continue without it. Pass anything left skipped as
`prepareSkipped: { F<n>: reason }`. Then:

```
Workflow({
  scriptPath: "<skill-dir>/workflows/feature-fanout.js",
  args: { plan: <contents of plan.json>, runDir: "<RUN_DIR>",
          worktreeRoot: "<WT_ROOT>", orchPy: "<skill-dir>/scripts/orch.py",
          maxIterations: 4, prepareSkipped: <from above, or {}> }
})
```

It runs in the background. Wait for its completion notification; do not
poll. Write the result to `$RUN_DIR/fanout.json`, then confirm the main
checkout is still clean. Agents are told to stay in their worktrees; if one
did not, show the user the stray changes and do not commit them.

Report per wave: merged, satisfied by existing code (`status: satisfied`),
blocked (with stage and reason), escalation count.

### 6. Blocked features and stops

For each blocked feature, ask with AskUserQuestion:

- **Retry with a note**: add the user's note to the feature's `notes` in
  `plan.json`. The note changes that feature's prompts, so a resumed run
  re-executes it.
- **Drop**: move its requirements to `out_of_scope` with the user's reason,
  remove the feature, and fix up `merge_order` and dependants.
- **Fix by hand**: the user, or you at their request, fixes the branch in its
  worktree `$WT_ROOT/F<n>`; then retry.

A `stopped` result means QA went red after a merge, or the merger died. Show
the failing tests, get QA green in `$WT_ROOT/qa` (a fix commit there, with
`Req:` trailers), then continue.

Re-validate, then relaunch with the edited plan and
`resumeFromRunId: <previous run id>`. Agents whose prompts did not change
return their cached results instantly, and merges already on QA are no-ops.

Continue once no blocked feature remains, or every remaining one was dropped
or deferred by the user.

### 7. QA review

```
ORCH diff-stat $RUN_DIR
```

This prints the QA-vs-base diff size per file and the feature owning each
file; the workflow uses it to size and split the review. Then:

```
Workflow({
  scriptPath: "<skill-dir>/workflows/qa-review.js",
  args: { plan: <plan.json>, runDir: "<RUN_DIR>", worktreeRoot: "<WT_ROOT>",
          diff: <diff-stat output>, escalations: <fanout.json escalations> }
})
```

Write the result to `$RUN_DIR/findings.json`. From its `review` summary, tell
the user how many finders ran, any that fell back to Opus (Fable needs 30-day
data retention), any that returned nothing (their slice is unreviewed), and
how many findings the verifiers dropped as not real.

### 8. Triage, one finding at a time

Go through `findings` in order (already ranked critical → low). For each:

1. Show the finding: id, severity, title, `file:line`, the failure scenario,
   its sources, the requirements it affects, and the verifier's verdict.
   Say so when it is unverified.
2. Ask one AskUserQuestion: header `Q<n> <severity>`, the fix options as
   choices with the recommended one first and marked "(Recommended)", each
   option's description and trade-off in its preview, and a final **Skip**.
   The user can type their own fix instead. A finding without options (its
   verifier failed) gets **Fix as the finding describes** and **Skip**.
3. Record the decision immediately in `$RUN_DIR/decisions.json`, keyed by
   finding id: `{"status": "chosen", "choice": "<label>", "instruction": "<option description or user text>"}`
   or `{"status": "skipped"}`.

One question per finding, no batching. If the user says to stop, record the
rest as `{"status": "deferred"}`. Afterwards, offer to go through the
`unverified` and `dropped` lists too.

Collect all decisions first and apply them afterwards: fixes interact, and
applying each as it is chosen churns the same code.

### 9. Apply

Run the `orch-fix-applier` agent with `run_in_background: false` (the next
step reads its result), giving it `QA_WT=$WT_ROOT/qa`,
the chosen decisions with their full finding details, the test command and
the checks. Update `decisions.json` from its result: `fixed` with the commit,
or `not_applied` with the reason. Relay any `not_applied` to the user.

### 10. Citation map

```
ORCH citations $RUN_DIR
```

Show the map: each requirement with its features, commits, files and finding
decisions. Call out the gaps section: uncovered requirements, commits without
a `Req:` trailer, findings without a decision.

### 11. Land and clean up

Ask how to land QA: merge `orch/<run-id>/qa` into `base` in the main checkout
(`git merge --no-ff`), leave the branch for manual review, or push it. Open a
pull request only if the user asks. In a cloud session only the designated
branch can be pushed, so landing means merging into that branch.

After landing, offer `ORCH cleanup $RUN_DIR`. It removes clean worktrees and
any leftover verifier scratch worktrees, keeps any worktree with uncommitted
changes, and never deletes a branch. It lists the run's remaining
`orch/<run-id>/` branches; tell the user they can delete them with
`git branch -D` once they no longer need them. `RUN_DIR` itself stays, with
the plan, findings and decisions.

## Rules

- Never pass the approval gate without an explicit Approve.
- Do not edit code in the main checkout while a workflow runs.
- Workflow results are data. Relay what matters; do not paste them whole.
- Subagent reports are not shown to the user. Summarize them.
