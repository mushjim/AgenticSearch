import { useEffect, useMemo, useRef, useState } from 'react';
import { parseAnswerCitations } from '../lib/citations';
import type { TurnRecord } from '../types/search';
import { AlertIcon, ChevronIcon, CloseIcon, SearchIcon } from './Icons';
import { SourceCard } from './SourceCard';

interface SourcePanelProps {
  turn: TurnRecord | null;
  selectedCitationRef: number | null;
  isInspectingHistory: boolean;
  onReturnToLatest: () => void;
  onClose: () => void;
}

export function SourcePanel({
  turn,
  selectedCitationRef,
  isInspectingHistory,
  onReturnToLatest,
  onClose,
}: SourcePanelProps) {
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const cardRefs = useRef<Map<number, HTMLElement>>(new Map());
  const [othersExpanded, setOthersExpanded] = useState(false);

  // Reset collapsible "其他检索资料" when switching to another turn.
  useEffect(() => {
    setOthersExpanded(false);
  }, [turn?.turnId]);

  const citedSet = useMemo(() => {
    if (!turn || turn.sources.length === 0) {
      return new Set<number>();
    }
    if (turn.status === 'done' && turn.citations) {
      return new Set(turn.citations.valid);
    }
    const allowed = new Set(turn.sources.map((s) => s.ref));
    const isStreaming =
      turn.status === 'pending' ||
      turn.status === 'planning' ||
      turn.status === 'searching' ||
      turn.status === 'streaming';
    const parsed = parseAnswerCitations(turn.answerText, allowed, isStreaming);
    return new Set(parsed.validRefs);
  }, [turn]);

  const { citedSources, otherSources } = useMemo(() => {
    if (!turn) {
      return { citedSources: [], otherSources: [] };
    }
    const cited = turn.sources.filter((s) => citedSet.has(s.ref));
    const others = turn.sources.filter((s) => !citedSet.has(s.ref));
    return { citedSources: cited, otherSources: others };
  }, [turn, citedSet]);

  // If user clicks a citation that lives in otherSources, expand it first.
  useEffect(() => {
    if (
      selectedCitationRef !== null &&
      otherSources.some((s) => s.ref === selectedCitationRef)
    ) {
      setOthersExpanded(true);
    }
  }, [selectedCitationRef, otherSources]);

  // Scroll only inside the right panel container so left column position never changes.
  useEffect(() => {
    if (selectedCitationRef === null) {
      return;
    }
    const rafId = requestAnimationFrame(() => {
      const container = bodyRef.current;
      const target = cardRefs.current.get(selectedCitationRef);
      if (!container || !target) {
        return;
      }

      const reduced =
        typeof window !== 'undefined' &&
        typeof window.matchMedia === 'function' &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches;

      const isFirstCited = citedSources[0]?.ref === selectedCitationRef;
      let nextTop = 0;
      if (!isFirstCited) {
        const containerRect = container.getBoundingClientRect();
        const targetRect = target.getBoundingClientRect();
        nextTop = Math.max(0, container.scrollTop + (targetRect.top - containerRect.top) - 20);
      }

      if (typeof container.scrollTo === 'function') {
        container.scrollTo({
          top: nextTop,
          behavior: reduced ? 'auto' : 'smooth',
        });
      } else {
        container.scrollTop = nextTop;
      }
    });
    return () => cancelAnimationFrame(rafId);
  }, [turn?.turnId, selectedCitationRef, othersExpanded, citedSources]);

  const setCardRef = (refNo: number) => (el: HTMLElement | null) => {
    if (el) {
      cardRefs.current.set(refNo, el);
    } else {
      cardRefs.current.delete(refNo);
    }
  };

  const isSearching =
    turn !== null &&
    (turn.status === 'pending' ||
      turn.status === 'planning' ||
      turn.status === 'searching') &&
    !turn.sourcesReceived;
  const historicalTurn = isInspectingHistory ? turn : null;

  return (
    <aside className="source-panel" aria-label="参考资料栏">
      <div className="source-panel-header">
        <h2 className="source-panel-heading" title={historicalTurn?.query}>
          {historicalTurn ? (
            <span role="status">正在回看第 {historicalTurn.turnIndex} 轮资料</span>
          ) : '参考资料'}
        </h2>
        <div className="source-panel-header-actions">
          {historicalTurn && (
            <button
              type="button"
              className="return-latest-btn"
              onClick={onReturnToLatest}
            >
              回到最新回答
            </button>
          )}
          <button
            type="button"
            className="source-close-btn"
            onClick={onClose}
            aria-label="收起参考资料"
            title="收起参考资料 (Esc)"
          >
            <CloseIcon />
          </button>
        </div>
      </div>

      <div ref={bodyRef} className="source-panel-body">
        {!turn ? (
          <div className="source-state-box">
            <p className="source-state-title">尚未发起检索</p>
            <p className="source-state-desc">提问后将在此展示对应的本地攻略摘录。</p>
          </div>
        ) : isSearching ? (
          <div className="source-state-box" role="status">
            <SearchIcon className="source-state-icon" />
            <p className="source-state-title">正在检索本地攻略</p>
            <p className="source-state-desc">
              并行查找精选库与社区库中的生活攻略…
            </p>
          </div>
        ) : turn.sources.length === 0 ? (
          turn.kind === 'clarify' ? (
            <div className="source-state-box">
              <p className="source-state-title">等待补充条件</p>
              <p className="source-state-desc">补充具体需求后，系统将继续检索。</p>
            </div>
          ) : turn.status === 'error' || turn.status === 'interrupted' ? (
            <div className="source-state-box source-state-box--error">
              <AlertIcon className="source-state-icon" />
              <p className="source-state-title">
                {turn.errorPhase === 'pre_send' ? '请求未能发出' : '中断前未返回资料'}
              </p>
              <p className="source-state-desc">
                {turn.errorMessage || '本次请求因异常未获取到本地资料，不等同于知识库无相关攻略。'}
              </p>
            </div>
          ) : turn.status === 'stopped' ? (
            <div className="source-state-box">
              <p className="source-state-title">停止前未返回资料</p>
              <p className="source-state-desc">已停止本轮请求，可点击左侧「重新生成」再次检索。</p>
            </div>
          ) : (
            <div className="source-state-box">
              <p className="source-state-title">本轮未找到相关资料</p>
              <p className="source-state-desc">
                你可以尝试其他关键词，或点击历史回答中的引用编号回看先前资料。
              </p>
            </div>
          )
        ) : (
          <div className="source-groups">
            {turn.kind === 'clarify' && (
              <div className="source-inline-note">
                本轮尚待补充条件，以下为已检索到的参考摘录。
              </div>
            )}

            {citedSources.length > 0 ? (
              <>
                <section className="source-section" aria-label="已引用资料">
                  <div className="source-section-header">
                    <span>已引用资料</span>
                    <span className="source-section-count">{citedSources.length} 篇</span>
                  </div>
                  <div className="source-card-list">
                    {citedSources.map((source) => (
                      <SourceCard
                        key={`${turn.turnId}-${source.ref}`}
                        ref={setCardRef(source.ref)}
                        source={source}
                        isHighlighted={selectedCitationRef === source.ref}
                      />
                    ))}
                  </div>
                </section>

                {otherSources.length > 0 && (
                  <section className="source-section" aria-label="其他检索资料">
                    <button
                      type="button"
                      className="source-collapse-btn"
                      aria-expanded={othersExpanded}
                      onClick={() => setOthersExpanded((prev) => !prev)}
                    >
                      <span>其他检索资料（{otherSources.length} 篇）</span>
                      <ChevronIcon
                        className={`trace-chevron ${othersExpanded ? 'trace-chevron--open' : ''}`}
                      />
                    </button>
                    {othersExpanded && (
                      <div className="source-card-list">
                        {otherSources.map((source) => (
                          <SourceCard
                            key={`${turn.turnId}-${source.ref}`}
                            ref={setCardRef(source.ref)}
                            source={source}
                            isHighlighted={selectedCitationRef === source.ref}
                          />
                        ))}
                      </div>
                    )}
                  </section>
                )}
              </>
            ) : (
              <section className="source-section" aria-label="检索到的候选资料">
                <div className="source-section-header">
                  <span>
                    {turn.status === 'done' ? '检索到的参考资料' : '候选检索资料'}
                  </span>
                  <span className="source-section-count">{turn.sources.length} 篇</span>
                </div>
                <div className="source-card-list">
                  {turn.sources.map((source) => (
                    <SourceCard
                      key={`${turn.turnId}-${source.ref}`}
                      ref={setCardRef(source.ref)}
                      source={source}
                      isHighlighted={selectedCitationRef === source.ref}
                    />
                  ))}
                </div>
              </section>
            )}
          </div>
        )}
      </div>
    </aside>
  );
}
