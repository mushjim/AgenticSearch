import { useRef, useState } from 'react';
import {
  drawFreshRecommendations,
  type RecommendedQuestion,
} from '../lib/recommendations';
import type { HealthInfo } from '../types/search';
import { Composer, type ComposerHandle } from './Composer';
import { AlertIcon, ArrowRightIcon, RefreshIcon } from './Icons';

export type { RecommendedQuestion, VerticalKey } from '../lib/recommendations';

interface HomeViewProps {
  draft: string;
  onDraftChange: (value: string) => void;
  onSubmit: (query: string) => void;
  health: HealthInfo | null;
  healthLoading: boolean;
  healthError: string | null;
  onRecheckHealth: () => void;
}

export function HomeView({
  draft,
  onDraftChange,
  onSubmit,
  health,
  healthLoading,
  healthError,
  onRecheckHealth,
}: HomeViewProps) {
  const composerRef = useRef<ComposerHandle | null>(null);
  const [recommendations] = useState<RecommendedQuestion[]>(() => drawFreshRecommendations());
  const [pendingRec, setPendingRec] = useState<RecommendedQuestion | null>(null);

  const applyRecommendation = (rec: RecommendedQuestion) => {
    onDraftChange(rec.query);
    setPendingRec(null);
    requestAnimationFrame(() => {
      composerRef.current?.focusEnd();
    });
  };

  const handleRecClick = (rec: RecommendedQuestion) => {
    if (draft.trim().length > 0 && draft.trim() !== rec.query) {
      setPendingRec(rec);
      return;
    }
    applyRecommendation(rec);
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
      </div>
    </main>
  );
}
