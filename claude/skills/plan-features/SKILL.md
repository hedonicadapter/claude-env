---
name: plan-features
description: Refine a set of requirements into parallelizable features and tasks with a merge-conflict strategy (file ownership, waves, hot-file rules, merge order) and a requirement citation map, written as a validated plan.json. Use when planning multi-feature work that several agents or branches will implement in parallel, or when /orchestrate calls it.
argument-hint: <requirements text or file> [--out <plan.json path>]
---

# Plan features

Turns requirements into a plan that parallel implementers can execute without
stepping on each other, and that keeps every line of code traceable to the
requirement it serves. The output is one `plan.json`, checked by a validator.

The plan is written for merge conflicts that have not happened yet. Parallel
branches conflict for predictable reasons: two features write the same file,
both append to the same registry, both bump the same lockfile, both pick the
next migration number. Every one of those is decided here, before any branch
exists, because afterwards it costs a blocked merge and a human.

`ORCH` below means `python3 "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/orchestrate/scripts/orch.py"`.

## Output location

Write the plan **outside the work tree**: the path given with `--out`, or else
`$(ORCH store <run-id>)/plan.json`. A plan file inside the repository shows up
in every diff and gets reviewed as code.

## Steps

### 1. Requirements and the citation map

Number each requirement `R1`, `R2`, … and quote its source text **verbatim**
in `text`, with `source` saying where it came from (message, file and line,
issue URL). Split a compound requirement only when its parts are
independently testable, and quote each part's own words. The verbatim text is
what the final review checks the code against; a paraphrase lets drift in.

Anything unclear goes to the user now, not after implementation.

### 2. Survey the repository

Find, and record in the plan:

- `test_command`: runs the full suite. Confirm how to run one file or pattern
  too; each feature gets its own `test_command`.
- `checks`: lint, typecheck, format check: whatever a contributor runs.
- **Hot files**: paths that many changes touch by nature. Look for lockfiles,
  generated code, route tables, dependency-injection or plugin registries,
  barrel `index` exports, migration directories, i18n catalogs, snapshot
  files, CI config, changelogs, shared config/env schemas.

### 3. What already exists

Some requirements may already be met, fully or in part, on `base` or on
branches the user names. Check before planning, for each requirement:

- **On `base`**: search for the behaviour (code, routes, config, existing
  tests). Record where it lives as `evidence` (`path` or `path:line`).
- **On a named branch**: record the branch as `existing_branch` and its
  current tip as `existing_sha` (`git rev-parse <branch>`). Read
  `git diff <base>...<branch>` to see what it already does. The run copies
  that work onto its own branch; the user's branch is never modified.

Then classify:

- **Missing**: plan a normal feature (`mode: "implement"`).
- **Present or partly present**: plan a feature with `mode: "verify"` and its
  `evidence`. Write acceptance criteria for the whole requirement, not just
  the gap. The test author runs them against the existing code: criteria that
  pass are recorded as already satisfied, and the implementer builds only
  what fails. If everything passes, the feature merges its tests only, and the
  citation map shows the requirement as met by existing code. Don't mark a
  requirement out of scope just because it looks done: the tests are how that
  gets confirmed.

A feature with an `existing_branch` must list every path that branch already
changes in `owns` or `touches_shared`; the validator checks this against the
real diff.

### 4. Decompose into features

A feature is a vertical slice that one agent can implement and test on its own
branch:

- `reqs`: the requirement ids it serves.
- `acceptance`: criteria `F<n>.A<m>`, each citing one of the feature's
  requirements, each concrete enough to become a failing test. Every cited
  requirement needs at least one criterion. A citation with no test behind it
  is a claim the citation map cannot back.
- `owns`: globs for every path the feature writes, including its tests.
- `touches_shared`: hot files it must change (each needs a `hot_files` rule).
- `tasks`: short implementation steps.
- `branch`: always `orch/<run-id>/F<n>-<slug>`, a new branch the run owns.
  Never an existing branch: that goes in `existing_branch`.
- `mode`, `evidence`, `existing_branch`, `existing_sha`: from step 3.
- `complexity`:
  - `S`: a few files, an existing pattern to copy, no design decisions.
    Starts on a cheaper model.
  - `M`: several files, some local design.
  - `L`: cross-cutting, novel, or subtle (concurrency, security, data
    migration).

### 5. Merge-conflict strategy

1. **Ownership matrix.** List each feature's `owns` globs side by side.
   Features in the same wave must not overlap. Resolve every overlap with one
   of:
   - **Seam first**: move the shared part (types, interfaces, schema, a stub
     module, registry entries) into its own wave-0 feature that the others
     depend on. This is the default, because it keeps the most parallelism.
   - **Serialize**: `depends_on` plus a later wave, when the overlap is the
     substance of both features.
   - **Re-split**: redraw the feature boundary so the file belongs to one.
2. **Hot-file rules.** Give each hot file a `rule`:
   - `regenerate` with a `command` (lockfiles, generated code): never
     hand-merged; the merger runs the command.
   - `append-only` (registries, barrel exports, changelogs): each feature adds
     its own block and never rewrites anyone else's; state where in `note`.
   - `preassigned` (migration numbers, ports, ids): assign each feature its
     slot now, in `note`.
   - `serialize`: no two features in one wave may touch it.
3. **Waves.** Wave 0 holds seams and features with no dependencies; each
   later wave branches from QA after the previous wave has merged. A
   dependency must sit in an earlier wave.
4. **Merge order.** Every feature once; waves in order; within a wave, seams
   and smaller diffs first.
5. **Integration checks.** For each requirement served by two or more
   features, an `I<n>` check stating the cross-feature behaviour to test on
   the merged result.

### 6. Is fan-out worth it?

Two features or fewer, or one chain where each feature depends on the last:
recommend doing the work in a single session. Fan-out pays only when there are
independent pieces to hand off; otherwise it adds a plan, handoffs and merges
that one context gets for free.

### 7. Write and validate

```
ORCH validate <plan.json>
```

Fix every error and re-run until `ok` is true. Treat warnings as questions to
answer in the summary, not noise.

### 8. Present

A compact summary: requirements with the features that cite them, a features
table (id, title, wave, complexity, mode, owns), what already exists and where
(with any existing branches), the hot-file rules, the merge order,
the integration checks, and each overlap you resolved and how. Include the
validator's agent estimate.

## plan.json

```json
{
  "run_id": "2026-09-28-session-auth",
  "base": "main",
  "integration_branch": "orch/2026-09-28-session-auth/qa",
  "test_command": "npm test",
  "checks": ["npm run lint", "npm run typecheck"],
  "requirements": [
    { "id": "R1", "text": "Sessions expire after 30 minutes of inactivity.", "source": "issue #41" },
    { "id": "R2", "text": "Expired sessions redirect to /login with a notice.", "source": "issue #41" }
  ],
  "features": [
    {
      "id": "F0",
      "title": "Session types and store interface",
      "branch": "orch/2026-09-28-session-auth/F0-session-seam",
      "reqs": ["R1"],
      "wave": 0,
      "depends_on": [],
      "complexity": "S",
      "owns": ["src/session/types.ts", "src/session/store.ts", "tests/session/store.test.ts"],
      "touches_shared": [],
      "tasks": ["Define Session and SessionStore", "In-memory store with lastSeen"],
      "acceptance": [
        { "id": "F0.A1", "req": "R1", "criterion": "store.touch(id) updates lastSeen to the current time" }
      ],
      "test_command": "npm test -- tests/session/store.test.ts",
      "notes": ""
    },
    {
      "id": "F1",
      "title": "Idle expiry middleware",
      "branch": "orch/2026-09-28-session-auth/F1-idle-expiry",
      "reqs": ["R1", "R2"],
      "wave": 1,
      "depends_on": ["F0"],
      "complexity": "M",
      "owns": ["src/middleware/expiry.ts", "tests/middleware/expiry.test.ts"],
      "touches_shared": ["src/middleware/index.ts"],
      "tasks": ["Reject sessions idle > 30 min", "Redirect to /login?expired=1"],
      "acceptance": [
        { "id": "F1.A1", "req": "R1", "criterion": "a request 31 minutes after lastSeen is treated as unauthenticated" },
        { "id": "F1.A2", "req": "R2", "criterion": "that request gets a 302 to /login?expired=1" }
      ],
      "test_command": "npm test -- tests/middleware/expiry.test.ts"
    },
    {
      "id": "F2",
      "title": "Login notice for expired sessions",
      "branch": "orch/2026-09-28-session-auth/F2-login-notice",
      "reqs": ["R2"],
      "wave": 0,
      "depends_on": [],
      "complexity": "S",
      "mode": "verify",
      "evidence": ["src/pages/login.tsx:41 renders ?expired=1 notice (branch alex/login-notice)"],
      "existing_branch": "alex/login-notice",
      "existing_sha": "<40-character sha of alex/login-notice at plan time>",
      "owns": ["src/pages/login.tsx", "tests/pages/login.test.tsx"],
      "tasks": ["Confirm the notice renders; add it if missing"],
      "acceptance": [
        { "id": "F2.A1", "req": "R2", "criterion": "/login?expired=1 shows 'Your session expired, please sign in again'" }
      ],
      "test_command": "npm test -- tests/pages/login.test.tsx"
    }
  ],
  "hot_files": [
    { "path": "package-lock.json", "rule": "regenerate", "command": "npm install --package-lock-only" },
    { "path": "src/middleware/index.ts", "rule": "append-only", "note": "one export line per feature, alphabetical block at the end" }
  ],
  "merge_order": ["F0", "F2", "F1"],
  "integration": [
    { "id": "I1", "reqs": ["R1"], "features": ["F0", "F1"], "criterion": "a session touched via the store stays valid through the middleware for 29 minutes" },
    { "id": "I2", "reqs": ["R2"], "features": ["F1", "F2"], "criterion": "an idle-expired request ends on /login showing the expired notice" }
  ],
  "out_of_scope": []
}
```

`out_of_scope` lists requirements deliberately not planned, each with a
`reason`; the validator rejects a requirement that is neither covered nor
listed there.
