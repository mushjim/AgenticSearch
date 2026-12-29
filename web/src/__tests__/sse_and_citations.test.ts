import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import { parseAnswerCitations } from '../lib/citations';
import { buildSearchContext } from '../lib/context';
import { summarizeTurnMetrics } from '../lib/metrics';
import { createInitialSessionState, sessionReducer } from '../lib/searchState';
import { createSseParser } from '../lib/sse';
import type { AgentSseEvent } from '../types/search';

const THIS_DIR = path.dirname(fileURLToPath(import.meta.url));
const PART2_DUAL_DIR = path.resolve(THIS_DIR, '../../../runs/part2/offline/dual');

function loadJsonlEvents(filename: 'dev01.jsonl' | 'dev02.jsonl' | 'dev03.jsonl'): AgentSseEvent[] {
  const fullPath = path.join(PART2_DUAL_DIR, filename);
  return fs
    .readFileSync(fullPath, 'utf-8')
    .split(/\r?\n/)
    .filter((line: string) => line.trim().length > 0)
    .map((line: string) => JSON.parse(line) as AgentSseEvent);
}

describe('SSE parser', () => {
  it('decodes multi-byte Chinese UTF-8 split across chunk boundaries and multiple events per chunk', () => {
    const encoder = new TextEncoder();
    const raw =
      ': keep-alive\n\n' +
      'event: answer_delta\n' +
      'data: {"event":"answer_delta","request_id":"req-1","text":"地铁5号线「和平里北街」D口出"}\n\n' +
      'event: done\r\n' +
      'data: {"event":"done","request_id":"req-1","answer":"地铁5号线「和平里北街」D口出","kind":"answer","rounds":1,"failed_calls":[],"conflict":false,"usage":[],"citations":{"valid":[],"invalid":[],"missing":false,"warning":false}}\r\n\r\n';

    const bytes = encoder.encode(raw);
    const received: AgentSseEvent[] = [];
    const parser = createSseParser((ev) => received.push(ev));

    // Feed 1 byte at a time to stress-test multi-byte UTF-8 and partial SSE frames.
    for (let i = 0; i < bytes.length; i += 1) {
      parser.push(bytes.subarray(i, i + 1));
    }
    parser.finish();

    expect(received).toHaveLength(2);
    expect(received[0].event).toBe('answer_delta');
    if (received[0].event === 'answer_delta') {
      expect(received[0].text).toBe('地铁5号线「和平里北街」D口出');
    }
    expect(received[1].event).toBe('done');
  });
});

describe('Citation parser', () => {
  it('preserves literal stars and unpaired markers in finished text', () => {
    const text = '2 * 3 = 6，**未闭合';
    expect(parseAnswerCitations(text, new Set(), false).segments).toEqual([{ type: 'text', value: text }]);
  });

  it('buffers incomplete trailing citation brackets while streaming and marks invalid refs non-clickable', () => {
    const allowed = new Set([1, 2]);

    const streamingPartial = parseAnswerCitations('从和平里北街D口出 [1] 继续走 [', allowed, true);
    expect(streamingPartial.bufferedTail).toBe('[');
    expect(streamingPartial.validRefs).toEqual([1]);
    expect(streamingPartial.invalidRefs).toEqual([]);

    const streamingHalfNumber = parseAnswerCitations('继续走 [1', allowed, true);
    expect(streamingHalfNumber.bufferedTail).toBe('[1');
    expect(streamingHalfNumber.segments).toEqual([{ type: 'text', value: '继续走 ' }]);

    const finished = parseAnswerCitations('路线见[1][99][2,3]', allowed, false);
    expect(finished.bufferedTail).toBe('');
    expect(finished.validRefs).toEqual([1]);
    expect(finished.invalidRefs).toEqual(['99', '2,3']);
    expect(finished.segments.map((s) => s.type)).toEqual([
      'text',
      'valid_ref',
      'invalid_ref',
      'invalid_ref',
    ]);
  });
});

describe('Part 2 JSONL trace replay & reducer invariants', () => {
  it('replays dev01, dev02, and dev03 accurately without duplicating answer text', () => {
    const dev01 = loadJsonlEvents('dev01.jsonl');
    const dev02 = loadJsonlEvents('dev02.jsonl');
    const dev03 = loadJsonlEvents('dev03.jsonl');

    let state = createInitialSessionState();

    // Replay dev01 (1 round, 4 calls, 3 sources, 1 cited)
    state = sessionReducer(state, {
      type: 'START_TURN',
      turnId: 't1',
      query: 'dev01',
      contextSnapshot: null,
      clearDraft: true,
    });
    for (const ev of dev01) {
      state = sessionReducer(state, { type: 'SSE_EVENT', turnId: 't1', event: ev });
    }
    const t1 = state.turns[0];
    expect(t1.status).toBe('done');
    expect(t1.kind).toBe('answer');
    expect(t1.totalRounds).toBe(1);
    expect(t1.rounds).toHaveLength(1);
    expect(t1.rounds[0].calls).toHaveLength(4);
    expect(t1.sources).toHaveLength(3);
    expect(t1.citations?.valid).toEqual([1]);
    expect(t1.traceExpanded).toBe(false);
    expect(t1.answerText).toContain('和平里北街');
    // Ensure done did not double-append deltas.
    expect(t1.answerText.match(/以上仅为离线检索摘录/g)?.length).toBe(1);

    // Replay dev02 (2 rounds, 6 calls, 4 sources, follow-up gap)
    state = sessionReducer(state, {
      type: 'START_TURN',
      turnId: 't2',
      query: 'dev02',
      contextSnapshot: null,
      clearDraft: true,
    });
    for (const ev of dev02) {
      state = sessionReducer(state, { type: 'SSE_EVENT', turnId: 't2', event: ev });
    }
    const t2 = state.turns[1];
    expect(t2.status).toBe('done');
    expect(t2.totalRounds).toBe(2);
    expect(t2.rounds).toHaveLength(2);
    expect(t2.rounds[0].calls.length + t2.rounds[1].calls.length).toBe(6);
    expect(t2.rounds[1].gap).toContain('步行里程');
    expect(t2.sources).toHaveLength(4);
    expect(t2.answerText).toContain('不能保证');

    // Replay dev03 (0 rounds clarify)
    state = sessionReducer(state, {
      type: 'START_TURN',
      turnId: 't3',
      query: '我想坐地铁去那里，怎么走？',
      contextSnapshot: null,
      clearDraft: true,
    });
    for (const ev of dev03) {
      state = sessionReducer(state, { type: 'SSE_EVENT', turnId: 't3', event: ev });
    }
    const t3 = state.turns[2];
    expect(t3.status).toBe('done');
    expect(t3.kind).toBe('clarify');
    expect(t3.totalRounds).toBe(0);
    expect(t3.rounds).toHaveLength(0);
    expect(state.pendingClarification).toBe('我想坐地铁去那里，怎么走？');
  });

  it('handles duplicate-query stop event, out-of-order tool_end, late events after user stop, and history inspection lock', () => {
    let state = createInitialSessionState();

    // Turn 1 completes with source ref 1
    state = sessionReducer(state, {
      type: 'START_TURN',
      turnId: 't1',
      query: '问题一',
      contextSnapshot: null,
      clearDraft: true,
    });
    const t1Events: AgentSseEvent[] = [
      { event: 'start', request_id: 'r1', mode: 'dual', city: '北京', snapshot: '2026-09-03', query: '问题一', provider: 'offline', model: 'local-rules-v1' },
      { event: 'tool_start', request_id: 'r1', round: 1, call_id: 'r1-1', tool: 'tag_search', query: '地坛', tag_ids: [] },
      { event: 'tool_start', request_id: 'r1', round: 1, call_id: 'r1-2', tool: 'community_search', query: '地坛', tag_ids: [] },
      // Out-of-order completion: r1-2 finishes before r1-1
      { event: 'tool_end', request_id: 'r1', round: 1, call_id: 'r1-2', tool: 'community_search', status: 'ok', hits: [{ post_id: 'p2', title: 'B', published_at: null, rank: 1 }], elapsed_ms: 4 },
      { event: 'tool_end', request_id: 'r1', round: 1, call_id: 'r1-1', tool: 'tag_search', status: 'ok', hits: [{ post_id: 'p1', title: 'A', published_at: '2026-05-30', rank: 1 }], elapsed_ms: 9 },
      // Agent duplicate-query stop must NOT mark turn stopped
      { event: 'stop', request_id: 'r1', reason: 'duplicate_query' },
      { event: 'sources', request_id: 'r1', items: [{ ref: 1, post_id: 'p1', title: '第一轮帖子A', published_at: '2026-05-30', excerpt: '摘录A', via: [{ round: 1, call_id: 'r1-1', tool: 'tag_search', rank: 1 }] }] },
      { event: 'answer_delta', request_id: 'r1', text: '回答一 [1]' },
      { event: 'done', request_id: 'r1', answer: '回答一 [1]', kind: 'answer', rounds: 1, failed_calls: [], conflict: false, usage: [], citations: { valid: [1], invalid: [], missing: false, warning: false } },
    ];
    for (const ev of t1Events) {
      state = sessionReducer(state, { type: 'SSE_EVENT', turnId: 't1', event: ev });
    }
    expect(state.turns[0].status).toBe('done');
    expect(state.turns[0].skippedDuplicate).toBe(true);
    expect(state.turns[0].rounds[0].calls[0].elapsedMs).toBe(9);
    expect(state.turns[0].rounds[0].calls[1].elapsedMs).toBe(4);

    // Turn 2 starts; user clicks Turn 1's [1] while Turn 2 is streaming
    state = sessionReducer(state, {
      type: 'START_TURN',
      turnId: 't2',
      query: '问题二',
      contextSnapshot: null,
      clearDraft: true,
    });
    state = sessionReducer(state, {
      type: 'SSE_EVENT',
      turnId: 't2',
      event: { event: 'start', request_id: 'r2', mode: 'dual', city: '北京', snapshot: '2026-09-03', query: '问题二', provider: 'offline', model: 'local-rules-v1' },
    });
    state = sessionReducer(state, { type: 'SELECT_CITATION', turnId: 't1', ref: 1 });
    expect(state.isInspectingHistory).toBe(true);
    expect(state.selectedSourceTurnId).toBe('t1');

    // Incoming events for Turn 2 must NOT hijack the right panel
    state = sessionReducer(state, {
      type: 'SSE_EVENT',
      turnId: 't2',
      event: { event: 'answer_delta', request_id: 'r2', text: '第二轮片段' },
    });
    expect(state.selectedSourceTurnId).toBe('t1');
    expect(state.selectedCitationRef).toBe(1);

    // User stops Turn 2; late answer_delta for Turn 2 must be ignored
    state = sessionReducer(state, { type: 'STOP_TURN', turnId: 't2' });
    expect(state.turns[1].status).toBe('stopped');
    state = sessionReducer(state, {
      type: 'SSE_EVENT',
      turnId: 't2',
      event: { event: 'answer_delta', request_id: 'r2', text: '迟到的片段不应出现' },
    });
    expect(state.turns[1].answerText).toBe('第二轮片段');

    // Bounded context excludes stopped turn t2 and keeps completed turn t1
    const ctx = buildSearchContext(state.turns, state.pendingClarification);
    expect(ctx?.recent).toHaveLength(1);
    expect(ctx?.recent[0].question).toBe('问题一');
  });

  it('isolates mismatched request_id streams and summarizes all-answered vs early-lead metrics', () => {
    let state = createInitialSessionState();
    state = sessionReducer(state, {
      type: 'START_TURN',
      turnId: 't1',
      query: '早首段题',
      contextSnapshot: null,
      clearDraft: true,
      submittedAtMs: 1000,
    });
    state = sessionReducer(state, {
      type: 'SSE_EVENT',
      turnId: 't1',
      receivedAtMs: 1200,
      event: { event: 'start', request_id: 'req-a', mode: 'dual', city: '多垂类', snapshot: '2026-09-03', query: '早首段题', provider: 'live', model: 'deepseek-flash' },
    });
    // Cross-request stale event must be ignored
    state = sessionReducer(state, {
      type: 'SSE_EVENT',
      turnId: 't1',
      receivedAtMs: 1300,
      event: { event: 'answer_delta', request_id: 'req-other', text: '串轮污染内容' },
    });
    expect(state.turns[0].answerText).toBe('');

    state = sessionReducer(state, {
      type: 'SSE_EVENT',
      turnId: 't1',
      receivedAtMs: 2500,
      event: { event: 'answer_delta', request_id: 'req-a', text: '正式首段 [1]' },
    });
    state = sessionReducer(state, {
      type: 'RECORD_ANSWER_PAINT',
      turnId: 't1',
      phase: 'first_visible',
      paintedAtMs: 2520,
    });
    state = sessionReducer(state, {
      type: 'SSE_EVENT',
      turnId: 't1',
      receivedAtMs: 3600,
      event: {
        event: 'done',
        request_id: 'req-a',
        ms: 2600,
        answer: '正式首段 [1]',
        kind: 'answer',
        rounds: 1,
        failed_calls: [],
        conflict: false,
        usage: [],
        citations: { valid: [1], invalid: [], missing: false, warning: false },
        timing: { first_answer_ms: 1500, total_ms: 2600, early_first_paragraph: true },
      },
    });
    state = sessionReducer(state, {
      type: 'RECORD_ANSWER_PAINT',
      turnId: 't1',
      phase: 'complete',
      paintedAtMs: 3620,
    });

    // Turn 2: non-early-lead answer
    state = sessionReducer(state, {
      type: 'START_TURN',
      turnId: 't2',
      query: '全文校验题',
      contextSnapshot: null,
      clearDraft: true,
      submittedAtMs: 5000,
    });
    state = sessionReducer(state, {
      type: 'SSE_EVENT',
      turnId: 't2',
      receivedAtMs: 5100,
      event: { event: 'start', request_id: 'req-b', mode: 'dual', city: '多垂类', snapshot: '2026-09-03', query: '全文校验题', provider: 'live', model: 'deepseek-flash' },
    });
    state = sessionReducer(state, {
      type: 'SSE_EVENT',
      turnId: 't2',
      receivedAtMs: 9000,
      event: { event: 'answer_delta', request_id: 'req-b', text: '全文回答 [1]' },
    });
    state = sessionReducer(state, {
      type: 'SSE_EVENT',
      turnId: 't2',
      receivedAtMs: 9010,
      event: {
        event: 'done',
        request_id: 'req-b',
        ms: 4000,
        answer: '全文回答 [1]',
        kind: 'answer',
        rounds: 1,
        failed_calls: [],
        conflict: false,
        usage: [],
        citations: { valid: [1], invalid: [], missing: false, warning: false },
        timing: { first_answer_ms: 3990, total_ms: 4000, early_first_paragraph: false },
      },
    });
    state = sessionReducer(state, {
      type: 'RECORD_ANSWER_PAINT',
      turnId: 't2',
      phase: 'complete',
      paintedAtMs: 9020,
    });

    const summary = summarizeTurnMetrics(state.turns);
    expect(summary.answeredCount).toBe(2);
    expect(summary.earlyFirstParagraphCount).toBe(1);
    expect(summary.earlyFirstParagraphCoverage).toBe(0.5);
    expect(summary.earlySubset.firstVisibleMs.median).toBe(1520);
    expect(summary.allAnswered.completeMs.count).toBe(2);
    expect(summary.byRequestId['req-a'].timing.backendFirstAnswerMs).toBe(1500);
    expect(summary.byRequestId['req-b'].timing.earlyFirstParagraph).toBe(false);
  });
});
