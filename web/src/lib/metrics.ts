import type { TurnRecord, TurnTiming } from '../types/search';

export interface LatencyDistribution {
  count: number;
  mean: number | null;
  median: number | null;
  p95: number | null;
}

export interface TurnMetricEntry {
  turnId: string;
  turnIndex: number;
  requestId: string | null;
  query: string;
  status: TurnRecord['status'];
  kind: TurnRecord['kind'];
  timing: TurnTiming;
}

export interface SessionMetricsSummary {
  answeredCount: number;
  earlyFirstParagraphCount: number;
  earlyFirstParagraphCoverage: number;
  allAnswered: {
    firstVisibleMs: LatencyDistribution;
    completeMs: LatencyDistribution;
  };
  earlySubset: {
    firstVisibleMs: LatencyDistribution;
    completeMs: LatencyDistribution;
  };
  byRequestId: Record<string, TurnMetricEntry>;
}

function summarizeValues(values: number[]): LatencyDistribution {
  if (values.length === 0) {
    return { count: 0, mean: null, median: null, p95: null };
  }
  const sorted = [...values].sort((a, b) => a - b);
  const sum = sorted.reduce((acc, v) => acc + v, 0);
  const mid = Math.floor(sorted.length / 2);
  const median =
    sorted.length % 2 === 1
      ? sorted[mid]
      : Math.round((sorted[mid - 1] + sorted[mid]) / 2);
  const p95Idx = Math.min(sorted.length - 1, Math.ceil(sorted.length * 0.95) - 1);
  return {
    count: sorted.length,
    mean: Math.round(sum / sorted.length),
    median,
    p95: sorted[p95Idx],
  };
}

export function summarizeTurnMetrics(turns: TurnRecord[]): SessionMetricsSummary {
  const byRequestId: Record<string, TurnMetricEntry> = {};
  for (const turn of turns) {
    if (turn.requestId) {
      byRequestId[turn.requestId] = {
        turnId: turn.turnId,
        turnIndex: turn.turnIndex,
        requestId: turn.requestId,
        query: turn.query,
        status: turn.status,
        kind: turn.kind,
        timing: turn.timing,
      };
    }
  }

  const answered = turns.filter(
    (t) => t.status === 'done' && t.kind === 'answer' && t.answerText.trim().length > 0,
  );
  const early = answered.filter((t) => t.timing.earlyFirstParagraph);

  const pickNums = (list: TurnRecord[], key: 'firstVisibleLatencyMs' | 'completeLatencyMs') =>
    list
      .map((t) => t.timing[key])
      .filter((v): v is number => typeof v === 'number' && Number.isFinite(v));

  return {
    answeredCount: answered.length,
    earlyFirstParagraphCount: early.length,
    earlyFirstParagraphCoverage:
      answered.length > 0 ? early.length / answered.length : 0,
    allAnswered: {
      firstVisibleMs: summarizeValues(pickNums(answered, 'firstVisibleLatencyMs')),
      completeMs: summarizeValues(pickNums(answered, 'completeLatencyMs')),
    },
    earlySubset: {
      firstVisibleMs: summarizeValues(pickNums(early, 'firstVisibleLatencyMs')),
      completeMs: summarizeValues(pickNums(early, 'completeLatencyMs')),
    },
    byRequestId,
  };
}
