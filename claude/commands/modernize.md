---
description: Scan a codebase for legacy web-platform patterns with the Chrome modern-web-guidance legacy-scan CLI, verify each finding, then modernize (or only report with "audit"). Usage — /modernize [path] [audit] (path defaults to ".")
argument-hint: "[path] [audit]"
allowed-tools: Bash(npx -y modern-web-guidance@1.0.2 *), Bash(rtk npx -y modern-web-guidance@1.0.2 *)
---

# /modernize

Path: `$0` (empty = current directory). Mode: `$1` (`audit` = report only).

The scan below already ran before this prompt reached you. Its JSON is the
**only** source of findings for this command. Do not substitute your own
grep or review for it, and do not skip it.

## Scan output

!`npx -y modern-web-guidance@1.0.2 legacy-scan $0 --json 2>&1`

## Procedure

The CLI is pinned to `modern-web-guidance@1.0.2`, matching the plugin tag in
`settings.json`. Every CLI call you make in this command uses that exact
spec — never `@latest`, never a bare `npx modern-web-guidance` (the
`retrieveCommand` strings in the JSON omit the version; add it).

1. **Check the scan ran.** If the output above is not JSON (network error,
   Node < 22, bad path), stop and report the error verbatim. Do not fall back
   to a manual review.
2. **Verify.** For every finding, open the file at `file:line` and apply the
   rule's `verifierRubric`: keep it only if a `keepWhen` matches and no
   `dropWhen` does. Drop false positives — intentional fallbacks, cross-file
   helpers, vendored/third-party code, lookalikes.
3. **Report.** Table of kept findings (guide id, file:line, one-line fix) and a
   count of dropped ones with reasons. State that `legacy-scan` covers only the
   deterministic subset (~20%) of the guidance catalog.
4. **Stop here if mode is `audit`.** Otherwise modernize:
   - For each kept guide, run
     `npx -y modern-web-guidance@1.0.2 retrieve <guideId>` and follow it.
     Keep existing libraries as fallbacks where the guide requires one.
   - Do not edit code the verifier step dropped, and do not read or game the
     scanner's rules to force zero findings.
   - Re-run `npx -y modern-web-guidance@1.0.2 legacy-scan <path> --json` and
     confirm each fixed finding is gone. Remaining matches must each be a
     dropped finding or a kept fallback; list them.
5. End with a `### Modern Web Guidance` section: one bullet per applied guide
   id, naming the non-obvious choice it drove.
