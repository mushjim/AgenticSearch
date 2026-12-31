import { useEffect, useRef, useState } from 'react';
import type { TurnRecord } from '../types/search';
import { AnswerView } from './AnswerView';
import { ArrowDownIcon } from './Icons';
import { SearchTrace } from './SearchTrace';

const AUTO_FOLLOW_THRESHOLD_PX = 64;

interface ConversationProps {
  turns: TurnRecord[];
  activeTurnId: string | null;
  selectedSourceTurnId: string | null;
  selectedCitationRef: number | null;
  isSourcePanelOpen: boolean;
  onToggleTrace: (turnId: string) => void;
  onSelectCitation: (turnId: string, ref: number) => void;
  onSelectSourceTurn: (turnId: string) => void;
  onRetry: (turnId: string) => void;
  onAnswerPaint?: (turnId: string, phase: 'first_visible' | 'complete', paintedAtMs: number) => void;
}

export function Conversation({
  turns,
  activeTurnId,
  selectedSourceTurnId,
  selectedCitationRef,
  isSourcePanelOpen,
  onToggleTrace,
  onSelectCitation,
  onSelectSourceTurn,
  onRetry,
  onAnswerPaint,
}: ConversationProps) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const autoFollowRef = useRef(true);
  const [showJumpLatest, setShowJumpLatest] = useState(false);

  const latestTurn = turns[turns.length - 1];
  const prevTurnCountRef = useRef(turns.length);

  const scrollToBottom = (smooth = false) => {
    const el = scrollRef.current;
    if (!el) {
      return;
    }
    const reduced =
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (typeof el.scrollTo === 'function') {
      el.scrollTo({
        top: el.scrollHeight,
        behavior: smooth && !reduced ? 'smooth' : 'auto',
      });
    } else {
      el.scrollTop = el.scrollHeight;
    }
    autoFollowRef.current = true;
    setShowJumpLatest(false);
  };

  // Scroll to the latest turn when mounting a conversation (e.g. opening from history).
  useEffect(() => {
    scrollToBottom(false);
  }, []);

  // When a new turn is submitted, snap to follow the new turn.
  useEffect(() => {
    if (turns.length > prevTurnCountRef.current) {
      scrollToBottom(false);
    }
    prevTurnCountRef.current = turns.length;
  }, [turns.length]);

  // Auto-follow streaming text only while user remains within 64px of bottom.
  useEffect(() => {
    if (!autoFollowRef.current) {
      return;
    }
    const el = scrollRef.current;
    if (!el) {
      return;
    }
    el.scrollTop = el.scrollHeight;
  }, [latestTurn?.answerText, latestTurn?.status, latestTurn?.rounds.length]);

  const handleScroll = () => {
    const el = scrollRef.current;
    if (!el) {
      return;
    }
    const distanceToBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    const isNearBottom = distanceToBottom <= AUTO_FOLLOW_THRESHOLD_PX;
    autoFollowRef.current = isNearBottom;
    setShowJumpLatest(!isNearBottom);
  };

  return (
    <div className="conversation-wrapper">
      <div
        ref={scrollRef}
        className="conversation-scroll"
        onScroll={handleScroll}
        role="log"
        aria-label="问答记录"
      >
        <div className="conversation-inner">
          {turns.map((turn) => (
            <article key={turn.turnId} className="turn-block" aria-label={`第 ${turn.turnIndex} 轮问答`}>
              <header className="turn-query-header">
                <h2 className="turn-query-heading">{turn.query}</h2>
              </header>

              <div className="assistant-block">
                <SearchTrace turn={turn} onToggle={onToggleTrace} />
                <AnswerView
                  turn={turn}
                  isSelectedSourceTurn={selectedSourceTurnId === turn.turnId}
                  isSourcePanelOpen={isSourcePanelOpen}
                  selectedCitationRef={selectedCitationRef}
                  canRetry={activeTurnId === null}
                  onSelectCitation={onSelectCitation}
                  onSelectSourceTurn={onSelectSourceTurn}
                  onRetry={onRetry}
                  onAnswerPaint={onAnswerPaint}
                />
              </div>
            </article>
          ))}
        </div>
      </div>

      {showJumpLatest && (
        <div className="jump-latest-wrap">
          <button
            type="button"
            className="jump-latest-btn"
            onClick={() => scrollToBottom(true)}
          >
            <ArrowDownIcon />
            <span>回到最新</span>
          </button>
        </div>
      )}
    </div>
  );
}
