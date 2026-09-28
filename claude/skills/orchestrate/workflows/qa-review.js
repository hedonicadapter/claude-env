export const meta = {
  name: 'orchestrate-qa-review',
  description: 'Integration tests on QA, parallel finder review against base, consolidation with escalated notes, per-finding verification with fix options',
  whenToUse: 'Called by the /orchestrate skill once feature fan-out has merged into QA',
  phases: [
    { title: 'Integration', detail: 'cross-feature tests and fixes (orch-integration-tester)' },
    { title: 'Review', detail: '3-8 parallel finders: areas + requirements + interactions (orch-review-finder)', model: 'fable' },
    { title: 'Consolidate', detail: 'dedupe findings with escalations (orch-finding-consolidator)', model: 'haiku' },
    { title: 'Verify', detail: 'refute or confirm each finding, propose fixes (orch-finding-verifier)' },
  ],
}

// args: { plan, runDir, worktreeRoot, diff?, escalations?, maxVerify? }
// diff: output of `orch.py diff-stat`, which sizes and splits the review.
const A = args || {}
for (const k of ['plan', 'runDir', 'worktreeRoot']) {
  if (!A[k]) throw new Error(`args.${k} is required`)
}
const plan = A.plan
const RUN = A.runDir
const WT_ROOT = A.worktreeRoot
const QA_WT = `${WT_ROOT}/qa`
const BASE = plan.base
const MAX_VERIFY = A.maxVerify || 30
const CHECKS = (plan.checks || []).length ? plan.checks.join('\n') : '(none listed)'
const escalations = A.escalations || []
const RANK = { critical: 0, high: 1, medium: 2, low: 3 }

const SEVERITY = { type: 'string', enum: ['critical', 'high', 'medium', 'low'] }
const STRINGS = { type: 'array', items: { type: 'string' } }
const FINDING_PROPS = {
  title: { type: 'string' },
  severity: SEVERITY,
  file: { type: 'string' },
  line: { type: 'integer' },
  failure_scenario: { type: 'string' },
  reqs: STRINGS,
}
const FINDING = { type: 'object', properties: FINDING_PROPS, required: ['title', 'severity', 'file', 'failure_scenario', 'reqs'] }
const INTEG = {
  type: 'object',
  properties: {
    tests: {
      type: 'array',
      items: { type: 'object', properties: { check: { type: 'string' }, file: { type: 'string' }, name: { type: 'string' } }, required: ['check', 'file', 'name'] },
    },
    fixes: {
      type: 'array',
      items: { type: 'object', properties: { summary: { type: 'string' }, commit: { type: 'string' } }, required: ['summary'] },
    },
    green: { type: 'boolean' },
    failing: {
      type: 'array',
      items: { type: 'object', properties: { check: { type: 'string' }, test: { type: 'string' }, reason: { type: 'string' } }, required: ['test', 'reason'] },
    },
    escalate: { type: 'array', items: FINDING },
    head: { type: 'string' },
  },
  required: ['tests', 'fixes', 'green', 'escalate', 'head'],
}
const REVIEW = {
  type: 'object',
  properties: {
    findings: {
      type: 'array',
      items: {
        type: 'object',
        properties: { ...FINDING_PROPS, confidence: { type: 'string', enum: ['high', 'medium', 'low'] } },
        required: ['title', 'severity', 'file', 'failure_scenario', 'reqs', 'confidence'],
      },
    },
  },
  required: ['findings'],
}
const CONSOL = {
  type: 'object',
  properties: {
    findings: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          ...FINDING_PROPS,
          sources: STRINGS,
          corroborated: { type: 'boolean' },
          absorbed: { type: 'array', items: { type: 'integer' }, description: 'input indexes merged into this finding' },
        },
        required: ['title', 'severity', 'file', 'failure_scenario', 'reqs', 'sources', 'corroborated', 'absorbed'],
      },
    },
  },
  required: ['findings'],
}
const VERDICT = {
  type: 'object',
  properties: {
    real: { type: 'boolean' },
    reason: { type: 'string' },
    severity: SEVERITY,
    options: {
      type: 'array',
      items: {
        type: 'object',
        properties: {
          label: { type: 'string' },
          description: { type: 'string' },
          tradeoff: { type: 'string' },
          needs_test: { type: 'boolean' },
          recommended: { type: 'boolean' },
        },
        required: ['label', 'description', 'tradeoff', 'recommended'],
      },
    },
  },
  required: ['real', 'reason', 'severity', 'options'],
}

const requirements = plan.requirements.map(r => `${r.id}: ${r.text}`).join('\n')
const ownership = plan.features.map(f => `${f.id} (${f.reqs.join(', ')}): ${f.owns.join(', ')}`).join('\n')

function integrationPrompt() {
  const checks = plan.integration.map(i => `${i.id} [${(i.reqs || []).join(', ')}] across ${(i.features || []).join(', ')}: ${i.criterion}`).join('\n')
  return `Run the integration stage of orchestrated run ${plan.run_id}.

QA_WT=${QA_WT}

Integration checks:
${checks}

Requirements:
${requirements}

Feature ownership (feature, requirements: paths):
${ownership}

Full test command: ${plan.test_command}
Checks:
${CHECKS}`
}

// Whole-diff lenses every review gets; the remaining finders split the diff by area.
const FIXED = [
  { name: 'requirements', lens: 'requirements' },
  { name: 'interactions', lens: 'interactions' },
]

// Sizing follows /code-review: about one finder per 150 diff lines, 2 to 8.
// Area finders get whole features, bin-packed by diff size, so each goes deep
// on its own slice; files no feature owns go into the lightest bin.
function planFinders() {
  const diff = A.diff
  if (!diff || !Array.isArray(diff.files)) {
    log('no diff stats passed; one area finder covers the whole diff')
    return [{ name: 'area-1', lens: 'area', features: plan.features.map(f => f.id), files: [] }, ...FIXED]
  }
  const total = Math.max(2, Math.min(8, Math.ceil(diff.lines / 150)))
  const groups = {}
  for (const f of diff.files) {
    const key = f.feature || 'shared'
    if (!groups[key]) groups[key] = { key, lines: 0, files: [] }
    groups[key].lines += f.lines
    groups[key].files.push(f.path)
  }
  const ordered = Object.values(groups).sort((a, b) => b.lines - a.lines || a.key.localeCompare(b.key))
  const count = Math.min(Math.max(1, total - FIXED.length), ordered.length)
  const bins = Array.from({ length: count }, (_, i) => ({ name: `area-${i + 1}`, lens: 'area', features: [], files: [], lines: 0 }))
  for (const g of ordered) {
    const bin = bins.reduce((m, b) => (b.lines < m.lines ? b : m))
    if (g.key !== 'shared') bin.features.push(g.key)
    bin.files.push(...g.files)
    bin.lines += g.lines
  }
  return [...bins, ...FIXED]
}

function finderPrompt(fd) {
  const scope = fd.lens === 'area'
    ? `Features: ${fd.features.join(', ') || 'none (shared files only)'}
Files:
${fd.files.join('\n') || '(all changed files)'}`
    : 'Scope: the whole diff.'
  return `Final review of orchestrated run ${plan.run_id}. Your lens: ${fd.lens}.

QA_WT=${QA_WT}
BASE=${BASE}

${scope}

Requirements, verbatim:
${requirements}

Feature ownership (feature, requirements: paths):
${ownership}`
}

function consolidatePrompt(inputs) {
  return `Deduplicate these ${inputs.length} findings. Indexes are positions in this array.

${JSON.stringify(inputs.map((f, i) => ({ index: i, ...f })), null, 2)}`
}

function verifyPrompt(q) {
  return `Verify finding ${q.key} of orchestrated run ${plan.run_id}.

QA_WT=${QA_WT}
BASE=${BASE}
Scratch worktree path, if you need one: ${WT_ROOT}/scratch-${q.key}

Finding:
${JSON.stringify(q, null, 2)}

${q.corroborated ? `Corroborated: independent sources reported it (${q.sources.join(', ')}).` : 'Uncorroborated: only one source reported it. Try to refute it.'}

Requirements it cites:
${plan.requirements.filter(r => (q.reqs || []).includes(r.id)).map(r => `${r.id}: ${r.text}`).join('\n') || 'none'}`
}

const byRank = (a, b) =>
  (RANK[a.severity] ?? 9) - (RANK[b.severity] ?? 9) || Number(b.corroborated) - Number(a.corroborated)

// ---- Integration
phase('Integration')
let integration = null
const integrationFindings = []
if ((plan.integration || []).length) {
  integration = await agent(integrationPrompt(), { agentType: 'orch-integration-tester', schema: INTEG, label: 'integration' })
  if (!integration) {
    log('integration tester did not return; reviewing without integration results')
  } else {
    for (const e of integration.escalate) integrationFindings.push({ ...e, source: 'integration' })
    for (const t of integration.failing || []) {
      const check = (plan.integration || []).find(i => i.id === t.check)
      integrationFindings.push({
        source: 'integration', severity: 'high', title: `Integration check ${t.check || '?'} fails: ${t.test}`,
        file: '', failure_scenario: t.reason, reqs: (check && check.reqs) || [],
      })
    }
  }
}

// ---- Review
phase('Review')
const finders = planFinders()
log(`final review: ${finders.length} finders (${finders.map(f => f.name).join(', ')})`)
const fellBack = []
// Barrier: consolidation needs every finder's output at once.
const found = await parallel(finders.map(fd => async () => {
  let r = await agent(finderPrompt(fd), { agentType: 'orch-review-finder', schema: REVIEW, phase: 'Review', label: `find:${fd.name}` })
  if (!r) {
    // Fable needs 30-day data retention; zero-retention orgs get a 400.
    fellBack.push(fd.name)
    r = await agent(finderPrompt(fd), { agentType: 'orch-review-finder', schema: REVIEW, phase: 'Review', label: `find:${fd.name}:opus`, model: 'opus', effort: 'high' })
  }
  return r && { finder: fd.name, findings: r.findings }
}))
const failed = finders.filter((fd, i) => !found[i]).map(fd => fd.name)
if (failed.length === finders.length) throw new Error('every final-review finder failed on both its preset model and the opus fallback')
if (failed.length) log(`no result from ${failed.join(', ')}: those slices are unreviewed`)
if (fellBack.length) log(`${fellBack.length} finder(s) fell back to opus/high`)
const reviewSummary = {
  finders: finders.map(fd => ({ name: fd.name, lens: fd.lens, features: fd.features, files: fd.files ? fd.files.length : undefined })),
  fell_back: fellBack,
  failed,
}

const inputs = [
  ...found.filter(Boolean).flatMap(r => r.findings.map(f => ({ ...f, source: `review:${r.finder}` }))),
  ...escalations.map(e => ({ ...e, source: e.source || `escalation:${e.feature || '?'}` })),
  ...integrationFindings,
]
const integrationSummary = integration && {
  green: integration.green, tests: integration.tests.length, fixes: integration.fixes, head: integration.head,
}
if (!inputs.length) {
  return { integration: integrationSummary, review: reviewSummary, findings: [], dropped: [], unverified: [] }
}

// ---- Consolidate
phase('Consolidate')
const consolidated = await agent(consolidatePrompt(inputs), { agentType: 'orch-finding-consolidator', schema: CONSOL, label: 'consolidate' })
let groups = consolidated ? consolidated.findings : []
if (!consolidated) log('consolidator did not return; keeping every input finding separately')
// Nothing may vanish in dedup: any input no group absorbed becomes its own finding.
const absorbed = new Set(groups.flatMap(g => g.absorbed))
const orphans = inputs.map((f, i) => ({ f, i })).filter(({ i }) => !absorbed.has(i))
if (consolidated && orphans.length) log(`consolidator dropped ${orphans.length} input(s); restored as separate findings`)
groups = groups.concat(orphans.map(({ f, i }) => ({
  title: f.title, severity: f.severity, file: f.file, line: f.line, failure_scenario: f.failure_scenario,
  reqs: f.reqs || [], sources: [f.source], corroborated: false, absorbed: [i],
})))
// Recomputed here rather than trusted from the consolidator.
for (const g of groups) g.corroborated = new Set(g.sources).size >= 2
const candidates = groups.sort(byRank).map((g, n) => ({ ...g, key: `C${n + 1}` }))

// ---- Verify
phase('Verify')
const toVerify = candidates.slice(0, MAX_VERIFY)
const overflow = candidates.slice(MAX_VERIFY)
if (overflow.length) log(`verifying top ${MAX_VERIFY} of ${candidates.length}; ${overflow.length} lowest-ranked left unverified`)
const verdicts = await parallel(toVerify.map(q => () =>
  agent(verifyPrompt(q), { agentType: 'orch-finding-verifier', schema: VERDICT, label: `verify:${q.key}` })))

const confirmed = []
const dropped = []
toVerify.forEach((q, i) => {
  const v = verdicts[i]
  if (!v) {
    confirmed.push({ ...q, verified: false, verdict: 'verifier did not return', options: [] })
  } else if (!v.real) {
    dropped.push({ key: q.key, title: q.title, severity: q.severity, sources: q.sources, reason: v.reason })
  } else {
    const options = [...v.options].sort((a, b) => Number(b.recommended) - Number(a.recommended))
    confirmed.push({ ...q, severity: v.severity, verified: true, verdict: v.reason, options })
  }
})
const findings = confirmed.sort(byRank).map((q, n) => ({ id: `Q${n + 1}`, ...q }))

return {
  integration: integrationSummary,
  review: reviewSummary,
  findings,
  dropped,
  unverified: overflow.map(q => ({ key: q.key, title: q.title, severity: q.severity, file: q.file, sources: q.sources })),
}
