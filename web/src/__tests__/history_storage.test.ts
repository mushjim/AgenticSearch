import { describe, expect, it, vi } from 'vitest';
import {
  clearStoredHistory,
  deriveConversationTitle,
  formatRelativeTime,
  HISTORY_STORAGE_KEY,
  loadHistory,
  MAX_HISTORY_CONVERSATIONS,
  removeConversation,
  saveHistory,
  upsertConversation,
} from '../lib/historyStorage';
import type { ConversationRecord, TurnRecord } from '../types/search';

function makeTurn(overrides: Partial<TurnRecord> = {}): TurnRecord {
  return {
    turnId: 'turn-1',
    turnIndex: 1,
    requestId: 'req-1',
    query: '黄皮怎么选粉色口红？',
    contextSnapshot: null,
    status: 'done',
    kind: 'answer',
    provider: 'offline',
    model: 'local-rules',
    city: '多垂类',
    snapshot: '2026-09-03',
    planAction: 'search',
    hardConstraints: [],
    softConstraints: [],
    resolvedQuery: '',
    rounds: [],
    checks: [],
    skippedDuplicate: false,
    sources: [],
    sourcesReceived: true,
    answerText: '优先选带灰调玫瑰豆沙粉。[1]',
    citations: { valid: [1], invalid: [], missing: false, warning: false },
    failedCalls: [],
    conflict: false,
    errorMessage: null,
    errorPhase: null,
    retryable: false,
    traceExpanded: true,
    totalRounds: 1,
    elapsedMs: 120,
    timing: {
      submitMonotonicMs: 0,
      firstDeltaMonotonicMs: 10,
      firstVisibleMonotonicMs: 20,
      completeMonotonicMs: 120,
      firstVisibleLatencyMs: 20,
      completeLatencyMs: 120,
      backendFirstAnswerMs: 10,
      backendTotalMs: 120,
      earlyFirstParagraph: false,
    },
    ...overrides,
  };
}

describe('historyStorage', () => {
  it('enforces LRU ordering with a 5-conversation cap and preserves createdAt on update', () => {
    let list: ConversationRecord[] = [];
    for (let i = 1; i <= 6; i += 1) {
      list = upsertConversation(
        list,
        {
          id: `conv-${i}`,
          turns: [makeTurn({ turnId: `t-${i}`, query: `问题 ${i}` })],
          pendingClarification: null,
        },
        1000 * i,
      );
    }

    expect(list).toHaveLength(MAX_HISTORY_CONVERSATIONS);
    expect(list.map((c) => c.id)).toEqual(['conv-6', 'conv-5', 'conv-4', 'conv-3', 'conv-2']);

    // Continuing conv-2 bumps it to #1 while keeping its original createdAt (2000).
    list = upsertConversation(
      list,
      {
        id: 'conv-2',
        turns: [
          makeTurn({ turnId: 't-2', query: '问题 2' }),
          makeTurn({ turnId: 't-2b', turnIndex: 2, query: '追问 2' }),
        ],
        pendingClarification: null,
      },
      9000,
    );

    expect(list.map((c) => c.id)).toEqual(['conv-2', 'conv-6', 'conv-5', 'conv-4', 'conv-3']);
    expect(list[0].createdAt).toBe(2000);
    expect(list[0].updatedAt).toBe(9000);
    expect(list[0].turns).toHaveLength(2);
  });

  it('normalizes in-flight turns to interrupted and collapses traceExpanded on reload', () => {
    const conv: ConversationRecord = {
      id: 'conv-stream',
      title: '半截问题',
      createdAt: 1000,
      updatedAt: 2000,
      pendingClarification: null,
      turns: [
        makeTurn({ turnId: 't-done', status: 'done', traceExpanded: true }),
        makeTurn({
          turnId: 't-streaming',
          turnIndex: 2,
          status: 'streaming',
          answerText: '已生成半截',
          retryable: false,
          errorMessage: null,
        }),
      ],
    };
    saveHistory([conv]);

    const loaded = loadHistory();
    expect(loaded).toHaveLength(1);
    expect(loaded[0].turns[0].status).toBe('done');
    expect(loaded[0].turns[0].traceExpanded).toBe(false);
    expect(loaded[0].turns[1].status).toBe('interrupted');
    expect(loaded[0].turns[1].retryable).toBe(true);
    expect(loaded[0].turns[1].answerText).toBe('已生成半截');
    expect(loaded[0].turns[1].errorMessage).toContain('上次生成尚未完成');
  });

  it('tolerates corrupted JSON, mismatched versions, and invalid entries', () => {
    window.localStorage.setItem(HISTORY_STORAGE_KEY, '{not-json');
    expect(loadHistory()).toEqual([]);

    window.localStorage.setItem(
      HISTORY_STORAGE_KEY,
      JSON.stringify({ version: 99, conversations: [] }),
    );
    expect(loadHistory()).toEqual([]);

    window.localStorage.setItem(
      HISTORY_STORAGE_KEY,
      JSON.stringify({
        version: 1,
        conversations: [
          { id: '', createdAt: 1, updatedAt: 1, turns: [] },
          {
            id: 'conv-ok',
            title: '',
            createdAt: 100,
            updatedAt: 200,
            turns: [makeTurn({ query: '  有效   问题  ' })],
            pendingClarification: null,
          },
        ],
      }),
    );
    const loaded = loadHistory();
    expect(loaded).toHaveLength(1);
    expect(loaded[0].id).toBe('conv-ok');
    expect(loaded[0].title).toBe('有效 问题');
  });

  it('degrades gracefully when localStorage throws QuotaExceededError', () => {
    const convs: ConversationRecord[] = [1, 2, 3].map((i) => ({
      id: `conv-${i}`,
      title: `对话 ${i}`,
      createdAt: i * 1000,
      updatedAt: i * 1000,
      pendingClarification: null,
      turns: [
        makeTurn({
          turnId: `t-${i}`,
          rounds: [{ round: 1, gap: null, queries: [{ query: 'q', tag_ids: [] }], calls: [] }],
        }),
      ],
    }));

    const originalSetItem = Storage.prototype.setItem;
    let calls = 0;
    const spy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(function (
      this: Storage,
      key: string,
      value: string,
    ) {
      calls += 1;
      if (calls === 1) {
        throw new DOMException('Quota exceeded', 'QuotaExceededError');
      }
      return originalSetItem.call(this, key, value);
    });

    expect(() => saveHistory(convs)).not.toThrow();
    spy.mockRestore();

    const loaded = loadHistory();
    expect(loaded).toHaveLength(3);
    // Newest conversation keeps rounds, older conversations were compacted.
    expect(loaded[0].turns[0].rounds).toHaveLength(1);
    expect(loaded[1].turns[0].rounds).toEqual([]);
  });

  it('removes individual conversations, clears storage, derives titles, and formats relative times', () => {
    const c1: ConversationRecord = {
      id: 'c1',
      title: '第一条',
      createdAt: 1,
      updatedAt: 1,
      turns: [makeTurn()],
      pendingClarification: null,
    };
    const c2: ConversationRecord = {
      id: 'c2',
      title: '第二条',
      createdAt: 2,
      updatedAt: 2,
      turns: [makeTurn()],
      pendingClarification: null,
    };
    saveHistory([c1, c2]);
    const remaining = removeConversation([c2, c1], 'c1');
    expect(remaining.map((c) => c.id)).toEqual(['c2']);

    clearStoredHistory();
    expect(loadHistory()).toEqual([]);

    expect(deriveConversationTitle([makeTurn({ query: 'a'.repeat(100) })])).toHaveLength(80);

    const now = new Date(2026, 11, 31, 18, 0, 0).getTime();
    expect(formatRelativeTime(now - 20_000, now)).toBe('刚刚');
    expect(formatRelativeTime(now - 5 * 60_000, now)).toBe('5 分钟前');
    expect(formatRelativeTime(now - 3 * 3_600_000, now)).toBe('3 小时前');
    expect(formatRelativeTime(new Date(2026, 11, 30, 9, 5, 0).getTime(), now)).toBe('昨天 09:05');
    expect(formatRelativeTime(new Date(2026, 9, 15, 14, 30, 0).getTime(), now)).toBe('10-15 14:30');
    expect(formatRelativeTime(new Date(2025, 4, 2, 8, 0, 0).getTime(), now)).toBe('2025-05-02');
  });
});
