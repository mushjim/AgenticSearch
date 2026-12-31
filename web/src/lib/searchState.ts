import type {
  AgentSseEvent,
  ConversationRecord,
  SearchContext,
  SearchRoundRecord,
  SessionState,
  ToolCallRecord,
  TurnRecord,
  TurnStatus,
} from '../types/search';
import { normalizeRestoredTurn } from './historyStorage';

const TERMINAL_STATUSES: ReadonlySet<TurnStatus> = new Set([
  'done',
  'stopped',
  'error',
  'interrupted',
]);

export function isTerminalStatus(status: TurnStatus): boolean {
  return TERMINAL_STATUSES.has(status);
}

export function createInitialSessionState(): SessionState {
  return {
    sessionId: null,
    lastActivityAt: null,
    turns: [],
    activeTurnId: null,
    selectedSourceTurnId: null,
    selectedCitationRef: null,
    isInspectingHistory: false,
    draft: '',
    pendingClarification: null,
  };
}

function monotonicNow(): number {
  return typeof performance !== 'undefined' && typeof performance.now === 'function'
    ? performance.now()
    : Date.now();
}

export type SessionAction =
  | { type: 'SET_DRAFT'; draft: string }
  | {
      type: 'START_TURN';
      sessionId?: string;
      turnId: string;
      query: string;
      contextSnapshot: SearchContext | null;
      clearDraft: boolean;
      submittedAtMs?: number;
      activityAtMs?: number;
    }
  | {
      type: 'SSE_EVENT';
      turnId: string;
      event: AgentSseEvent;
      receivedAtMs?: number;
      activityAtMs?: number;
    }
  | {
      type: 'RECORD_ANSWER_PAINT';
      turnId: string;
      phase: 'first_visible' | 'complete';
      paintedAtMs: number;
    }
  | {
      type: 'PRE_SEND_ERROR';
      turnId: string;
      message: string;
      retryable: boolean;
      activityAtMs?: number;
    }
  | { type: 'STOP_TURN'; turnId: string; activityAtMs?: number }
  | {
      type: 'STREAM_INTERRUPTED';
      turnId: string;
      message?: string;
      activityAtMs?: number;
    }
  | { type: 'TOGGLE_TRACE'; turnId: string }
  | { type: 'SELECT_CITATION'; turnId: string; ref: number }
  | { type: 'SELECT_SOURCE_TURN'; turnId: string }
  | { type: 'RETURN_TO_LATEST_SOURCES' }
  | { type: 'LOAD_CONVERSATION'; conversation: ConversationRecord }
  | { type: 'RESET_SESSION' };

function createTurn(
  turnId: string,
  turnIndex: number,
  query: string,
  contextSnapshot: SearchContext | null,
  submittedAtMs: number,
): TurnRecord {
  return {
    turnId,
    turnIndex,
    requestId: null,
    query,
    contextSnapshot,
    status: 'pending',
    kind: null,
    provider: null,
    model: null,
    city: null,
    snapshot: null,
    planAction: null,
    hardConstraints: [],
    softConstraints: [],
    resolvedQuery: '',
    rounds: [],
    checks: [],
    skippedDuplicate: false,
    sources: [],
    sourcesReceived: false,
    answerText: '',
    citations: null,
    failedCalls: [],
    conflict: false,
    errorMessage: null,
    errorPhase: null,
    retryable: false,
    traceExpanded: true,
    totalRounds: 0,
    elapsedMs: null,
    timing: {
      submitMonotonicMs: submittedAtMs,
      firstDeltaMonotonicMs: null,
      firstVisibleMonotonicMs: null,
      completeMonotonicMs: null,
      firstVisibleLatencyMs: null,
      completeLatencyMs: null,
      backendFirstAnswerMs: null,
      backendTotalMs: null,
      earlyFirstParagraph: false,
    },
  };
}

function upsertRound(rounds: SearchRoundRecord[], roundNo: number): SearchRoundRecord[] {
  if (rounds.some((r) => r.round === roundNo)) {
    return rounds;
  }
  return [...rounds, { round: roundNo, gap: null, queries: [], calls: [] }].sort(
    (a, b) => a.round - b.round,
  );
}

function applySseEvent(turn: TurnRecord, event: AgentSseEvent, receivedAtMs: number): TurnRecord {
  if (isTerminalStatus(turn.status)) {
    return turn;
  }

  // Enforce request_id isolation once bound by start.
  if (
    event.event !== 'start' &&
    turn.requestId &&
    'request_id' in event &&
    event.request_id &&
    event.request_id !== turn.requestId
  ) {
    return turn;
  }

  switch (event.event) {
    case 'start':
      return {
        ...turn,
        requestId: event.request_id,
        status: 'planning',
        provider: event.provider,
        model: event.model,
        city: event.city,
        snapshot: event.snapshot,
        rounds: [],
        checks: [],
        skippedDuplicate: false,
        sources: [],
        sourcesReceived: false,
        answerText: '',
        citations: null,
        failedCalls: [],
        conflict: false,
        errorMessage: null,
        errorPhase: null,
        retryable: false,
        traceExpanded: true,
        totalRounds: 0,
      };

    case 'plan': {
      let rounds = turn.rounds;
      if (event.action === 'search' && event.queries.length > 0) {
        rounds = [
          {
            round: 1,
            gap: null,
            queries: event.queries,
            calls: [],
          },
        ];
      }
      return {
        ...turn,
        status: event.action === 'search' ? 'searching' : 'streaming',
        planAction: event.action,
        hardConstraints: event.hard ?? [],
        softConstraints: event.soft ?? [],
        resolvedQuery: event.resolved_query ?? '',
        rounds,
      };
    }

    case 'tool_start': {
      const rounds = upsertRound(turn.rounds, event.round).map((roundRec) => {
        if (roundRec.round !== event.round) {
          return roundRec;
        }
        const existingIdx = roundRec.calls.findIndex((c) => c.callId === event.call_id);
        const call: ToolCallRecord = {
          callId: event.call_id,
          round: event.round,
          tool: event.tool,
          query: event.query,
          tagIds: event.tag_ids ?? [],
          routing: event.routing,
          status: 'running',
          hitCount: 0,
          elapsedMs: null,
          fallback: false,
          error: null,
        };
        const calls =
          existingIdx === -1
            ? [...roundRec.calls, call]
            : roundRec.calls.map((c, idx) => (idx === existingIdx ? { ...c, ...call } : c));
        return { ...roundRec, calls };
      });
      return {
        ...turn,
        status: 'searching',
        totalRounds: Math.max(turn.totalRounds, event.round),
        rounds,
      };
    }

    case 'tool_end': {
      const rounds = upsertRound(turn.rounds, event.round).map((roundRec) => {
        if (roundRec.round !== event.round) {
          return roundRec;
        }
        const existingIdx = roundRec.calls.findIndex((c) => c.callId === event.call_id);
        const hitCount = Array.isArray(event.hits) ? event.hits.length : 0;
        if (existingIdx === -1) {
          const fallbackCall: ToolCallRecord = {
            callId: event.call_id,
            round: event.round,
            tool: event.tool,
            query: '',
            tagIds: [],
            status: event.status,
            hitCount,
            elapsedMs: event.elapsed_ms ?? null,
            fallback: event.fallback ?? false,
            retrievalMode: event.retrieval_mode,
            gatedEntities: event.gated_entities,
            error: event.error ?? null,
          };
          return { ...roundRec, calls: [...roundRec.calls, fallbackCall] };
        }
        const calls = roundRec.calls.map((c, idx) =>
          idx === existingIdx
            ? {
                ...c,
                status: event.status,
                hitCount,
                elapsedMs: event.elapsed_ms ?? c.elapsedMs,
                fallback: event.fallback ?? false,
                retrievalMode: event.retrieval_mode,
                gatedEntities: event.gated_entities,
                error: event.error ?? null,
              }
            : c,
        );
        return { ...roundRec, calls };
      });

      const failedCalls =
        event.status === 'error' && !turn.failedCalls.includes(event.call_id)
          ? [...turn.failedCalls, event.call_id]
          : turn.failedCalls;

      return {
        ...turn,
        rounds,
        failedCalls,
        totalRounds: Math.max(turn.totalRounds, event.round),
      };
    }

    case 'check':
      return {
        ...turn,
        conflict: turn.conflict || Boolean(event.conflict),
        checks: [
          ...turn.checks,
          {
            action: event.action,
            covered: event.covered ?? [],
            gap: event.gap ?? '',
            conflict: Boolean(event.conflict),
          },
        ],
      };

    case 'follow_up': {
      const rounds = upsertRound(turn.rounds, 2).map((roundRec) =>
        roundRec.round === 2
          ? {
              ...roundRec,
              gap: event.gap || roundRec.gap,
              queries: event.queries ?? roundRec.queries,
            }
          : roundRec,
      );
      return {
        ...turn,
        status: 'searching',
        totalRounds: Math.max(turn.totalRounds, 2),
        rounds,
      };
    }

    case 'stop':
      // Agent 'stop' means duplicate follow-up query was skipped; NOT user cancellation.
      return {
        ...turn,
        skippedDuplicate: true,
      };

    case 'sources':
      return {
        ...turn,
        sources: Array.isArray(event.items) ? event.items : [],
        sourcesReceived: true,
      };

    case 'answer_delta': {
      const chunk = event.text ?? '';
      const hasFormalText = chunk.trim().length > 0;
      const firstDeltaMonotonicMs =
        turn.timing.firstDeltaMonotonicMs === null && hasFormalText
          ? receivedAtMs
          : turn.timing.firstDeltaMonotonicMs;
      return {
        ...turn,
        status: 'streaming',
        answerText: turn.answerText + chunk,
        timing: {
          ...turn.timing,
          firstDeltaMonotonicMs,
        },
      };
    }

    case 'done': {
      // Never duplicate already streamed answer text.
      const finalAnswer =
        turn.answerText.length > 0 ? turn.answerText : (event.answer ?? '');
      const earlyFirstParagraph = Boolean(
        event.timing?.early_first_paragraph ?? event.verification?.early_first_paragraph,
      );
      return {
        ...turn,
        status: 'done',
        kind: event.kind,
        answerText: finalAnswer,
        totalRounds: event.rounds,
        failedCalls: event.failed_calls ?? turn.failedCalls,
        conflict: Boolean(event.conflict),
        citations: event.citations ?? null,
        traceExpanded: false,
        elapsedMs: event.ms ?? turn.elapsedMs,
        timing: {
          ...turn.timing,
          backendFirstAnswerMs: event.timing?.first_answer_ms ?? turn.timing.backendFirstAnswerMs,
          backendTotalMs: event.ms ?? turn.timing.backendTotalMs,
          earlyFirstParagraph,
        },
      };
    }

    case 'error': {
      const preserved =
        turn.answerText.length > 0 ? turn.answerText : (event.partial ?? '');
      return {
        ...turn,
        status: 'error',
        answerText: preserved,
        errorMessage: event.message || '请求执行失败，请稍后重试。',
        errorPhase: 'stream',
        retryable: Boolean(event.retryable),
        totalRounds: event.rounds ?? turn.totalRounds,
        elapsedMs: event.ms ?? turn.elapsedMs,
        traceExpanded: true,
      };
    }

    default:
      return turn;
  }
}

export function sessionReducer(state: SessionState, action: SessionAction): SessionState {
  switch (action.type) {
    case 'SET_DRAFT':
      return { ...state, draft: action.draft };

    case 'START_TURN': {
      const nextIndex = state.turns.length + 1;
      const newTurn = createTurn(
        action.turnId,
        nextIndex,
        action.query,
        action.contextSnapshot,
        action.submittedAtMs ?? monotonicNow(),
      );
      return {
        ...state,
        sessionId: state.sessionId ?? action.sessionId ?? action.turnId,
        lastActivityAt: action.activityAtMs ?? Date.now(),
        turns: [...state.turns, newTurn],
        activeTurnId: action.turnId,
        selectedSourceTurnId: action.turnId,
        selectedCitationRef: null,
        isInspectingHistory: false,
        draft: action.clearDraft ? '' : state.draft,
      };
    }

    case 'SSE_EVENT': {
      let updatedTurn: TurnRecord | null = null;
      let turnChanged = false;
      const receivedAtMs = action.receivedAtMs ?? monotonicNow();
      const turns = state.turns.map((turn) => {
        if (turn.turnId !== action.turnId) {
          return turn;
        }
        updatedTurn = applySseEvent(turn, action.event, receivedAtMs);
        turnChanged = updatedTurn !== turn;
        return updatedTurn;
      });
      if (!updatedTurn || !turnChanged) {
        return state;
      }

      const turnNow = updatedTurn as TurnRecord;
      const isTerminal = isTerminalStatus(turnNow.status);
      const activeTurnId =
        isTerminal && state.activeTurnId === action.turnId ? null : state.activeTurnId;

      let pendingClarification = state.pendingClarification;
      if (action.event.event === 'done') {
        if (action.event.kind === 'clarify') {
          pendingClarification = turnNow.query;
        } else {
          pendingClarification = null;
        }
      }

      // Preserve user's historical inspection target if they are manually viewing an older turn.
      const selectedSourceTurnId = state.isInspectingHistory
        ? state.selectedSourceTurnId
        : (state.selectedSourceTurnId ?? action.turnId);

      return {
        ...state,
        lastActivityAt: action.activityAtMs ?? Date.now(),
        turns,
        activeTurnId,
        pendingClarification,
        selectedSourceTurnId,
      };
    }

    case 'RECORD_ANSWER_PAINT': {
      let changed = false;
      const turns = state.turns.map((turn) => {
        if (turn.turnId !== action.turnId) {
          return turn;
        }
        if (action.phase === 'first_visible') {
          if (turn.timing.firstVisibleMonotonicMs !== null || !turn.answerText.trim()) {
            return turn;
          }
          changed = true;
          return {
            ...turn,
            timing: {
              ...turn.timing,
              firstVisibleMonotonicMs: action.paintedAtMs,
              firstVisibleLatencyMs: Math.max(
                0,
                Math.round(action.paintedAtMs - turn.timing.submitMonotonicMs),
              ),
            },
          };
        }
        if (
          action.phase === 'complete' &&
          turn.status === 'done' &&
          turn.timing.completeMonotonicMs === null &&
          turn.answerText.trim().length > 0
        ) {
          changed = true;
          const firstVis = turn.timing.firstVisibleMonotonicMs ?? action.paintedAtMs;
          return {
            ...turn,
            timing: {
              ...turn.timing,
              firstVisibleMonotonicMs: firstVis,
              firstVisibleLatencyMs:
                turn.timing.firstVisibleLatencyMs ??
                Math.max(0, Math.round(firstVis - turn.timing.submitMonotonicMs)),
              completeMonotonicMs: action.paintedAtMs,
              completeLatencyMs: Math.max(
                0,
                Math.round(action.paintedAtMs - turn.timing.submitMonotonicMs),
              ),
            },
          };
        }
        return turn;
      });
      return changed ? { ...state, turns } : state;
    }

    case 'PRE_SEND_ERROR': {
      let changed = false;
      const turns = state.turns.map((turn) => {
        if (turn.turnId !== action.turnId || isTerminalStatus(turn.status)) {
          return turn;
        }
        changed = true;
        return {
          ...turn,
          status: 'error' as const,
          errorMessage: action.message,
          errorPhase: 'pre_send' as const,
          retryable: action.retryable,
          traceExpanded: false,
        };
      });
      return {
        ...state,
        lastActivityAt: changed ? (action.activityAtMs ?? Date.now()) : state.lastActivityAt,
        turns,
        activeTurnId: state.activeTurnId === action.turnId ? null : state.activeTurnId,
      };
    }

    case 'STOP_TURN': {
      let changed = false;
      const turns = state.turns.map((turn) => {
        if (turn.turnId !== action.turnId || isTerminalStatus(turn.status)) {
          return turn;
        }
        changed = true;
        return {
          ...turn,
          status: 'stopped' as const,
          retryable: true,
          traceExpanded: true,
        };
      });
      return {
        ...state,
        lastActivityAt: changed ? (action.activityAtMs ?? Date.now()) : state.lastActivityAt,
        turns,
        activeTurnId: state.activeTurnId === action.turnId ? null : state.activeTurnId,
      };
    }

    case 'STREAM_INTERRUPTED': {
      let changed = false;
      const turns = state.turns.map((turn) => {
        if (turn.turnId !== action.turnId || isTerminalStatus(turn.status)) {
          return turn;
        }
        changed = true;
        return {
          ...turn,
          status: 'interrupted' as const,
          errorMessage: action.message || '连接意外中断，已保留已收到的内容，可手动重试。',
          errorPhase: 'stream' as const,
          retryable: true,
          traceExpanded: true,
        };
      });
      return {
        ...state,
        lastActivityAt: changed ? (action.activityAtMs ?? Date.now()) : state.lastActivityAt,
        turns,
        activeTurnId: state.activeTurnId === action.turnId ? null : state.activeTurnId,
      };
    }

    case 'TOGGLE_TRACE':
      return {
        ...state,
        turns: state.turns.map((turn) =>
          turn.turnId === action.turnId
            ? { ...turn, traceExpanded: !turn.traceExpanded }
            : turn,
        ),
      };

    case 'SELECT_CITATION': {
      const latestTurn = state.turns[state.turns.length - 1];
      const inspectingOld = Boolean(latestTurn && latestTurn.turnId !== action.turnId);
      return {
        ...state,
        selectedSourceTurnId: action.turnId,
        selectedCitationRef: action.ref,
        isInspectingHistory: inspectingOld,
      };
    }

    case 'SELECT_SOURCE_TURN': {
      const latestTurn = state.turns[state.turns.length - 1];
      const inspectingOld = Boolean(latestTurn && latestTurn.turnId !== action.turnId);
      return {
        ...state,
        selectedSourceTurnId: action.turnId,
        selectedCitationRef: null,
        isInspectingHistory: inspectingOld,
      };
    }

    case 'RETURN_TO_LATEST_SOURCES': {
      const latestTurn = state.turns[state.turns.length - 1];
      return {
        ...state,
        selectedSourceTurnId: latestTurn ? latestTurn.turnId : null,
        selectedCitationRef: null,
        isInspectingHistory: false,
      };
    }

    case 'LOAD_CONVERSATION': {
      const restoredTurns = action.conversation.turns.map((turn, idx) =>
        normalizeRestoredTurn(turn, idx),
      );
      const latestTurn = restoredTurns[restoredTurns.length - 1] ?? null;
      return {
        sessionId: action.conversation.id,
        lastActivityAt: action.conversation.updatedAt,
        turns: restoredTurns,
        activeTurnId: null,
        selectedSourceTurnId: latestTurn ? latestTurn.turnId : null,
        selectedCitationRef: null,
        isInspectingHistory: false,
        draft: '',
        pendingClarification: action.conversation.pendingClarification ?? null,
      };
    }

    case 'RESET_SESSION':
      return createInitialSessionState();

    default:
      return state;
  }
}
