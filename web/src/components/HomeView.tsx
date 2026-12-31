import { useRef, useState } from 'react';
import { formatRelativeTime, MAX_HISTORY_CONVERSATIONS } from '../lib/historyStorage';
import {
  drawFreshRecommendations,
  type RecommendedQuestion,
} from '../lib/recommendations';
import type { ConversationRecord, HealthInfo } from '../types/search';
import { Composer, type ComposerHandle } from './Composer';
import { AlertIcon, ArrowRightIcon, RefreshIcon, TrashIcon } from './Icons';

export type { RecommendedQuestion, VerticalKey } from '../lib/recommendations';

interface HomeViewProps {
  draft: string;
  history: ConversationRecord[];
  onDraftChange: (value: string) => void;
  onSubmit: (query: string) => void;
  onSelectConversation: (conversationId: string) => void;
  onDeleteConversation: (conversationId: string) => void;
  onClearHistory: () => void;
  health: HealthInfo | null;
  healthLoading: boolean;
  healthError: string | null;
  onRecheckHealth: () => void;
}

export function HomeView({
  draft,
  history,
  onDraftChange,
  onSubmit,
  onSelectConversation,
  onDeleteConversation,
  onClearHistory,
  health,
  healthLoading,
  healthError,
  onRecheckHealth,
}: HomeViewProps) {
  const composerRef = useRef<ComposerHandle | null>(null);
  const [recommendations] = useState<RecommendedQuestion[]>(() => drawFreshRecommendations());
  const [pendingRec, setPendingRec] = useState<RecommendedQuestion | null>(null);
  const [pendingHistoryOpen, setPendingHistoryOpen] = useState<ConversationRecord | null>(null);
  const [confirmClearHistory, setConfirmClearHistory] = useState(false);

  const applyRecommendation = (rec: RecommendedQuestion) => {
    onDraftChange(rec.query);
    setPendingRec(null);
    setPendingHistoryOpen(null);
    requestAnimationFrame(() => {
      composerRef.current?.focusEnd();
    });
  };

  const handleRecClick = (rec: RecommendedQuestion) => {
    setPendingHistoryOpen(null);
    if (draft.trim().length > 0 && draft.trim() !== rec.query) {
      setPendingRec(rec);
      return;
    }
    applyRecommendation(rec);
  };

  const handleHistoryClick = (conv: ConversationRecord) => {
    setPendingRec(null);
    if (draft.trim().length > 0) {
      setPendingHistoryOpen(conv);
      return;
    }
    onSelectConversation(conv.id);
  };

  const serviceBlocked = Boolean(healthError || (health && !health.ready));

  return (
    <main className="home-view">
      <div className="home-center">
        <div className="home-hero">
          <h1 className="home-title">今天想查什么攻略？</h1>
        </div>

        {serviceBlocked && (
          <div className="service-alert-banner" role="alert">
            <AlertIcon />
            <div className="service-alert-text">
              <strong>
                {healthError
                  ? '无法连接本地服务'
                  : health?.status === 'config_error'
                    ? '后端配置未就绪'
                    : '本地索引尚未就绪'}
              </strong>
              <span>{healthError || health?.message || '请检查本地后端服务与索引文件后重试。'}</span>
            </div>
            <button
              type="button"
              className="secondary-btn"
              onClick={onRecheckHealth}
              disabled={healthLoading}
            >
              <RefreshIcon />
              重新检查
            </button>
          </div>
        )}

        <Composer
          ref={composerRef}
          variant="home"
          value={draft}
          onChange={(val) => {
            onDraftChange(val);
            if (pendingRec) {
              setPendingRec(null);
            }
            if (pendingHistoryOpen) {
              setPendingHistoryOpen(null);
            }
          }}
          onSubmit={onSubmit}
          disabled={false}
        />

        {pendingRec && (
          <div className="draft-replace-bar" role="status">
            <span>输入框已有草稿，是否替换为「{pendingRec.label}」？</span>
            <div className="draft-replace-actions">
              <button
                type="button"
                className="primary-ghost-btn"
                onClick={() => applyRecommendation(pendingRec)}
              >
                替换草稿
              </button>
              <button
                type="button"
                className="secondary-btn"
                onClick={() => {
                  setPendingRec(null);
                  composerRef.current?.focusEnd();
                }}
              >
                保留原文
              </button>
            </div>
          </div>
        )}

        <div className="recommendations" aria-label="推荐问题">
          {recommendations.map((rec) => (
            <button
              key={rec.verticalKey}
              type="button"
              className={`rec-card rec-card--${rec.verticalKey}`}
              onClick={() => handleRecClick(rec)}
            >
              <span className="rec-card-top">
                <span className="rec-card-tag">
                  <span className="rec-card-dot" aria-hidden="true" />
                  <span>{rec.vertical}</span>
                </span>
                <ArrowRightIcon className="rec-card-arrow" />
              </span>
              <span className="rec-card-query">{rec.query}</span>
            </button>
          ))}
        </div>

        {history.length > 0 && (
          <section className="recent-history" aria-label="最近对话">
            <div className="recent-history-header">
              <div className="recent-history-heading-group">
                <h2 className="recent-history-title">最近对话</h2>
                <span className="recent-history-hint">
                  保留近 {MAX_HISTORY_CONVERSATIONS} 条，点击继续对话
                </span>
              </div>

              {!confirmClearHistory ? (
                <button
                  type="button"
                  className="history-clear-btn"
                  onClick={() => setConfirmClearHistory(true)}
                >
                  清空
                </button>
              ) : (
                <div className="history-inline-confirm" role="alertdialog" aria-label="确认清空最近对话">
                  <button
                    type="button"
                    className="confirm-danger-btn"
                    onClick={() => {
                      setConfirmClearHistory(false);
                      setPendingHistoryOpen(null);
                      onClearHistory();
                    }}
                  >
                    确认清空
                  </button>
                  <button
                    type="button"
                    className="confirm-cancel-btn"
                    onClick={() => setConfirmClearHistory(false)}
                  >
                    取消
                  </button>
                </div>
              )}
            </div>

            {pendingHistoryOpen && (
              <div className="draft-replace-bar recent-history-confirm" role="status">
                <span>输入框已有草稿，是否放弃草稿并打开「{pendingHistoryOpen.title}」？</span>
                <div className="draft-replace-actions">
                  <button
                    type="button"
                    className="primary-ghost-btn"
                    onClick={() => {
                      const targetId = pendingHistoryOpen.id;
                      setPendingHistoryOpen(null);
                      onSelectConversation(targetId);
                    }}
                  >
                    打开对话
                  </button>
                  <button
                    type="button"
                    className="secondary-btn"
                    onClick={() => {
                      setPendingHistoryOpen(null);
                      composerRef.current?.focusEnd();
                    }}
                  >
                    保留草稿
                  </button>
                </div>
              </div>
            )}

            <ul className="recent-history-list">
              {history.map((conv) => (
                <li key={conv.id} className="recent-history-card">
                  <button
                    type="button"
                    className="recent-history-main"
                    onClick={() => handleHistoryClick(conv)}
                  >
                    <span className="recent-history-content">
                      <span className="recent-history-query">{conv.title}</span>
                      <span className="recent-history-meta">
                        <span>{conv.turns.length} 轮对话</span>
                        <span aria-hidden="true">·</span>
                        <span>{formatRelativeTime(conv.updatedAt)}</span>
                        {conv.pendingClarification && (
                          <span className="history-badge history-badge--clarify">待补充</span>
                        )}
                      </span>
                    </span>
                    <ArrowRightIcon className="recent-history-arrow" />
                  </button>
                  <button
                    type="button"
                    className="recent-history-delete"
                    onClick={() => {
                      if (pendingHistoryOpen?.id === conv.id) {
                        setPendingHistoryOpen(null);
                      }
                      onDeleteConversation(conv.id);
                    }}
                    aria-label={`删除对话「${conv.title}」`}
                    title="删除这条对话"
                  >
                    <TrashIcon />
                  </button>
                </li>
              ))}
            </ul>
          </section>
        )}
      </div>
    </main>
  );
}
