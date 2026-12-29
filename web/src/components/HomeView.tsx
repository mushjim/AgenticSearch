import { useRef, useState } from 'react';
import type { HealthInfo } from '../types/search';
import { Composer, type ComposerHandle } from './Composer';
import { AlertIcon, RefreshIcon, TempleSketch } from './Icons';

export interface RecommendedQuestion {
  label: string;
  query: string;
}

export const RECOMMENDED_QUESTIONS: RecommendedQuestion[] = [
  {
    label: '地坛到五道营怎么走？',
    query: '地坛公园到五道营胡同怎么走？坐地铁在哪个出口下车？',
  },
  {
    label: '陪父母少走路',
    query: '带父母从和平里北街经地坛、五道营到雍和宫，能保证全程不超过 3 公里且无台阶吗？',
  },
  {
    label: '八达岭直通车',
    query: '带父母去八达岭，直通车从哪里出发？',
  },
];

const V2_QUESTIONS: RecommendedQuestion[] = [
  { label: '免烤箱芝士蛋糕', query: '不用烤箱怎么做芝士蛋糕？' },
  { label: '八达岭交通', query: '去八达岭长城怎么坐高铁？' },
  { label: '黄皮选口红', query: '黄皮怎么选粉色口红？' },
  { label: '宝宝夜奶', query: '夜里给宝宝冲奶有哪些省事的准备方法？' },
];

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
  const v2 = health?.profile === 'v2';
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
          <TempleSketch className="home-sketch" />
          <h1 className="home-title">{!health || v2 ? '今天想查什么攻略？' : '想在北京怎么逛？'}</h1>
          <p className="home-subtitle">
            {!health ? '写下你的问题，查看每条建议对应的本地攻略摘录。'
              : v2 ? '从美食、旅游、美妆和育儿笔记中查找经验，逐条对照原文。'
              : '写下想去的地点、同行人和限制条件，查看每条建议对应的本地攻略摘录。'}
          </p>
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
          multiCategory={!health || v2}
          placeholder={!health ? '输入你想了解的问题…' : undefined}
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
          {health && (v2 ? V2_QUESTIONS : RECOMMENDED_QUESTIONS).map((rec) => (
            <button
              key={rec.label}
              type="button"
              className="rec-chip"
              onClick={() => handleRecClick(rec)}
            >
              {rec.label}
            </button>
          ))}
        </div>
      </div>
    </main>
  );
}
