import { useEffect, useId, useRef, useState } from 'react';
import { formatRelativeTime, MAX_HISTORY_CONVERSATIONS } from '../lib/historyStorage';
import type { ConversationRecord } from '../types/search';
import { HistoryIcon, TrashIcon } from './Icons';

interface HistoryPopoverProps {
  history: ConversationRecord[];
  activeSessionId: string | null;
  isStreaming: boolean;
  hasUnsentDraft: boolean;
  onSelectConversation: (conversationId: string) => void;
  onDeleteConversation: (conversationId: string) => void;
  onClearHistory: () => void;
}

export function HistoryPopover({
  history,
  activeSessionId,
  isStreaming,
  hasUnsentDraft,
  onSelectConversation,
  onDeleteConversation,
  onClearHistory,
}: HistoryPopoverProps) {
  const [open, setOpen] = useState(false);
  const [confirmClear, setConfirmClear] = useState(false);
  const [pendingSwitchId, setPendingSwitchId] = useState<string | null>(null);
  const containerRef = useRef<HTMLDivElement | null>(null);
  const popoverId = useId();

  useEffect(() => {
    if (!open) {
      setConfirmClear(false);
      setPendingSwitchId(null);
      return;
    }

    const handlePointerDown = (event: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(event.target as Node)) {
        setOpen(false);
      }
    };

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setOpen(false);
      }
    };

    document.addEventListener('mousedown', handlePointerDown);
    window.addEventListener('keydown', handleKeyDown);
    return () => {
      document.removeEventListener('mousedown', handlePointerDown);
      window.removeEventListener('keydown', handleKeyDown);
    };
  }, [open]);

  const handleSelectClick = (conversationId: string) => {
    if (conversationId === activeSessionId) {
      setOpen(false);
      return;
    }
    if (isStreaming || hasUnsentDraft) {
      setConfirmClear(false);
      setPendingSwitchId(conversationId);
      return;
    }
    setOpen(false);
    onSelectConversation(conversationId);
  };

  const handleConfirmSwitch = () => {
    if (!pendingSwitchId) {
      return;
    }
    const targetId = pendingSwitchId;
    setPendingSwitchId(null);
    setOpen(false);
    onSelectConversation(targetId);
  };

  const handleConfirmClear = () => {
    setConfirmClear(false);
    setPendingSwitchId(null);
    setOpen(false);
    onClearHistory();
  };

  const pendingTarget = pendingSwitchId
    ? history.find((item) => item.id === pendingSwitchId) ?? null
    : null;

  return (
    <div ref={containerRef} className="history-popover-anchor">
      <button
        type="button"
        className={`header-pill-btn ${open ? 'header-pill-btn--active' : ''}`}
        onClick={() => setOpen((prev) => !prev)}
        aria-expanded={open}
        aria-controls={popoverId}
        aria-haspopup="dialog"
        aria-label={history.length > 0 ? `历史对话（${history.length} 条）` : '历史对话'}
      >
        <HistoryIcon />
        <span>{history.length > 0 ? `历史对话 ${history.length}` : '历史对话'}</span>
      </button>

      {open && (
        <div
          id={popoverId}
          className="history-popover"
          role="dialog"
          aria-label="历史对话列表"
        >
          <div className="history-popover-header">
            <span className="history-popover-title">
              最近对话（{history.length}/{MAX_HISTORY_CONVERSATIONS}）
            </span>

            {history.length > 0 && !confirmClear && (
              <button
                type="button"
                className="history-clear-btn"
                onClick={() => {
                  setPendingSwitchId(null);
                  setConfirmClear(true);
                }}
              >
                清空全部
              </button>
            )}

            {history.length > 0 && confirmClear && (
              <div className="history-inline-confirm" role="alertdialog" aria-label="确认清空全部历史对话">
                <button
                  type="button"
                  className="confirm-danger-btn"
                  onClick={handleConfirmClear}
                >
                  确认清空
                </button>
                <button
                  type="button"
                  className="confirm-cancel-btn"
                  onClick={() => setConfirmClear(false)}
                >
                  取消
                </button>
              </div>
            )}
          </div>

          {pendingTarget && (
            <div className="history-switch-confirm" role="alertdialog" aria-label="确认切换历史对话">
              <span>
                {isStreaming
                  ? '正在生成回答，确认中止并切换至该对话？'
                  : '当前有未发送草稿，确认放弃并切换至该对话？'}
              </span>
              <div className="history-switch-confirm-actions">
                <button
                  type="button"
                  className="confirm-danger-btn"
                  onClick={handleConfirmSwitch}
                >
                  确认切换
                </button>
                <button
                  type="button"
                  className="confirm-cancel-btn"
                  onClick={() => setPendingSwitchId(null)}
                >
                  取消
                </button>
              </div>
            </div>
          )}

          {history.length === 0 ? (
            <div className="history-empty">
              <p className="history-empty-title">暂无历史对话</p>
              <p className="history-empty-desc">
                提问后会自动保存在当前浏览器，最多保留近 {MAX_HISTORY_CONVERSATIONS} 条。
              </p>
            </div>
          ) : (
            <ul className="history-list" aria-label="最近对话">
              {history.map((conv) => {
                const isActive = conv.id === activeSessionId;
                return (
                  <li
                    key={conv.id}
                    className={`history-item ${isActive ? 'history-item--active' : ''}`}
                  >
                    <button
                      type="button"
                      className="history-item-main"
                      onClick={() => handleSelectClick(conv.id)}
                      aria-current={isActive ? 'true' : undefined}
                    >
                      <span className="history-item-title">{conv.title}</span>
                      <span className="history-item-meta">
                        <span>{conv.turns.length} 轮对话</span>
                        <span aria-hidden="true">·</span>
                        <span>{formatRelativeTime(conv.updatedAt)}</span>
                        {isActive && <span className="history-badge history-badge--active">当前</span>}
                        {conv.pendingClarification && (
                          <span className="history-badge history-badge--clarify">待补充</span>
                        )}
                      </span>
                    </button>
                    <button
                      type="button"
                      className="history-item-delete"
                      onClick={() => {
                        if (pendingSwitchId === conv.id) {
                          setPendingSwitchId(null);
                        }
                        onDeleteConversation(conv.id);
                      }}
                      aria-label={`删除对话「${conv.title}」`}
                      title="删除这条对话"
                    >
                      <TrashIcon />
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}
