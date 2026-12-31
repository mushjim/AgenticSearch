import type { ConversationRecord, TurnRecord, TurnStatus, TurnTiming } from '../types/search';

export const HISTORY_STORAGE_KEY = 'agentic_search_history_v1';
export const MAX_HISTORY_CONVERSATIONS = 5;
const MAX_TITLE_CHARS = 80;
const STORAGE_VERSION = 1;

const NON_TERMINAL_STATUSES: ReadonlySet<TurnStatus> = new Set([
  'pending',
  'planning',
  'searching',
  'streaming',
]);

interface StoredHistoryEnvelope {
  version: number;
  conversations: ConversationRecord[];
}

function defaultTiming(): TurnTiming {
  return {
    submitMonotonicMs: 0,
    firstDeltaMonotonicMs: null,
    firstVisibleMonotonicMs: null,
    completeMonotonicMs: null,
    firstVisibleLatencyMs: null,
    completeLatencyMs: null,
    backendFirstAnswerMs: null,
    backendTotalMs: null,
    earlyFirstParagraph: false,
  };
}

export function deriveConversationTitle(turns: TurnRecord[]): string {
  const raw = turns[0]?.query ?? '';
  const clean = raw.replace(/\s+/g, ' ').trim();
  if (!clean) {
    return '未命名对话';
  }
  if (clean.length <= MAX_TITLE_CHARS) {
    return clean;
  }
  return `${clean.slice(0, MAX_TITLE_CHARS - 1)}…`;
}

export function normalizeRestoredTurn(turn: TurnRecord, index: number): TurnRecord {
  const isInFlight = NON_TERMINAL_STATUSES.has(turn.status);
  const timing: TurnTiming = {
    ...defaultTiming(),
    ...(turn.timing && typeof turn.timing === 'object' ? turn.timing : {}),
  };

  const base: TurnRecord = {
    ...turn,
    turnIndex: typeof turn.turnIndex === 'number' && turn.turnIndex > 0 ? turn.turnIndex : index + 1,
    requestId: typeof turn.requestId === 'string' ? turn.requestId : null,
    contextSnapshot: turn.contextSnapshot ?? null,
    kind: turn.kind ?? null,
    provider: turn.provider ?? null,
    model: turn.model ?? null,
    city: turn.city ?? null,
    snapshot: turn.snapshot ?? null,
    planAction: turn.planAction ?? null,
    hardConstraints: Array.isArray(turn.hardConstraints) ? turn.hardConstraints : [],
    softConstraints: Array.isArray(turn.softConstraints) ? turn.softConstraints : [],
    resolvedQuery: typeof turn.resolvedQuery === 'string' ? turn.resolvedQuery : '',
    rounds: Array.isArray(turn.rounds) ? turn.rounds : [],
    checks: Array.isArray(turn.checks) ? turn.checks : [],
    skippedDuplicate: Boolean(turn.skippedDuplicate),
    sources: Array.isArray(turn.sources) ? turn.sources : [],
    sourcesReceived: Boolean(turn.sourcesReceived),
    answerText: typeof turn.answerText === 'string' ? turn.answerText : '',
    citations: turn.citations ?? null,
    failedCalls: Array.isArray(turn.failedCalls) ? turn.failedCalls : [],
    conflict: Boolean(turn.conflict),
    errorMessage: typeof turn.errorMessage === 'string' ? turn.errorMessage : null,
    errorPhase: turn.errorPhase ?? null,
    retryable: Boolean(turn.retryable),
    traceExpanded: false,
    totalRounds: typeof turn.totalRounds === 'number' ? turn.totalRounds : 0,
    elapsedMs: typeof turn.elapsedMs === 'number' ? turn.elapsedMs : null,
    timing,
  };

  if (isInFlight) {
    return {
      ...base,
      status: 'interrupted',
      errorPhase: base.errorPhase ?? 'stream',
      errorMessage: base.errorMessage || '上次生成尚未完成，已保留已收到的内容，可手动重试。',
      retryable: true,
      traceExpanded: false,
    };
  }

  return base;
}

function isValidTurnShape(item: unknown): item is TurnRecord {
  if (!item || typeof item !== 'object') {
    return false;
  }
  const obj = item as Record<string, unknown>;
  return (
    typeof obj.turnId === 'string' &&
    obj.turnId.length > 0 &&
    typeof obj.query === 'string' &&
    typeof obj.status === 'string'
  );
}

function isValidConversationShape(item: unknown): item is ConversationRecord {
  if (!item || typeof item !== 'object') {
    return false;
  }
  const obj = item as Record<string, unknown>;
  return (
    typeof obj.id === 'string' &&
    obj.id.length > 0 &&
    typeof obj.createdAt === 'number' &&
    Number.isFinite(obj.createdAt) &&
    typeof obj.updatedAt === 'number' &&
    Number.isFinite(obj.updatedAt) &&
    Array.isArray(obj.turns) &&
    obj.turns.length > 0 &&
    obj.turns.every(isValidTurnShape)
  );
}

function sortAndCap(list: ConversationRecord[]): ConversationRecord[] {
  return [...list]
    .sort((a, b) => (b.updatedAt - a.updatedAt) || (b.createdAt - a.createdAt))
    .slice(0, MAX_HISTORY_CONVERSATIONS);
}

export function loadHistory(): ConversationRecord[] {
  if (typeof window === 'undefined' || !window.localStorage) {
    return [];
  }
  try {
    const raw = window.localStorage.getItem(HISTORY_STORAGE_KEY);
    if (!raw) {
      return [];
    }
    const parsed = JSON.parse(raw) as Partial<StoredHistoryEnvelope> | null;
    if (!parsed || parsed.version !== STORAGE_VERSION || !Array.isArray(parsed.conversations)) {
      return [];
    }
    const valid: ConversationRecord[] = [];
    for (const item of parsed.conversations) {
      if (!isValidConversationShape(item)) {
        continue;
      }
      const normalizedTurns = item.turns.map((turn, idx) => normalizeRestoredTurn(turn, idx));
      valid.push({
        id: item.id,
        title: typeof item.title === 'string' && item.title.trim()
          ? item.title.trim()
          : deriveConversationTitle(normalizedTurns),
        createdAt: item.createdAt,
        updatedAt: item.updatedAt,
        turns: normalizedTurns,
        pendingClarification:
          typeof item.pendingClarification === 'string' && item.pendingClarification.trim()
            ? item.pendingClarification.trim()
            : null,
      });
    }
    return sortAndCap(valid);
  } catch {
    return [];
  }
}

function tryWritePayload(conversations: ConversationRecord[]): boolean {
  if (typeof window === 'undefined' || !window.localStorage) {
    return false;
  }
  try {
    const envelope: StoredHistoryEnvelope = {
      version: STORAGE_VERSION,
      conversations,
    };
    window.localStorage.setItem(HISTORY_STORAGE_KEY, JSON.stringify(envelope));
    return true;
  } catch {
    return false;
  }
}

export function saveHistory(conversations: ConversationRecord[]): void {
  const capped = sortAndCap(conversations);
  if (tryWritePayload(capped)) {
    return;
  }

  // Fallback 1: strip verbose search trace rounds/checks from older conversations.
  const compact = capped.map((conv, idx) =>
    idx === 0
      ? conv
      : {
          ...conv,
          turns: conv.turns.map((turn) => ({
            ...turn,
            rounds: [],
            checks: [],
          })),
        },
  );
  if (tryWritePayload(compact)) {
    return;
  }

  // Fallback 2: drop oldest conversations progressively until storage quota accepts it.
  for (let len = compact.length - 1; len >= 1; len -= 1) {
    if (tryWritePayload(compact.slice(0, len))) {
      return;
    }
  }
}

export function upsertConversation(
  list: ConversationRecord[],
  session: {
    id: string;
    turns: TurnRecord[];
    pendingClarification: string | null;
  },
  updatedAt: number = Date.now(),
): ConversationRecord[] {
  if (!session.id || session.turns.length === 0) {
    return list;
  }
  const existing = list.find((item) => item.id === session.id);
  const record: ConversationRecord = {
    id: session.id,
    title: deriveConversationTitle(session.turns),
    createdAt: existing ? existing.createdAt : updatedAt,
    updatedAt,
    turns: session.turns,
    pendingClarification: session.pendingClarification?.trim() || null,
  };
  const rest = list.filter((item) => item.id !== session.id);
  return sortAndCap([record, ...rest]);
}

export function removeConversation(
  list: ConversationRecord[],
  id: string,
): ConversationRecord[] {
  return list.filter((item) => item.id !== id);
}

export function clearStoredHistory(): void {
  if (typeof window === 'undefined' || !window.localStorage) {
    return;
  }
  try {
    window.localStorage.removeItem(HISTORY_STORAGE_KEY);
  } catch {
    // Ignore storage access errors in restricted environments.
  }
}

function pad2(n: number): string {
  return n < 10 ? `0${n}` : String(n);
}

export function formatRelativeTime(timestampMs: number, nowMs: number = Date.now()): string {
  const diffMs = Math.max(0, nowMs - timestampMs);
  if (diffMs < 60_000) {
    return '刚刚';
  }
  if (diffMs < 3_600_000) {
    return `${Math.floor(diffMs / 60_000)} 分钟前`;
  }

  const target = new Date(timestampMs);
  const now = new Date(nowMs);
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startOfYesterday = startOfToday - 86_400_000;
  const hhmm = `${pad2(target.getHours())}:${pad2(target.getMinutes())}`;

  if (timestampMs >= startOfToday) {
    return `${Math.floor(diffMs / 3_600_000)} 小时前`;
  }
  if (timestampMs >= startOfYesterday) {
    return `昨天 ${hhmm}`;
  }
  if (target.getFullYear() === now.getFullYear()) {
    return `${pad2(target.getMonth() + 1)}-${pad2(target.getDate())} ${hhmm}`;
  }
  return `${target.getFullYear()}-${pad2(target.getMonth() + 1)}-${pad2(target.getDate())}`;
}
