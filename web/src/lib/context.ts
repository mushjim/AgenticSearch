import type { ContextTurn, SearchContext, TurnRecord } from '../types/search';

const MAX_RECENT_TURNS = 3;
const MAX_SUMMARY_CHARS = 300;

function truncate(text: string, maxLen: number): string {
  const clean = text.replace(/\s+/g, ' ').trim();
  if (clean.length <= maxLen) {
    return clean;
  }
  return clean.slice(0, maxLen - 1) + '…';
}

function summarizeTurn(turn: TurnRecord): string {
  const parts: string[] = [];
  if (turn.resolvedQuery && turn.resolvedQuery !== turn.query) {
    parts.push(`补全问题：${turn.resolvedQuery}`);
  } else {
    parts.push(`提问：${turn.query}`);
  }
  if (turn.hardConstraints.length > 0) {
    parts.push(`硬条件：${turn.hardConstraints.join('；')}`);
  }
  if (turn.softConstraints.length > 0) {
    parts.push(`偏好：${turn.softConstraints.join('、')}`);
  }
  if (turn.kind === 'empty') {
    parts.push('本轮未命中本地资料');
  } else if (turn.sources.length > 0) {
    parts.push(`检索到 ${turn.sources.length} 篇本地资料`);
  }
  return truncate(parts.join('；'), MAX_SUMMARY_CHARS);
}

/**
 * Build bounded multi-turn context for the next search request.
 * Only completed turns enter context; stopped, interrupted, and failed turns are excluded.
 */
export function buildSearchContext(
  turns: TurnRecord[],
  pendingClarification: string | null,
): SearchContext | undefined {
  const completed: ContextTurn[] = [];

  for (const turn of turns) {
    if (turn.status !== 'done') {
      continue;
    }
    if (turn.kind === 'clarify' || turn.kind === 'outside') {
      continue;
    }
    completed.push({
      question: turn.query.slice(0, 1000),
      summary: summarizeTurn(turn),
    });
  }

  const recent = completed.slice(-MAX_RECENT_TURNS);
  const pending = pendingClarification?.trim() || null;

  if (recent.length === 0 && !pending) {
    return undefined;
  }

  return {
    recent,
    pending_clarification: pending,
  };
}
