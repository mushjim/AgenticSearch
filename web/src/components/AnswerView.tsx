import { useLayoutEffect, useMemo } from 'react';
import { parseAnswerCitations } from '../lib/citations';
import type { TurnRecord } from '../types/search';
import { AlertIcon, BookIcon, RefreshIcon } from './Icons';

interface AnswerViewProps {
  turn: TurnRecord;
  isSelectedSourceTurn: boolean;
  selectedCitationRef: number | null;
  canRetry: boolean;
  onSelectCitation: (turnId: string, ref: number) => void;
  onSelectSourceTurn: (turnId: string) => void;
  onRetry: (turnId: string) => void;
  onAnswerPaint?: (turnId: string, phase: 'first_visible' | 'complete', paintedAtMs: number) => void;
}

export function AnswerView({
  turn,
  isSelectedSourceTurn,
  selectedCitationRef,
  canRetry,
  onSelectCitation,
  onSelectSourceTurn,
  onRetry,
  onAnswerPaint,
}: AnswerViewProps) {
  const isStreaming =
    turn.status === 'pending' ||
    turn.status === 'planning' ||
    turn.status === 'searching' ||
    turn.status === 'streaming';

  const allowedRefs = useMemo(
    () => new Set(turn.sources.map((s) => s.ref)),
    [turn.sources],
  );

  const blocks = useMemo(() => {
    if (!turn.answerText) {
      return [];
    }
    const rawLines = turn.answerText.split('\n');
    const nonEmpty: Array<{ text: string; isLastRaw: boolean }> = [];
    rawLines.forEach((line, index) => {
      if (line.trim().length > 0) {
        nonEmpty.push({ text: line, isLastRaw: index === rawLines.length - 1 });
      }
    });
    const out: Array<
      | { kind: 'paragraph'; parsed: ReturnType<typeof parseAnswerCitations>; isLast: boolean }
      | { kind: 'list'; items: Array<{ parsed: ReturnType<typeof parseAnswerCitations>; isLast: boolean }> }
    > = [];
    nonEmpty.forEach((entry, idx) => {
      const isLast = idx === nonEmpty.length - 1;
      const bulletMatch = /^\s*[-•]\s+(.*)$/.exec(entry.text);
      if (bulletMatch) {
        const parsed = parseAnswerCitations(
          bulletMatch[1],
          allowedRefs,
          isStreaming && isLast && entry.isLastRaw,
        );
        const prev = out[out.length - 1];
        if (prev && prev.kind === 'list') {
          prev.items.push({ parsed, isLast });
        } else {
          out.push({ kind: 'list', items: [{ parsed, isLast }] });
        }
      } else {
        const parsed = parseAnswerCitations(
          entry.text,
          allowedRefs,
          isStreaming && isLast && entry.isLastRaw,
        );
        out.push({ kind: 'paragraph', parsed, isLast });
      }
    });
    return out;
  }, [turn.answerText, allowedRefs, isStreaming]);

  const hasFormalContent = blocks.length > 0;

  useLayoutEffect(() => {
    if (!onAnswerPaint || !hasFormalContent) {
      return;
    }
    const now = performance.now();
    if (turn.timing.firstVisibleMonotonicMs === null) {
      onAnswerPaint(turn.turnId, 'first_visible', now);
    }
    if (turn.status === 'done' && turn.timing.completeMonotonicMs === null) {
      onAnswerPaint(turn.turnId, 'complete', now);
    }
  }, [
    hasFormalContent,
    onAnswerPaint,
    turn.status,
    turn.timing.completeMonotonicMs,
    turn.timing.firstVisibleMonotonicMs,
    turn.turnId,
  ]);

  const showCitationWarning =
    turn.status === 'done' &&
    turn.kind === 'answer' &&
    Boolean(turn.citations?.warning);

  const renderSegments = (parsedLine: ReturnType<typeof parseAnswerCitations>, showCaret: boolean) => (
    <>
      {parsedLine.segments.map((seg, segIdx) => {
        if (seg.type === 'text') {
          if (seg.strong) return <strong key={segIdx}>{seg.value}</strong>;
          return <span key={segIdx}>{seg.value}</span>;
        }
        if (seg.type === 'valid_ref') {
          const isActive =
            isSelectedSourceTurn && selectedCitationRef === seg.ref;
          return (
            <button
              key={segIdx}
              type="button"
              className={`citation-btn ${isActive ? 'citation-btn--active' : ''}`}
              onClick={() => onSelectCitation(turn.turnId, seg.ref)}
              aria-label={`查看第 ${turn.turnIndex} 轮回答的第 ${seg.ref} 条参考资料`}
              aria-pressed={isActive}
            >
              {seg.raw}
            </button>
          );
        }
        return (
          <span
            key={segIdx}
            className="citation-invalid"
            title="该引用编号无法在本次检索资料中核对"
          >
            {seg.raw}
            <span className="citation-invalid-tag">无法核对</span>
          </span>
        );
      })}
      {showCaret && <span className="streaming-caret" aria-hidden="true" />}
    </>
  );

  return (
    <div
      className="answer-view"
      data-request-id={turn.requestId ?? ''}
      data-early-lead={turn.timing.earlyFirstParagraph ? 'true' : 'false'}
    >
      {turn.answerText ? (
        <div className="answer-body">
          {blocks.map((block, blockIdx) =>
            block.kind === 'list' ? (
              <ul key={blockIdx} className="answer-list">
                {block.items.map((item, itemIdx) => (
                  <li key={itemIdx} className="answer-list-item">
                    {renderSegments(item.parsed, isStreaming && item.isLast)}
                  </li>
                ))}
              </ul>
            ) : (
              <p key={blockIdx} className="answer-paragraph">
                {renderSegments(block.parsed, isStreaming && block.isLast)}
              </p>
            ),
          )}
        </div>
      ) : isStreaming ? (
        <p className="answer-placeholder">正在整理本地资料与核对条件...</p>
      ) : null}

      {showCitationWarning && turn.citations && (
        <div className="answer-notice answer-notice--warn" role="status">
          <AlertIcon />
          <span>
            {turn.citations.invalid.length > 0
              ? `存在无法核对的引用编号（${turn.citations.invalid.map((v) => `[${v}]`).join(' ')}），已保留原文且不可点击。`
              : '引用待核对：本轮已有检索资料，但回答正文中未标出可点击的有效引用编号。'}
          </span>
        </div>
      )}

      {turn.status === 'done' && turn.failedCalls.length > 0 && (
        <div className="answer-notice answer-notice--warn" role="status">
          <AlertIcon />
          <span>部分本地检索通道本次未能完成，回答基于其余可用通道的资料整理。</span>
        </div>
      )}

      {turn.status === 'done' && turn.kind === 'clarify' && (
        <div className="answer-notice answer-notice--info">
          <span>{turn.profile === 'v2' ? '请在下方补充具体需求或条件。' : '请在下方补充具体景点或条件，我会接着这条问题继续检索。'}</span>
        </div>
      )}

      {turn.status === 'done' && turn.kind === 'empty' && (
        <div className="answer-notice answer-notice--info">
          <span>{turn.profile === 'v2' ? '请尝试更具体的名称或调整限制条件。' : '本地快照未覆盖该条件，建议补充具体景点名、地铁站或放宽限制后重试。'}</span>
        </div>
      )}

      {turn.status === 'done' && turn.kind === 'outside' && (
        <div className="answer-notice answer-notice--info">
          <span>当前知识库仅覆盖北京地区攻略，可修改问题中的城市后重新提问。</span>
        </div>
      )}

      {turn.status === 'stopped' && (
        <div className="answer-notice answer-notice--warn" role="status">
          <AlertIcon />
          <span>已停止 · 回答未完成</span>
          <button
            type="button"
            className="retry-btn"
            disabled={!canRetry}
            onClick={() => onRetry(turn.turnId)}
          >
            <RefreshIcon />
            重新生成
          </button>
        </div>
      )}

      {turn.status === 'interrupted' && (
        <div className="answer-notice answer-notice--error" role="alert">
          <AlertIcon />
          <span>{turn.errorMessage || '连接意外中断 · 回答未完成'}</span>
          {turn.retryable && (
            <button
              type="button"
              className="retry-btn"
              disabled={!canRetry}
              onClick={() => onRetry(turn.turnId)}
            >
              <RefreshIcon />
              重试
            </button>
          )}
        </div>
      )}

      {turn.status === 'error' && (
        <div className="answer-notice answer-notice--error" role="alert">
          <AlertIcon />
          <span>
            {turn.errorPhase === 'pre_send' ? '发送失败：' : '生成异常：'}
            {turn.errorMessage || '请求未能完成。'}
          </span>
          {turn.retryable && (
            <button
              type="button"
              className="retry-btn"
              disabled={!canRetry}
              onClick={() => onRetry(turn.turnId)}
            >
              <RefreshIcon />
              重试
            </button>
          )}
        </div>
      )}

      {turn.sources.length > 0 && !isSelectedSourceTurn && (
        <div className="turn-footer-actions">
          <button
            type="button"
            className="turn-sources-link"
            onClick={() => onSelectSourceTurn(turn.turnId)}
          >
            <BookIcon />
            <span>查看本轮 {turn.sources.length} 篇资料</span>
          </button>
        </div>
      )}
    </div>
  );
}
