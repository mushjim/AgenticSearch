import { useState } from 'react';
import type { HealthInfo } from '../types/search';
import { AlertIcon, BrandMark, PlusIcon, RefreshIcon } from './Icons';

interface HeaderProps {
  health: HealthInfo | null;
  healthLoading: boolean;
  healthError: string | null;
  hasConversation: boolean;
  isStreaming: boolean;
  hasUnsentDraft: boolean;
  onNewChat: () => void;
  onRecheckHealth: () => void;
}

export function Header({
  health,
  healthLoading,
  healthError,
  hasConversation,
  isStreaming,
  hasUnsentDraft,
  onNewChat,
  onRecheckHealth,
}: HeaderProps) {
  const [confirmReset, setConfirmReset] = useState(false);

  const v2 = health?.profile === 'v2';
  const verticals = health?.verticals?.length ? health.verticals : ['美食', '旅游', '美妆', '育儿'];
  const cityLabel = v2 ? `${verticals.length} 垂类（${verticals.join('·')}）` : health?.city || '北京';
  const snapshotLabel = health?.snapshot ? `快照 ${health.snapshot}` : null;
  const providerLabel = !health ? '正在连接' :
    health.provider === 'live' ? '在线模型模式' : '离线本地模式';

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
    <header className="app-header">
      <div className="app-header-inner">
        <div className="brand-group">
          <BrandMark className="brand-mark" />
          <div className="brand-text">
            <span className="brand-name">{!health ? '本地攻略问答' : v2 ? '生活漫游' : '北京漫游'}</span>
            <span className="brand-meta">
              {!health ? (
                healthLoading ? '正在检查本地资料...' : '等待连接'
              ) : snapshotLabel ? (
                `${cityLabel} · ${snapshotLabel}`
              ) : (
                `${cityLabel} · 本地攻略`
              )}
            </span>
          </div>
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
            <div className="mode-badge" title={health?.model ? `引擎：${health.model}` : undefined}>
              <span className="mode-dot" aria-hidden="true" />
              <span>{providerLabel}</span>
              {health?.ready && health.counts && (
                <span className="mode-counts">
                  精选 {health.counts.curated} · 社区 {health.counts.community}
                </span>
              )}
            </div>
          )}

          {hasConversation && !confirmReset && (
            <button
              type="button"
              className="new-chat-btn"
              onClick={handleNewChatClick}
            >
              <PlusIcon />
              <span>新对话</span>
            </button>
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
