import { useEffect, useMemo, useState } from 'react';
import { Composer } from './components/Composer';
import { Conversation } from './components/Conversation';
import { Header } from './components/Header';
import { HomeView } from './components/HomeView';
import { SourcePanel } from './components/SourcePanel';
import { useSearchStream } from './hooks/useSearchStream';

export function App() {
  const {
    state,
    history,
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
    openConversation,
    deleteConversation,
    clearHistory,
    resetSession,
  } = useSearchStream();

  const [sourcePanelOpen, setSourcePanelOpen] = useState(false);

  const hasConversation = state.turns.length > 0;
  useEffect(() => {
    document.title = '生活漫游 · 本地攻略问答';
  }, []);
  const isStreaming = state.activeTurnId !== null;
  const latestTurn = state.turns[state.turns.length - 1] ?? null;

  const selectedSourceTurn = useMemo(() => {
    if (!hasConversation) {
      return null;
    }
    const found = state.turns.find((t) => t.turnId === state.selectedSourceTurnId);
    return found ?? latestTurn;
  }, [hasConversation, state.turns, state.selectedSourceTurnId, latestTurn]);

  useEffect(() => {
    if (!sourcePanelOpen) {
      return;
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setSourcePanelOpen(false);
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [sourcePanelOpen]);

  const handleSelectCitation = (turnId: string, ref: number) => {
    selectCitation(turnId, ref);
    setSourcePanelOpen(true);
  };

  const handleSelectSourceTurn = (turnId: string) => {
    selectSourceTurn(turnId);
    setSourcePanelOpen(true);
  };

  const handleNewChat = () => {
    setSourcePanelOpen(false);
    resetSession();
  };

  const handleSelectConversation = (conversationId: string) => {
    setSourcePanelOpen(false);
    openConversation(conversationId);
  };

  const handleDeleteConversation = (conversationId: string) => {
    if (conversationId === state.sessionId) {
      setSourcePanelOpen(false);
    }
    deleteConversation(conversationId);
  };

  const handleClearHistory = () => {
    setSourcePanelOpen(false);
    clearHistory();
  };

  const sourceCount = selectedSourceTurn?.sources.length ?? 0;

  // Announce only major status milestones to screen readers (not per-chunk deltas).
  const [liveAnnouncement, setLiveAnnouncement] = useState('');
  const latestStatusKey = latestTurn
    ? `${latestTurn.turnId}:${latestTurn.status}:${latestTurn.kind ?? ''}`
    : '';

  useEffect(() => {
    if (!latestTurn) {
      setLiveAnnouncement('');
      return;
    }
    switch (latestTurn.status) {
      case 'planning':
      case 'searching':
        setLiveAnnouncement(`第 ${latestTurn.turnIndex} 轮开始检索本地攻略`);
        break;
      case 'done':
        setLiveAnnouncement(
          latestTurn.kind === 'clarify'
            ? `第 ${latestTurn.turnIndex} 轮需要补充信息`
            : latestTurn.kind === 'empty'
              ? `第 ${latestTurn.turnIndex} 轮检索完成，未找到匹配资料`
              : `第 ${latestTurn.turnIndex} 轮回答已完成`,
        );
        break;
      case 'stopped':
        setLiveAnnouncement(`第 ${latestTurn.turnIndex} 轮已停止生成`);
        break;
      case 'interrupted':
      case 'error':
        setLiveAnnouncement(`第 ${latestTurn.turnIndex} 轮请求未完成，可查看提示或重试`);
        break;
      default:
        break;
    }
  }, [latestStatusKey, latestTurn]);

  return (
    <div className="app-shell">
      <Header
        health={health}
        healthLoading={healthLoading}
        healthError={healthError}
        hasConversation={hasConversation}
        activeSessionId={state.sessionId}
        history={history}
        isStreaming={isStreaming}
        hasUnsentDraft={state.draft.trim().length > 0}
        sourceCount={sourceCount}
        sourcePanelOpen={sourcePanelOpen}
        onToggleSourcePanel={() => setSourcePanelOpen((prev) => !prev)}
        onNewChat={handleNewChat}
        onSelectConversation={handleSelectConversation}
        onDeleteConversation={handleDeleteConversation}
        onClearHistory={handleClearHistory}
        onRecheckHealth={() => void checkHealth(true)}
      />

      {!hasConversation ? (
        <HomeView
          draft={state.draft}
          history={history}
          onDraftChange={setDraft}
          onSubmit={(q) => void submitQuery(q)}
          onSelectConversation={handleSelectConversation}
          onDeleteConversation={handleDeleteConversation}
          onClearHistory={handleClearHistory}
          health={health}
          healthLoading={healthLoading}
          healthError={healthError}
          onRecheckHealth={() => void checkHealth(true)}
        />
      ) : (
        <div className="result-shell">
          <div className={`result-layout ${sourcePanelOpen ? 'result-layout--with-panel' : ''}`}>
            <main className="conversation-column" aria-label="问答区">
              <Conversation
                key={state.sessionId ?? 'empty'}
                turns={state.turns}
                activeTurnId={state.activeTurnId}
                selectedSourceTurnId={selectedSourceTurn?.turnId ?? null}
                selectedCitationRef={state.selectedCitationRef}
                isSourcePanelOpen={sourcePanelOpen}
                onToggleTrace={toggleTrace}
                onSelectCitation={handleSelectCitation}
                onSelectSourceTurn={handleSelectSourceTurn}
                onRetry={(id) => void retryTurn(id)}
                onAnswerPaint={recordAnswerPaint}
              />

              <div className="result-composer-dock">
                <div className="result-composer-inner">
                  <Composer
                    variant="result"
                    value={state.draft}
                    onChange={setDraft}
                    onSubmit={(q) => void submitQuery(q)}
                    onStop={stopGeneration}
                    isStreaming={isStreaming}
                    hintText={
                      state.pendingClarification
                        ? '正在等待补充条件，直接输入即可接续原问题'
                        : isStreaming
                          ? '生成中可先编辑下一条追问'
                          : undefined
                    }
                  />
                </div>
              </div>
            </main>

            {sourcePanelOpen && (
              <>
                <div
                  className="source-backdrop"
                  aria-hidden="true"
                  onClick={() => setSourcePanelOpen(false)}
                />
                <SourcePanel
                  turn={selectedSourceTurn}
                  selectedCitationRef={state.selectedCitationRef}
                  isInspectingHistory={state.isInspectingHistory}
                  onReturnToLatest={returnToLatestSources}
                  onClose={() => setSourcePanelOpen(false)}
                />
              </>
            )}
          </div>
        </div>
      )}

      <div className="sr-only" aria-live="polite" aria-atomic="true">
        {liveAnnouncement}
      </div>
    </div>
  );
}

export default App;
