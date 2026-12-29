import { forwardRef } from 'react';
import type { SourceItem } from '../types/search';

interface SourceCardProps {
  source: SourceItem;
  isHighlighted: boolean;
}

function libraryLabels(source: SourceItem): string[] {
  const labels = new Set<string>();
  for (const v of source.via ?? []) {
    if (v.tool === 'tag_search') {
      labels.add('精选库');
    } else if (v.tool === 'community_search') {
      labels.add('社区库');
    } else if (v.tool) {
      labels.add(v.tool);
    }
  }
  return Array.from(labels);
}

function hitRoundsLabel(source: SourceItem): string | null {
  const rounds = Array.from(
    new Set((source.via ?? []).map((v) => v.round).filter((n) => Number.isFinite(n))),
  ).sort((a, b) => a - b);
  if (rounds.length === 0) {
    return null;
  }
  return `第 ${rounds.join('、')} 轮命中`;
}

export const SourceCard = forwardRef<HTMLElement, SourceCardProps>(function SourceCard(
  { source, isHighlighted },
  ref,
) {
  const titleText = source.title?.trim()
    ? source.title.trim()
    : `无标题笔记 · ${source.post_id}`;
  const dateText = source.published_at?.trim() || '日期未知';
  const metadata = [dateText, ...libraryLabels(source), hitRoundsLabel(source)].filter(Boolean).join(' · ');

  return (
    <article
      ref={ref}
      className={`source-card ${isHighlighted ? 'source-card--highlighted' : ''}`}
      data-source-ref={source.ref}
      aria-label={`资料 ${source.ref}：${titleText}`}
    >
      <header className="source-card-header">
        <span className="source-ref">[{source.ref}]</span>
        <h3 className="source-card-title">{titleText}</h3>
      </header>

      <p className="source-card-meta">{metadata}</p>

      <p className="source-card-excerpt">{source.excerpt}</p>
    </article>
  );
});
