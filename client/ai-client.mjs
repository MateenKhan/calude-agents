#!/usr/bin/env node
// Node client worker — runs on ANY machine (Windows/macOS/Linux), no tmux, no python.
//
//   node ai-client.mjs            (or on Windows:  ai / ai.cmd)
//   WORKER_CONCURRENCY=3 ai       (pin the agent count)
//   WORKER_SELFTEST=1 ai selftest (preflight check)
//
// Runs a RESOURCE-GOVERNED local fleet: N agents in parallel, each in its own git
// WORKTREE, each claiming + fixing one task headlessly via `claude -p`, then
// committing + pushing `worker/<id>/<task>` for central to gate & merge. Ships a
// live log + heartbeat per agent; obeys kill from the relay.
//
// Concurrency auto-scales to min(cores-1, RAM/2.5GB); override with WORKER_CONCURRENCY.
// Config is baked in (private repo); every value is env-overridable.
import { spawn, spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { existsSync, mkdirSync } from 'node:fs';
import os from 'node:os';

const REPO = process.env.ORCH_REPO || dirname(fileURLToPath(import.meta.url));
const API = (process.env.ORCH_API_URL || 'http://YOUR_CENTRAL_HOST:8790').replace(/\/$/, '');
const TOKEN = process.env.ORCH_API_TOKEN || '';
const WORKER_ID = process.env.WORKER_ID || 'w2';
const AGENT_BASE = process.env.WORKER_AGENT || 'node';        // agent ids: node1, node2, …
const REMOTE = process.env.ORCH_REMOTE || 'origin';
const POLL_MS = (parseInt(process.env.POLL_SECONDS || '15', 10)) * 1000;
const CLAUDE = process.env.CLAUDE_BIN || 'claude';
// Workers run Sonnet/Haiku ONLY — the single Opus stays the brain. Coerce any Opus
// (or empty/unknown) task.model down to Sonnet; keep Haiku when the brain assigns it.
const SONNET = 'claude-sonnet-5';
const HAIKU = 'claude-haiku-4-5-20251001';
// Safety net ONLY: trust the brain's per-task model (assigned at task creation),
// just never let a worker run Opus. Empty -> Sonnet (shouldn't happen).
function sanitizeWorkerModel(m) { return m ? (/opus/i.test(m) ? SONNET : m) : SONNET; }
const TASK_TIMEOUT_MS = (parseInt(process.env.WORKER_TASK_TIMEOUT || '5400', 10)) * 1000;
const MIN_FREE_MB = parseInt(process.env.WORKER_MIN_FREE_MB || '1500', 10); // don't claim below this
const WT_DIR = join(REPO, '.aiworktrees');
const IS_WIN = process.platform === 'win32';

// ── FINDER (backfill) — when the fix queue runs dry, idle slots hunt for NEW bugs
// by CODE ANALYSIS (read source + reason about pure functions), then file them via
// the central API (deduped server-side). Fixing is always prioritized; finders only
// run when `claim fix` returns nothing. Cap how many slots may find at once.
const FINDER_ENABLED = (process.env.WORKER_FINDER || '1') !== '0';
const FINDER_MAX_FINDINGS = parseInt(process.env.WORKER_FINDER_MAX_FINDINGS || '5', 10);
// Distinct subsystems — each sweep gets one focus so parallel finders don't collide.
const FINDER_FOCUS = [
  { key: 'geometry-hittest', desc: 'geometry hit-testing: src/components/canvas/geometry/intersections.ts (marquee/lasso/fence getAbsolutePoints, findSnapPoint) and src/components/canvas/utils/boundingBox.ts (getRotatedPoints/getAABB). Look for CIRCLE/ELLIPSE (x,y) treated as CENTER instead of bbox top-left corner, and rotation pivoted about the anchor instead of the bbox center (the renderer SingleShape/ShapeMesh pivots about bbox center).' },
  { key: 'cam-gcode', desc: 'CAM g-code: src/services/gcodeService.ts and gcodeWorkerEngine.ts. Look for CIRCLE/ELLIPSE toolpath centered at (x,y) not (x+r,y+r), getTransformation rotation pivot missing shape types (PATH/TEXT/POLYLINE), G-word classification (startsWith swallowing G17/G21), and feed/jog/tool-diameter/depth handling.' },
  { key: 'snapping', desc: 'snapping: src/components/canvas/geometry/intersections.ts findSnapPoint, rectangleSnapping.ts, measureSnapping.ts. Look for group child offset dropped, rotation ignored, or the grid-snap gate always-on.' },
  { key: 'svg-export-import', desc: 'SVG export/import: src/utils/index.ts shapesToSvg and src/utils/svgParser.ts. Look for rotation pivot (TEXT baseline / PATH), fill/stroke opacity, primitive round-trip degrading to PATH, and color alpha loss.' },
  { key: 'offset-boolean', desc: 'shape offset & booleans: src/components/canvas/helpers/shapeOffset.ts and manifoldUtils.ts. Look for closed-loop seam edge skipped (loop stops at points.length-1), circle offset not concentric, and origin-centered vs top-left-anchor mesh mismatch.' },
  { key: 'history-clone', desc: 'history/undo & clone: src/hooks/canvas/useHistory.ts and useShapeManagement.ts / useShapeOperations.ts. Look for updateShape/nudge/recolor not calling saveToHistory, undo-after-duplicate restoring a stale snapshot, and clone referencing an undefined symbol.' },
];
let finderFocusIdx = 0;

const H = { 'X-Orch-Token': TOKEN, 'Content-Type': 'application/json' };
const log = (...a) => console.log(`[${new Date().toISOString().slice(11, 19)}]`, ...a);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function resolveConcurrency() {
  const env = parseInt(process.env.WORKER_CONCURRENCY || '', 10);
  if (env > 0) return env;
  const cores = Math.max(1, (os.cpus()?.length || 2) - 1);
  const byRam = Math.max(1, Math.floor(os.totalmem() / (2.5 * 1024 ** 3)));  // ~2.5GB/agent
  return Math.max(1, Math.min(cores, byRam));
}
const CONCURRENCY = resolveConcurrency();
// Depends on CONCURRENCY, so it must be declared AFTER it (no temporal-dead-zone).
const FINDER_MAX = parseInt(process.env.WORKER_FINDER_MAX || String(Math.max(1, Math.floor(CONCURRENCY / 3))), 10);

async function api(method, path, body) {
  try {
    const res = await fetch(API + path, { method, headers: H, body: body ? JSON.stringify(body) : undefined });
    const txt = await res.text();
    return { status: res.status, data: txt ? JSON.parse(txt) : null };
  } catch (e) { return { status: 0, data: { error: String(e) } }; }
}
function git(args, cwd = REPO) {
  return spawnSync('git', args, { cwd, encoding: 'utf8' });
}
function freeMB() { return Math.round(os.freemem() / (1024 * 1024)); }

// ── Claude usage-limit backoff ────────────────────────────────────────────────
// When `claude -p` reports the usage/rate limit, we DON'T burn the task (it gets
// requeued) — we pause claiming/finding for a while, then auto-resume. When the
// limit window resets, work continues on its own; nothing needs restarting.
const LIMIT_BACKOFF_MS = Math.max(1, parseInt(process.env.WORKER_LIMIT_BACKOFF_MIN || '20', 10)) * 60_000;
let pausedUntil = 0;
function detectClaudeLimit(buf) {
  if (!buf) return false;
  // Deliberately specific — bare "429"/"rate limit" can appear in a task's own
  // content and must NOT falsely trip the backoff.
  return /usage limit reached|your limit will reset|rate_limit_error|overloaded_error|429 too many requests|quota exceeded|insufficient credit/i.test(buf);
}
function noteLimit(where) {
  pausedUntil = Date.now() + LIMIT_BACKOFF_MS;
  const at = new Date(pausedUntil).toISOString().slice(11, 19);
  log(`⏸ Claude usage limit hit (${where}) — pausing ${Math.round(LIMIT_BACKOFF_MS / 60000)}min; auto-resume ~${at} UTC. In-flight agents finish; no new work claimed until then.`);
}
function isPaused() { return Date.now() < pausedUntil; }

// ── worktrees: one isolated checkout per agent slot ───────────────────────────
function ensureWorktree(slot, { deps = true } = {}) {
  if (!existsSync(WT_DIR)) mkdirSync(WT_DIR, { recursive: true });
  if (!existsSync(join(slot.wt, '.git'))) {
    git(['worktree', 'add', '-f', '--detach', slot.wt, `${REMOTE}/vps-dev`]);
  }
  // Best-effort deps so the agent can self-verify (central still gates regardless).
  // Pure code-analysis FINDERS pass deps:false — they only read source, so they skip
  // the slow per-worktree pnpm install and spin up fast.
  if (deps && !existsSync(join(slot.wt, 'node_modules'))) {
    log(`[${slot.id}] pnpm install in worktree (first time, cached after)…`);
    const p = spawnSync('pnpm', ['install', '--prefer-offline'], { cwd: slot.wt, encoding: 'utf8', shell: IS_WIN });
    if (p.status !== 0) log(`[${slot.id}] pnpm install skipped/failed — agent relies on central's gate for build.`);
  }
}

// ── control commands (kill targets a specific agent) ──────────────────────────
async function pollCommands(slots) {
  const { status, data } = await api('GET', `/workers/${WORKER_ID}/commands/pending`);
  if (status !== 200 || !data?.commands?.length) return;
  for (const cmd of data.commands) {
    let result = '', st = 'done';
    const target = String(cmd.payload?.agent || '').replace(`${WORKER_ID}:`, '');
    const slot = slots.find((s) => s.id === target);
    try {
      if (cmd.kind === 'kill') {
        if (slot?.child) { slot.child.kill('SIGTERM'); result = `killed ${slot.id}`; }
        else result = `agent ${target} is not running here`;
      } else if (cmd.kind === 'chat') {
        st = 'error';
        result = 'the Node worker runs agents non-interactively — chat mid-run isn\'t supported. Use Kill, or read the live log.';
      } else if (cmd.kind === 'pause' || cmd.kind === 'resume') {
        st = 'error'; result = `${cmd.kind} not supported on the Node worker; use Kill.`;
      } else if (cmd.kind === 'spin') {
        result = `fix pool is ${CONCURRENCY} agents (auto-scaled; set WORKER_CONCURRENCY + restart). ` +
                 `To spin FINDER agents that fill the queue, run \`ai finder ${cmd.payload?.count || FINDER_MAX}\` on the client.`;
      } else { st = 'error'; result = `unknown command ${cmd.kind}`; }
    } catch (e) { st = 'error'; result = String(e); }
    await api('POST', `/workers/commands/${cmd.id}/result`, { status: st, result });
  }
}

// ── run one task in a slot's worktree ─────────────────────────────────────────
function buildPrompt(task) {
  return [
    `You are an autonomous fixer in this git worktree (task ${task.id}). Make a SURGICAL,`,
    `correct fix. Central runs the full verification gate (typecheck + build + review) after`,
    `you finish, so focus on a correct minimal change; run a quick check if node_modules is`,
    `present. Do NOT commit or push — the worker does that. Stop when the fix is complete.`,
    ``, `TASK ${task.id}: ${task.title || ''}`, ``, task.detail || '(no detail provided)',
  ].join('\n');
}
async function shipStatus(slot, task, startTs, extra = '') {
  const mins = Math.floor((Date.now() - startTs) / 60000);
  const header =
    `════ LIVE STATUS · ${WORKER_ID}:${slot.id} · task ${task.id} ════\n` +
    `elapsed: ${mins} min · host: ${os.hostname()} (${process.platform}) · free ${freeMB()}MB ${extra}\n` +
    `── recent activity (tail) ──\n`;
  await api('POST', `/logs/${task.id}-${WORKER_ID}-${slot.id}.commands.log`, { content: header + slot.buf.slice(-380_000) });
  await api('PATCH', `/tasks/${task.id}`, { agent: `${WORKER_ID}:${slot.id}`, worker_step: `running ${mins}min` });
}

async function runInSlot(slot, task) {
  const tid = task.id, base = task.base || 'vps-dev';
  await api('PATCH', `/tasks/${tid}`,
    { status: 'in_progress', agent: `${WORKER_ID}:${slot.id}`, machine: WORKER_ID, assigned_ts: Date.now() / 1000 });
  // fresh base + a task branch in this worktree
  git(['fetch', REMOTE, '--quiet'], slot.wt);
  git(['checkout', '-f', '--detach', `${REMOTE}/${base}`], slot.wt);
  git(['reset', '--hard', `${REMOTE}/${base}`], slot.wt);
  git(['clean', '-fd'], slot.wt);
  const br = git(['checkout', '-B', `ai/${WORKER_ID}/${tid}`, `${REMOTE}/${base}`], slot.wt);
  if (br.status !== 0) return { status: 'abandoned', note: `git branch failed: ${(br.stderr || '').slice(-160)}` };

  slot.buf = '';
  const startTs = Date.now();
  // Sonnet/Haiku only (never Opus); model + effort come off the task (brain-assigned).
  const workerModel = sanitizeWorkerModel(task.model);
  const effortArgs = task.effort ? ['--effort', task.effort] : [];
  const child = spawn(CLAUDE, ['-p', '--dangerously-skip-permissions', '--model', workerModel, ...effortArgs], { cwd: slot.wt, shell: IS_WIN });
  slot.child = child;
  child.stdin.write(buildPrompt(task)); child.stdin.end();
  child.stdout.on('data', (d) => { slot.buf += d.toString(); });
  child.stderr.on('data', (d) => { slot.buf += d.toString(); });
  const beat = setInterval(() => shipStatus(slot, task, startTs), 15_000);
  const killer = setTimeout(() => { try { child.kill('SIGTERM'); } catch {} }, TASK_TIMEOUT_MS);

  const code = await new Promise((resolve) => child.on('exit', resolve));
  clearInterval(beat); clearTimeout(killer); slot.child = null;
  await shipStatus(slot, task, startTs, `· exited ${code}`);
  // Claude usage limit → don't burn the task; signal the loop to requeue + pause.
  if (detectClaudeLimit(slot.buf)) return { status: 'limit', note: 'Claude usage limit' };
  if (code !== 0) return { status: 'abandoned', note: `claude exited ${code}` };

  git(['add', '-A'], slot.wt);
  git(['commit', '-m', `[${WORKER_ID}:${slot.id}] ${tid} ${(task.title || '').slice(0, 55)}`], slot.wt);
  const pushBr = `worker/${WORKER_ID}/${tid}`;
  const p = git(['push', REMOTE, `HEAD:refs/heads/${pushBr}`, '-f'], slot.wt);
  if (p.status !== 0) return { status: 'review', branch: null, note: `push failed: ${(p.stderr || '').slice(-160)}` };
  return { status: 'review', branch: pushBr, note: 'pushed for central gate' };
}

// ── FINDER: code-analysis discovery that refills the fix queue ────────────────
function buildFinderPrompt(focus) {
  return [
    `You are a CODE-ANALYSIS bug finder for "Open CNC Forge" (React + TypeScript + Three.js CAD/CAM).`,
    `You do NOT run or drive the app, you do NOT start a dev server, and you do NOT fix product code.`,
    `You READ the real source in this checkout, find CONFIRMED logic bugs by reasoning about pure`,
    `functions, and output them as ready-to-file task specs. Load the \`cnc-forge-cad\` skill first.`,
    ``,
    `CONVENTIONS THAT ARE CORRECT — do NOT report these as bugs:`,
    `  • CIRCLE/ELLIPSE shape.x,shape.y is the bounding-box TOP-LEFT corner; the visual center is (x+radius, y+ry).`,
    `  • design-Y is inverted (Three-Y = -shape.y).`,
    `A real bug is code that VIOLATES a convention INCONSISTENTLY vs the renderer or other paths`,
    `(e.g. treats circle x,y as center in one path but corner elsewhere; rotates about the wrong pivot;`,
    `drops the closing edge of a closed loop; ignores rotation/group-offset that siblings honor).`,
    ``,
    `FOCUS THIS SWEEP: ${focus.desc}`,
    ``,
    `METHOD: read the named files; trace the arithmetic by hand for a concrete input. If node_modules`,
    `exists you MAY confirm with \`npx tsx\` import-eval of the on-disk module from the repo root, but a`,
    `careful hand-trace is acceptable for a candidate. Report ONLY bugs backed by a specific file:line`,
    `and an arithmetic/logic trace that shows the wrong output. No speculation, no style nits.`,
    ``,
    `OUTPUT: finish your response with ONE fenced \`\`\`json block — an array of AT MOST ${FINDER_MAX_FINDINGS}`,
    `findings — and NOTHING after it. Each finding is an object with "title" and "detail". The detail MUST`,
    `contain ALL of these labelled sections (a fixer starts from zero context):`,
    `  STEPS TO REPRODUCE (numbered click-by-click OR an import-eval repro), WHAT SHOULD HAPPEN,`,
    `  WHAT ACTUALLY HAPPENS (with the traced wrong value), FILES TO OPEN (src/ paths + line hints),`,
    `  LIKELY CAUSE (function/line + why), HOW TO VERIFY THE FIX (exact assertion + a teeth check that`,
    `  fails on the current build; pnpm typecheck + build pass), CONSTRAINTS (pnpm only; test on 5173,`,
    `  never 8443; surgical additive change).`,
    `If you find NO real bug in this focus area, output exactly: \`\`\`json\\n[]\\n\`\`\``,
  ].join('\n');
}

function parseFindings(buf) {
  if (!buf) return [];
  let text = buf;
  const fences = [...buf.matchAll(/```(?:json)?\s*([\s\S]*?)```/g)];
  if (fences.length) text = fences[fences.length - 1][1];   // last fenced block
  const s = text.indexOf('['), e = text.lastIndexOf(']');
  if (s === -1 || e === -1 || e < s) return [];
  try { const a = JSON.parse(text.slice(s, e + 1)); return Array.isArray(a) ? a : []; }
  catch { return []; }
}

function validFinding(f) {
  const title = String(f?.title || '').trim();
  const detail = String(f?.detail || '').trim();
  return title.length > 8 && detail.length >= 300 &&
    /STEPS TO REPRODUCE/i.test(detail) && /HOW TO VERIFY/i.test(detail) &&
    /FILES TO OPEN/i.test(detail);
}

async function shipFinderStatus(slot, focus, startTs, extra = '') {
  const mins = Math.floor((Date.now() - startTs) / 60000);
  const header =
    `════ FINDER · ${WORKER_ID}:${slot.id} · focus ${focus.key} ════\n` +
    `elapsed: ${mins} min · host: ${os.hostname()} · free ${freeMB()}MB ${extra}\n` +
    `── recent activity (tail) ──\n`;
  await api('POST', `/logs/finder-${WORKER_ID}-${slot.id}.commands.log`, { content: header + slot.buf.slice(-380_000) });
}

async function runFinder(slot, focus) {
  slot.mode = 'find'; slot.buf = '';
  // Read-only sweep on a fresh vps-dev checkout (no branch, nothing pushed).
  git(['fetch', REMOTE, '--quiet'], slot.wt);
  git(['checkout', '-f', '--detach', `${REMOTE}/vps-dev`], slot.wt);
  git(['reset', '--hard', `${REMOTE}/vps-dev`], slot.wt);
  git(['clean', '-fd'], slot.wt);

  const startTs = Date.now();
  // Finder = Haiku (cheap) at high effort — files unverified candidates for the brain.
  const child = spawn(CLAUDE, ['-p', '--dangerously-skip-permissions', '--model', HAIKU, '--effort', 'high'], { cwd: slot.wt, shell: IS_WIN });
  slot.child = child;
  child.stdin.write(buildFinderPrompt(focus)); child.stdin.end();
  child.stdout.on('data', (d) => { slot.buf += d.toString(); });
  child.stderr.on('data', (d) => { slot.buf += d.toString(); });
  const beat = setInterval(() => shipFinderStatus(slot, focus, startTs), 15_000);
  const killer = setTimeout(() => { try { child.kill('SIGTERM'); } catch {} }, TASK_TIMEOUT_MS);

  const code = await new Promise((resolve) => child.on('exit', resolve));
  clearInterval(beat); clearTimeout(killer); slot.child = null;

  // Claude usage limit → pause and try again after the window resets.
  if (detectClaudeLimit(slot.buf)) { noteLimit(`finder ${slot.id}`); slot.mode = null; return 0; }

  // Parse findings and file each via the central API (deduped server-side).
  const findings = parseFindings(slot.buf);
  let filed = 0, dup = 0, bad = 0;
  for (const f of findings.slice(0, FINDER_MAX_FINDINGS)) {
    if (!validFinding(f)) { bad++; continue; }
    const detail = String(f.detail).trim() +
      `\n\n(filed by ${WORKER_ID} code-analysis finder · focus: ${focus.key})`;
    const { status, data } = await api('POST', '/tasks',
      { kind: 'fix', title: String(f.title).trim(), detail, base: 'vps-dev', priority: 0 });
    if (status === 201) filed++;
    else if (status === 200 && data?.deduped) dup++;
    else bad++;
  }
  await shipFinderStatus(slot, focus, startTs, `· done: filed ${filed}, dup ${dup}, rejected ${bad}, exit ${code}`);
  log(`finder ${slot.id} [${focus.key}] -> filed ${filed}, dup ${dup}, rejected ${bad} (parsed ${findings.length})`);
  slot.mode = null;
  return filed;
}

// ── FINDER POOL mode: `ai finder [N]` — spin N finder agents ON DEMAND to fill
// the central task DB, regardless of whether the fix queue is empty. Runs until
// you Ctrl+C, or until WORKER_FINDER_TARGET queued fix-tasks exist. ───────────────
async function finderMain() {
  if (git(['rev-parse', '--is-inside-work-tree']).status !== 0) {
    console.error(`[finder] ${REPO} is not a git repo.`); process.exit(1);
  }
  const count = Math.max(1, parseInt(process.argv[3] || process.env.WORKER_FINDER_COUNT || String(FINDER_MAX), 10));
  const target = parseInt(process.env.WORKER_FINDER_TARGET || '0', 10);  // 0 = run forever
  const slots = Array.from({ length: count }, (_, i) => ({
    id: `finder${i + 1}`, wt: join(WT_DIR, `finder-${i + 1}`), busy: false, child: null, buf: '', mode: 'find',
  }));
  log(`FINDER pool ${WORKER_ID} on ${os.hostname()}: ${count} finder agents` +
      `${target ? ` until ${target} queued fix-tasks` : ' (until Ctrl+C)'}; filing to ${API}`);
  git(['fetch', REMOTE, '--quiet']);
  for (const s of slots) ensureWorktree(s, { deps: false });   // read-only sweeps — no pnpm

  let totalFiled = 0;
  for (;;) {
    await pollCommands(slots);
    // Paused for the Claude usage limit? Let in-flight finders finish; start no new sweeps.
    if (isPaused()) { await sleep(Math.min(60_000, POLL_MS * 2)); continue; }
    if (target > 0 && !slots.some((s) => s.busy)) {
      const { data } = await api('GET', '/tasks?status=queued&kind=fix&limit=1000');
      const q = Array.isArray(data) ? data.length : (data?.tasks?.length || 0);
      if (q >= target) { log(`reached ${q} queued fix-tasks >= target ${target}; filed ~${totalFiled} this run. Done.`); process.exit(0); }
    }
    const free = slots.filter((s) => !s.busy);
    if (free.length && freeMB() >= MIN_FREE_MB) {
      const slot = free[0];
      const focus = FINDER_FOCUS[finderFocusIdx++ % FINDER_FOCUS.length];
      slot.busy = true;
      log(`${slot.id} FINDING [${focus.key}] (${slots.filter((s) => s.busy).length}/${count} active)`);
      runFinder(slot, focus)
        .catch((e) => log(`finder ${slot.id} error: ${e}`))
        .then((n) => { if (typeof n === 'number') totalFiled += n; slot.busy = false; });
      continue;
    }
    await sleep(slots.some((s) => s.busy) ? Math.max(2000, POLL_MS / 3) : POLL_MS);
  }
}

// ── preflight ─────────────────────────────────────────────────────────────────
async function selftest() {
  const isRepo = git(['rev-parse', '--is-inside-work-tree']).status === 0;
  const cv = spawnSync(CLAUDE, ['--version'], { encoding: 'utf8', shell: IS_WIN });
  const gv = spawnSync('git', ['--version'], { encoding: 'utf8' });
  const reach = await api('GET', '/tasks?limit=1');
  console.log('── ai-client self-test ──');
  console.log(`  repo:`, isRepo ? 'OK' : 'NOT A GIT REPO');
  console.log('  git:', gv.status === 0 ? gv.stdout.trim() : 'NOT FOUND');
  console.log('  claude CLI:', cv.status === 0 ? cv.stdout.trim() : 'NOT RUNNABLE (install + `claude` to log in)');
  console.log(`  central API:`, reach.status === 200 ? 'reachable + authorized' : `unreachable/denied (${reach.status})`);
  console.log(`  cores: ${os.cpus()?.length}, RAM: ${Math.round(os.totalmem() / 1e9)}GB free ${freeMB()}MB -> concurrency ${CONCURRENCY}`);
  const ok = isRepo && gv.status === 0 && cv.status === 0 && reach.status === 200;
  console.log(ok ? '\n✅ ready — run without WORKER_SELFTEST to start.' : '\n❌ fix the NOT-OK items, then retry.');
  process.exit(ok ? 0 : 1);
}

// ── main loop ─────────────────────────────────────────────────────────────────
async function main() {
  if (process.env.WORKER_SELFTEST) return selftest();
  if (git(['rev-parse', '--is-inside-work-tree']).status !== 0) {
    console.error(`[worker] ${REPO} is not a git repo.`); process.exit(1);
  }
  const slots = Array.from({ length: CONCURRENCY }, (_, i) => ({
    id: `${AGENT_BASE}${i + 1}`, wt: join(WT_DIR, `agent-${i + 1}`), busy: false, child: null, buf: '', mode: null,
  }));
  const busyCount = () => slots.filter((s) => s.busy).length;
  const finderCount = () => slots.filter((s) => s.busy && s.mode === 'find').length;
  log(`Node fleet ${WORKER_ID} on ${os.hostname()} (${process.platform}); ${CONCURRENCY} agents` +
      `${FINDER_ENABLED ? ` (+ up to ${FINDER_MAX} finders when fix queue is dry)` : ''}; polling ${API}`);
  git(['fetch', REMOTE, '--quiet']);
  for (const s of slots) ensureWorktree(s);   // set up worktrees (once)

  for (;;) {
    await pollCommands(slots);
    // Paused for the Claude usage limit? Let in-flight agents finish; claim nothing new.
    if (isPaused()) { await sleep(Math.min(60_000, POLL_MS * 2)); continue; }
    const free = slots.filter((s) => !s.busy);
    // Resource gate: only claim more when there's headroom on THIS box.
    if (free.length && freeMB() >= MIN_FREE_MB) {
      const { status, data: task } = await api('POST', '/tasks/claim', { kind: 'fix', agent: WORKER_ID });
      if (status === 200 && task) {
        const slot = free[0];
        slot.busy = true; slot.mode = 'fix';
        log(`claimed ${task.id} -> ${slot.id} (${busyCount()}/${CONCURRENCY} busy)`);
        runInSlot(slot, task)
          .catch((e) => ({ status: 'abandoned', note: `worker error: ${e}` }))
          .then(async (res) => {
            if (res.status === 'limit') {
              // Requeue the task (don't count it as failed) and pause the fleet.
              await api('PATCH', `/tasks/${task.id}`, { status: 'queued', agent: null });
              noteLimit(`task ${task.id}`);
              log(`${task.id} -> requeued (Claude limit)`);
            } else {
              await api('POST', `/tasks/${task.id}/complete`, { status: res.status, branch: res.branch || null, notes: res.note });
              log(`${task.id} -> ${res.status}${res.branch ? ` (${res.branch})` : ''}`);
            }
            slot.busy = false; slot.mode = null;
          });
        continue;  // immediately try to fill remaining capacity
      }
      // No fix work available → put idle capacity to FINDING (refill the queue).
      if (FINDER_ENABLED && finderCount() < FINDER_MAX) {
        const slot = free[0];
        const focus = FINDER_FOCUS[finderFocusIdx++ % FINDER_FOCUS.length];
        slot.busy = true; slot.mode = 'find';
        log(`no fix work — ${slot.id} FINDING [${focus.key}] (${finderCount()}/${FINDER_MAX} finders)`);
        runFinder(slot, focus)
          .catch((e) => log(`finder ${slot.id} error: ${e}`))
          .then(() => { slot.busy = false; slot.mode = null; });
        continue;
      }
    }
    await sleep(slots.some((s) => s.busy) ? Math.max(2000, POLL_MS / 3) : POLL_MS);
  }
}
// ── entry dispatch ────────────────────────────────────────────────────────────
const CMD = (process.argv[2] || '').toLowerCase();
if (CMD === 'finder' || CMD === 'find') {
  finderMain().catch((e) => { console.error(e); process.exit(1); });
} else {
  main().catch((e) => { console.error(e); process.exit(1); });
}
