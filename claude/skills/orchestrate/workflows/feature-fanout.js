export const meta = {
  name: 'orchestrate-fanout',
  description: 'Test-first implementation per feature in its own worktree, cheap review with fixes, wave merges into QA',
  whenToUse: 'Called by the /orchestrate skill after the user approves a plan',
  phases: [
    { title: 'Tests', detail: 'acceptance tests per feature (orch-test-author)' },
    { title: 'Implement', detail: 'test/implement loop, retried at xhigh when red (orch-feature-implementer)' },
    { title: 'Review', detail: 'single-pass review with fixes (orch-cheap-reviewer)', model: 'sonnet' },
    { title: 'Merge', detail: 'wave merge into QA, next wave prepared (orch-qa-merger)', model: 'sonnet' },
  ],
}

// args: { plan, runDir, worktreeRoot, orchPy, maxIterations?, waves?, alreadyMerged?, prepareSkipped? }
// prepareSkipped: { F<n>: reason } from the caller's own prepare-wave run.
// Caller runs `orch.py prepare-wave <runDir> <first wave>` before launch and
// passes its `worktree_root`; the merger prepares each later wave once the
// previous one is on QA.
const A = args || {}
for (const k of ['plan', 'runDir', 'worktreeRoot', 'orchPy']) {
  if (!A[k]) throw new Error(`args.${k} is required`)
}
const plan = A.plan
const RUN = A.runDir
const QA = plan.integration_branch
const WT_ROOT = A.worktreeRoot
const QA_WT = `${WT_ROOT}/qa`
const MAX_RUNS = A.maxIterations || 4
const CHECKS = (plan.checks || []).length ? plan.checks.join('\n') : '(none listed)'
const HOT = JSON.stringify(plan.hot_files || [], null, 2)
const feats = Object.fromEntries(plan.features.map(f => [f.id, f]))
const reqText = Object.fromEntries(plan.requirements.map(r => [r.id, r.text]))
const wt = f => `${WT_ROOT}/${f.id}`
const allWaves = [...new Set(plan.features.map(f => f.wave))].sort((a, b) => a - b)
const waves = A.waves ? allWaves.filter(w => A.waves.includes(w)) : allWaves

// Role presets live in agent frontmatter. Overrides here are ladder steps only:
// small features start on Sonnet; any red feature gets one retry at Opus/xhigh.
const FIRST_ATTEMPT = { S: { model: 'sonnet', effort: 'medium' }, M: {}, L: {} }
const RETRY = { model: 'opus', effort: 'xhigh' }

const SEVERITY = { type: 'string', enum: ['critical', 'high', 'medium', 'low'] }
const STRINGS = { type: 'array', items: { type: 'string' } }
const FINDING = {
  type: 'object',
  properties: {
    title: { type: 'string' },
    severity: SEVERITY,
    file: { type: 'string' },
    line: { type: 'integer' },
    failure_scenario: { type: 'string' },
    reqs: STRINGS,
    reason: { type: 'string', description: 'why this was escalated instead of fixed' },
  },
  required: ['title', 'severity', 'file', 'failure_scenario', 'reqs', 'reason'],
}
const TESTS = {
  type: 'object',
  properties: {
    tests: {
      type: 'array',
      items: {
        type: 'object',
        properties: { criterion: { type: 'string' }, file: { type: 'string' }, name: { type: 'string' } },
        required: ['criterion', 'file', 'name'],
      },
    },
    test_files: STRINGS,
    test_command: { type: 'string' },
    red: { type: 'boolean', description: 'true when at least one new test fails because its behaviour is missing' },
    red_reason: { type: 'string' },
    already_satisfied: STRINGS,
    commit: { type: 'string' },
    notes: { type: 'string' },
  },
  required: ['tests', 'test_files', 'test_command', 'red', 'commit'],
}
const IMPL = {
  type: 'object',
  properties: {
    status: { type: 'string', enum: ['green', 'red', 'blocked'] },
    test_runs: { type: 'integer' },
    head: { type: 'string' },
    summary: { type: 'string' },
    failing: STRINGS,
    test_disputes: {
      type: 'array',
      items: { type: 'object', properties: { test: { type: 'string' }, file: { type: 'string' }, reason: { type: 'string' } }, required: ['test', 'reason'] },
    },
    out_of_scope: {
      type: 'array',
      items: { type: 'object', properties: { path: { type: 'string' }, reason: { type: 'string' } }, required: ['path', 'reason'] },
    },
  },
  required: ['status', 'head', 'summary'],
}
const REVIEW = {
  type: 'object',
  properties: {
    fixed: {
      type: 'array',
      items: { type: 'object', properties: { file: { type: 'string' }, line: { type: 'integer' }, summary: { type: 'string' } }, required: ['file', 'summary'] },
    },
    escalate: { type: 'array', items: FINDING },
    tests_intact: { type: 'boolean', description: 'acceptance tests unchanged since the test commit' },
    tests_green: { type: 'boolean' },
    head: { type: 'string' },
  },
  required: ['fixed', 'escalate', 'tests_intact', 'tests_green', 'head'],
}
const MERGE = {
  type: 'object',
  properties: {
    merged: STRINGS,
    blocked: {
      type: 'array',
      items: { type: 'object', properties: { feature: { type: 'string' }, files: STRINGS, reason: { type: 'string' } }, required: ['feature', 'files', 'reason'] },
    },
    qa_green: { type: 'boolean' },
    qa_head: { type: 'string' },
    failing: STRINGS,
    prepare_output: { type: 'string', description: 'verbatim JSON printed by prepare-wave, or empty' },
  },
  required: ['merged', 'blocked', 'qa_green', 'qa_head'],
}

const trailers = f => `Req: ${f.reqs.join(', ')}\nFeature: ${f.id}`
const featureBlock = f => JSON.stringify({
  id: f.id,
  title: f.title,
  requirements: f.reqs.map(id => ({ id, text: reqText[id] })),
  tasks: f.tasks || [],
  acceptance: f.acceptance,
  owns: f.owns,
  touches_shared: f.touches_shared || [],
  test_command: f.test_command || plan.test_command,
  mode: f.mode || 'implement',
  // verify mode: where the requirement is (partly) implemented already.
  evidence: f.evidence || [],
  existing_branch: f.existing_branch || null,
  // Retry notes from the user; also what makes a resumed run re-execute this feature.
  notes: f.notes || '',
}, null, 2)

function testPrompt(f) {
  return `Write the acceptance tests for feature ${f.id} of orchestrated run ${plan.run_id}.

WT=${wt(f)}
The worktree is on branch ${f.branch}, started from ${QA}.

Feature:
${featureBlock(f)}

Final paragraph of every commit message:
${trailers(f)}`
}

function implPrompt(f, tests, prev) {
  const retry = prev
    ? `
A previous attempt ended "${prev.status}" after ${prev.test_runs ?? '?'} test runs.
Its summary: ${prev.summary}
Still failing: ${(prev.failing || []).join('; ') || 'not reported'}
Continue from the branch as it is now. Start over only if that approach is wrong.
`
    : ''
  return `Implement feature ${f.id} of orchestrated run ${plan.run_id}.

WT=${wt(f)}
Branch: ${f.branch}

Feature:
${featureBlock(f)}

Acceptance tests (read-only), committed in ${tests.commit}:
${tests.test_files.join('\n')}
Run them with: ${tests.test_command}
${tests.notes ? `Test author's notes: ${tests.notes}\n` : ''}${(tests.already_satisfied || []).length ? `Already satisfied by existing code (keep it working, do not rewrite it): ${tests.already_satisfied.join(', ')}\n` : ''}
You may run the tests at most ${MAX_RUNS} times.

Repository checks to run once the tests pass:
${CHECKS}

Hot-file rules:
${HOT}

Final paragraph of every commit message:
${trailers(f)}
${retry}`
}

function reviewPrompt(f, rec) {
  const known = [
    ...((rec.impl && rec.impl.test_disputes) || []).map(d => `- test dispute: ${d.test}: ${d.reason}`),
    ...((rec.impl && rec.impl.out_of_scope) || []).map(o => `- out of scope: ${o.path}: ${o.reason}`),
  ]
  return `Review feature ${f.id} of orchestrated run ${plan.run_id}.

WT=${wt(f)}
BASE=${QA}
TESTS_COMMIT=${rec.tests.commit}
Test files:
${rec.tests.test_files.join('\n')}
Test command: ${rec.tests.test_command}
Checks:
${CHECKS}

Feature:
${featureBlock(f)}

Already escalated by the implementer:
${known.join('\n') || '- none'}

Final paragraph of every commit message:
${trailers(f)}`
}

function mergePrompt(w, ids, nextWave) {
  const order = ids.map(id => `${id} ${feats[id].title}: ${feats[id].branch}`).join('\n')
  const prepare = nextWave === undefined
    ? 'No next wave.'
    : `Next wave: ${nextWave}. After the merges and tests, run:
cd "${QA_WT}" && python3 "${A.orchPy}" prepare-wave "${RUN}" ${nextWave}`
  return `Merge wave ${w} of orchestrated run ${plan.run_id} into ${QA}.

QA_WT=${QA_WT}

Branches, in merge order:
${order || '(none: nothing in this wave passed review)'}

Dependencies between them:
${ids.map(id => `${id}: ${(feats[id].depends_on || []).join(', ') || 'none'}`).join('\n') || 'none'}

Hot-file rules:
${HOT}

Full test command: ${plan.test_command}
Checks:
${CHECKS}

${prepare}`
}

async function writeTests(f) {
  const t = await agent(testPrompt(f), { agentType: 'orch-test-author', phase: 'Tests', label: `tests:${f.id}`, schema: TESTS })
  if (!t) return { feature: f.id, status: 'blocked', stage: 'tests', reason: 'test author did not return' }
  if (!t.red) {
    // verify mode expected this: the tests now document existing behaviour.
    if (f.mode === 'verify') return { feature: f.id, status: 'satisfied', tests: t }
    return {
      feature: f.id, status: 'blocked', stage: 'tests', tests: t,
      reason: `acceptance tests pass before implementation: ${t.red_reason || 'no reason given'}. If this already exists, re-plan it with mode "verify".`,
    }
  }
  return { feature: f.id, status: 'tests', tests: t }
}

async function implement(rec, f) {
  if (rec.status !== 'tests') return rec
  const first = FIRST_ATTEMPT[f.complexity] || {}
  let r = await agent(implPrompt(f, rec.tests, null), {
    agentType: 'orch-feature-implementer', phase: 'Implement', label: `impl:${f.id}`, schema: IMPL, ...first,
  })
  const attempts = [{ model: first.model || 'preset', effort: first.effort || 'preset', status: r ? r.status : 'died' }]
  // Blocked means a test dispute or ownership problem: more effort will not help.
  if (!r || r.status === 'red') {
    log(`${f.id}: ${r ? 'still red' : 'implementer died'}, retrying on ${RETRY.model}/${RETRY.effort}`)
    const prev = r
    r = await agent(implPrompt(f, rec.tests, prev || { status: 'died', summary: 'no result returned' }), {
      agentType: 'orch-feature-implementer', phase: 'Implement', label: `impl:${f.id}:retry`, schema: IMPL, ...RETRY,
    })
    attempts.push({ ...RETRY, status: r ? r.status : 'died' })
    if (!r && prev) r = prev
  }
  if (!r || r.status !== 'green') {
    return { ...rec, status: 'blocked', stage: 'implement', impl: r, attempts, reason: r ? `${r.status}: ${r.summary}` : 'implementer did not return' }
  }
  return { ...rec, status: 'implemented', impl: r, attempts }
}

async function review(rec, f) {
  // Satisfied on base: the branch adds only tests. Satisfied from an existing
  // branch: that branch's code is new to QA and still gets reviewed.
  if (rec.status === 'satisfied' && !f.existing_branch) return rec
  if (rec.status !== 'implemented' && rec.status !== 'satisfied') return rec
  const v = await agent(reviewPrompt(f, rec), { agentType: 'orch-cheap-reviewer', phase: 'Review', label: `review:${f.id}`, schema: REVIEW })
  if (!v) return { ...rec, status: 'reviewed', review: null, unreviewed: true }
  if (!v.tests_intact) {
    return { ...rec, status: 'blocked', stage: 'review', review: v, reason: 'acceptance tests changed after the test commit' }
  }
  if (!v.tests_green) return { ...rec, status: 'blocked', stage: 'review', review: v, reason: 'branch red after review fixes' }
  return { ...rec, status: 'reviewed', review: v }
}

function collectEscalations(rec) {
  const f = feats[rec.feature]
  const base = { source: `escalation:${f.id}`, feature: f.id, reqs: f.reqs }
  const out = []
  for (const d of rec.impl?.test_disputes || []) {
    out.push({ ...base, severity: 'medium', title: `Disputed acceptance test: ${d.test}`, file: d.file || '', failure_scenario: d.reason, reason: 'implementer disputes the test; tests are read-only for it' })
  }
  for (const o of rec.impl?.out_of_scope || []) {
    out.push({ ...base, severity: 'medium', title: `Change needed outside ${f.id} ownership: ${o.path}`, file: o.path, failure_scenario: o.reason, reason: 'outside the feature\'s owns globs' })
  }
  for (const e of rec.review?.escalate || []) out.push({ ...base, ...e, source: base.source, feature: f.id })
  if (rec.unreviewed) {
    out.push({ ...base, severity: 'medium', title: `${f.id} merged without cheap review`, file: '', failure_scenario: 'cheap reviewer did not return', reason: 'review agent failed' })
  }
  return out
}

function compact(rec) {
  return {
    feature: rec.feature,
    status: rec.status,
    stage: rec.stage,
    reason: rec.reason,
    tests: rec.tests && { count: rec.tests.tests.length, commit: rec.tests.commit, already_satisfied: rec.tests.already_satisfied || [] },
    impl: rec.impl && { status: rec.impl.status, head: rec.impl.head, test_runs: rec.impl.test_runs, summary: rec.impl.summary },
    attempts: rec.attempts,
    review: rec.review && { fixed: rec.review.fixed.length, escalated: rec.review.escalate.length, head: rec.review.head },
  }
}

const merged = new Set(A.alreadyMerged || [])
// Features prepare-wave could not set up (existing work conflicting with QA, ...).
const prepSkipped = new Map(Object.entries(A.prepareSkipped || {}))
const escalations = []
const blocked = []
const report = []
let stopped = null

for (const w of waves) {
  const ready = []
  const skipped = []
  for (const f of plan.features.filter(x => x.wave === w)) {
    const missing = (f.depends_on || []).filter(d => !merged.has(d))
    if (missing.length) skipped.push({ feature: f.id, stage: 'dependencies', reason: `not merged: ${missing.join(', ')}` })
    else if (prepSkipped.has(f.id)) skipped.push({ feature: f.id, stage: 'prepare', reason: prepSkipped.get(f.id) })
    else ready.push(f)
  }
  if (skipped.length) log(`wave ${w}: skipping ${skipped.map(s => `${s.feature} (${s.stage})`).join(', ')}`)
  log(`wave ${w}: ${ready.map(f => f.id).join(', ') || 'nothing ready'}`)
  blocked.push(...skipped)

  const results = await pipeline(ready, writeTests, implement, review)
  const recs = results.map((r, i) => r || { feature: ready[i].id, status: 'blocked', stage: 'pipeline', reason: 'a stage threw' })
  for (const r of recs) {
    escalations.push(...collectEscalations(r))
    if (r.status === 'blocked') blocked.push({ feature: r.feature, stage: r.stage, reason: r.reason })
  }

  const green = plan.merge_order.filter(id => recs.some(r => r.feature === id && (r.status === 'reviewed' || r.status === 'satisfied')))
  const nextWave = allWaves.find(x => x > w)
  const entry = { wave: w, features: recs.map(compact), skipped }
  report.push(entry)
  if (!green.length && nextWave === undefined) continue

  const m = await agent(mergePrompt(w, green, nextWave), { agentType: 'orch-qa-merger', phase: 'Merge', label: `merge:wave-${w}`, schema: MERGE })
  if (!m) {
    stopped = { wave: w, reason: 'merger did not return; QA state unknown, inspect it before resuming' }
    break
  }
  m.merged.forEach(id => merged.add(id))
  for (const b of m.blocked) blocked.push({ feature: b.feature, stage: 'merge', reason: `conflict in ${b.files.join(', ')}: ${b.reason}` })
  let prepared = null
  try { prepared = m.prepare_output ? JSON.parse(m.prepare_output) : null } catch (e) { prepared = { unparsed: m.prepare_output } }
  if (nextWave !== undefined && !(prepared && prepared.prepared)) log(`wave ${nextWave} preparation output unreadable; its features may fail to start`)
  for (const s of (prepared && prepared.skipped) || []) prepSkipped.set(s.feature, s.reason)
  entry.merge = { merged: m.merged, blocked: m.blocked, qa_green: m.qa_green, qa_head: m.qa_head, failing: m.failing || [], prepared }
  if (!m.qa_green) {
    stopped = { wave: w, reason: `${QA} red after merging wave ${w}`, failing: m.failing || [] }
    break
  }
}

return {
  run_id: plan.run_id,
  merged: plan.merge_order.filter(id => merged.has(id)),
  blocked,
  stopped,
  escalations,
  waves: report,
}
