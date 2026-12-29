import { useCallback, useEffect, useReducer, useRef, useState } from 'react';

import { buildSearchContext } from '../lib/context';
import { summarizeTurnMetrics, type SessionMetricsSummary } from '../lib/metrics';
import { createInitialSessionState, sessionReducer } from '../lib/searchState';
import { readSseStream } from '../lib/sse';
import type { HealthInfo, SearchContext, SearchMode } from '../types/search';

declare global {
  interface Window {
    __agenticMetrics?: {
      summary: SessionMetricsSummary;
      turns: Array<{
        turnId: string;
        requestId: string | null;
        status: string;
        kind: string | null;
        timing: ReturnType<typeof sessionReducer>['turns'][number]['timing'];
      }>;
    };
  }
}

const MAX_QUERY_LENGTH = 1000;

let turnCounter = 0;
function nextTurnId(): string {
  turnCounter += 1;
  return `turn-${Date.now()}-${turnCounter}`;
}

export interface UseSearchStreamResult {
  state: ReturnType<typeof sessionReducer>;
  health: HealthInfo | null;
  healthLoading: boolean;
  healthError: string | null;
  checkHealth: (recheck?: boolean) => Promise<void>;
  setDraft: (draft: string) => void;
  submitQuery: (rawQuery: string, options?: { clearDraft?: boolean; contextOverride?: SearchContext | null }) => Promise<void>;
  stopGeneration: () => void;
  retryTurn: (turnId: string) => Promise<void>;
  recordAnswerPaint: (turnId: string, phase: 'first_visible' | 'complete', paintedAtMs?: number) => void;
  toggleTrace: (turnId: string) => void;
  selectCitation: (turnId: string, ref: number) => void;
  selectSourceTurn: (turnId: string) => void;
  returnToLatestSources: () => void;
  resetSession: () => void;
}

export function useSearchStream(): UseSearchStreamResult {
  const [state, dispatch] = useReducer(sessionReducer, undefined, createInitialSessionState);
  const [health, setHealth] = useState<HealthInfo | null>(null);
  const [healthLoading, setHealthLoading] = useState(true);
  const [healthError, setHealthError] = useState<string | null>(null);

  const stateRef = useRef(state);
  stateRef.current = state;

  const activeControllerRef = useRef<AbortController | null>(null);
  const activeTurnIdRef = useRef<string | null>(null);

  const checkHealth = useCallback(async (recheck = false) => {
    setHealthLoading(true);
    setHealthError(null);
    try {
      const url = recheck ? '/api/health?recheck=1' : '/api/health';
      const resp = await fetch(url, { method: 'GET' });
      if (!resp.ok) {
        throw new Error(`健康检查失败（HTTP ${resp.status}）`);
      }
      const data = (await resp.json()) as HealthInfo;
      setHealth(data);
    } catch {
      setHealth(null);
      setHealthError('无法连接本地问答服务，请确认后端已启动。');
    } finally {
      setHealthLoading(false);
    }
  }, []);

  useEffect(() => {
    void checkHealth(false);
  }, [checkHealth]);

  useEffect(() => {
    return () => {
      activeControllerRef.current?.abort();
      activeControllerRef.current = null;
      activeTurnIdRef.current = null;
    };
  }, []);

  useEffect(() => {
    if (typeof window !== 'undefined') {
      window.__agenticMetrics = {
        summary: summarizeTurnMetrics(state.turns),
        turns: state.turns.map((t) => ({
          turnId: t.turnId,
          requestId: t.requestId,
          status: t.status,
          kind: t.kind,
          timing: t.timing,
        })),
      };
    }
  }, [state.turns]);

  const setDraft = useCallback((draft: string) => {
    dispatch({ type: 'SET_DRAFT', draft });
  }, []);

  const stopGeneration = useCallback(() => {
    const turnId = activeTurnIdRef.current;
    const controller = activeControllerRef.current;
    activeTurnIdRef.current = null;
    activeControllerRef.current = null;
    controller?.abort();
    if (turnId) {
      dispatch({ type: 'STOP_TURN', turnId });
    }
  }, []);

  const submitQuery = useCallback(
    async (
      rawQuery: string,
      options?: { clearDraft?: boolean; contextOverride?: SearchContext | null },
    ) => {
      const trimmed = rawQuery.trim();
      if (!trimmed || trimmed.length > MAX_QUERY_LENGTH) {
        return;
      }
      if (activeTurnIdRef.current !== null) {
        return;
      }

      const currentState = stateRef.current;
      const contextToSend =
        options && 'contextOverride' in options
          ? options.contextOverride ?? undefined
          : buildSearchContext(currentState.turns, currentState.pendingClarification);

      const turnId = nextTurnId();
      const controller = new AbortController();
      activeTurnIdRef.current = turnId;
      activeControllerRef.current = controller;

      dispatch({
        type: 'START_TURN',
        profile: health ? health.profile ?? 'v1' : undefined,
        turnId,
        query: trimmed,
        contextSnapshot: contextToSend ?? null,
        clearDraft: options?.clearDraft ?? true,
        submittedAtMs: performance.now(),
      });

      const mode: SearchMode = 'dual';
      const bodyPayload: Record<string, unknown> = { query: trimmed, mode };
      if (contextToSend) {
        bodyPayload.context = contextToSend;
      }

      let sawTerminal = false;
      const isStillActive = () =>
        activeTurnIdRef.current === turnId && !controller.signal.aborted;

      try {
        const response = await fetch('/api/search', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(bodyPayload),
          signal: controller.signal,
        });

        if (!isStillActive()) {
          return;
        }

        if (!response.ok) {
          let detail = `请求被拒绝（HTTP ${response.status}）`;
          try {
            const errJson = (await response.json()) as { detail?: unknown };
            if (typeof errJson.detail === 'string' && errJson.detail.trim()) {
              detail = errJson.detail.trim();
            } else if (Array.isArray(errJson.detail) && errJson.detail.length > 0) {
              detail = '输入参数不符合要求，请检查问题长度或格式后重试。';
            }
          } catch {
            // keep default readable message
          }
          const retryable = response.status >= 500 || response.status === 429 || response.status === 408;
          sawTerminal = true;
          dispatch({ type: 'PRE_SEND_ERROR', turnId, message: detail, retryable });
          return;
        }

        if (!response.body) {
          sawTerminal = true;
          dispatch({
            type: 'STREAM_INTERRUPTED',
            turnId,
            message: '服务端未返回有效事件流，请重试。',
          });
          return;
        }

        await readSseStream(
          response.body,
          (ev) => {
            if (!isStillActive()) {
              return;
            }
            if (ev.event === 'done' || ev.event === 'error') {
              sawTerminal = true;
            }
            dispatch({ type: 'SSE_EVENT', turnId, event: ev, receivedAtMs: performance.now() });
          },
          controller.signal,
        );

        if (isStillActive() && !sawTerminal) {
          dispatch({
            type: 'STREAM_INTERRUPTED',
            turnId,
            message: '连接在完成前意外中断，已保留已收到的内容，可手动重试。',
          });
        }
      } catch (err) {
        if (!isStillActive()) {
          return;
        }
        const isAbort =
          err instanceof DOMException && err.name === 'AbortError';
        if (isAbort) {
          dispatch({ type: 'STOP_TURN', turnId });
          return;
        }
        const hasStarted = stateRef.current.turns.some(
          (t) => t.turnId === turnId && (t.requestId !== null || t.answerText.length > 0),
        );
        if (hasStarted) {
          dispatch({
            type: 'STREAM_INTERRUPTED',
            turnId,
            message: '网络连接中断，已保留已收到的内容，可手动重试。',
          });
        } else {
          dispatch({
            type: 'PRE_SEND_ERROR',
            turnId,
            message: '无法连接本地问答服务，请检查服务是否已启动后重试。',
            retryable: true,
          });
        }
      } finally {
        if (activeTurnIdRef.current === turnId) {
          activeTurnIdRef.current = null;
          activeControllerRef.current = null;
        }
      }
    },
    [health],
  );

  const retryTurn = useCallback(
    async (turnId: string) => {
      if (activeTurnIdRef.current !== null) {
        return;
      }
      const target = stateRef.current.turns.find((t) => t.turnId === turnId);
      if (!target) {
        return;
      }
      // Retry reuses original query and original context snapshot without overwriting user's new draft.
      await submitQuery(target.query, {
        clearDraft: false,
        contextOverride: target.contextSnapshot,
      });
    },
    [submitQuery],
  );

  const recordAnswerPaint = useCallback(
    (turnId: string, phase: 'first_visible' | 'complete', paintedAtMs?: number) => {
      dispatch({
        type: 'RECORD_ANSWER_PAINT',
        turnId,
        phase,
        paintedAtMs: paintedAtMs ?? performance.now(),
      });
    },
    [],
  );

  const toggleTrace = useCallback((turnId: string) => {
    dispatch({ type: 'TOGGLE_TRACE', turnId });
  }, []);

  const selectCitation = useCallback((turnId: string, ref: number) => {
    dispatch({ type: 'SELECT_CITATION', turnId, ref });
  }, []);

  const selectSourceTurn = useCallback((turnId: string) => {
    dispatch({ type: 'SELECT_SOURCE_TURN', turnId });
  }, []);

  const returnToLatestSources = useCallback(() => {
    dispatch({ type: 'RETURN_TO_LATEST_SOURCES' });
  }, []);

  const resetSession = useCallback(() => {
    const controller = activeControllerRef.current;
    activeTurnIdRef.current = null;
    activeControllerRef.current = null;
    controller?.abort();
    dispatch({ type: 'RESET_SESSION' });
  }, []);

  return {
    state,
    health,
    healthLoading,
    healthError,
    checkHealth,
    setDraft,
    submitQuery,
    stopGeneration,
    retryTurn,
    recordAnswerPaint,
    toggleTrace,
    selectCitation,
    selectSourceTurn,
    returnToLatestSources,
    resetSession,
  };
}
