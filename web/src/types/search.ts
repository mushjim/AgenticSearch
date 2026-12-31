export type SearchMode = 'dual' | 'community' | 'tag';

export interface HealthInfo {
  verticals?: string[];
  taxonomy?: { l1: number; l2: number; l3: number } | null;
  status: string;
  ready: boolean;
  city: string | null;
  snapshot: string | null;
  provider: string;
  model: string;
  mode: SearchMode;
  counts: {
    community: number;
    curated: number;
  } | null;
  message: string;
  latency_flags?: Record<string, boolean>;
}

export interface ContextTurn {
  question: string;
  summary: string;
}

export interface SearchContext {
  recent: ContextTurn[];
  pending_clarification: string | null;
}

export interface SearchRequestPayload {
  query: string;
  mode?: SearchMode;
  context?: SearchContext;
}

export interface PlannedQuery {
  query: string;
  tag_ids: string[];
}

export interface SourceVia {
  round: number;
  call_id: string;
  tool: 'tag_search' | 'community_search' | string;
  rank: number;
}

export interface SourceItem {
  ref: number;
  post_id: string;
  title: string;
  published_at: string | null;
  excerpt: string;
  via: SourceVia[];
}

export interface CitationCheck {
  valid: number[];
  invalid: string[];
  missing: boolean;
  warning: boolean;
}

export interface ToolHitSummary {
  bm25_rank?: number | null;
  dense_sim?: number;
  rrf_score?: number;
  post_id: string;
  title: string;
  published_at: string | null;
  rank: number;
}

export interface StartEvent {
  verticals?: string[];
  event: 'start';
  request_id: string;
  ms?: number;
  mode: SearchMode;
  city: string;
  snapshot: string;
  query: string;
  provider: string;
  model: string;
}

export interface PlanEvent {
  event: 'plan';
  request_id: string;
  ms?: number;
  action: 'search' | 'clarify' | 'outside';
  hard: string[];
  soft: string[];
  question?: string;
  resolved_query?: string;
  queries: PlannedQuery[];
}

interface Routing {
  l1: string[];
  l3: string[];
  confidence: number;
  ms?: number;
}

export interface ToolStartEvent {
  routing?: Routing;
  event: 'tool_start';
  request_id: string;
  ms?: number;
  round: number;
  call_id: string;
  tool: 'tag_search' | 'community_search' | string;
  query: string;
  tag_ids: string[];
}

export interface ToolEndEvent {
  event: 'tool_end';
  request_id: string;
  ms?: number;
  round: number;
  call_id: string;
  tool: 'tag_search' | 'community_search' | string;
  status: 'ok' | 'empty' | 'error';
  fallback?: boolean | 'l2' | 'l1';
  retrieval_mode?: 'hybrid' | 'bm25';
  gated_entities?: string[];
  hits: ToolHitSummary[];
  elapsed_ms?: number;
  error?: string;
}

export interface CheckEvent {
  event: 'check';
  request_id: string;
  ms?: number;
  action: 'answer' | 'follow_up' | 'clarify';
  covered: string[];
  gap: string;
  conflict: boolean;
}

export interface FollowUpEvent {
  event: 'follow_up';
  request_id: string;
  ms?: number;
  gap: string;
  queries: PlannedQuery[];
}

export interface StopEvent {
  event: 'stop';
  request_id: string;
  ms?: number;
  reason: string;
}

export interface SourcesEvent {
  event: 'sources';
  request_id: string;
  ms?: number;
  items: SourceItem[];
}

export interface AnswerDeltaEvent {
  event: 'answer_delta';
  request_id: string;
  ms?: number;
  text: string;
}

export type AnswerKind = 'answer' | 'clarify' | 'empty' | 'outside';

export interface DoneTiming {
  total_ms?: number;
  first_answer_ms?: number | null;
  llm_wall_ms?: number;
  early_first_paragraph?: boolean;
  early_skip_reason?: string | null;
  speculative_facts_status?: string;
  speculative_compose_status?: string;
  flags?: Record<string, boolean>;
}

export interface DoneVerification {
  accepted?: unknown[];
  rejected?: number;
  local_rejections?: number;
  semantic_rejections?: number;
  missing?: string[];
  composed?: boolean;
  early_first_paragraph?: boolean;
  fallback_continuation?: boolean;
}

export interface DoneEvent {
  event: 'done';
  request_id: string;
  ms?: number;
  answer: string;
  kind: AnswerKind;
  rounds: number;
  failed_calls: string[];
  conflict: boolean;
  usage: unknown[];
  citations: CitationCheck | null;
  timing?: DoneTiming;
  verification?: DoneVerification;
}

export interface ErrorEvent {
  event: 'error';
  request_id?: string;
  ms?: number;
  message: string;
  retryable: boolean;
  partial?: string;
  rounds?: number;
  usage?: unknown[];
}

export type AgentSseEvent =
  | StartEvent
  | PlanEvent
  | ToolStartEvent
  | ToolEndEvent
  | CheckEvent
  | FollowUpEvent
  | StopEvent
  | SourcesEvent
  | AnswerDeltaEvent
  | DoneEvent
  | ErrorEvent;

export interface ToolCallRecord {
  routing?: Routing;
  retrievalMode?: ToolEndEvent['retrieval_mode'];
  gatedEntities?: string[];
  callId: string;
  round: number;
  tool: 'tag_search' | 'community_search' | string;
  query: string;
  tagIds: string[];
  status: 'running' | 'ok' | 'empty' | 'error';
  hitCount: number;
  elapsedMs: number | null;
  fallback: NonNullable<ToolEndEvent['fallback']>;
  error: string | null;
}

export interface SearchRoundRecord {
  round: number;
  gap: string | null;
  queries: PlannedQuery[];
  calls: ToolCallRecord[];
}

export type TurnStatus =
  | 'pending'
  | 'planning'
  | 'searching'
  | 'streaming'
  | 'done'
  | 'stopped'
  | 'error'
  | 'interrupted';

export interface TurnTiming {
  submitMonotonicMs: number;
  firstDeltaMonotonicMs: number | null;
  firstVisibleMonotonicMs: number | null;
  completeMonotonicMs: number | null;
  firstVisibleLatencyMs: number | null;
  completeLatencyMs: number | null;
  backendFirstAnswerMs: number | null;
  backendTotalMs: number | null;
  earlyFirstParagraph: boolean;
}

export interface TurnRecord {
  turnId: string;
  turnIndex: number;
  requestId: string | null;
  query: string;
  contextSnapshot: SearchContext | null;
  status: TurnStatus;
  kind: AnswerKind | null;
  provider: string | null;
  model: string | null;
  city: string | null;
  snapshot: string | null;
  planAction: 'search' | 'clarify' | 'outside' | null;
  hardConstraints: string[];
  softConstraints: string[];
  resolvedQuery: string;
  rounds: SearchRoundRecord[];
  checks: Array<{
    action: 'answer' | 'follow_up' | 'clarify';
    covered: string[];
    gap: string;
    conflict: boolean;
  }>;
  skippedDuplicate: boolean;
  sources: SourceItem[];
  sourcesReceived: boolean;
  answerText: string;
  citations: CitationCheck | null;
  failedCalls: string[];
  conflict: boolean;
  errorMessage: string | null;
  errorPhase: 'pre_send' | 'stream' | null;
  retryable: boolean;
  traceExpanded: boolean;
  totalRounds: number;
  elapsedMs: number | null;
  timing: TurnTiming;
}

export interface ConversationRecord {
  id: string;
  title: string;
  createdAt: number;
  updatedAt: number;
  turns: TurnRecord[];
  pendingClarification: string | null;
}

export interface SessionState {
  sessionId: string | null;
  lastActivityAt: number | null;
  turns: TurnRecord[];
  activeTurnId: string | null;
  selectedSourceTurnId: string | null;
  selectedCitationRef: number | null;
  isInspectingHistory: boolean;
  draft: string;
  pendingClarification: string | null;
}
