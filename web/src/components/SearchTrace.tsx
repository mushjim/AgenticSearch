import type { TurnRecord } from '../types/search';
import { AlertIcon, CheckCircleIcon, ChevronIcon, SearchIcon } from './Icons';

interface SearchTraceProps {
  turn: TurnRecord;
  onToggle: (turnId: string) => void;
}

function toolLabel(tool: string): string {
  if (tool === 'tag_search') {
    return '精选库';
  }
  if (tool === 'community_search') {
    return '社区库';
  }
  return tool;
}

function callStatusText(status: string, hitCount: number): string {
  if (status === 'running') {
    return '检索中...';
  }
  if (status === 'error') {
    return '通道失败';
  }
  if (status === 'empty' || hitCount === 0) {
    return '0 篇命中';
  }
  return `命中 ${hitCount} 篇`;
}

function buildSummaryText(turn: TurnRecord): string {
  if (turn.status === 'pending' || turn.status === 'planning') {
    return '正在分析问题并规划检索...';
  }
  if (turn.status === 'searching') {
    const round2 = turn.rounds.find((r) => r.round === 2);
    if (round2?.gap) {
      return `正在补查：${round2.gap}`;
    }
    return '正在检索本地攻略...';
  }
  if (turn.status === 'streaming') {
    if (turn.totalRounds === 0) {
      return '正在整理回复...';
    }
    return `已检索 ${turn.totalRounds} 轮 · ${turn.sources.length} 篇资料，正在生成回答...`;
  }
  if (turn.status === 'done') {
    if (turn.totalRounds === 0) {
      if (turn.kind === 'clarify') {
        return '需先补充信息 · 未发起检索';
      }
      if (turn.kind === 'outside') {
        return '超出覆盖范围 · 未发起检索';
      }
      return '直接回复 · 未发起检索';
    }
    if (turn.sources.length === 0) {
      return `已检索 ${turn.totalRounds} 轮 · 未命中资料`;
    }
    return `已检索 ${turn.totalRounds} 轮 · ${turn.sources.length} 篇资料`;
  }
  if (turn.status === 'stopped') {
    return turn.totalRounds > 0
      ? `已停止 · 已完成 ${turn.totalRounds} 轮检索`
      : '已停止生成';
  }
  if (turn.status === 'interrupted') {
    return turn.totalRounds > 0
      ? `连接中断 · 已检索 ${turn.totalRounds} 轮`
      : '连接意外中断';
  }
  if (turn.errorPhase === 'pre_send') {
    return '未能发起请求';
  }
  return turn.totalRounds > 0
    ? `检索异常 · 已执行 ${turn.totalRounds} 轮`
    : '检索过程出现异常';
}

export function SearchTrace({ turn, onToggle }: SearchTraceProps) {
  const isActive =
    turn.status === 'pending' ||
    turn.status === 'planning' ||
    turn.status === 'searching' ||
    turn.status === 'streaming';
  const hasWarning =
    turn.status === 'error' ||
    turn.status === 'interrupted' ||
    turn.failedCalls.length > 0;
  const summaryText = buildSummaryText(turn);
  const detailsId = `trace-details-${turn.turnId}`;

  return (
    <section className={`search-trace ${isActive ? 'search-trace--active' : ''}`} aria-label="检索过程">
      <button
        type="button"
        className="trace-toggle-btn"
        aria-expanded={turn.traceExpanded}
        aria-controls={detailsId}
        onClick={() => onToggle(turn.turnId)}
      >
        <span className={`trace-status-icon ${isActive ? 'trace-status-icon--pulse' : ''} ${hasWarning ? 'trace-status-icon--warn' : ''}`}>
          {hasWarning ? (
            <AlertIcon />
          ) : turn.status === 'done' ? (
            <CheckCircleIcon />
          ) : (
            <SearchIcon />
          )}
        </span>
        <span className="trace-summary-text">{summaryText}</span>
        <ChevronIcon className={`trace-chevron ${turn.traceExpanded ? 'trace-chevron--open' : ''}`} />
      </button>

      <div
        id={detailsId}
        className={`trace-body ${turn.traceExpanded ? 'trace-body--open' : ''}`}
        hidden={!turn.traceExpanded}
      >
        {turn.elapsedMs !== null && turn.status === 'done' && (
          <p className="trace-elapsed">总耗时 {turn.elapsedMs} ms</p>
        )}
        {turn.resolvedQuery && turn.resolvedQuery !== turn.query && (
          <div className="trace-note">
            <span className="trace-note-label">上下文补全</span>
            <span>{turn.resolvedQuery}</span>
          </div>
        )}

        {(turn.hardConstraints.length > 0 || turn.softConstraints.length > 0) && (
          <div className="trace-constraints">
            {turn.hardConstraints.map((item) => (
              <span key={`h-${item}`} className="constraint-chip constraint-chip--hard">
                限制：{item}
              </span>
            ))}
            {turn.softConstraints.map((item) => (
              <span key={`s-${item}`} className="constraint-chip">
                偏好：{item}
              </span>
            ))}
          </div>
        )}

        {turn.rounds.length === 0 && (
          <p className="trace-empty-note">
            {turn.status === 'pending' || turn.status === 'planning'
              ? '正在拆解检索关键词与核验条件...'
              : turn.planAction === 'clarify'
                ? '问题缺少关键条件，本次未发起资料检索。'
                : turn.planAction === 'outside'
                  ? '问题超出当前知识库覆盖范围，本次未发起资料检索。'
                  : '本次未产生检索调用记录。'}
          </p>
        )}

        {turn.rounds.map((roundRec) => (
          <div key={roundRec.round} className="trace-round">
            <div className="trace-round-header">
              <span className="trace-round-title">
                {roundRec.round === 1 ? '第 1 轮检索' : '第 2 轮补查'}
              </span>
              {roundRec.gap && (
                <span className="trace-round-gap">补查缺口：{roundRec.gap}</span>
              )}
            </div>

            {roundRec.queries.length > 0 && roundRec.calls.length === 0 && (
              <ul className="trace-query-list">
                {roundRec.queries.map((q, idx) => (
                  <li key={`${roundRec.round}-q-${idx}`}>{q.query}</li>
                ))}
              </ul>
            )}

            {roundRec.calls.length > 0 && (
              <ul className="trace-call-list">
                {roundRec.calls.map((call) => (
                  <li
                    key={`${turn.requestId || turn.turnId}-${call.callId}`}
                    className={`trace-call-item trace-call-item--${call.status}`}
                  >
                    <span className="trace-tool-tag">{toolLabel(call.tool)}</span>
                    <span className="trace-call-query" title={call.query}>
                      {call.query || call.callId}
                    </span>
                    <span className="trace-call-meta">
                      {call.fallback && <span className="trace-fallback-pill">
                        {call.fallback === true ? '关键词回退' : `回退至 ${call.fallback.toUpperCase()}`}
                      </span>}
                      <span className={`trace-call-status trace-call-status--${call.status}`}>
                        {callStatusText(call.status, call.hitCount)}
                      </span>
                      {call.elapsedMs !== null && (
                        <span className="trace-call-ms">{call.elapsedMs} ms</span>
                      )}
                    </span>
                    {(call.routing || call.retrievalMode) && (
                      <span className="trace-routing">
                        {call.retrievalMode === 'hybrid' && <span>混合检索</span>}
                        {call.routing && (
                          <span title={`垂类置信度 ${Math.round(call.routing.confidence * 100)}% · 路由 ${call.routing.ms?.toFixed(2) ?? '—'} ms`}>
                            L1 {call.routing.l1.join(' / ')} → {call.routing.l3.length ? `L3 ${call.routing.l3.join(' / ')}` : 'L2 分支检索'}
                          </span>
                        )}
                        {!!call.gatedEntities?.length && <span>未匹配专名「{call.gatedEntities.join('、')}」</span>}
                      </span>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </div>
        ))}

        {turn.skippedDuplicate && (
          <div className="trace-note">
            <span className="trace-note-label">补查说明</span>
            <span>补查检索词与首轮重复，已跳过重复调用并基于现有资料整理回答。</span>
          </div>
        )}

        {turn.failedCalls.length > 0 && (
          <div className="trace-note trace-note--warn">
            <span className="trace-note-label">通道异常</span>
            <span>
              部分检索调用失败（{turn.failedCalls.join('、')}），其余可用通道的资料已保留。
            </span>
          </div>
        )}
      </div>
    </section>
  );
}
