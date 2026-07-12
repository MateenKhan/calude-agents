import React from 'react';
import { createPortal } from 'react-dom';

/**
 * AEO: Remote orchestrator task-queue viewer (route `/remote`).
 *
 * Read-only dashboard over the central task API. Data comes through the Vite
 * dev-server proxy at `/orch-api` (see vite.config.ts) which injects the
 * X-Orch-Token header server-side — the browser never sees the secret.
 */

type TaskStatus = 'queued' | 'in_progress' | 'review' | 'done' | 'failed' | 'abandoned';
type TaskKind = 'fix' | 'discover' | 'feature';

// Distinct glyph per kind — feature (design brief) is visually separated from
// bug-fix and discovery so a feature never reads as a plain bug.
const KIND_ICON: Record<string, string> = { fix: '🐛', discover: '🔍', feature: '🧩' };

interface OrchTask {
  id: string;
  kind: TaskKind;
  title: string;
  detail: string;
  base: string;
  priority: number;
  status: TaskStatus;
  agent: string | null;
  reopens: number;
  dispatch_attempts: number;
  stuck_ticks: number;
  created_ts: number;
  updated_ts: number;
  deadline_ts: number;
  machine: string | null;
  model: string | null;
  assigned_ts?: number | null;
  log_path?: string | null;
  parent_id?: string | null;
  resolution?: string | null;
  substatus?: string | null;
  summary?: string | null;
  effort?: string | null;
}

const STATUSES: TaskStatus[] = ['queued', 'in_progress', 'review', 'done', 'failed', 'abandoned'];
const KINDS: TaskKind[] = ['fix', 'discover', 'feature'];
const REFRESH_MS = 15000;

// ── URL state (deep-link + reload survival) ─────────────────────────────────
// The /remote view lives in the query string so reload keeps your place and
// links work: ?tab=logs&log=<name> · ?tab=agents · ?chat=1&task=<id>
const TABS = ['tasks', 'agents', 'logs', 'settings'] as const;
type RemoteTab = typeof TABS[number];
function readUrlState() {
  if (typeof window === 'undefined') return {} as any;
  const p = new URLSearchParams(window.location.search);
  const tab = p.get('tab');
  return {
    tab: (TABS as readonly string[]).includes(tab || '') ? (tab as RemoteTab) : 'tasks',
    task: p.get('task'),
    log: p.get('log'),
    chat: p.get('chat') === '1',
  };
}
function writeUrlState(s: { tab: RemoteTab; chat: boolean; task: string | null; log: string | null }) {
  if (typeof window === 'undefined') return;
  const p = new URLSearchParams(window.location.search);
  s.tab === 'tasks' ? p.delete('tab') : p.set('tab', s.tab);
  s.chat ? p.set('chat', '1') : p.delete('chat');
  s.task ? p.set('task', s.task) : p.delete('task');
  (s.tab === 'logs' && s.log) ? p.set('log', s.log) : p.delete('log');
  const qs = p.toString();
  const url = window.location.pathname + (qs ? '?' + qs : '');
  if (url !== window.location.pathname + window.location.search) window.history.replaceState(null, '', url);
}

// Small copy-to-clipboard button. Copies `value`, shows a ✓ tick for ~1.2s.
// Handy on mobile: tap to grab a task id / log name, then paste into the chat.
const CopyBtn: React.FC<{ value: string; title?: string; className?: string }> = ({ value, title, className }) => {
  const [done, setDone] = React.useState(false);
  const copy = React.useCallback(async (e: React.MouseEvent) => {
    e.stopPropagation();
    e.preventDefault();
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(value);
      } else {
        // Fallback for non-secure contexts (some mobile in-app browsers).
        const ta = document.createElement('textarea');
        ta.value = value; ta.style.position = 'fixed'; ta.style.opacity = '0';
        document.body.appendChild(ta); ta.focus(); ta.select();
        document.execCommand('copy'); document.body.removeChild(ta);
      }
      setDone(true);
      window.setTimeout(() => setDone(false), 1200);
    } catch { /* clipboard blocked; ignore */ }
  }, [value]);
  return (
    <button
      type="button"
      data-feature-id={`remote-copy-${value}`}
      onClick={copy}
      title={title || `Copy "${value}"`}
      aria-label={title || `Copy ${value}`}
      className={`shrink-0 inline-flex items-center justify-center w-5 h-5 rounded text-[12px] leading-none transition-colors ${
        done ? 'text-emerald-500' : 'text-slate-400 hover:text-sky-500 hover:bg-slate-100 dark:hover:bg-slate-800'
      } ${className || ''}`}
    >
      {done ? '✓' : '📋'}
    </button>
  );
};

// Per-task model override options. Empty value = default (no --model; null in DB).
// Kept as literals so a user can pick a bigger model for a hard task.
const MODEL_OPTIONS: { value: string; label: string }[] = [
  { value: '', label: 'Default' },
  { value: 'claude-opus-4-8', label: 'Opus 4.8' },
  { value: 'claude-sonnet-5', label: 'Sonnet 5' },
  { value: 'claude-haiku-4-5-20251001', label: 'Haiku 4.5' },
];

// Which machine ran a task. Prefer the stamped `machine` field; otherwise derive
// from the agent id ("w2:agent" → worker "w2", any other agent → "central").
function machineOf(t: OrchTask): string {
  if (t.machine) return t.machine;
  const a = t.agent || '';
  const i = a.indexOf(':');
  if (i > 0) return a.slice(0, i);
  return a ? 'central' : '—';
}

// Human label for a task's model (default when unset / unknown value).
function modelLabel(model: string | null | undefined): string {
  if (!model) return 'Default';
  return MODEL_OPTIONS.find((o) => o.value === model)?.label ?? model;
}

// Status → tailwind chip classes (light + dark). Kept explicit so Tailwind's
// JIT scanner picks up every class literally.
const STATUS_STYLE: Record<TaskStatus, string> = {
  queued: 'bg-slate-200 text-slate-700 dark:bg-slate-700 dark:text-slate-200',
  in_progress: 'bg-blue-100 text-blue-700 dark:bg-blue-900/60 dark:text-blue-200',
  review: 'bg-amber-100 text-amber-700 dark:bg-amber-900/60 dark:text-amber-200',
  done: 'bg-emerald-100 text-emerald-700 dark:bg-emerald-900/60 dark:text-emerald-200',
  failed: 'bg-rose-100 text-rose-700 dark:bg-rose-900/60 dark:text-rose-200',
  abandoned: 'bg-zinc-200 text-zinc-500 dark:bg-zinc-800 dark:text-zinc-400',
};

const STATUS_LABEL: Record<TaskStatus, string> = {
  queued: 'Queued',
  in_progress: 'In Progress',
  review: 'Review',
  done: 'Done',
  failed: 'Failed',
  abandoned: 'Abandoned',
};

function fmtTime(ts?: number): string {
  if (!ts) return '—';
  try {
    return new Date(ts * 1000).toLocaleString();
  } catch {
    return String(ts);
  }
}

// Compact time for table cells (full timestamp is shown in the detail drawer).
function fmtShort(ts?: number): string {
  if (!ts) return '—';
  try {
    const d = new Date(ts * 1000);
    return `${d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })} ${d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })}`;
  } catch {
    return String(ts);
  }
}

// Human-friendly elapsed duration (e.g. "2h 14m", "3m 5s").
function fmtDuration(seconds: number): string {
  if (!seconds || seconds < 0 || !isFinite(seconds)) return '—';
  const s = Math.floor(seconds);
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${sec}s`;
  return `${sec}s`;
}

// Terminal statuses whose agent-time is final (updated_ts is the completion).
const TERMINAL_STATUSES = new Set<TaskStatus>(['done', 'failed', 'abandoned']);

// Human "why" for terminal states, per the task spec.
function whyText(t: OrchTask): string | null {
  // Prefer the concrete resolution the orchestrator recorded at the terminal
  // transition (says exactly what happened + why); fall back to a generic line.
  if (t.resolution && t.resolution.trim()) return t.resolution.trim();
  if (t.status === 'failed') return 'Failed — hit the quality/verification gate cutoff after repeated attempts.';
  if (t.status === 'abandoned') return 'Abandoned — task passed its deadline before completing.';
  if (t.status === 'done') return 'Done — passed the verification gate.';
  return null;
}

// ── Table column model ──────────────────────────────────────────────────────
// Every column is sortable + per-column filterable. `type` drives both the
// sort comparator (num/time = numeric, string = alphabetical) and the cell
// text used for filtering/search.
type ColType = 'string' | 'num' | 'time';
interface Col {
  key: keyof OrchTask;
  label: string;
  type: ColType;
  align?: 'right';
}
const COLUMNS: Col[] = [
  { key: 'id', label: 'ID', type: 'string' },
  { key: 'kind', label: 'Kind', type: 'string' },
  { key: 'status', label: 'Status', type: 'string' },
  { key: 'substatus', label: 'Substatus', type: 'string' },
  { key: 'agent', label: 'Agent', type: 'string' },
  { key: 'machine', label: 'Machine', type: 'string' },
  { key: 'model', label: 'Model', type: 'string' },
  { key: 'effort', label: 'Effort', type: 'string' },
  { key: 'reopens', label: 'Reopens', type: 'num', align: 'right' },
  { key: 'dispatch_attempts', label: 'Attempts', type: 'num', align: 'right' },
  { key: 'stuck_ticks', label: 'Stuck', type: 'num', align: 'right' },
  { key: 'priority', label: 'Priority', type: 'num', align: 'right' },
  { key: 'assigned_ts', label: 'Assigned', type: 'time' },
  { key: 'updated_ts', label: 'Updated', type: 'time' },
  { key: 'created_ts', label: 'Created', type: 'time' },
  { key: 'deadline_ts', label: 'Deadline', type: 'time' },
  { key: 'title', label: 'Title', type: 'string' },
  { key: 'summary', label: 'Summary', type: 'string' },
];

// Columns whose values come from a small, known set -> filter via a dropdown
// (auto-filled from the data) instead of a free-text input.
const ENUM_FILTER_COLS = new Set<string>(['status', 'substatus', 'kind', 'agent', 'machine', 'model', 'effort']);

// Text used for per-column filtering AND global search (timestamps match on
// their human-readable form).
function cellText(t: OrchTask, key: keyof OrchTask): string {
  if (key === 'created_ts' || key === 'updated_ts' || key === 'deadline_ts' || key === 'assigned_ts') {
    return fmtShort(t[key] as number);
  }
  if (key === 'machine') return machineOf(t);
  if (key === 'model') return modelLabel(t.model);
  const v = t[key];
  return v == null ? '' : String(v);
}

type SortDir = 'asc' | 'desc' | null;
interface SortState { key: keyof OrchTask | null; dir: SortDir; }

const StatusChip: React.FC<{ status: TaskStatus }> = ({ status }) => (
  <span className={`inline-block px-2 py-0.5 rounded-full text-[11px] font-semibold whitespace-nowrap ${STATUS_STYLE[status]}`}>
    {STATUS_LABEL[status] ?? status}
  </span>
);

// Inline, editable per-task model dropdown. Stops row-click propagation so
// changing the model doesn't also open the detail drawer. Empty value → null.
const ModelSelect: React.FC<{ task: OrchTask; onSelect: (model: string | null) => void; ariaScope?: string }> = ({ task, onSelect, ariaScope = 'row' }) => {
  const cur = task.model || '';
  const opts = cur && !MODEL_OPTIONS.some((o) => o.value === cur)
    ? [{ value: cur, label: cur }, ...MODEL_OPTIONS]
    : MODEL_OPTIONS;
  return (
    <select
      data-feature-id={`remote-model-${ariaScope}-${task.id}`}
      aria-label={`Model for ${task.id}`}
      value={cur}
      onClick={(e) => e.stopPropagation()}
      onChange={(e) => { e.stopPropagation(); onSelect(e.target.value || null); }}
      className="max-w-[130px] px-1.5 py-1 rounded-md text-[11px] bg-white dark:bg-slate-800 border border-slate-300 dark:border-slate-600 outline-none focus:border-slate-400 dark:focus:border-slate-500 text-slate-700 dark:text-slate-200"
    >
      {opts.map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
    </select>
  );
};

// Per-column cell renderer for the tasks table. `onModel` PATCHes the row model.
function renderCell(t: OrchTask, col: Col, onModel?: (id: string, model: string | null) => void): React.ReactNode {
  switch (col.key) {
    case 'status':
      return <StatusChip status={t.status} />;
    case 'kind':
      return (
        <span className={`text-xs font-semibold whitespace-nowrap ${
          t.kind === 'feature' ? 'text-amber-600 dark:text-amber-300'
            : t.kind === 'discover' ? 'text-violet-600 dark:text-violet-300'
            : 'text-sky-600 dark:text-sky-300'}`}>
          <span className="mr-1">{KIND_ICON[t.kind] ?? ''}</span>{t.kind}
        </span>
      );
    case 'id':
      return (
        <span className="font-mono text-xs text-slate-500 dark:text-slate-400 whitespace-nowrap inline-flex items-center gap-0.5">
          {t.id}
          <CopyBtn value={t.id} title={`Copy task id ${t.id}`} />
        </span>
      );
    case 'title':
      return <span className="block max-w-[380px] truncate text-slate-700 dark:text-slate-200">{t.title}</span>;
    case 'agent':
      return <span className="text-xs text-slate-600 dark:text-slate-300 whitespace-nowrap">{t.agent || '—'}</span>;
    case 'machine':
      return <span className="text-xs text-slate-600 dark:text-slate-300 whitespace-nowrap">{machineOf(t)}</span>;
    case 'model':
      return <ModelSelect task={t} ariaScope="row" onSelect={(m) => onModel?.(t.id, m)} />;
    case 'substatus':
      return <span className="text-xs whitespace-nowrap text-slate-600 dark:text-slate-300">{t.substatus || '—'}</span>;
    case 'effort':
      return <span className="text-xs whitespace-nowrap text-slate-600 dark:text-slate-300">{t.effort || '—'}</span>;
    case 'summary':
      return <span className="block max-w-[440px] text-xs text-slate-500 dark:text-slate-400 line-clamp-2" title={t.summary || ''}>{t.summary || ''}</span>;
    case 'created_ts':
    case 'updated_ts':
    case 'deadline_ts':
    case 'assigned_ts':
      return <span className="text-xs text-slate-500 dark:text-slate-400 whitespace-nowrap">{fmtShort(t[col.key] as number)}</span>;
    default:
      // numeric columns
      return <span className="tabular-nums text-slate-600 dark:text-slate-300">{Number(t[col.key] ?? 0)}</span>;
  }
}

const RemotePage: React.FC = () => {
  const [tasks, setTasks] = React.useState<OrchTask[]>([]);
  const [loading, setLoading] = React.useState(true);
  const [error, setError] = React.useState<string | null>(null);
  const [lastSync, setLastSync] = React.useState<number | null>(null);
  const [statusFilter, setStatusFilter] = React.useState<TaskStatus | 'all'>('all');
  const [kindFilter, setKindFilter] = React.useState<TaskKind | 'all'>('all');
  const [search, setSearch] = React.useState('');
  const [selectedId, setSelectedId] = React.useState<string | null>(() => readUrlState().task || null);
  const [sort, setSort] = React.useState<SortState>({ key: null, dir: null });
  const [colFilters, setColFilters] = React.useState<Record<string, string>>({});
  // Mobile-only accordions: collapse the header nav and the summary cards so the
  // task list is reachable without scrolling past them. Ignored at sm+ (see sm:contents/sm:block).
  const [headerOpen, setHeaderOpen] = React.useState(false);
  const [summaryOpen, setSummaryOpen] = React.useState(false);
  // Which columns are visible (Gmail-style picker). v2 key so newly-added columns
  // (substatus/summary/effort) show by default even for users with old saved prefs.
  const [visibleCols, setVisibleCols] = React.useState<string[]>(() => {
    try { const s = localStorage.getItem('remote-visible-cols-v2'); if (s) return JSON.parse(s); } catch { /* */ }
    return COLUMNS.map((c) => c.key as string);
  });
  React.useEffect(() => {
    try { localStorage.setItem('remote-visible-cols-v2', JSON.stringify(visibleCols)); } catch { /* */ }
  }, [visibleCols]);
  const shownColumns = React.useMemo(
    () => COLUMNS.filter((c) => visibleCols.includes(c.key as string)), [visibleCols]);
  // Per-column drag-resize widths (px); absent => auto width.
  const [colWidths, setColWidths] = React.useState<Record<string, number>>(() => {
    try { const s = localStorage.getItem('remote-col-widths'); if (s) return JSON.parse(s); } catch { /* */ }
    return {};
  });
  React.useEffect(() => {
    try { localStorage.setItem('remote-col-widths', JSON.stringify(colWidths)); } catch { /* */ }
  }, [colWidths]);
  // Detail-drawer edit mode: draft holds the in-progress field values; append is
  // extra text tacked onto `detail` on save.
  const [editing, setEditing] = React.useState(false);
  const [draft, setDraft] = React.useState<Partial<OrchTask>>({});
  const [appendText, setAppendText] = React.useState('');
  const [saving, setSaving] = React.useState(false);
  // Chat feature: which task rows are selected + whether the chat panel is open.
  const [selectedIds, setSelectedIds] = React.useState<string[]>([]);
  const [chatOpen, setChatOpen] = React.useState<boolean>(() => readUrlState().chat);
  // When set, the table shows only the child sub-tasks of this feature id.
  const [parentFilter, setParentFilter] = React.useState<string | null>(null);
  // Top-level tab: tasks table, logs viewer, or settings.
  const [activeTab, setActiveTab] = React.useState<RemoteTab>(() => readUrlState().tab);
  // Map of task id -> log file name (built from GET /logs), so rows can show a
  // log icon that jumps straight to that task's log. `logFocus` tells the Logs
  // tab which log to open when arriving from a row click.
  const [logsIndex, setLogsIndex] = React.useState<Record<string, string>>({});
  const [logFocus, setLogFocus] = React.useState<string | null>(() => readUrlState().log || null);
  // The log currently open in the viewer (for URL sync / deep-links).
  const [currentLog, setCurrentLog] = React.useState<string | null>(() => readUrlState().log || null);

  // Keep the URL in sync with the view so reload + hyperlinks work.
  React.useEffect(() => {
    writeUrlState({ tab: activeTab, chat: chatOpen, task: selectedId, log: currentLog });
  }, [activeTab, chatOpen, selectedId, currentLog]);

  // Browser back/forward → re-read the URL into state.
  React.useEffect(() => {
    const onPop = () => {
      const s = readUrlState();
      setActiveTab(s.tab);
      setChatOpen(s.chat);
      setSelectedId(s.task || null);
      setLogFocus(s.log || null);
      setCurrentLog(s.log || null);
    };
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, []);

  const loadLogsIndex = React.useCallback(async () => {
    try {
      const res = await fetch('/orch-api/logs', { headers: { Accept: 'application/json' } });
      if (!res.ok) return;
      const d = await res.json();
      // Prefer the READABLE command history (<task>-<agent>.commands.log) over
      // the raw tmux pane capture (<task>-<agent>.log, ANSI noise). Build both
      // maps, then pick commands-first per task so the row 📄 opens the useful one.
      const cmd: Record<string, string> = {};
      const pane: Record<string, string> = {};
      for (const l of (d.logs ?? [])) {
        const name = l.name || '';
        const m = /^(t\d+)-/.exec(name);
        if (!m) continue;
        if (name.endsWith('.commands.log')) { if (!cmd[m[1]]) cmd[m[1]] = name; }
        else if (name.endsWith('.log')) { if (!pane[m[1]]) pane[m[1]] = name; }
      }
      const idx: Record<string, string> = {};
      for (const tid of new Set([...Object.keys(cmd), ...Object.keys(pane)])) {
        idx[tid] = cmd[tid] || pane[tid];
      }
      setLogsIndex(idx);
    } catch { /* logs optional */ }
  }, []);

  React.useEffect(() => { loadLogsIndex(); }, [loadLogsIndex]);

  // Resolve a task's log file name. Prefer the index (which points at the
  // READABLE .commands.log when one exists) over the stamped log_path, which is
  // the raw tmux pane capture. Fall back to log_path only if the index has none.
  const taskLogName = React.useCallback((t: OrchTask): string | null => {
    return logsIndex[t.id] || (t.log_path ? t.log_path.split('/').pop() || null : null);
  }, [logsIndex]);

  const openTaskLog = React.useCallback((name: string) => {
    setLogFocus(name);
    setActiveTab('logs');
  }, []);

  const toggleSelected = React.useCallback((id: string) => {
    setSelectedIds((cur) => (cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id]));
  }, []);

  // Esc closes the detail drawer — but only when the chat panel (a higher
  // overlay, which handles its own Esc) isn't open, so the topmost closes first.
  React.useEffect(() => {
    if (!selectedId || chatOpen) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setSelectedId(null); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [selectedId, chatOpen]);

  // Click cycles a column: asc → desc → off. Switching columns starts at asc.
  const toggleSort = React.useCallback((key: keyof OrchTask) => {
    setSort((cur) => {
      if (cur.key !== key) return { key, dir: 'asc' };
      if (cur.dir === 'asc') return { key, dir: 'desc' };
      if (cur.dir === 'desc') return { key: null, dir: null };
      return { key, dir: 'asc' };
    });
  }, []);

  const fetchTasks = React.useCallback(async () => {
    try {
      const res = await fetch('/orch-api/tasks', { headers: { Accept: 'application/json' } });
      if (!res.ok) throw new Error(`API ${res.status}`);
      const data = await res.json();
      // API wraps the array as { tasks: [...] }; tolerate a raw array too.
      const list: OrchTask[] = Array.isArray(data) ? data : (data.tasks ?? []);
      setTasks(list);
      setError(null);
      setLastSync(Date.now());
    } catch (e: any) {
      setError(e?.message || 'fetch failed');
    } finally {
      setLoading(false);
    }
  }, []);

  React.useEffect(() => {
    fetchTasks();
    const iv = setInterval(fetchTasks, REFRESH_MS);
    return () => clearInterval(iv);
  }, [fetchTasks]);

  // "Scan failed" — ask the orchestrator to classify failed/abandoned tasks (derive
  // substatus + summary from their logs) so the queue shows WHY each is stuck.
  const [scanning, setScanning] = React.useState(false);
  const [scanMsg, setScanMsg] = React.useState<string | null>(null);
  const scanFailed = React.useCallback(async () => {
    setScanning(true); setScanMsg(null);
    try {
      const res = await fetch('/orch-api/tasks/scan-failed', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
      });
      const d = await res.json();
      if (!res.ok) throw new Error(d.detail || d.error || `API ${res.status}`);
      const by = Object.entries(d.by_substatus || {}).map(([k, v]) => `${v} ${k}`).join(', ');
      setScanMsg(`Classified ${d.scanned} task${d.scanned === 1 ? '' : 's'}${by ? ' — ' + by : ''}`);
      await fetchTasks();
    } catch (e: any) {
      setScanMsg(`⚠ ${e?.message || 'scan failed'}`);
    } finally {
      setScanning(false);
    }
  }, [fetchTasks]);

  // PATCH a task's fields on the live sqlite store, then refresh. Used by both
  // the inline model dropdown and the detail-drawer editor. Same single store
  // the orchestrator (tasks.py) reads, so edits are visible everywhere at once.
  const patchTask = React.useCallback(async (id: string, fields: Record<string, any>): Promise<boolean> => {
    try {
      const res = await fetch(`/orch-api/tasks/${id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(fields),
      });
      if (!res.ok) throw new Error(`API ${res.status}`);
      await fetchTasks();
      return true;
    } catch (e: any) {
      setError(e?.message || 'update failed');
      return false;
    }
  }, [fetchTasks]);

  // Leaving/switching the selected row always drops out of edit mode.
  React.useEffect(() => { setEditing(false); setAppendText(''); }, [selectedId]);

  // Summary counts
  const statusCounts = React.useMemo(() => {
    const c: Record<string, number> = {};
    for (const s of STATUSES) c[s] = 0;
    for (const t of tasks) c[t.status] = (c[t.status] ?? 0) + 1;
    return c;
  }, [tasks]);

  const kindCounts = React.useMemo(() => {
    const c: Record<string, number> = {};
    for (const k of KINDS) c[k] = 0;
    for (const t of tasks) c[t.kind] = (c[t.kind] ?? 0) + 1;
    return c;
  }, [tasks]);

  // Distinct values per limited-value column, auto-filled from the current tasks —
  // powers the filter-row dropdowns (pick a value instead of typing free text).
  const colOptions = React.useMemo(() => {
    const m: Record<string, string[]> = {};
    for (const key of ENUM_FILTER_COLS) {
      const vals = new Set<string>();
      for (const t of tasks) {
        const v = (t as any)[key];
        if (v != null && v !== '') vals.add(String(v));
      }
      m[key] = Array.from(vals).sort();
    }
    return m;
  }, [tasks]);

  // Status/kind buttons + global search + per-column filters + sort all compose.
  const filtered = React.useMemo(() => {
    const q = search.trim().toLowerCase();
    const activeColFilters = Object.entries(colFilters)
      .map(([k, v]) => [k, String(v).trim().toLowerCase()] as const)
      .filter(([, v]) => v.length > 0);

    let rows = tasks.filter((t) => {
      // Feature drill-down: show only this feature's child sub-tasks.
      if (parentFilter && t.parent_id !== parentFilter) return false;
      if (statusFilter !== 'all' && t.status !== statusFilter) return false;
      if (kindFilter !== 'all' && t.kind !== kindFilter) return false;
      // Global search matches across ALL fields, including detail + base.
      if (q) {
        const hay = (
          COLUMNS.map((c) => cellText(t, c.key)).join(' ') +
          ' ' + (t.detail ?? '') + ' ' + (t.base ?? '')
        ).toLowerCase();
        if (!hay.includes(q)) return false;
      }
      // Per-column filters.
      for (const [key, fv] of activeColFilters) {
        if (!cellText(t, key as keyof OrchTask).toLowerCase().includes(fv)) return false;
      }
      return true;
    });

    if (sort.key && sort.dir) {
      const col = COLUMNS.find((c) => c.key === sort.key);
      if (col) {
        const mul = sort.dir === 'asc' ? 1 : -1;
        rows = [...rows].sort((a, b) => {
          let cmp: number;
          if (col.type === 'string') {
            cmp = String(a[col.key] ?? '').localeCompare(String(b[col.key] ?? ''));
          } else {
            // num + time both compare numerically (timestamps are epoch numbers).
            cmp = Number(a[col.key] ?? 0) - Number(b[col.key] ?? 0);
          }
          return cmp * mul;
        });
      }
    }
    return rows;
  }, [tasks, statusFilter, kindFilter, search, colFilters, sort, parentFilter]);

  const selected = React.useMemo(
    () => tasks.find((t) => t.id === selectedId) ?? null,
    [tasks, selectedId]
  );

  // Child sub-tasks of the currently-selected task (if it's a feature).
  const selectedChildren = React.useMemo(
    () => (selected ? tasks.filter((t) => t.parent_id === selected.id) : []),
    [tasks, selected]
  );

  const startEdit = React.useCallback(() => {
    if (!selected) return;
    setDraft({
      title: selected.title,
      detail: selected.detail,
      priority: selected.priority,
      status: selected.status,
      base: selected.base,
      model: selected.model || '',
    });
    setAppendText('');
    setEditing(true);
  }, [selected]);

  const saveEdit = React.useCallback(async () => {
    if (!selected) return;
    setSaving(true);
    const extra = appendText.trim();
    const baseDetail = String(draft.detail ?? '');
    const fields: Record<string, any> = {
      title: draft.title ?? '',
      detail: extra ? (baseDetail ? `${baseDetail}\n\n${extra}` : extra) : baseDetail,
      priority: Number(draft.priority) || 0,
      status: draft.status,
      base: draft.base ?? '',
      model: draft.model ? draft.model : null,
      event: 'edited:ui',
    };
    const ok = await patchTask(selected.id, fields);
    setSaving(false);
    if (ok) { setEditing(false); setAppendText(''); }
  }, [selected, draft, appendText, patchTask]);

  return (
    <div
      id="remote-tasks"
      data-feature-id="remote-tasks"
      className="min-h-screen bg-slate-50 text-slate-800 dark:bg-slate-950 dark:text-slate-100 font-['Montserrat']"
    >
      {/* Header */}
      <header className="sticky top-0 z-10 border-b border-slate-200 dark:border-slate-800 bg-white/90 dark:bg-slate-900/90 backdrop-blur px-4 sm:px-6 py-3 flex items-center gap-3 flex-wrap">
        <div className="flex items-center gap-2 w-full sm:w-auto">
          <span className="w-2.5 h-2.5 rounded-full bg-emerald-500 animate-pulse" />
          <h1 className="text-base font-bold tracking-tight">Remote Task Queue</h1>
          <button
            data-feature-id="remote-header-toggle"
            aria-expanded={headerOpen}
            aria-label={headerOpen ? 'Collapse menu' : 'Expand menu'}
            onClick={() => setHeaderOpen((o) => !o)}
            className="ml-auto sm:hidden text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 px-2 py-1 rounded-lg"
          >
            <span className={`inline-block transition-transform ${headerOpen ? 'rotate-180' : ''}`}>▾</span>
          </button>
        </div>
        <div className={`${headerOpen ? 'flex' : 'hidden'} sm:contents w-full flex-wrap items-center gap-3`}>
        <nav className="flex items-center gap-1" data-feature-id="remote-tabs">
          {(['tasks', 'agents', 'logs', 'settings'] as const).map((t) => (
            <button
              key={t}
              data-feature-id={`remote-tab-${t}`}
              onClick={() => setActiveTab(t)}
              className={`text-xs font-semibold px-2.5 py-1 rounded-lg transition-colors capitalize ${
                activeTab === t
                  ? 'bg-slate-800 text-white dark:bg-slate-200 dark:text-slate-900'
                  : 'text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800'
              }`}
            >
              {t}
            </button>
          ))}
        </nav>
        <div className="text-[11px] text-slate-400 dark:text-slate-500">
          {error ? (
            <span className="text-rose-500 font-semibold">API error: {error}</span>
          ) : lastSync ? (
            <>Synced {new Date(lastSync).toLocaleTimeString()} · auto-refresh {REFRESH_MS / 1000}s</>
          ) : (
            'Loading…'
          )}
        </div>
        <div className="ml-auto flex items-center gap-2">
          <button
            data-feature-id="remote-chat-open"
            onClick={() => setChatOpen(true)}
            className="text-xs font-semibold px-3 py-1.5 rounded-lg bg-emerald-600 text-white hover:bg-emerald-500 transition-colors"
          >
            💬 Chat{selectedIds.length > 0 ? ` (${selectedIds.length})` : ''}
          </button>
          <button
            data-feature-id="remote-tasks-refresh"
            onClick={fetchTasks}
            className="text-xs font-semibold px-3 py-1.5 rounded-lg bg-slate-800 text-white hover:bg-slate-700 dark:bg-slate-200 dark:text-slate-900 dark:hover:bg-white transition-colors"
          >
            Refresh
          </button>
        </div>
        </div>
      </header>

      <main className="max-w-[1400px] mx-auto px-4 sm:px-6 py-5">
        {activeTab === 'agents' && <AgentsTab onOpenTask={setSelectedId} />}
        {activeTab === 'logs' && <LogsTab focus={logFocus} onFocusHandled={() => setLogFocus(null)} onSelect={setCurrentLog} />}
        {activeTab === 'settings' && <SettingsTab />}
        {activeTab === 'tasks' && (<>
        {/* Summary row */}
        <section data-feature-id="remote-tasks-summary" className="mb-5">
          <button
            data-feature-id="remote-summary-toggle"
            aria-expanded={summaryOpen}
            onClick={() => setSummaryOpen((o) => !o)}
            className="sm:hidden w-full mb-2 flex items-center gap-2 px-3 py-2 rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 text-xs font-semibold text-slate-600 dark:text-slate-300"
          >
            <span>Stats</span>
            <span className="text-slate-400 font-normal">
              {statusCounts['queued'] ?? 0} queued · {statusCounts['in_progress'] ?? 0} active · {statusCounts['review'] ?? 0} review
            </span>
            <span className={`ml-auto inline-block transition-transform ${summaryOpen ? 'rotate-180' : ''}`}>▾</span>
          </button>
          <div className={`${summaryOpen ? 'block' : 'hidden'} sm:block`}>
          <div className="flex flex-wrap gap-2 mb-2">
            {STATUSES.map((s) => (
              <button
                key={s}
                data-feature-id={`remote-summary-${s}`}
                onClick={() => setStatusFilter((cur) => (cur === s ? 'all' : s))}
                className={`px-3 py-2 rounded-xl border text-left transition-colors ${
                  statusFilter === s
                    ? 'border-slate-800 dark:border-slate-200 ring-1 ring-slate-800 dark:ring-slate-200'
                    : 'border-slate-200 dark:border-slate-800 hover:border-slate-400 dark:hover:border-slate-600'
                } bg-white dark:bg-slate-900`}
              >
                <div className="text-lg font-bold leading-none">{statusCounts[s] ?? 0}</div>
                <div className="mt-1"><StatusChip status={s} /></div>
              </button>
            ))}
          </div>
          <div className="flex flex-wrap gap-2 text-xs text-slate-500 dark:text-slate-400">
            <span className="font-semibold text-slate-600 dark:text-slate-300">By kind:</span>
            {KINDS.map((k) => (
              <span key={k} className="px-2 py-0.5 rounded-full bg-slate-100 dark:bg-slate-800">
                {k}: <b className="text-slate-700 dark:text-slate-200">{kindCounts[k] ?? 0}</b>
              </span>
            ))}
            <span className="px-2 py-0.5 rounded-full bg-slate-100 dark:bg-slate-800">
              total: <b className="text-slate-700 dark:text-slate-200">{tasks.length}</b>
            </span>
            <button
              data-feature-id="remote-scan-failed"
              onClick={scanFailed}
              disabled={scanning}
              title="Ask the orchestrator to classify failed/abandoned tasks — derive why each is stuck (substatus + summary)"
              className="ml-auto px-2.5 py-0.5 rounded-full text-[11px] font-semibold bg-amber-100 text-amber-800 hover:bg-amber-200 dark:bg-amber-900/50 dark:text-amber-200 disabled:opacity-50"
            >
              {scanning ? 'Scanning…' : '🔍 Scan failed'}
            </button>
            {scanMsg && <span className="text-[11px] text-slate-500 dark:text-slate-400 self-center">{scanMsg}</span>}
          </div>
          </div>
        </section>

        {/* Filters */}
        <section className="mb-3 flex flex-wrap items-center gap-2">
          <button
            data-feature-id="remote-filter-all"
            onClick={() => setStatusFilter('all')}
            className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition-colors ${
              statusFilter === 'all'
                ? 'bg-slate-800 text-white dark:bg-slate-200 dark:text-slate-900'
                : 'bg-slate-100 text-slate-600 hover:bg-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:hover:bg-slate-700'
            }`}
          >
            All
          </button>
          {/* Status buttons live in the Summary row above (with counts) — no dup here. */}
          <select
            data-feature-id="remote-filter-kind"
            value={kindFilter}
            onChange={(e) => setKindFilter(e.target.value as TaskKind | 'all')}
            className="px-3 py-1.5 rounded-lg text-xs font-semibold bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300 border-none outline-none"
          >
            <option value="all">All kinds</option>
            {KINDS.map((k) => (
              <option key={k} value={k}>{k}</option>
            ))}
          </select>
          <input
            data-feature-id="remote-search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search all fields (incl. detail)…"
            className="ml-auto min-w-[200px] flex-1 sm:flex-none px-3 py-2 rounded-lg text-xs bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-600 outline-none focus:border-slate-400 dark:focus:border-slate-500"
          />
        </section>

        {/* Feature drill-down banner */}
        {parentFilter && (
          <div data-feature-id="remote-parent-filter-banner" className="mb-3 flex items-center gap-2 rounded-lg px-3 py-2 text-xs bg-amber-100 text-amber-800 dark:bg-amber-900/50 dark:text-amber-200">
            <span>🧩 Showing child sub-tasks of feature <b>{parentFilter}</b></span>
            <button
              data-feature-id="remote-parent-filter-clear"
              onClick={() => setParentFilter(null)}
              className="ml-auto font-semibold px-2 py-0.5 rounded bg-amber-200 dark:bg-amber-800 hover:bg-amber-300 dark:hover:bg-amber-700"
            >
              Clear
            </button>
          </div>
        )}

        {/* Table */}
        <section data-feature-id="remote-tasks-table" className="rounded-xl border border-slate-200 dark:border-slate-800 overflow-auto max-h-[70vh] bg-white dark:bg-slate-900">
          <table className="w-full text-sm border-collapse min-w-[1100px]">
            <thead className="sticky top-0 z-20">
              {/* Sortable header row */}
              <tr className="text-left text-[11px] uppercase tracking-wider text-slate-500 dark:text-slate-400 bg-slate-100 dark:bg-slate-800 border-b-2 border-slate-300 dark:border-slate-700">
                <th
                  data-feature-id="remote-select-all"
                  className="px-3 py-2 border border-slate-300 dark:border-slate-700 w-10 text-center"
                  title="Select all shown"
                >
                  <input
                    type="checkbox"
                    aria-label="Select all shown rows"
                    className="align-middle cursor-pointer accent-emerald-600"
                    checked={filtered.length > 0 && filtered.every((t) => selectedIds.includes(t.id))}
                    onChange={(e) => {
                      const shown = filtered.map((t) => t.id);
                      if (e.target.checked) setSelectedIds((cur) => Array.from(new Set([...cur, ...shown])));
                      else setSelectedIds((cur) => cur.filter((id) => !shown.includes(id)));
                    }}
                  />
                </th>
                {COLUMNS.map((col) => {
                  const active = sort.key === col.key && sort.dir;
                  return (
                    <th
                      key={col.key}
                      data-feature-id={`remote-sort-${col.key}`}
                      onClick={() => toggleSort(col.key)}
                      title={`Sort by ${col.label}`}
                      className={`px-3 py-2 font-semibold cursor-pointer select-none whitespace-nowrap border border-slate-300 dark:border-slate-700 hover:text-slate-700 dark:hover:text-slate-200 ${col.align === 'right' ? 'text-right' : ''}`}
                    >
                      <span className="inline-flex items-center gap-1">
                        {col.label}
                        <span className={active ? 'text-slate-700 dark:text-slate-200' : 'text-slate-300 dark:text-slate-600'}>
                          {active ? (sort.dir === 'asc' ? '▲' : '▼') : '↕'}
                        </span>
                      </span>
                    </th>
                  );
                })}
              </tr>
              {/* Per-column filter row */}
              <tr className="border-b border-slate-300 dark:border-slate-700 bg-slate-50 dark:bg-slate-800/60">
                <th className="px-2 py-1.5 border border-slate-300 dark:border-slate-700" />
                {COLUMNS.map((col) => (
                  <th key={col.key} className="px-2 py-1.5 border border-slate-300 dark:border-slate-700">
                    {ENUM_FILTER_COLS.has(col.key) ? (
                      <select
                        data-feature-id={`remote-colfilter-${col.key}`}
                        value={colFilters[col.key] ?? ''}
                        onChange={(e) => setColFilters((cur) => ({ ...cur, [col.key]: e.target.value }))}
                        className="w-full min-w-[64px] px-1 py-1 rounded-md text-[11px] font-normal normal-case tracking-normal bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-600 outline-none focus:border-slate-400 dark:focus:border-slate-500"
                      >
                        <option value="">all</option>
                        {(colOptions[col.key] || []).map((v) => (
                          <option key={v} value={v}>{v}</option>
                        ))}
                      </select>
                    ) : (
                      <input
                        data-feature-id={`remote-colfilter-${col.key}`}
                        value={colFilters[col.key] ?? ''}
                        onChange={(e) => setColFilters((cur) => ({ ...cur, [col.key]: e.target.value }))}
                        placeholder="filter…"
                        className={`w-full min-w-[64px] px-2 py-1 rounded-md text-[11px] font-normal normal-case tracking-normal bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-600 outline-none focus:border-slate-400 dark:focus:border-slate-500 ${col.align === 'right' ? 'text-right' : ''}`}
                      />
                    )}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {filtered.map((t, i) => {
                const isChecked = selectedIds.includes(t.id);
                return (
                <tr
                  key={t.id}
                  data-feature-id={`remote-row-${t.id}`}
                  onClick={() => setSelectedId(t.id)}
                  className={`cursor-pointer transition-colors ${
                    selectedId === t.id
                      ? 'bg-slate-200 dark:bg-slate-800'
                      : isChecked
                        ? 'bg-emerald-50 dark:bg-emerald-950/30 hover:bg-emerald-100 dark:hover:bg-emerald-950/50'
                        : i % 2 === 1
                          ? 'bg-slate-50/70 dark:bg-slate-900/40 hover:bg-slate-100 dark:hover:bg-slate-800/60'
                          : 'hover:bg-slate-100 dark:hover:bg-slate-800/60'
                  }`}
                >
                  <td
                    className="px-3 py-2 border border-slate-200 dark:border-slate-800 text-center whitespace-nowrap"
                    onClick={(e) => e.stopPropagation()}
                  >
                    <input
                      type="checkbox"
                      data-feature-id={`remote-select-${t.id}`}
                      aria-label={`Select ${t.id}`}
                      className="align-middle cursor-pointer accent-emerald-600"
                      checked={isChecked}
                      onChange={() => toggleSelected(t.id)}
                    />
                    {taskLogName(t) && (
                      <button
                        data-feature-id={`remote-row-log-${t.id}`}
                        onClick={(e) => { e.stopPropagation(); openTaskLog(taskLogName(t)!); }}
                        title={`Open log for ${t.id}`}
                        aria-label={`Open log for ${t.id}`}
                        className="ml-1.5 align-middle text-sm hover:scale-110 transition-transform"
                      >
                        📄
                      </button>
                    )}
                  </td>
                  {COLUMNS.map((col) => (
                    <td key={col.key} className={`px-3 py-2 border border-slate-200 dark:border-slate-800 ${col.align === 'right' ? 'text-right' : ''}`}>
                      {renderCell(t, col, (id, model) => patchTask(id, { model, event: 'model_changed' }))}
                    </td>
                  ))}
                </tr>
                );
              })}
              {filtered.length === 0 && (
                <tr>
                  <td colSpan={COLUMNS.length + 1} className="px-3 py-10 text-center text-slate-400 text-sm">
                    {loading ? 'Loading tasks…' : 'No tasks match the current filter.'}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </section>
        <div className="mt-2 text-[11px] text-slate-400">{filtered.length} of {tasks.length} shown</div>
        </>)}
      </main>

      {/* Detail drawer (portaled to body so `fixed` maps to the viewport even
          under the app shell's transformed #root — see ChatPanel note). */}
      {selected && createPortal(
        <div
          className="fixed inset-0 z-40 flex justify-end bg-slate-900/40"
          onClick={() => setSelectedId(null)}
        >
          <aside
            data-feature-id="remote-task-detail"
            onClick={(e) => e.stopPropagation()}
            className="w-full sm:max-w-xl h-[100dvh] flex flex-col bg-white dark:bg-slate-900 text-slate-900 dark:text-slate-100 shadow-2xl border-l border-slate-200 dark:border-slate-800"
          >
            <div className="shrink-0 bg-white/95 dark:bg-slate-900/95 backdrop-blur px-5 py-4 border-b border-slate-200 dark:border-slate-800 flex items-start gap-3">
              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-2 flex-wrap">
                  <span className="font-mono text-xs text-slate-400">{selected.id}</span>
                  <CopyBtn value={selected.id} title={`Copy task id ${selected.id}`} />
                  <StatusChip status={selected.status} />
                  <span className={`text-xs font-semibold ${selected.kind === 'discover' ? 'text-violet-600 dark:text-violet-300' : 'text-sky-600 dark:text-sky-300'}`}>{selected.kind}</span>
                </div>
                <div className="mt-1.5 flex items-start gap-1.5">
                  <h2 className="flex-1 text-sm font-bold leading-snug">{selected.title}</h2>
                  <CopyBtn value={selected.title} title="Copy task title" className="mt-0.5" />
                </div>
              </div>
              <div className="flex items-center gap-1.5 shrink-0">
                {editing ? (
                  <>
                    <button
                      data-feature-id="remote-detail-save"
                      onClick={saveEdit}
                      disabled={saving}
                      className="text-xs font-semibold px-2.5 py-1.5 rounded-lg bg-emerald-600 text-white hover:bg-emerald-500 disabled:opacity-40"
                    >
                      {saving ? 'Saving…' : 'Save'}
                    </button>
                    <button
                      data-feature-id="remote-detail-cancel"
                      onClick={() => { setEditing(false); setAppendText(''); }}
                      disabled={saving}
                      className="text-xs font-semibold px-2.5 py-1.5 rounded-lg bg-slate-100 text-slate-600 hover:bg-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:hover:bg-slate-700 disabled:opacity-40"
                    >
                      Cancel
                    </button>
                  </>
                ) : (
                  <button
                    data-feature-id="remote-detail-edit"
                    onClick={startEdit}
                    className="text-xs font-semibold px-2.5 py-1.5 rounded-lg bg-slate-800 text-white hover:bg-slate-700 dark:bg-slate-200 dark:text-slate-900 dark:hover:bg-white"
                  >
                    Edit
                  </button>
                )}
                <button
                  data-feature-id="remote-detail-close"
                  onClick={() => setSelectedId(null)}
                  aria-label="Close"
                  className="text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 text-2xl leading-none"
                >
                  ×
                </button>
              </div>
            </div>

            <div data-feature-id="remote-detail-scroll" className="flex-1 overflow-y-auto p-5 space-y-4">
              {whyText(selected) && (
                <div data-feature-id="remote-detail-resolution" className={`rounded-lg px-3 py-2 text-xs font-medium ${
                  selected.status === 'failed'
                    ? 'bg-rose-50 text-rose-700 dark:bg-rose-950/60 dark:text-rose-200'
                    : selected.status === 'abandoned'
                      ? 'bg-amber-50 text-amber-800 dark:bg-amber-950/50 dark:text-amber-200'
                      : selected.status === 'done'
                        ? 'bg-emerald-50 text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-200'
                        : 'bg-zinc-100 text-zinc-600 dark:bg-zinc-800 dark:text-zinc-300'
                }`}>
                  <span className="uppercase tracking-wider text-[10px] font-bold opacity-70 mr-1.5">Resolution</span>
                  {whyText(selected)}
                </div>
              )}

              {editing ? (
                <div data-feature-id="remote-detail-edit-form" className="space-y-3.5">
                  <EditField label="Title">
                    <input
                      data-feature-id="remote-edit-title"
                      value={String(draft.title ?? '')}
                      onChange={(e) => setDraft((d) => ({ ...d, title: e.target.value }))}
                      className="w-full px-2.5 py-1.5 rounded-lg text-sm bg-white dark:bg-slate-800 border border-slate-300 dark:border-slate-600 outline-none focus:border-slate-400 dark:focus:border-slate-500"
                    />
                  </EditField>
                  <div className="grid grid-cols-2 sm:grid-cols-3 gap-3">
                    <EditField label="Status">
                      <select
                        data-feature-id="remote-edit-status"
                        value={String(draft.status ?? 'queued')}
                        onChange={(e) => setDraft((d) => ({ ...d, status: e.target.value as TaskStatus }))}
                        className="w-full px-2 py-1.5 rounded-lg text-xs bg-white dark:bg-slate-800 border border-slate-300 dark:border-slate-600 outline-none"
                      >
                        {STATUSES.map((s) => <option key={s} value={s}>{STATUS_LABEL[s]}</option>)}
                      </select>
                    </EditField>
                    <EditField label="Priority">
                      <input
                        data-feature-id="remote-edit-priority"
                        type="number"
                        value={Number(draft.priority ?? 0)}
                        onChange={(e) => setDraft((d) => ({ ...d, priority: Number(e.target.value) }))}
                        className="w-full px-2 py-1.5 rounded-lg text-xs bg-white dark:bg-slate-800 border border-slate-300 dark:border-slate-600 outline-none"
                      />
                    </EditField>
                    <EditField label="Base">
                      <input
                        data-feature-id="remote-edit-base"
                        value={String(draft.base ?? '')}
                        onChange={(e) => setDraft((d) => ({ ...d, base: e.target.value }))}
                        className="w-full px-2 py-1.5 rounded-lg text-xs bg-white dark:bg-slate-800 border border-slate-300 dark:border-slate-600 outline-none"
                      />
                    </EditField>
                    <EditField label="Model">
                      <select
                        data-feature-id="remote-edit-model"
                        value={String(draft.model ?? '')}
                        onChange={(e) => setDraft((d) => ({ ...d, model: e.target.value }))}
                        className="w-full px-2 py-1.5 rounded-lg text-xs bg-white dark:bg-slate-800 border border-slate-300 dark:border-slate-600 outline-none"
                      >
                        {(draft.model && !MODEL_OPTIONS.some((o) => o.value === draft.model)
                          ? [{ value: String(draft.model), label: String(draft.model) }, ...MODEL_OPTIONS]
                          : MODEL_OPTIONS
                        ).map((o) => <option key={o.value} value={o.value}>{o.label}</option>)}
                      </select>
                    </EditField>
                  </div>
                  <EditField label="Detail">
                    <textarea
                      data-feature-id="remote-edit-detail"
                      value={String(draft.detail ?? '')}
                      onChange={(e) => setDraft((d) => ({ ...d, detail: e.target.value }))}
                      rows={10}
                      className="w-full px-2.5 py-2 rounded-lg text-xs font-mono leading-relaxed bg-white dark:bg-slate-800 border border-slate-300 dark:border-slate-600 outline-none focus:border-slate-400 dark:focus:border-slate-500"
                    />
                  </EditField>
                  <EditField label="Append to detail (optional)">
                    <textarea
                      data-feature-id="remote-edit-append"
                      value={appendText}
                      onChange={(e) => setAppendText(e.target.value)}
                      rows={3}
                      placeholder="Extra note appended to detail on save…"
                      className="w-full px-2.5 py-2 rounded-lg text-xs bg-white dark:bg-slate-800 border border-slate-300 dark:border-slate-600 outline-none focus:border-slate-400 dark:focus:border-slate-500"
                    />
                  </EditField>
                </div>
              ) : (<>
              {/* Feature ⇄ child relationships */}
              {selected.parent_id && (
                <div data-feature-id="remote-detail-parent" className="rounded-lg px-3 py-2 text-xs bg-amber-50 text-amber-800 dark:bg-amber-950/40 dark:text-amber-200">
                  🧩 Child of feature{' '}
                  <button
                    data-feature-id="remote-detail-parent-link"
                    onClick={() => setSelectedId(selected.parent_id!)}
                    className="font-mono font-semibold underline hover:no-underline"
                  >
                    {selected.parent_id}
                  </button>
                </div>
              )}
              {(selected.kind === 'feature' || selectedChildren.length > 0) && (
                <button
                  data-feature-id="remote-detail-show-children"
                  onClick={() => { setParentFilter(selected.id); setActiveTab('tasks'); setSelectedId(null); }}
                  disabled={selectedChildren.length === 0}
                  className="text-xs font-semibold px-3 py-1.5 rounded-lg bg-amber-500 text-white hover:bg-amber-400 disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  🧩 Show child sub-tasks ({selectedChildren.length})
                </button>
              )}
              <div className="grid grid-cols-2 sm:grid-cols-3 gap-3 text-xs">
                <Meta label="Agent" value={selected.agent || '—'} />
                <Meta label="Machine" value={machineOf(selected)} />
                <Meta label="Model" value={modelLabel(selected.model)} />
                <Meta label="Base" value={selected.base || '—'} />
                <Meta label="Priority" value={String(selected.priority ?? 0)} />
                <Meta label="Reopens" value={String(selected.reopens ?? 0)} />
                <Meta label="Dispatch attempts" value={String(selected.dispatch_attempts ?? 0)} />
                <Meta label="Stuck ticks" value={String(selected.stuck_ticks ?? 0)} />
                <Meta label="Assigned" value={selected.assigned_ts ? fmtTime(selected.assigned_ts) : '—'} />
                <Meta
                  label={TERMINAL_STATUSES.has(selected.status) ? 'Agent time (to done)' : 'Agent time so far'}
                  value={selected.assigned_ts
                    ? fmtDuration((TERMINAL_STATUSES.has(selected.status) ? selected.updated_ts : Date.now() / 1000) - selected.assigned_ts)
                    : '—'}
                />
                <Meta label="Created" value={fmtTime(selected.created_ts)} />
                <Meta label="Updated" value={fmtTime(selected.updated_ts)} />
                <Meta label="Deadline" value={fmtTime(selected.deadline_ts)} />
              </div>

              {taskLogName(selected) && (
                <button
                  data-feature-id="remote-detail-viewlog"
                  onClick={() => { openTaskLog(taskLogName(selected)!); setSelectedId(null); }}
                  className="text-xs font-semibold px-3 py-1.5 rounded-lg bg-slate-800 text-white hover:bg-slate-700 dark:bg-slate-200 dark:text-slate-900 dark:hover:bg-white"
                >
                  📄 View task log
                </button>
              )}

              <div>
                <div className="text-[11px] uppercase tracking-wider text-slate-400 mb-1.5 font-semibold">Detail</div>
                <pre className="whitespace-pre-wrap break-words text-xs leading-relaxed text-slate-700 dark:text-slate-200 bg-slate-50 dark:bg-slate-800/60 rounded-lg p-3 border border-slate-200 dark:border-slate-800 font-mono">
{selected.detail || '(no detail)'}
                </pre>
              </div>
              </>)}
            </div>
          </aside>
        </div>,
        document.body,
      )}

      <ChatPanel open={chatOpen} onClose={() => setChatOpen(false)} selectedIds={selectedIds} />
    </div>
  );
};

const Meta: React.FC<{ label: string; value: string }> = ({ label, value }) => (
  <div>
    <div className="text-[10px] uppercase tracking-wider text-slate-400 font-semibold">{label}</div>
    <div className="mt-0.5 text-slate-700 dark:text-slate-200 break-words">{value}</div>
  </div>
);

// Labelled wrapper for an edit-mode form control in the detail drawer.
const EditField: React.FC<{ label: string; children: React.ReactNode }> = ({ label, children }) => (
  <label className="block">
    <span className="text-[10px] uppercase tracking-wider text-slate-400 font-semibold">{label}</span>
    <div className="mt-1">{children}</div>
  </label>
);

// ── Settings feature ────────────────────────────────────────────────────────
interface Setting {
  key: string; group: string; type: 'int' | 'float';
  default: number; value: number; min: number | null; max: number | null;
  applies: 'live' | 'restart'; description: string; env?: string;
}
const SETTINGS_GROUP_ORDER = ['Resources', 'Caps', 'Gate', 'Chat', 'Loop'];
const humanizeKey = (k: string) => k.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());

const SettingsTab: React.FC = () => {
  const [settings, setSettings] = React.useState<Setting[]>([]);
  const [search, setSearch] = React.useState('');
  const [edits, setEdits] = React.useState<Record<string, string>>({});
  const [saving, setSaving] = React.useState(false);
  const [msg, setMsg] = React.useState<{ ok: boolean; text: string } | null>(null);
  const [loading, setLoading] = React.useState(true);

  const load = React.useCallback(async () => {
    setLoading(true);
    try {
      const res = await fetch('/orch-api/settings', { headers: { Accept: 'application/json' } });
      if (!res.ok) throw new Error(`API ${res.status}`);
      const d = await res.json();
      setSettings(d.settings ?? []);
    } catch (e: any) {
      setMsg({ ok: false, text: e?.message || 'failed to load settings' });
    } finally {
      setLoading(false);
    }
  }, []);
  React.useEffect(() => { load(); }, [load]);

  const dirty = Object.keys(edits).filter((k) => {
    const s = settings.find((x) => x.key === k);
    return s && String(s.value) !== edits[k] && edits[k] !== '';
  });

  const save = async () => {
    if (dirty.length === 0 || saving) return;
    setSaving(true); setMsg(null);
    const payload: Record<string, number> = {};
    for (const k of dirty) payload[k] = Number(edits[k]);
    try {
      const res = await fetch('/orch-api/settings', {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(d.detail || d.error || `API ${res.status}`);
      setSettings(d.settings ?? []);
      setEdits({});
      setMsg({ ok: true, text: `Saved ${dirty.length} setting${dirty.length > 1 ? 's' : ''}.` });
    } catch (e: any) {
      setMsg({ ok: false, text: e?.message || 'save failed' });
    } finally {
      setSaving(false);
    }
  };

  const q = search.trim().toLowerCase();
  const shown = settings.filter((s) =>
    !q || s.key.toLowerCase().includes(q) || s.description.toLowerCase().includes(q) || s.group.toLowerCase().includes(q)
  );
  const groups = SETTINGS_GROUP_ORDER
    .map((g) => ({ group: g, rows: shown.filter((s) => s.group === g) }))
    .filter((g) => g.rows.length > 0);

  return (
    <div data-feature-id="remote-settings" className="max-w-3xl">
      {/* Search */}
      <div className="flex items-center gap-2 mb-4 sticky top-0 z-10 bg-slate-50 dark:bg-slate-950 py-1">
        <div className="relative flex-1">
          <span className="absolute left-2.5 top-1/2 -translate-y-1/2 text-slate-400 text-sm">🔍</span>
          <input
            data-feature-id="remote-settings-search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search settings by name or description…"
            className="w-full pl-8 pr-3 py-2 rounded-lg text-sm bg-white dark:bg-slate-900 text-slate-900 dark:text-slate-100 border border-slate-300 dark:border-slate-600 outline-none focus:border-slate-400"
          />
        </div>
        <button
          data-feature-id="remote-settings-save"
          onClick={save}
          disabled={dirty.length === 0 || saving}
          className="px-4 py-2 rounded-lg text-sm font-semibold bg-emerald-600 text-white hover:bg-emerald-500 disabled:opacity-40 disabled:cursor-not-allowed shrink-0"
        >
          {saving ? 'Saving…' : dirty.length > 0 ? `Save (${dirty.length})` : 'Saved'}
        </button>
      </div>
      {msg && (
        <div data-feature-id="remote-settings-msg" className={`mb-3 rounded-lg px-3 py-2 text-xs font-medium ${
          msg.ok ? 'bg-emerald-100 text-emerald-800 dark:bg-emerald-900/50 dark:text-emerald-200'
                 : 'bg-rose-100 text-rose-800 dark:bg-rose-900/50 dark:text-rose-200'}`}>
          {msg.text}
        </div>
      )}

      {loading && <div className="text-sm text-slate-400 py-8 text-center">Loading settings…</div>}
      {!loading && groups.length === 0 && <div className="text-sm text-slate-400 py-8 text-center">No settings match "{search}".</div>}

      {groups.map(({ group, rows }) => (
        <section key={group} data-feature-id={`remote-settings-group-${group.toLowerCase()}`} className="mb-6">
          <h3 className="text-xs font-bold uppercase tracking-wider text-slate-500 dark:text-slate-400 mb-2">{group}</h3>
          <div className="rounded-xl border border-slate-200 dark:border-slate-800 divide-y divide-slate-100 dark:divide-slate-800 bg-white dark:bg-slate-900">
            {rows.map((s) => {
              const editedVal = edits[s.key];
              const isDirty = editedVal !== undefined && String(s.value) !== editedVal && editedVal !== '';
              return (
                <div key={s.key} data-feature-id={`remote-setting-${s.key}`} className="p-3 flex flex-col sm:flex-row sm:items-start gap-2">
                  <div className="flex-1 min-w-0">
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="text-sm font-semibold text-slate-800 dark:text-slate-100">{humanizeKey(s.key)}</span>
                      <span
                        data-feature-id={`remote-setting-badge-${s.key}`}
                        title={s.applies === 'live' ? 'Takes effect on the next tick/task' : 'Requires a service restart'}
                        className={`text-[10px] font-semibold px-1.5 py-0.5 rounded-full ${
                          s.applies === 'live'
                            ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-900/60 dark:text-emerald-200'
                            : 'bg-amber-100 text-amber-700 dark:bg-amber-900/60 dark:text-amber-200'}`}
                      >
                        {s.applies === 'live' ? 'live' : 'needs restart'}
                      </span>
                      {isDirty && <span className="text-[10px] text-sky-600 dark:text-sky-300">● unsaved</span>}
                    </div>
                    <div className="text-xs text-slate-500 dark:text-slate-400 mt-0.5">{s.description}</div>
                    <div className="text-[10px] text-slate-400 mt-0.5">
                      default {s.default}{s.min != null && s.max != null ? ` · range ${s.min}–${s.max}` : ''}
                    </div>
                  </div>
                  <input
                    type="number"
                    data-feature-id={`remote-setting-input-${s.key}`}
                    aria-label={s.key}
                    value={editedVal !== undefined ? editedVal : String(s.value)}
                    min={s.min ?? undefined}
                    max={s.max ?? undefined}
                    step={s.type === 'float' ? '0.1' : '1'}
                    onChange={(e) => setEdits((cur) => ({ ...cur, [s.key]: e.target.value }))}
                    onKeyDown={(e) => { if (e.key === 'Enter') save(); }}
                    className={`w-28 shrink-0 px-2.5 py-1.5 rounded-lg text-sm tabular-nums bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 border outline-none focus:border-slate-400 ${
                      isDirty ? 'border-sky-400 dark:border-sky-500' : 'border-slate-300 dark:border-slate-600'}`}
                  />
                </div>
              );
            })}
          </div>
        </section>
      ))}
    </div>
  );
};

// ── Agents feature (fleet across machines) ──────────────────────────────────
interface FleetAgent {
  id: string;
  label?: string | null;
  machine?: string;
  kind?: string;         // 'local' (central tmux) | 'remote' (worker, from task DB) | 'coordinator'
  state?: string | null;
  step?: string | null;
  task?: { id: string; title?: string; status?: string } | null;
  assigned_ts?: number | null;
  model?: string | null;   // per-agent model override (empty/absent => auto = task's model)
  effort?: string | null;  // per-agent effort override (empty/absent => default)
}

const AGENT_STATE_STYLE: Record<string, string> = {
  working: 'bg-emerald-100 text-emerald-700 dark:bg-emerald-900/50 dark:text-emerald-300',
  idle: 'bg-slate-200 text-slate-500 dark:bg-slate-700 dark:text-slate-300',
  stuck: 'bg-amber-100 text-amber-700 dark:bg-amber-900/50 dark:text-amber-300',
  error: 'bg-rose-100 text-rose-700 dark:bg-rose-900/50 dark:text-rose-300',
  review: 'bg-sky-100 text-sky-700 dark:bg-sky-900/50 dark:text-sky-300',
};

// Default display name with a machine prefix so central vs client agents read at a
// glance: central-1001, central-2001, client-node1. A custom label (set via the ✎
// rename) overrides this.
function defaultAgentName(a: FleetAgent): string {
  const local = a.id.includes(':') ? a.id.split(':')[1] : a.id;
  const isRemote = a.kind === 'remote' || (!!a.machine && a.machine !== 'central');
  return isRemote ? `client-${local}` : `central-${local.replace(/^emp-/, '')}`;
}
function agentDisplayName(a: FleetAgent): string {
  return (a.label && a.label.trim()) || defaultAgentName(a);
}

const AgentsTab: React.FC<{ onOpenTask: (id: string) => void }> = ({ onOpenTask }) => {
  const [agents, setAgents] = React.useState<FleetAgent[]>([]);
  const [err, setErr] = React.useState<string | null>(null);
  const [lastSync, setLastSync] = React.useState<number>(0);
  // Per-agent control feedback (relay command result), keyed "machine:id".
  const [ctl, setCtl] = React.useState<Record<string, string>>({});

  // Enqueue a control command for a remote worker and (for chat) poll its result.
  const sendCommand = React.useCallback(async (machine: string, id: string, kind: string, text?: string) => {
    const key = `${machine}:${id}`;
    setCtl((c) => ({ ...c, [key]: kind === 'chat' ? 'asking…' : `${kind}…` }));
    try {
      const res = await fetch(`/orch-api/workers/${encodeURIComponent(machine)}/commands`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind, payload: { agent: id, ...(text ? { text } : {}) } }),
      });
      if (!res.ok) throw new Error(`API ${res.status}`);
      const cmd = await res.json();
      if (kind !== 'chat') { setCtl((c) => ({ ...c, [key]: `✓ ${kind} sent` })); return; }
      // chat: poll the command until the worker reports a result (~up to 60s)
      for (let i = 0; i < 30; i++) {
        await new Promise((r) => setTimeout(r, 2000));
        const pr = await fetch(`/orch-api/workers/commands/${cmd.id}`);
        if (!pr.ok) continue;
        const d = await pr.json();
        if (d.status && d.status !== 'pending') {
          setCtl((c) => ({ ...c, [key]: `↩ ${String(d.result || '(no reply)').slice(0, 500)}` }));
          return;
        }
      }
      setCtl((c) => ({ ...c, [key]: '↩ (no reply within 60s — the client may be offline)' }));
    } catch (e: any) {
      setCtl((c) => ({ ...c, [key]: `⚠ ${e?.message || 'failed'}` }));
    }
  }, []);

  const load = React.useCallback(async () => {
    try {
      const res = await fetch('/orch-api/agents/all', { headers: { Accept: 'application/json' } });
      if (!res.ok) throw new Error(`API ${res.status}`);
      const d = await res.json();
      setAgents(d.agents ?? []);
      setErr(null);
      setLastSync(Date.now());
    } catch (e: any) {
      setErr(e?.message || 'failed to load agents');
    }
  }, []);

  // Inline rename (display label only — never touches tmux/worktree/branch).
  // PATCH /agents/<id> {label}; an empty label clears it back to the default name.
  const [renamingId, setRenamingId] = React.useState<string | null>(null);
  const [labelText, setLabelText] = React.useState('');
  const saveLabel = React.useCallback(async (id: string) => {
    try {
      await fetch(`/orch-api/agents/${encodeURIComponent(id)}`, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ label: labelText.trim() }),
      });
    } catch { /* display-only — non-fatal */ }
    setRenamingId(null); setLabelText(''); load();
  }, [labelText, load]);

  // Per-agent model/effort override. PATCH /agents/<id> {model, effort}; a ':' id
  // (client agent) is routed to the worker via a relay set_model command, a bare id
  // (central agent) is stored where dispatch reads it. Empty model => back to auto
  // (the task's brain-assigned model). Takes effect on the agent's NEXT task spin.
  const setAgentModel = React.useCallback(async (id: string, model: string, effort: string) => {
    try {
      await fetch(`/orch-api/agents/${encodeURIComponent(id)}`, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model, effort }),
      });
    } catch { /* non-fatal */ }
    load();
  }, [load]);

  React.useEffect(() => {
    load();
    const iv = setInterval(load, 5000);   // fleet state moves fast — poll every 5s
    return () => clearInterval(iv);
  }, [load]);

  // Group by machine; central first, then remote workers alphabetically.
  const byMachine = React.useMemo(() => {
    const m: Record<string, FleetAgent[]> = {};
    for (const a of agents) {
      const key = a.machine || (a.kind === 'remote' ? 'remote' : 'central');
      (m[key] ||= []).push(a);
    }
    const keys = Object.keys(m).sort((x, y) =>
      x === 'central' ? -1 : y === 'central' ? 1 : x.localeCompare(y));
    return keys.map((k) => [k, m[k]] as const);
  }, [agents]);

  const total = agents.length;
  const working = agents.filter((a) => a.state === 'working').length;

  return (
    <div data-feature-id="remote-agents" className="space-y-5">
      <div className="flex items-center gap-3 flex-wrap">
        <h2 className="text-sm font-bold text-slate-700 dark:text-slate-200">
          Fleet — {total} agent{total === 1 ? '' : 's'} · {working} working
        </h2>
        <button data-feature-id="remote-agents-refresh" onClick={load}
          className="text-[11px] px-2 py-1 rounded bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700">Refresh</button>
        {lastSync > 0 && <span className="text-[11px] text-slate-400">synced {new Date(lastSync).toLocaleTimeString()} · auto 5s</span>}
        {err && <span className="text-[11px] text-rose-500">{err}</span>}
      </div>

      {byMachine.length === 0 && (
        <div className="rounded-xl border border-slate-200 dark:border-slate-800 p-10 text-center text-sm text-slate-400 bg-white dark:bg-slate-900">
          No agents running. Start one on central (💬 Chat → ⚙ Agents → Spin agent) or bring up a remote worker.
        </div>
      )}

      {byMachine.map(([machine, list]) => (
        <section key={machine} data-feature-id={`remote-agents-machine-${machine}`}>
          <div className="flex items-center gap-2 mb-2">
            <span className={`text-xs font-bold px-2 py-0.5 rounded-full ${
              machine === 'central'
                ? 'bg-indigo-100 text-indigo-700 dark:bg-indigo-900/50 dark:text-indigo-300'
                : 'bg-fuchsia-100 text-fuchsia-700 dark:bg-fuchsia-900/50 dark:text-fuchsia-300'}`}>
              {machine === 'central' ? '🖥 central (this machine)' : `🌐 ${machine} (remote worker)`}
            </span>
            <span className="text-[11px] text-slate-400">{list.length} agent{list.length === 1 ? '' : 's'}</span>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
            {list.map((a) => (
              <div key={`${machine}:${a.id}`} data-feature-id={`remote-agent-card-${machine}-${a.id}`}
                className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 p-3">
                <div className="flex items-center gap-2">
                  {renamingId === a.id ? (
                    <input
                      autoFocus
                      value={labelText}
                      onChange={(e) => setLabelText(e.target.value)}
                      onBlur={() => saveLabel(a.id)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') { e.preventDefault(); saveLabel(a.id); }
                        if (e.key === 'Escape') { e.preventDefault(); setRenamingId(null); setLabelText(''); }
                      }}
                      placeholder={defaultAgentName(a)}
                      data-feature-id={`remote-agent-rename-${machine}-${a.id}`}
                      className="flex-1 min-w-0 px-1.5 py-0.5 rounded text-xs font-mono bg-white dark:bg-slate-900 border border-slate-400 dark:border-slate-500 outline-none"
                    />
                  ) : (
                    <>
                      <span className="font-mono text-xs font-bold text-slate-700 dark:text-slate-200 truncate" title={a.id}>{agentDisplayName(a)}</span>
                      <button
                        onClick={() => { setRenamingId(a.id); setLabelText(a.label || ''); }}
                        title="Rename (display only)"
                        data-feature-id={`remote-agent-rename-btn-${machine}-${a.id}`}
                        className="text-slate-400 hover:text-slate-600 dark:hover:text-slate-200 text-xs shrink-0"
                      >✎</button>
                      <CopyBtn value={a.id} title={`Copy agent id ${a.id}`} />
                    </>
                  )}
                  <span className={`ml-auto text-[10px] font-bold px-1.5 py-0.5 rounded-full ${AGENT_STATE_STYLE[a.state || ''] || 'bg-slate-200 text-slate-500 dark:bg-slate-700 dark:text-slate-300'}`}>
                    {a.state || 'unknown'}
                  </span>
                </div>
                {a.task ? (
                  <button
                    data-feature-id={`remote-agent-task-${a.task.id}`}
                    onClick={() => onOpenTask(a.task!.id)}
                    className="mt-2 w-full text-left group"
                    title="Open task detail"
                  >
                    <div className="text-[11px] font-mono text-sky-600 dark:text-sky-400 group-hover:underline">{a.task.id}</div>
                    <div className="text-[11px] text-slate-500 dark:text-slate-400 line-clamp-2">{a.task.title || ''}</div>
                  </button>
                ) : (
                  <div className="mt-2 text-[11px] text-slate-400 italic">no active task</div>
                )}
                {a.step && <div className="mt-1.5 text-[10px] text-slate-400 truncate" title={a.step}>▹ {a.step}</div>}
                {a.kind !== 'coordinator' && (
                  <div className="mt-2 flex items-center gap-1 flex-wrap" data-feature-id={`remote-agent-modelrow-${a.id}`}
                       title="Override this agent's model/level — applies on its NEXT task spin. 'auto' uses the task's assigned model.">
                    <span className="text-[10px] text-slate-400">model</span>
                    <select data-feature-id={`remote-agent-model-${a.id}`} value={a.model || ''}
                      onChange={(e) => setAgentModel(a.id, e.target.value, a.effort || '')}
                      className="text-[10px] rounded bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-600 px-1 py-0.5 outline-none">
                      <option value="">auto</option>
                      <option value="claude-sonnet-5">sonnet</option>
                      <option value="claude-haiku-4-5-20251001">haiku</option>
                    </select>
                    <span className="text-[10px] text-slate-400 ml-1">level</span>
                    <select data-feature-id={`remote-agent-effort-${a.id}`} value={a.effort || ''}
                      onChange={(e) => setAgentModel(a.id, a.model || '', e.target.value)}
                      className="text-[10px] rounded bg-white dark:bg-slate-900 border border-slate-300 dark:border-slate-600 px-1 py-0.5 outline-none">
                      <option value="">default</option>
                      <option value="low">low</option>
                      <option value="medium">medium</option>
                      <option value="high">high</option>
                      <option value="xhigh">xhigh</option>
                      <option value="max">max</option>
                    </select>
                  </div>
                )}
                {a.kind === 'remote' && (() => {
                  const machine = a.machine || 'remote';
                  const localId = a.id.includes(':') ? a.id.split(':')[1] : a.id;
                  const key = `${machine}:${localId}`;
                  return (
                    <div className="mt-2 pt-2 border-t border-slate-100 dark:border-slate-800">
                      <div className="flex items-center gap-1 flex-wrap">
                        <button data-feature-id={`remote-agent-ask-${localId}`}
                          onClick={() => { const t = window.prompt(`Ask ${localId} (on ${machine}):`); if (t) sendCommand(machine, localId, 'chat', t); }}
                          className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-sky-100 text-sky-700 dark:bg-sky-900/50 dark:text-sky-300 hover:bg-sky-200">💬 Ask</button>
                        <button data-feature-id={`remote-agent-pause-${localId}`}
                          onClick={() => sendCommand(machine, localId, 'pause')}
                          className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-amber-100 text-amber-700 dark:bg-amber-900/50 dark:text-amber-300 hover:bg-amber-200">⏸ Pause</button>
                        <button data-feature-id={`remote-agent-resume-${localId}`}
                          onClick={() => sendCommand(machine, localId, 'resume')}
                          className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-emerald-100 text-emerald-700 dark:bg-emerald-900/50 dark:text-emerald-300 hover:bg-emerald-200">▶ Resume</button>
                        <button data-feature-id={`remote-agent-kill-${localId}`}
                          onClick={() => { if (window.confirm(`Kill ${localId} on ${machine}? (worktree kept)`)) sendCommand(machine, localId, 'kill'); }}
                          className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-rose-100 text-rose-700 dark:bg-rose-900/50 dark:text-rose-300 hover:bg-rose-200">⏹ Kill</button>
                      </div>
                      {ctl[key] && <div className="mt-1.5 text-[10px] text-slate-500 dark:text-slate-400 whitespace-pre-wrap break-words">{ctl[key]}</div>}
                      <div className="mt-1 text-[10px] text-slate-400">state inferred from the task DB · controls relay via the worker poll</div>
                    </div>
                  );
                })()}
              </div>
            ))}
          </div>
        </section>
      ))}
    </div>
  );
};

// ── Logs feature ────────────────────────────────────────────────────────────
interface LogEntry { name: string; size: number | null; mtime: number; kind?: string; }

function fmtBytes(n: number | null): string {
  if (n == null) return 'live';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

const TAIL_OPTIONS = [200, 500, 2000, 10000];

const LogsTab: React.FC<{ focus?: string | null; onFocusHandled?: () => void; onSelect?: (name: string) => void }> = ({ focus, onFocusHandled, onSelect }) => {
  const [logs, setLogs] = React.useState<LogEntry[]>([]);
  const [selected, setSelected] = React.useState<string | null>(null);
  // Line-based state so the viewer can open at the last N lines and PREPEND
  // older lines as the user scrolls up (like the chat history).
  const [lines, setLines] = React.useState<string[]>([]);
  const [hasMore, setHasMore] = React.useState(false);
  const [loadingOlder, setLoadingOlder] = React.useState(false);
  const [tail, setTail] = React.useState(500);
  const [q, setQ] = React.useState('');
  const [following, setFollowing] = React.useState(false);
  const [err, setErr] = React.useState<string | null>(null);
  const [loading, setLoading] = React.useState(false);
  const viewRef = React.useRef<HTMLPreElement>(null);
  const esRef = React.useRef<EventSource | null>(null);
  const followTimerRef = React.useRef<number | null>(null);
  // Post-render scroll intent: 'bottom' (open/follow) or a saved position to
  // preserve after prepending older lines.
  const pendingRef = React.useRef<'bottom' | { h: number; t: number } | null>(null);

  const loadLogs = React.useCallback(async () => {
    try {
      const res = await fetch('/orch-api/logs', { headers: { Accept: 'application/json' } });
      if (!res.ok) throw new Error(`API ${res.status}`);
      const d = await res.json();
      setLogs(d.logs ?? []);
    } catch (e: any) {
      setErr(e?.message || 'failed to list logs');
    }
  }, []);

  React.useEffect(() => { loadLogs(); }, [loadLogs]);

  const stopFollow = React.useCallback(() => {
    if (esRef.current) { esRef.current.close(); esRef.current = null; }
    if (followTimerRef.current) { clearInterval(followTimerRef.current); followTimerRef.current = null; }
    setFollowing(false);
  }, []);

  // Open a log at its NEWEST `t` lines (pinned to the bottom).
  const loadInitial = React.useCallback(async (name: string, t: number, query: string) => {
    setLoading(true); setErr(null);
    try {
      const params = new URLSearchParams({ tail: String(t), json: '1' });
      if (query.trim()) params.set('q', query.trim());
      const res = await fetch(`/orch-api/logs/${encodeURIComponent(name)}?${params}`);
      if (!res.ok) throw new Error(`API ${res.status}`);
      const d = await res.json();
      pendingRef.current = 'bottom';
      setLines(d.lines ?? []);
      setHasMore(!!d.has_more);
    } catch (e: any) {
      setErr(e?.message || 'failed to load log');
    } finally {
      setLoading(false);
    }
  }, []);

  // Fetch the block of OLDER lines and prepend, preserving scroll position.
  const loadOlder = React.useCallback(async () => {
    const el = viewRef.current;
    if (loadingOlder || !hasMore || !selected || following || !el) return;
    setLoadingOlder(true);
    const prevH = el.scrollHeight, prevT = el.scrollTop;
    try {
      const params = new URLSearchParams({ tail: String(tail), json: '1', before: String(lines.length) });
      if (q.trim()) params.set('q', q.trim());
      const res = await fetch(`/orch-api/logs/${encodeURIComponent(selected)}?${params}`);
      if (!res.ok) throw new Error(`API ${res.status}`);
      const d = await res.json();
      const older: string[] = d.lines ?? [];
      if (older.length) {
        pendingRef.current = { h: prevH, t: prevT };
        setLines((cur) => [...older, ...cur]);
      }
      setHasMore(!!d.has_more);
    } catch (e: any) {
      setErr(e?.message || 'failed to load older lines');
    } finally {
      setLoadingOlder(false);
    }
  }, [loadingOlder, hasMore, selected, following, tail, q, lines.length]);

  // Re-fetch the static view whenever the selection / tail / search changes
  // (unless we are live-following).
  React.useEffect(() => {
    if (selected && !following) loadInitial(selected, tail, q);
  }, [selected, tail, q, following, loadInitial]);

  // After lines change: pin to bottom (open/follow) or preserve position
  // (prepended older). useLayoutEffect avoids a visible jump.
  React.useLayoutEffect(() => {
    const el = viewRef.current;
    if (!el) return;
    const p = pendingRef.current;
    if (p === 'bottom') el.scrollTop = el.scrollHeight;
    else if (p) el.scrollTop = el.scrollHeight - p.h + p.t;
    pendingRef.current = null;
  }, [lines]);

  // Near the top → fetch older lines and prepend.
  const onViewScroll = React.useCallback(() => {
    const el = viewRef.current;
    if (!el) return;
    if (el.scrollTop < 120 && hasMore && !loadingOlder && !following) loadOlder();
  }, [hasMore, loadingOlder, following, loadOlder]);

  const openLog = React.useCallback((name: string) => {
    stopFollow();
    setLines([]); setHasMore(false); setQ('');
    setSelected(name);
    onSelect?.(name);   // report to the parent for URL sync / deep-links
  }, [stopFollow, onSelect]);

  // Arriving from a task-row log icon: open that task's log, then clear focus.
  React.useEffect(() => {
    if (focus) {
      openLog(focus);
      onFocusHandled?.();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [focus]);

  const toggleFollow = () => {
    if (following) { stopFollow(); if (selected) loadInitial(selected, tail, q); return; }
    if (!selected) return;
    setFollowing(true);
    // Poll the newest tail on an interval. This follows BOTH appended (central) and
    // REPLACED logs — a remote worker re-ships its FULL command log every ~15s, so
    // the file is rewritten wholesale, which an SSE append-stream cannot follow.
    // Re-reading the tail each cycle shows the latest live status for in-progress tasks.
    loadInitial(selected, tail, q);
    followTimerRef.current = window.setInterval(() => {
      loadInitial(selected, tail, q);
    }, 5000);
  };

  // Stop following (stream + poll timer) when leaving the tab.
  React.useEffect(() => () => {
    if (esRef.current) esRef.current.close();
    if (followTimerRef.current) clearInterval(followTimerRef.current);
  }, []);

  const download = () => {
    if (!selected) return;
    const params = new URLSearchParams({ tail: String(tail), download: '1' });
    if (q.trim()) params.set('q', q.trim());
    window.open(`/orch-api/logs/${encodeURIComponent(selected)}?${params}`, '_blank');
  };

  return (
    <div data-feature-id="remote-logs" className="flex flex-col md:flex-row gap-4">
      {/* Log list */}
      <aside className="md:w-72 shrink-0">
        <div className="flex items-center gap-2 mb-2">
          <h2 className="text-xs font-bold uppercase tracking-wider text-slate-500">Logs ({logs.length})</h2>
          <button data-feature-id="remote-logs-refresh" onClick={loadLogs} className="ml-auto text-[11px] px-2 py-1 rounded bg-slate-100 dark:bg-slate-800 hover:bg-slate-200 dark:hover:bg-slate-700">Refresh</button>
        </div>
        <div className="rounded-xl border border-slate-200 dark:border-slate-800 overflow-hidden max-h-[65vh] overflow-y-auto bg-white dark:bg-slate-900">
          {logs.map((l) => (
            <div
              key={l.name}
              className={`w-full flex items-center border-b border-slate-100 dark:border-slate-800/70 transition-colors ${
                selected === l.name ? 'bg-slate-100 dark:bg-slate-800' : 'hover:bg-slate-50 dark:hover:bg-slate-800/50'
              }`}
            >
              <button
                data-feature-id={`remote-log-item-${l.name}`}
                onClick={() => openLog(l.name)}
                className="flex-1 min-w-0 text-left px-3 py-2"
              >
                <div className="text-xs font-mono truncate flex items-center gap-1.5">
                  {l.kind === 'journal' && <span className="text-emerald-500">●</span>}
                  {l.kind === 'commands' && <span className="shrink-0 text-[9px] font-sans font-bold px-1 py-px rounded bg-emerald-100 text-emerald-700 dark:bg-emerald-900/60 dark:text-emerald-300" title="Readable command history (verbatim commands + output)">cmd</span>}
                  {l.kind === 'pane' && <span className="shrink-0 text-[9px] font-sans font-bold px-1 py-px rounded bg-slate-200 text-slate-500 dark:bg-slate-700 dark:text-slate-400" title="Raw tmux terminal capture (ANSI noise)">raw</span>}
                  <span className="truncate">{l.name.replace(/\.commands\.log$/, '').replace(/\.log$/, '')}</span>
                </div>
                <div className="text-[10px] text-slate-400">{fmtBytes(l.size)} · {fmtShort(l.mtime)}</div>
              </button>
              <CopyBtn value={l.name} title={`Copy log name ${l.name}`} className="mr-2" />
            </div>
          ))}
          {logs.length === 0 && <div className="px-3 py-6 text-center text-xs text-slate-400">No logs.</div>}
        </div>
      </aside>

      {/* Viewer */}
      <section className="flex-1 min-w-0">
        {!selected ? (
          <div className="rounded-xl border border-slate-200 dark:border-slate-800 p-10 text-center text-sm text-slate-400 bg-white dark:bg-slate-900">
            Select a log to view. The green ● entry streams the live orchestrator journal.
          </div>
        ) : (
          <div className="rounded-xl border border-slate-200 dark:border-slate-800 bg-white dark:bg-slate-900 flex flex-col max-h-[72vh]">
            {/* Toolbar */}
            <div className="flex flex-wrap items-center gap-2 p-2 border-b border-slate-200 dark:border-slate-800">
              <span className="text-xs font-mono truncate max-w-[36%]" title={selected}>{selected}</span>
              <CopyBtn value={selected} title={`Copy log name ${selected}`} />
              <input
                data-feature-id="remote-log-search"
                value={q}
                onChange={(e) => setQ(e.target.value)}
                placeholder="filter (grep)…"
                className="flex-1 min-w-[120px] px-2 py-1 rounded-lg text-xs bg-white dark:bg-slate-800 border border-slate-300 dark:border-slate-600 outline-none"
              />
              <select
                data-feature-id="remote-log-tail"
                value={tail}
                onChange={(e) => setTail(Number(e.target.value))}
                disabled={following}
                className="px-2 py-1 rounded-lg text-xs bg-white dark:bg-slate-800 border border-slate-300 dark:border-slate-600 outline-none disabled:opacity-40"
              >
                {TAIL_OPTIONS.map((t) => <option key={t} value={t}>tail {t}</option>)}
              </select>
              <button
                data-feature-id="remote-log-follow"
                onClick={toggleFollow}
                className={`px-2.5 py-1 rounded-lg text-xs font-semibold ${
                  following ? 'bg-emerald-600 text-white' : 'bg-slate-100 text-slate-600 dark:bg-slate-800 dark:text-slate-300 hover:bg-slate-200 dark:hover:bg-slate-700'
                }`}
              >
                {following ? '● Following' : 'Follow live'}
              </button>
              <button
                data-feature-id="remote-log-download"
                onClick={download}
                className="px-2.5 py-1 rounded-lg text-xs font-semibold bg-slate-800 text-white dark:bg-slate-200 dark:text-slate-900 hover:bg-slate-700 dark:hover:bg-white"
              >
                Download
              </button>
            </div>
            {err && <div className="px-3 py-1 text-[11px] text-rose-500">{err}</div>}
            <pre
              ref={viewRef}
              data-feature-id="remote-log-view"
              onScroll={onViewScroll}
              className="flex-1 overflow-auto p-3 text-[11px] leading-relaxed font-mono whitespace-pre text-slate-700 dark:text-slate-200 bg-slate-50/60 dark:bg-slate-950/40"
            >
{loading ? 'Loading…'
  : lines.length
    ? (following ? '' : (hasMore ? (loadingOlder ? '⋯ loading older lines…\n' : '↑ scroll up for older lines\n') : '— start of log —\n')) + lines.join('\n')
    : '(empty)'}
            </pre>
          </div>
        )}
      </section>
    </div>
  );
};

// ── Chat feature ────────────────────────────────────────────────────────────
// Talk to the orchestrator assistant (claude CLI) about the SELECTED task rows.
// Backend routes live on the same token-protected task API, reached through the
// `/orch-api` dev proxy (see vite.config.ts).
interface ChatSummary {
  id: number;
  title: string;
  created_ts: number;
  updated_ts: number;
  message_count: number;
  // Conversation partner this thread belongs to: an agent id, or
  // 'orchestrator'/'assistant'. Empty = legacy (bucketed under orchestrator).
  target?: string;
}
interface ChatAttachment { name: string; orig: string; }
interface ChatMessage {
  id: number;
  chat_id: number;
  role: 'user' | 'assistant' | 'agent';
  text: string;
  task_ids: string[];
  attachments?: ChatAttachment[];
  ts: number;
}
interface LiveAgent {
  id: string;
  label?: string | null;
  kind?: string;             // 'local' (central) | 'remote' (worker) | 'coordinator'
  machine?: string;          // 'central' | worker id (e.g. 'w2')
  task: { id: string; status?: string; title?: string } | null;
  state: string | null;
  step?: string | null;
  signal_task_id?: string | null;
}
// A pending upload staged in the composer before the message is sent.
interface PendingUpload { name: string; orig: string; url: string; isImage: boolean; }

const ASSISTANT_TARGET = 'assistant';
const ORCHESTRATOR_TARGET = 'orchestrator';
// Non-agent targets route to the claude -p responder (not tmux injection).
const RESPONDER_TARGETS = new Set([ASSISTANT_TARGET, ORCHESTRATOR_TARGET]);
const IMAGE_RE = /\.(png|jpe?g|gif|webp|bmp)$/i;

// Role decides the default open/closed state:
//  - USER messages collapse to a short preview by default (the user wrote them);
//  - AGENT/ASSISTANT replies show fully by default.
// Both get a toggle. Trivially short messages render fully with no toggle.
// Inherits the bubble's text color (works on user + light/dark assistant bubbles).
const MessageBody: React.FC<{ text: string; role: string }> = ({ text, role }) => {
  const lines = text.split('\n');
  const toggleable = text.length > 80 || lines.length > 1;
  const [expanded, setExpanded] = React.useState(role !== 'user'); // user starts collapsed
  if (!toggleable) return <>{text}</>;
  let preview = lines[0];
  if (preview.length > 140) preview = preview.slice(0, 140);
  preview = preview.trimEnd() + ' …';
  return (
    <>
      {expanded ? text : preview}
      <button
        data-feature-id="remote-chat-msg-toggle"
        onClick={(e) => { e.stopPropagation(); setExpanded((v) => !v); }}
        className="block mt-1 text-[11px] font-semibold underline opacity-80 hover:opacity-100"
      >
        {expanded ? 'Hide' : 'Show'}
      </button>
    </>
  );
};

const TaskChips: React.FC<{ ids: string[] }> = ({ ids }) =>
  ids.length === 0 ? null : (
    <div className="flex flex-wrap gap-1 mt-1">
      {ids.map((id) => (
        <span
          key={id}
          data-feature-id={`remote-chat-msg-task-${id}`}
          className="font-mono text-[10px] px-1.5 py-0.5 rounded bg-slate-200/80 text-slate-600 dark:bg-slate-700 dark:text-slate-300"
        >
          {id}
        </span>
      ))}
    </div>
  );

const ChatPanel: React.FC<{
  open: boolean;
  onClose: () => void;
  selectedIds: string[];
}> = ({ open, onClose, selectedIds }) => {
  const [chats, setChats] = React.useState<ChatSummary[]>([]);
  const [activeId, setActiveId] = React.useState<number | null>(null);
  const [messages, setMessages] = React.useState<ChatMessage[]>([]);
  const [input, setInput] = React.useState('');
  const [sending, setSending] = React.useState(false);
  const [ctx, setCtx] = React.useState<{ chars: number; cap: number } | null>(null);
  const [err, setErr] = React.useState<string | null>(null);
  // Target selector: orchestrator/assistant (claude -p) or a live agent (tmux inject).
  const [agents, setAgents] = React.useState<LiveAgent[]>([]);
  const [target, setTarget] = React.useState<string>(ORCHESTRATOR_TARGET);
  // Inline rename of a chat tab.
  const [renamingId, setRenamingId] = React.useState<number | null>(null);
  const [renameText, setRenameText] = React.useState('');
  // Staged uploads + drag-over highlight.
  const [uploads, setUploads] = React.useState<PendingUpload[]>([]);
  const [dragOver, setDragOver] = React.useState(false);
  // Agent lifecycle management.
  const [showAgentMgr, setShowAgentMgr] = React.useState(false);
  const [spinning, setSpinning] = React.useState(false);
  const [spinError, setSpinError] = React.useState<any>(null);
  const [renamingAgentId, setRenamingAgentId] = React.useState<string | null>(null);
  const [agentLabelText, setAgentLabelText] = React.useState('');
  // Lazy-load / pagination of the message history.
  const [hasMore, setHasMore] = React.useState(false);
  const [loadingOlder, setLoadingOlder] = React.useState(false);
  const scrollRef = React.useRef<HTMLDivElement>(null);
  const fileInputRef = React.useRef<HTMLInputElement>(null);
  // Drives post-render scroll:
  //  'force-bottom' — always jump to newest (opening a chat / the user's OWN send)
  //  'bottom'       — jump to newest ONLY if the user is already at the bottom
  //                   (an incoming reply must NOT yank a user who scrolled up to read)
  //  {prevHeight,prevTop} — preserve position after PREPENDING older messages
  const pendingScrollRef = React.useRef<'bottom' | 'force-bottom' | { prevHeight: number; prevTop: number } | null>(null);
  // Whether the view is pinned to the bottom (updated on scroll). Starts true.
  const stickToBottomRef = React.useRef(true);
  // Show a "↓ new messages" pill when content arrives while scrolled up.
  const [showJump, setShowJump] = React.useState(false);
  const MSG_PAGE = 10;

  // Resizable panel (persisted): width on desktop, height on the mobile sheet.
  const [isMobile, setIsMobile] = React.useState(
    () => typeof window !== 'undefined' && window.matchMedia('(max-width: 639px)').matches
  );
  const [panelWidth, setPanelWidth] = React.useState<number>(() => {
    try { return JSON.parse(localStorage.getItem('remote-chat-size') || '{}').w || 440; } catch { return 440; }
  });
  const [panelHeight, setPanelHeight] = React.useState<number>(() => {
    try {
      const s = JSON.parse(localStorage.getItem('remote-chat-size') || '{}');
      return s.h || Math.round((typeof window !== 'undefined' ? window.innerHeight : 800) * 0.85);
    } catch { return 640; }
  });
  React.useEffect(() => {
    const mq = window.matchMedia('(max-width: 639px)');
    const h = () => setIsMobile(mq.matches);
    mq.addEventListener('change', h);
    return () => mq.removeEventListener('change', h);
  }, []);
  React.useEffect(() => {
    try { localStorage.setItem('remote-chat-size', JSON.stringify({ w: panelWidth, h: panelHeight })); } catch { /* ignore */ }
  }, [panelWidth, panelHeight]);

  const startResize = React.useCallback((e: React.PointerEvent) => {
    e.preventDefault();
    const mobile = window.matchMedia('(max-width: 639px)').matches;
    const onMove = (ev: PointerEvent) => {
      if (mobile) {
        const h = window.innerHeight - ev.clientY;
        setPanelHeight(Math.max(240, Math.min(window.innerHeight, Math.round(h))));
      } else {
        const w = window.innerWidth - ev.clientX;
        setPanelWidth(Math.max(320, Math.min(Math.round(window.innerWidth * 0.95), Math.round(w))));
      }
    };
    const onUp = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      document.body.style.userSelect = '';
    };
    document.body.style.userSelect = 'none';
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
  }, []);

  // Esc closes the chat panel. If typing in the input (with text), the first Esc
  // just blurs; inline rename editors keep their own Esc (cancel).
  React.useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      if (renamingId != null || renamingAgentId != null) return;
      const ae = document.activeElement as HTMLElement | null;
      if (ae && ae.getAttribute('data-feature-id') === 'remote-chat-input' && input.trim()) {
        ae.blur();
        return;
      }
      onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, renamingId, renamingAgentId, input, onClose]);

  // Chat targets: all agents (central + remote), minus the coordinator entry.
  const liveAgents = React.useMemo(() => agents.filter((a) => a.kind !== 'coordinator'), [agents]);
  // The ⚙ manager (local spin/stop/rename) only handles CENTRAL agents; remote
  // ones are controlled from the Agents tab (pause/kill via the relay).
  const localAgents = React.useMemo(
    () => liveAgents.filter((a) => a.kind !== 'remote' && (a.machine ?? 'central') === 'central'),
    [liveAgents]);
  const isAgentTarget = !RESPONDER_TARGETS.has(target);
  const targetAgent = liveAgents.find((a) => a.id === target) || null;

  // Each conversation partner gets its OWN set of threads. Only the chats
  // belonging to the current `target` are shown; switching the target swaps the
  // whole tab list. Legacy chats (empty target) bucket under the orchestrator so
  // existing history isn't orphaned.
  const chatTarget = React.useCallback(
    (c: ChatSummary) => (c.target && c.target.length ? c.target : ORCHESTRATOR_TARGET),
    [],
  );
  const visibleChats = React.useMemo(
    () => chats.filter((c) => chatTarget(c) === target),
    [chats, target, chatTarget],
  );

  const loadChats = React.useCallback(async (): Promise<ChatSummary[]> => {
    try {
      const res = await fetch('/orch-api/chats', { headers: { Accept: 'application/json' } });
      if (!res.ok) throw new Error(`API ${res.status}`);
      const d = await res.json();
      const list: ChatSummary[] = d.chats ?? [];
      setChats(list);
      return list;
    } catch (e: any) {
      setErr(e?.message || 'failed to load chats');
      return [];
    }
  }, []);

  // Load only the most recent page, and pin the view to the bottom.
  const loadMessages = React.useCallback(async (id: number) => {
    try {
      const res = await fetch(`/orch-api/chats/${id}/messages?limit=${MSG_PAGE}`, { headers: { Accept: 'application/json' } });
      if (!res.ok) throw new Error(`API ${res.status}`);
      const d = await res.json();
      pendingScrollRef.current = 'bottom';
      setMessages(d.messages ?? []);
      setHasMore(!!d.has_more);
      setCtx({ chars: d.active_context_chars ?? 0, cap: d.cap ?? 20000 });
    } catch (e: any) {
      setErr(e?.message || 'failed to load messages');
    }
  }, []);

  // Fetch the next page of OLDER messages and prepend, preserving scroll.
  const loadOlder = React.useCallback(async () => {
    const el = scrollRef.current;
    if (loadingOlder || !hasMore || activeId == null || messages.length === 0 || !el) return;
    setLoadingOlder(true);
    const before = messages[0].id;
    const prevHeight = el.scrollHeight;
    const prevTop = el.scrollTop;
    try {
      const res = await fetch(`/orch-api/chats/${activeId}/messages?limit=${MSG_PAGE}&before=${before}`, { headers: { Accept: 'application/json' } });
      if (!res.ok) throw new Error(`API ${res.status}`);
      const d = await res.json();
      const older: ChatMessage[] = d.messages ?? [];
      if (older.length) {
        pendingScrollRef.current = { prevHeight, prevTop };
        setMessages((cur) => [...older, ...cur]);
      }
      setHasMore(!!d.has_more);
    } catch (e: any) {
      setErr(e?.message || 'failed to load older messages');
    } finally {
      setLoadingOlder(false);
    }
  }, [loadingOlder, hasMore, activeId, messages]);

  const loadAgents = React.useCallback(async () => {
    try {
      // /agents/all = central (machine='central') + remote worker agents, so
      // remote agents are chat targets too (routed via the relay on send).
      const res = await fetch('/orch-api/agents/all', { headers: { Accept: 'application/json' } });
      if (!res.ok) return;
      const d = await res.json();
      setAgents(d.agents ?? []);
    } catch { /* agents are optional; ignore */ }
  }, []);

  // Load the chat list + live agents when the panel opens.
  React.useEffect(() => {
    if (!open) return;
    loadAgents();
    loadChats();
  }, [open, loadChats, loadAgents]);

  // Keep the active thread pinned to the CURRENT target: when the target changes
  // (or the chat list reloads), jump to that target's most-recent thread. If the
  // active thread still belongs to the target, keep it. If the target has no
  // thread yet, clear it — one is created (tagged with the target) on first send.
  React.useEffect(() => {
    if (!open) return;
    const mine = chats.filter((c) => chatTarget(c) === target);
    setActiveId((cur) => (cur != null && mine.some((c) => c.id === cur) ? cur : (mine[0]?.id ?? null)));
  }, [open, chats, target, chatTarget]);

  // If the selected agent target disappears, fall back to the orchestrator.
  React.useEffect(() => {
    if (isAgentTarget && !liveAgents.some((a) => a.id === target)) setTarget(ORCHESTRATOR_TARGET);
  }, [liveAgents, target, isAgentTarget]);

  React.useEffect(() => {
    // Opening/switching a chat starts pinned to the newest message.
    stickToBottomRef.current = true;
    setShowJump(false);
    if (activeId != null) loadMessages(activeId);
    else { setMessages([]); setCtx(null); }
  }, [activeId, loadMessages]);

  // After messages change: pin to bottom (new/sent) or preserve position
  // (prepended older). useLayoutEffect avoids a visible jump.
  React.useLayoutEffect(() => {
    const el = scrollRef.current;
    if (!el) return;
    const p = pendingScrollRef.current;
    if (p === 'force-bottom') {
      el.scrollTop = el.scrollHeight;  // user action → always show newest
      setShowJump(false);
    } else if (p === 'bottom') {
      if (stickToBottomRef.current) {
        el.scrollTop = el.scrollHeight;
        setShowJump(false);
      } else {
        setShowJump(true);  // new content arrived while the user is scrolled up
      }
    } else if (p) {
      // keep the same content anchored after new content was added on top
      el.scrollTop = el.scrollHeight - p.prevHeight + p.prevTop;
    }
    pendingScrollRef.current = null;
  }, [messages]);

  // Show the "thinking" indicator at the bottom while a reply is in flight —
  // but only pull down if the user is still parked at the bottom.
  React.useLayoutEffect(() => {
    const el = scrollRef.current;
    if (el && sending && stickToBottomRef.current) el.scrollTop = el.scrollHeight;
  }, [sending]);

  const jumpToBottom = React.useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    el.scrollTop = el.scrollHeight;
    stickToBottomRef.current = true;
    setShowJump(false);
  }, []);

  // Near the top of an ACTUALLY-scrollable list → fetch older messages. The
  // scrollable guard avoids auto-paging when the initial ~10 don't fill the view
  // (so "load only ~10 on open" holds; more loads only on a real scroll-up).
  const onHistoryScroll = React.useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    // Track whether the user is parked at the bottom. Once true again, a fresh
    // reply may auto-scroll; while scrolled up, it must not.
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
    stickToBottomRef.current = atBottom;
    if (atBottom) setShowJump(false);
    const scrollable = el.scrollHeight - el.clientHeight > 40;
    if (scrollable && el.scrollTop < 120 && hasMore && !loadingOlder) loadOlder();
  }, [hasMore, loadingOlder, loadOlder]);

  const newChat = React.useCallback(async () => {
    try {
      const res = await fetch('/orch-api/chats', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title: 'New chat', target }),
      });
      const c = await res.json();
      await loadChats();
      setActiveId(c.id);
      setMessages([]);
    } catch (e: any) {
      setErr(e?.message || 'failed to create chat');
    }
  }, [loadChats, target]);

  const deleteChat = React.useCallback(async (id: number) => {
    try {
      await fetch(`/orch-api/chats/${id}`, { method: 'DELETE' });
      const list = await loadChats();
      // Fall back to the newest thread OF THE SAME TARGET (not just any chat).
      const mine = list.filter((c) => chatTarget(c) === target);
      setActiveId((cur) => (cur === id ? (mine[0]?.id ?? null) : cur));
    } catch (e: any) {
      setErr(e?.message || 'failed to delete chat');
    }
  }, [loadChats, target, chatTarget]);

  // Create a chat on demand and return its id (used before upload / first send).
  const ensureChat = React.useCallback(async (titleSeed: string): Promise<number | null> => {
    if (activeId != null) return activeId;
    try {
      const res = await fetch('/orch-api/chats', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title: (titleSeed || 'New chat').slice(0, 40), target }),
      });
      const c = await res.json();
      setActiveId(c.id);
      await loadChats();
      return c.id;
    } catch (e: any) {
      setErr(e?.message || 'failed to create chat');
      return null;
    }
  }, [activeId, loadChats, target]);

  const saveRename = React.useCallback(async (id: number) => {
    const title = renameText.trim();
    setRenamingId(null);
    if (!title) return;
    try {
      await fetch(`/orch-api/chats/${id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ title }),
      });
      await loadChats();
    } catch (e: any) {
      setErr(e?.message || 'rename failed');
    }
  }, [renameText, loadChats]);

  const uploadFiles = React.useCallback(async (files: FileList | File[]) => {
    const list = Array.from(files);
    if (list.length === 0) return;
    const id = await ensureChat(list[0].name);
    if (id == null) return;
    for (const f of list) {
      try {
        const dataUrl: string = await new Promise((resolve, reject) => {
          const r = new FileReader();
          r.onload = () => resolve(String(r.result));
          r.onerror = () => reject(r.error);
          r.readAsDataURL(f);
        });
        const res = await fetch(`/orch-api/chats/${id}/upload`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ filename: f.name, data_base64: dataUrl }),
        });
        if (!res.ok) throw new Error(`upload ${res.status}`);
        const d = await res.json();
        setUploads((cur) => [...cur, {
          name: d.name, orig: d.orig, url: `/orch-api${d.url}`, isImage: !!d.is_image,
        }]);
      } catch (e: any) {
        setErr(e?.message || 'upload failed');
      }
    }
  }, [ensureChat]);

  // Paste an image straight from the clipboard (Ctrl+V) → upload like 📎/drag.
  const handlePaste = React.useCallback((e: React.ClipboardEvent) => {
    if (isAgentTarget) return; // attachments go to the assistant only
    const items = e.clipboardData?.items;
    if (!items) return;
    const imgs: File[] = [];
    for (let i = 0; i < items.length; i++) {
      const it = items[i];
      if (it.kind === 'file' && it.type.startsWith('image/')) {
        const f = it.getAsFile();
        if (f) imgs.push(f);
      }
    }
    if (imgs.length) { e.preventDefault(); uploadFiles(imgs); }
  }, [isAgentTarget, uploadFiles]);

  // ── Agent lifecycle: spin / stop / rename-label ──
  const spinAgent = React.useCallback(async () => {
    setSpinning(true); setSpinError(null); setErr(null);
    try {
      const res = await fetch('/orch-api/agents', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ role: 'fix' }),
      });
      const d = await res.json().catch(() => ({}));
      if (res.status === 409) { setSpinError(d); return; }
      if (!res.ok) throw new Error(d.error || `spin ${res.status}`);
      await loadAgents();
    } catch (e: any) {
      setErr(e?.message || 'spin failed');
    } finally {
      setSpinning(false);
    }
  }, [loadAgents]);

  const stopAgent = React.useCallback(async (id: string) => {
    try {
      await fetch(`/orch-api/agents/${id}/stop`, { method: 'POST' });
      if (target === id) setTarget(ASSISTANT_TARGET);
      await loadAgents();
    } catch (e: any) {
      setErr(e?.message || 'stop failed');
    }
  }, [loadAgents, target]);

  const saveAgentLabel = React.useCallback(async (id: string) => {
    const label = agentLabelText.trim();
    setRenamingAgentId(null);
    try {
      await fetch(`/orch-api/agents/${id}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ label }),
      });
      await loadAgents();
    } catch (e: any) {
      setErr(e?.message || 'agent rename failed');
    }
  }, [agentLabelText, loadAgents]);

  const send = React.useCallback(async () => {
    const text = input.trim();
    if ((!text && uploads.length === 0) || sending) return;
    setErr(null);
    const id = await ensureChat(text);
    if (id == null) return;
    setSending(true);
    setInput('');
    const staged = uploads;
    setUploads([]);

    // ── Agent target: inject into the tmux session, capture pane output ──
    if (isAgentTarget) {
      const optimistic: ChatMessage = {
        id: -Date.now(), chat_id: id, role: 'user', text, task_ids: [`@${target}`], ts: Date.now() / 1000,
      };
      stickToBottomRef.current = true;       // sending re-pins to the bottom
      pendingScrollRef.current = 'force-bottom';
      setMessages((cur) => [...cur, optimistic]);
      try {
        const res = await fetch(`/orch-api/agents/${target}/message`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text, chat_id: id }),
        });
        const d = await res.json().catch(() => ({}));
        if (!res.ok && !d.output) throw new Error(d.error || `agent ${res.status}`);
        await loadMessages(id);
        await loadChats();
      } catch (e: any) {
        // Send failed — NEVER silently lose the message. Drop the optimistic
        // bubble but restore the typed text to the composer so it can be resent.
        setErr(e?.message || 'agent send failed');
        setMessages((cur) => cur.filter((m) => m.id !== optimistic.id));
        setInput((cur) => cur || text);
      } finally {
        setSending(false);
      }
      return;
    }

    // ── Assistant target: claude -p, with any selected tasks + attachments ──
    const optimistic: ChatMessage = {
      id: -Date.now(), chat_id: id, role: 'user', text, task_ids: selectedIds,
      attachments: staged.map((u) => ({ name: u.name, orig: u.orig })), ts: Date.now() / 1000,
    };
    stickToBottomRef.current = true;         // sending re-pins to the bottom
    pendingScrollRef.current = 'force-bottom';
    setMessages((cur) => [...cur, optimistic]);
    try {
      const res = await fetch(`/orch-api/chats/${id}/messages`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          text, task_ids: selectedIds,
          attachments: staged.map((u) => ({ name: u.name, orig: u.orig })),
        }),
      });
      if (!res.ok) throw new Error(`API ${res.status}`);
      await loadMessages(id);
      await loadChats();
    } catch (e: any) {
      // Send failed — never lose the message. The server stores the user
      // message BEFORE running the responder, so reload to recover it; also
      // restore the typed text to the composer as a belt-and-suspenders retry.
      setErr(e?.message || 'send failed');
      setMessages((cur) => cur.filter((m) => m.id !== optimistic.id));
      setInput((cur) => cur || text);
      try { await loadMessages(id); } catch { /* keep restored input */ }
    } finally {
      setSending(false);
    }
  }, [input, uploads, sending, activeId, selectedIds, isAgentTarget, target, ensureChat, loadMessages, loadChats]);

  if (!open) return null;

  // Portal to <body>: the app shell (#root) carries a transform/filter, which
  // would otherwise make `position: fixed` resolve against #root (full document
  // height) instead of the viewport — breaking the panel on mobile.
  return createPortal(
    <div
      data-feature-id="remote-chat-panel"
      onPaste={handlePaste}
      style={isMobile ? { height: panelHeight, maxHeight: '100dvh' } : { width: panelWidth, maxWidth: '95vw' }}
      className={`fixed z-50 flex flex-col bg-white dark:bg-slate-900 text-slate-900 dark:text-slate-100 shadow-2xl border-slate-200 dark:border-slate-800 ${
        isMobile
          ? 'inset-x-0 bottom-0 rounded-t-2xl border-t'
          : 'inset-y-0 right-0 border-l'
      }`}
    >
      {/* Resize handle: left edge (desktop) / top bar (mobile) */}
      {isMobile ? (
        <div
          data-feature-id="remote-chat-resize"
          onPointerDown={startResize}
          className="shrink-0 flex items-center justify-center py-1.5 cursor-ns-resize touch-none"
          title="Drag to resize"
        >
          <div className="w-10 h-1.5 rounded-full bg-slate-300 dark:bg-slate-600" />
        </div>
      ) : (
        <div
          data-feature-id="remote-chat-resize"
          onPointerDown={startResize}
          className="absolute left-0 top-0 h-full w-1.5 -ml-0.5 cursor-ew-resize touch-none z-10 hover:bg-sky-400/40"
          title="Drag to resize"
        />
      )}

      {/* Panel header */}
      <div className="flex items-center gap-2 px-4 py-3 border-b border-slate-200 dark:border-slate-800 shrink-0">
        <span className="text-sm font-bold text-slate-900 dark:text-slate-100">
          {target === ORCHESTRATOR_TARGET ? '🧭 Chat with the orchestrator'
            : isAgentTarget ? `Chat with ${target}` : 'Chat with the assistant'}
        </span>
        <button
          data-feature-id="remote-chat-new"
          onClick={newChat}
          className="ml-auto text-xs font-semibold px-2.5 py-1.5 rounded-lg bg-emerald-600 text-white hover:bg-emerald-500"
        >
          + New chat
        </button>
        <button
          data-feature-id="remote-chat-close"
          onClick={onClose}
          aria-label="Close chat"
          className="text-slate-400 hover:text-slate-700 dark:hover:text-slate-200 text-2xl leading-none"
        >
          ×
        </button>
      </div>

      {/* Conversation partner — pick WHO you're talking to BEFORE starting a
          thread. Each partner (the orchestrator or a live agent) keeps its own
          set of threads, so switching here swaps the thread list below. */}
      <div className="px-3 pt-2.5 pb-2 border-b border-slate-200 dark:border-slate-800 shrink-0 bg-slate-50/60 dark:bg-slate-800/30">
        <div className="flex items-center gap-2 flex-wrap">
          <label htmlFor="remote-chat-target" className="text-[11px] font-semibold text-slate-500 dark:text-slate-300 shrink-0">Chat with:</label>
          <select
            id="remote-chat-target"
            data-feature-id="remote-chat-target"
            value={target}
            onChange={(e) => setTarget(e.target.value)}
            className="flex-1 min-w-[140px] px-2 py-1 rounded-lg text-xs font-medium bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 border border-slate-300 dark:border-slate-600 outline-none focus:border-sky-400"
          >
            <option value={ORCHESTRATOR_TARGET}>🧭 Orchestrator (coordinator)</option>
            {liveAgents.map((a) => {
              const localId = a.id.includes(':') ? a.id.split(':')[1] : a.id;
              const prefix = a.kind === 'remote' ? `🌐 ${a.machine}: ${localId}` : `🖥 ${a.label || a.id}`;
              const suffix = a.task ? ` · ${a.state || '?'}: ${a.task.id}` : a.state ? ` · ${a.state}` : '';
              return <option key={a.id} value={a.id}>{prefix}{suffix}</option>;
            })}
          </select>
          <button
            data-feature-id="remote-chat-agents-toggle"
            onClick={() => setShowAgentMgr((v) => !v)}
            title="Manage agents"
            className={`px-2 py-1 rounded-lg text-xs shrink-0 border ${
              showAgentMgr
                ? 'bg-slate-800 text-white border-slate-800 dark:bg-slate-200 dark:text-slate-900'
                : 'bg-slate-100 text-slate-600 border-slate-300 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-600'
            }`}
          >
            ⚙ Agents
          </button>
        </div>

        {/* Agent manager: spin / rename-label / stop */}
        {showAgentMgr && (
          <div data-feature-id="remote-chat-agent-mgr" className="mt-2 rounded-lg border border-slate-200 dark:border-slate-700 p-2 bg-white dark:bg-slate-800/50">
            <div className="flex items-center gap-2 mb-1.5">
              <span className="text-[11px] font-semibold text-slate-500 dark:text-slate-300">Central agents ({localAgents.length})</span>
              <button
                data-feature-id="remote-chat-spin-agent"
                onClick={spinAgent}
                disabled={spinning}
                className="ml-auto text-[11px] font-semibold px-2 py-1 rounded-lg bg-emerald-600 text-white hover:bg-emerald-500 disabled:opacity-40"
              >
                {spinning ? 'Spinning…' : '＋ Spin agent'}
              </button>
            </div>
            {spinError && (
              <div data-feature-id="remote-chat-spin-error" className="mb-1.5 rounded-lg px-2.5 py-1.5 text-[11px] font-medium bg-rose-100 text-rose-800 dark:bg-rose-950/60 dark:text-rose-200">
                ⛔ Cannot spin — insufficient resources.
                {' '}load {spinError.load_ratio}× (limit {spinError.high_load_ratio}), RAM {spinError.mem_mb}MB (min {spinError.min_mem_mb}),
                {' '}active {spinError.active}/{spinError.max}.
              </div>
            )}
            <div className="space-y-1">
              {localAgents.length === 0 && <div className="text-[11px] text-slate-400">No central agents.</div>}
              {localAgents.map((a) => (
                <div key={a.id} data-feature-id={`remote-chat-agent-row-${a.id}`} className="flex items-center gap-2 text-xs">
                  {renamingAgentId === a.id ? (
                    <input
                      data-feature-id={`remote-chat-agent-label-input-${a.id}`}
                      autoFocus
                      value={agentLabelText}
                      onChange={(e) => setAgentLabelText(e.target.value)}
                      onBlur={() => saveAgentLabel(a.id)}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') { e.preventDefault(); saveAgentLabel(a.id); }
                        if (e.key === 'Escape') { e.preventDefault(); setRenamingAgentId(null); }
                      }}
                      placeholder="display label"
                      className="flex-1 px-1.5 py-0.5 rounded text-xs bg-white dark:bg-slate-900 border border-slate-400 outline-none"
                    />
                  ) : (
                    <span className="flex-1 truncate">
                      <b className="text-slate-700 dark:text-slate-200">{a.label || a.id}</b>
                      {a.label && <span className="text-slate-400"> ({a.id})</span>}
                      {a.task && <span className="text-slate-400"> · {a.state}: {a.task.id}</span>}
                    </span>
                  )}
                  <button
                    data-feature-id={`remote-chat-agent-rename-${a.id}`}
                    onClick={() => { setRenamingAgentId(a.id); setAgentLabelText(a.label || ''); }}
                    title="Rename (display label only)"
                    className="w-5 h-5 rounded flex items-center justify-center hover:bg-sky-500 hover:text-white text-[10px]"
                  >
                    ✎
                  </button>
                  <button
                    data-feature-id={`remote-chat-agent-stop-${a.id}`}
                    onClick={() => stopAgent(a.id)}
                    title="Stop agent (frees capacity, keeps worktree)"
                    className="w-5 h-5 rounded flex items-center justify-center hover:bg-rose-500 hover:text-white text-[10px]"
                  >
                    ⏹
                  </button>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>

      {/* Chat selector (horizontal scroll of chat pills) */}
      <div className="flex gap-1.5 px-3 py-2 overflow-x-auto border-b border-slate-200 dark:border-slate-800 shrink-0">
        {visibleChats.length === 0 && (
          <span className="text-[11px] text-slate-400 py-1">
            No threads with {target === ORCHESTRATOR_TARGET ? 'the orchestrator' : isAgentTarget ? target : 'the assistant'} yet — start one below.
          </span>
        )}
        {visibleChats.map((c) => (
          <div
            key={c.id}
            data-feature-id={`remote-chat-tab-${c.id}`}
            onClick={() => renamingId !== c.id && setActiveId(c.id)}
            onDoubleClick={() => { setRenamingId(c.id); setRenameText(c.title || ''); }}
            title="Double-click to rename"
            className={`group flex items-center gap-1 pl-2.5 pr-1 py-1 rounded-full text-xs whitespace-nowrap cursor-pointer border transition-colors ${
              activeId === c.id
                ? 'bg-slate-800 text-white border-slate-800 dark:bg-slate-200 dark:text-slate-900 dark:border-slate-200'
                : 'bg-slate-100 text-slate-600 border-slate-200 hover:bg-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:border-slate-700 dark:hover:bg-slate-700'
            }`}
          >
            {renamingId === c.id ? (
              <input
                data-feature-id={`remote-chat-rename-${c.id}`}
                autoFocus
                value={renameText}
                onChange={(e) => setRenameText(e.target.value)}
                onClick={(e) => e.stopPropagation()}
                onBlur={() => saveRename(c.id)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') { e.preventDefault(); saveRename(c.id); }
                  if (e.key === 'Escape') { e.preventDefault(); setRenamingId(null); }
                }}
                className="w-28 px-1 py-0.5 rounded text-xs text-slate-800 dark:text-slate-100 bg-white dark:bg-slate-900 border border-slate-400 outline-none"
              />
            ) : (
              <span className="max-w-[120px] truncate">{c.title || `Chat ${c.id}`}</span>
            )}
            <span className="opacity-60 tabular-nums">{c.message_count}</span>
            <button
              data-feature-id={`remote-chat-rename-btn-${c.id}`}
              onClick={(e) => { e.stopPropagation(); setRenamingId(c.id); setRenameText(c.title || ''); }}
              aria-label={`Rename chat ${c.id}`}
              className="w-4 h-4 rounded-full flex items-center justify-center hover:bg-sky-500 hover:text-white text-[10px]"
              title="Rename chat"
            >
              ✎
            </button>
            <button
              data-feature-id={`remote-chat-delete-${c.id}`}
              onClick={(e) => { e.stopPropagation(); deleteChat(c.id); }}
              aria-label={`Delete chat ${c.id}`}
              className="w-4 h-4 rounded-full flex items-center justify-center hover:bg-rose-500 hover:text-white"
              title="Delete chat"
            >
              🗑
            </button>
          </div>
        ))}
      </div>

      {/* Message history (also a drag-drop target for uploads). Wrapped in a
          relative container so the "↓ new messages" pill can float above it. */}
      <div className="relative flex-1 min-h-0 flex flex-col">
      {showJump && (
        <button
          data-feature-id="remote-chat-jump-bottom"
          onClick={jumpToBottom}
          className="absolute z-10 left-1/2 -translate-x-1/2 bottom-3 px-3 py-1.5 rounded-full text-xs font-semibold shadow-lg bg-sky-600 text-white hover:bg-sky-500 flex items-center gap-1"
        >
          ↓ New messages
        </button>
      )}
      <div
        ref={scrollRef}
        data-feature-id="remote-chat-history"
        onScroll={onHistoryScroll}
        onDragOver={(e) => { e.preventDefault(); setDragOver(true); }}
        onDragLeave={() => setDragOver(false)}
        onDrop={(e) => {
          e.preventDefault(); setDragOver(false);
          if (e.dataTransfer?.files?.length) uploadFiles(e.dataTransfer.files);
        }}
        className={`relative flex-1 overflow-y-auto px-3 py-3 space-y-3 bg-slate-100 dark:bg-slate-950 ${
          dragOver ? 'ring-2 ring-inset ring-sky-400' : ''
        }`}
      >
        {dragOver && (
          <div className="pointer-events-none absolute inset-0 flex items-center justify-center bg-sky-500/10 text-sky-600 dark:text-sky-300 text-sm font-semibold">
            Drop image to attach
          </div>
        )}
        {loadingOlder && (
          <div data-feature-id="remote-chat-loading-older" className="text-center text-[11px] text-slate-400 animate-pulse py-1">
            loading older…
          </div>
        )}
        {!hasMore && messages.length > MSG_PAGE && (
          <div className="text-center text-[10px] text-slate-300 dark:text-slate-600 py-1">— start of conversation —</div>
        )}
        {messages.length === 0 && !sending && (
          <div className="text-xs text-slate-400 text-center mt-8">
            Select task rows on the left, then ask about them.<br />Attach a screenshot with 📎 or drag-drop.
          </div>
        )}
        {messages.map((m) => (
          <div
            key={m.id}
            data-feature-id={`remote-chat-msg-${m.role}`}
            className={`flex ${m.role === 'user' ? 'justify-end' : 'justify-start'}`}
          >
            <div
              className={`max-w-[85%] rounded-2xl px-3 py-2 text-sm whitespace-pre-wrap break-words shadow-sm ${
                m.role === 'user'
                  ? 'bg-sky-600 text-white rounded-br-sm'
                  : m.role === 'agent'
                    ? 'bg-violet-100 text-violet-900 border border-violet-300 dark:bg-violet-900/40 dark:text-violet-50 dark:border-violet-700/60 rounded-bl-sm font-mono text-[12px]'
                    : 'bg-white text-slate-800 border border-slate-200 dark:bg-slate-800 dark:text-slate-100 dark:border-slate-700 rounded-bl-sm'
              }`}
            >
              {m.role === 'agent' && (
                <div className="text-[10px] uppercase tracking-wider font-semibold text-violet-600 dark:text-violet-300 mb-1 not-italic">
                  agent {m.task_ids?.[0]?.replace('@', '') || ''} · pane output
                </div>
              )}
              <MessageBody text={m.text} role={m.role} />
              {/* Image attachment thumbnails */}
              {m.attachments && m.attachments.length > 0 && m.chat_id > 0 && (
                <div className="flex flex-wrap gap-1.5 mt-1.5">
                  {m.attachments.filter((a) => IMAGE_RE.test(a.name)).map((a) => (
                    <a
                      key={a.name}
                      data-feature-id={`remote-chat-msg-img-${a.name}`}
                      href={`/orch-api/chats/${m.chat_id}/uploads/${a.name}`}
                      target="_blank" rel="noreferrer"
                      onClick={(e) => e.stopPropagation()}
                    >
                      <img
                        src={`/orch-api/chats/${m.chat_id}/uploads/${a.name}`}
                        alt={a.orig}
                        className="max-h-32 rounded-lg border border-white/30"
                      />
                    </a>
                  ))}
                </div>
              )}
              {m.role === 'user' && <TaskChips ids={(m.task_ids || []).filter((t) => !t.startsWith('@'))} />}
              <div className={`text-[10px] mt-1 ${m.role === 'user' ? 'text-sky-100/90' : 'text-slate-400 dark:text-slate-500'}`}>
                {fmtShort(m.ts)}
              </div>
            </div>
          </div>
        ))}
        {sending && (
          <div className="flex justify-start" data-feature-id="remote-chat-typing">
            <div className="rounded-2xl px-3 py-2 text-sm bg-white border border-slate-200 dark:bg-slate-800 dark:border-slate-700 text-slate-400 animate-pulse">
              {isAgentTarget ? `injecting into ${target}…` : 'assistant is thinking…'}
            </div>
          </div>
        )}
      </div>
      </div>

      {/* Composer */}
      <div className="border-t border-slate-200 dark:border-slate-800 p-3 shrink-0">
        {err && <div className="text-[11px] text-rose-500 mb-1.5">{err}</div>}

        {/* Warning: injecting interrupts a live agent's work */}
        {isAgentTarget && (
          <div
            data-feature-id="remote-chat-agent-warning"
            className="mb-1.5 rounded-lg px-2.5 py-1.5 text-[11px] font-medium bg-amber-100 text-amber-800 dark:bg-amber-900/50 dark:text-amber-200"
          >
            ⚠ Sending will type directly into <b>{target}</b>'s live session and interrupt
            {targetAgent?.task ? ` its work on ${targetAgent.task.id}` : ' its current work'}.
          </div>
        )}

        <div className="flex items-center justify-between mb-1.5 text-[11px] text-slate-400 gap-2">
          <span data-feature-id="remote-chat-attached">
            {isAgentTarget ? (
              <>Tasks are not sent to agents.</>
            ) : selectedIds.length > 0 ? (
              <>Attached: <b className="text-slate-600 dark:text-slate-300">{selectedIds.join(', ')}</b> ({selectedIds.length})</>
            ) : (
              'No tasks attached — select rows to attach.'
            )}
          </span>
          {ctx && <span className="tabular-nums shrink-0">{ctx.chars}/{ctx.cap} ctx</span>}
        </div>

        {/* Staged upload thumbnails */}
        {uploads.length > 0 && (
          <div data-feature-id="remote-chat-uploads" className="flex flex-wrap gap-2 mb-2">
            {uploads.map((u, i) => (
              <div key={u.name} className="relative">
                {u.isImage ? (
                  <img src={u.url} alt={u.orig} className="h-14 w-14 object-cover rounded-lg border border-slate-300 dark:border-slate-600" />
                ) : (
                  <div className="h-14 w-14 rounded-lg border border-slate-300 dark:border-slate-600 flex items-center justify-center text-[9px] p-1 text-center break-all bg-slate-100 dark:bg-slate-800">{u.orig}</div>
                )}
                <button
                  data-feature-id={`remote-chat-upload-remove-${i}`}
                  onClick={() => setUploads((cur) => cur.filter((x) => x.name !== u.name))}
                  aria-label="Remove attachment"
                  className="absolute -top-1.5 -right-1.5 w-4 h-4 rounded-full bg-rose-500 text-white text-[10px] leading-none flex items-center justify-center"
                >
                  ×
                </button>
              </div>
            ))}
          </div>
        )}

        <div className="flex items-end gap-2">
          <input
            ref={fileInputRef}
            data-feature-id="remote-chat-file-input"
            type="file"
            accept="image/*"
            multiple
            className="hidden"
            onChange={(e) => { if (e.target.files) uploadFiles(e.target.files); e.target.value = ''; }}
          />
          <button
            data-feature-id="remote-chat-attach"
            onClick={() => fileInputRef.current?.click()}
            disabled={isAgentTarget}
            title={isAgentTarget ? 'Attachments go to the assistant only' : 'Attach screenshot'}
            className="px-2.5 py-2.5 rounded-lg text-base bg-slate-100 hover:bg-slate-200 dark:bg-slate-800 dark:hover:bg-slate-700 disabled:opacity-40 disabled:cursor-not-allowed shrink-0"
          >
            📎
          </button>
          <textarea
            data-feature-id="remote-chat-input"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); }
            }}
            onPaste={handlePaste}
            rows={2}
            placeholder={isAgentTarget ? `Type a command for ${target}…` : 'Ask about tasks… (Enter to send · paste/📎 an image)'}
            className="flex-1 resize-none px-3 py-2 rounded-lg text-sm bg-white dark:bg-slate-800 text-slate-900 dark:text-slate-100 placeholder:text-slate-400 dark:placeholder:text-slate-500 border border-slate-300 dark:border-slate-600 outline-none focus:border-slate-400 dark:focus:border-slate-500"
          />
          <button
            data-feature-id="remote-chat-send"
            onClick={send}
            disabled={sending || (!input.trim() && uploads.length === 0)}
            className="px-4 py-2.5 rounded-lg text-sm font-semibold bg-slate-800 text-white hover:bg-slate-700 dark:bg-slate-200 dark:text-slate-900 dark:hover:bg-white disabled:opacity-40 disabled:cursor-not-allowed shrink-0"
          >
            Send
          </button>
        </div>
      </div>
    </div>,
    document.body,
  );
};

export default RemotePage;
