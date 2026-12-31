import { useEffect, useState } from 'react';
import type { ConversationRecord, HealthInfo } from '../types/search';
import { HistoryPopover } from './HistoryPopover';
import { AlertIcon, BookIcon, BrandMark, PlusIcon, RefreshIcon } from './Icons';

interface HeaderProps {
  health: HealthInfo | null;
  healthLoading: boolean;
  healthError: string | null;
  hasConversation: boolean;
  activeSessionId: string | null;
  history: ConversationRecord[];
  isStreaming: boolean;
  hasUnsentDraft: boolean;
  sourceCount: number;
  sourcePanelOpen: boolean;
  onToggleSourcePanel: () => void;
  onNewChat: () => void;
  onSelectConversation: (conversationId: string) => void;
  onDeleteConversation: (conversationId: string) => void;
  onClearHistory: () => void;
  onRecheckHealth: () => void;
}

export function Header({
  health,
  healthLoading,
  healthError,
  hasConversation,
  activeSessionId,
  history,
  isStreaming,
  hasUnsentDraft,
  sourceCount,
  sourcePanelOpen,
  onToggleSourcePanel,
  onNewChat,
  onSelectConversation,
  onDeleteConversation,
  onClearHistory,
  onRecheckHealth,
}: HeaderProps) {
  const [confirmReset, setConfirmReset] = useState(false);

  useEffect(() => {
    setConfirmReset(false);
  }, [activeSessionId, hasConversation]);

  const verticals = health?.verticals?.length ? health.verticals : ['美食', '旅游', '美妆', '育儿'];
  const providerLabel = !health
    ? (healthLoading ? '连接中' : '等待连接')
    : health.provider === 'live'
      ? '在线'
      : '离线';
  const statusTooltip = !health
    ? undefined
    : [
        health.provider === 'live' ? '在线模型模式' : '离线本地模式',
        health.model ? `模型 ${health.model}` : null,
        `${verticals.length} 垂类（${verticals.join('·')}）`,
        health.snapshot ? `快照 ${health.snapshot}` : null,
        health.ready && health.counts
          ? `精选 ${health.counts.curated} · 社区 ${health.counts.community}`
          : null,
      ]
        .filter(Boolean)
        .join(' · ');

  const handleNewChatClick = () => {
    if (isStreaming || hasUnsentDraft) {
      setConfirmReset(true);
      return;
    }
    setConfirmReset(false);
    onNewChat();
  };

  const handleConfirmReset = () => {
    setConfirmReset(false);
    onNewChat();
  };

  return (
    <header className={`app-header ${hasConversation ? 'app-header--bordered' : ''}`}>
      <div className="app-header-inner">
        <div className="brand-group">
          <BrandMark className="brand-mark" />
          <span className="brand-name">生活漫游</span>
        </div>

        <div className="header-actions">
          {healthError || (health && !health.ready) ? (
            <div className="header-status-warning" role="status">
              <AlertIcon />
              <span>
                {healthError
                  ? '本地服务离线'
                  : health?.status === 'config_error'
                    ? '配置缺失'
                    : '索引未就绪'}
              </span>
              <button
                type="button"
                className="inline-link-btn"
                onClick={onRecheckHealth}
                disabled={healthLoading}
              >
                <RefreshIcon />
                重新检查
              </button>
            </div>
          ) : (
            <div
              className="mode-status"
              title={statusTooltip}
              aria-label={statusTooltip || providerLabel}
            >
              <span
                className={`mode-dot ${!health ? 'mode-dot--pending' : ''}`}
                aria-hidden="true"
              />
              <span>{providerLabel}</span>
            </div>
          )}

          <HistoryPopover
            history={history}
            activeSessionId={activeSessionId}
            isStreaming={isStreaming}
            hasUnsentDraft={hasUnsentDraft}
            onSelectConversation={onSelectConversation}
            onDeleteConversation={onDeleteConversation}
            onClearHistory={onClearHistory}
          />

          {hasConversation && !confirmReset && (
            <>
              <button
                type="button"
                className={`header-pill-btn ${sourcePanelOpen ? 'header-pill-btn--active' : ''}`}
                onClick={onToggleSourcePanel}
                aria-expanded={sourcePanelOpen}
                aria-label={sourceCount > 0 ? `参考资料（${sourceCount} 篇）` : '参考资料'}
              >
                <BookIcon />
                <span>{sourceCount > 0 ? `参考资料 ${sourceCount}` : '参考资料'}</span>
              </button>

              <button
                type="button"
                className="new-chat-btn"
                onClick={handleNewChatClick}
              >
                <PlusIcon />
                <span>新对话</span>
              </button>
            </>
          )}

          {hasConversation && confirmReset && (
            <div className="reset-confirm-bar" role="alertdialog" aria-label="确认开始新对话">
              <span>
                {isStreaming ? '正在生成回答，确认放弃并开启新对话？' : '当前有未发送草稿，确认放弃？'}
              </span>
              <button
                type="button"
                className="confirm-danger-btn"
                onClick={handleConfirmReset}
              >
                确认放弃
              </button>
              <button
                type="button"
                className="confirm-cancel-btn"
                onClick={() => setConfirmReset(false)}
              >
                取消
              </button>
            </div>
          )}
        </div>
      </div>
    </header>
  );
}
