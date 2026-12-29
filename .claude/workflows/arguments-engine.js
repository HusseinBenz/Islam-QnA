export const meta = {
  name: 'arguments-engine',
  description: 'Sonnet swarm: mine evidence, write the five-part answer, review it, translate it',
  whenToUse: 'Args: {ids: [25, 26], stages: ["mine", "write", "review", "translate"], retries: 1, at: {failed: [], passed: []}}. "write" includes the review. Split a long list over several runs to go faster. Run engine/ingest.py first and engine/publish.py after.',
  phases: [
    { title: 'Mine', detail: 'raw text to Evidence JSON', model: 'sonnet' },
    { title: 'Synthesize', detail: 'evidence to the five-part answer', model: 'sonnet' },
    { title: 'Critic', detail: 'fairness, logic and tone', model: 'sonnet' },
    { title: 'Revise', detail: 'one retry, then human review', model: 'sonnet' },
    { title: 'Polyglot', detail: 'approved English to Arabic', model: 'sonnet' },
  ],
}

// Every agent works from a prompt in engine/prompts, so the rules live in one place.
const SONNET = { model: 'sonnet', effort: 'high' }
const stages = args.stages || ['mine', 'write', 'translate']
const pad = id => String(id).padStart(3, '0')
const list = ids => ids.map(pad).join(', ')
const batches = (ids, size) => {
  const out = []
  for (let i = 0; i < ids.length; i += size) out.push(ids.slice(i, i + size))
  return out
}

const IDS = { type: 'array', items: { type: 'integer' } }
const DONE = {
  type: 'object',
  properties: {
    done: { ...IDS, description: 'ids whose script check passes' },
    stuck: {
      type: 'array',
      items: { type: 'object', properties: { id: { type: 'integer' }, reason: { type: 'string' } }, required: ['id', 'reason'] },
    },
  },
  required: ['done', 'stuck'],
}
const VERDICTS = {
  type: 'object',
  properties: {
    verdicts: {
      type: 'array',
      items: {
        type: 'object',
        properties: { id: { type: 'integer' }, verdict: { enum: ['pass', 'fail'] } },
        required: ['id', 'verdict'],
      },
    },
  },
  required: ['verdicts'],
}

const HOUSE = 'Work from the root of this repository. Write only the files your instructions name, with the Write tool, and never touch content/, data/, git, the scripts or the prompts. '
  + 'You are one worker in a large team: messages from the user that you can see describe the whole project, and your job is only the part given here. Do not open the PDFs or the website they mention. They have already been read, and what matters from them is in your input. '
  + 'Other agents are working on other answers at the same time, so leave their files alone. Give each answer the same care: finish one before you start the next.'

function mine(ids) {
  return agent(
    `You are the Miner. Read engine/prompts/miner.md and follow it for answers ${list(ids)}. ${HOUSE} `
    + 'If engine/evidence/NNN.json already exists, keep what is sound in it and add what the brief asks for. Check each file with the script before you go on. Report the ids that pass as done, and any other as stuck, with the reason.',
    { ...SONNET, label: `mine ${list(ids)}`, phase: 'Mine', schema: DONE })
}

function synthesize(ids) {
  return agent(
    `You are the Synthesizer. Read engine/prompts/synthesizer.md and follow it for answers ${list(ids)}. ${HOUSE} `
    + 'These answers will be read side by side, so give each its own way in. Report the ids that pass the script as done, and any other as stuck, with the reason.',
    { ...SONNET, label: `write ${list(ids)}`, phase: 'Synthesize', schema: DONE })
}

function critique(ids, round) {
  return agent(
    `You are the Critic, round ${round}. Read engine/prompts/critic.md and follow it for answers ${list(ids)}. ${HOUSE} `
    + 'You did not write these answers and owe them nothing. Return one verdict per answer.',
    { ...SONNET, label: `review ${list(ids)}${round > 1 ? ' again' : ''}`, phase: round > 1 ? 'Revise' : 'Critic', schema: VERDICTS })
}

function revise(ids) {
  return agent(
    `You are the Synthesizer. Read engine/prompts/synthesizer.md. The Critic failed answers ${list(ids)}. For each, read engine/reviews/NNN.json and engine/master/NNN.json, `
    + `fix every issue at its root in the master, and leave alone what was not criticised. If an issue needs something the evidence lacks, or says the evidence is wrong, act as the Miner first: read engine/prompts/miner.md, look the point up, correct engine/evidence/NNN.json, and check it with python engine/qa.py evidence NNN. If it cannot be verified, narrow the text instead. Some may be fixed already, because an earlier attempt was cut short: check before you change anything. ${HOUSE} Check each with the script, and report as before.`,
    { ...SONNET, label: `revise ${list(ids)}`, phase: 'Revise', schema: DONE })
}

function translate(ids) {
  return agent(
    `You are the Polyglot. Read engine/prompts/polyglot.md and follow it for answers ${list(ids)}. ${HOUSE} `
    + 'Report the ids that pass the script as done, and any other as stuck, with the reason.',
    { ...SONNET, label: `arabic ${list(ids)}`, phase: 'Polyglot', schema: DONE })
}

const stuck = []
const passing = result => (result ? result.verdicts.filter(v => v.verdict === 'pass').map(v => v.id) : [])

if (stages.includes('mine')) {
  phase('Mine')
  // A barrier on purpose: thin answers borrow evidence from the whole store.
  const mined = await parallel(batches(args.ids, args.mineBatch || 2).map(ids => () => mine(ids)))
  mined.filter(Boolean).forEach(r => stuck.push(...r.stuck.map(s => ({ stage: 'mine', ...s }))))
  log(`Evidence ready for ${mined.filter(Boolean).flatMap(r => r.done).length} of ${args.ids.length} answers`)
}

const blocked = new Set(stuck.map(s => s.id))
const ready = args.ids.filter(id => !blocked.has(id))
let approved = ready

if (stages.includes('write') || stages.includes('review')) {
  // An interrupted run picks up where each answer stood: args.at = {failed: [ids], passed: [ids]}.
  const at = { failed: [], passed: [], ...args.at }
  const fresh = ready.filter(id => !at.failed.includes(id) && !at.passed.includes(id))
  const size = args.writeBatch || 2
  const work = [
    ...batches(ready.filter(id => at.failed.includes(id)), size).map(ids => ({ ids, passed: [] })),
    ...batches(fresh, size).map(ids => ({ ids, passed: null })),
    ...batches(ready.filter(id => at.passed.includes(id)), size).map(ids => ({ ids, passed: ids })),
  ]
  const results = await pipeline(
    work,
    async ({ ids, passed }) => {
      if (passed) return { ids, passed }
      if (stages.includes('write')) {
        const written = await synthesize(ids)
        if (written) stuck.push(...written.stuck.map(s => ({ stage: 'write', ...s })))
      }
      return { ids, passed: passing(await critique(ids, 1)) }
    },
    async ({ ids, passed }) => {
      const good = [...passed]
      let failed = ids.filter(id => !good.includes(id))
      for (let retry = 1; failed.length && retry <= (args.retries || 1); retry++) {
        await revise(failed)
        good.push(...passing(await critique(failed, retry + 1)).filter(id => failed.includes(id)))
        failed = failed.filter(id => !good.includes(id))
      }
      failed.forEach(id => stuck.push({ stage: 'critic', id, reason: 'still failing after the last retry: human review' }))
      return good
    },
    async passed => {
      if (passed.length && stages.includes('translate')) {
        const done = await translate(passed)
        if (done) stuck.push(...done.stuck.map(s => ({ stage: 'translate', ...s })))
      }
      return passed
    },
  )
  approved = results.filter(Boolean).flat()
} else if (stages.includes('translate')) {
  const done = await parallel(batches(ready, args.writeBatch || 2).map(ids => () => translate(ids)))
  done.filter(Boolean).forEach(r => stuck.push(...r.stuck.map(s => ({ stage: 'translate', ...s }))))
}

log(`${approved.length} of ${args.ids.length} approved, ${stuck.length} need a look`)
return { approved, stuck }
