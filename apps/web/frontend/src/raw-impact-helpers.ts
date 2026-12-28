import type {
  RawImpactLineDrift,
  RawImpactPage,
  RawImpactReference,
  RawRevisionImpact,
  WikiPageFreshness,
} from './types';

export type ImpactPageFilter = 'all' | 'direct' | 'line_drift' | 'unknown';
export type PageImpactCategory = 'direct' | 'unknown';

const DRIFT_WARNING_STATUSES = new Set<RawImpactLineDrift['status']>([
  'out_of_bounds',
  'drifted',
  'symbol_missing',
  'shifted',
]);

export function isLineDriftWarning(drift: RawImpactLineDrift | null | undefined): boolean {
  return !!drift && DRIFT_WARNING_STATUSES.has(drift.status);
}

export function pageImpactCategory(page: RawImpactPage): PageImpactCategory {
  return page.status === 'affected' ? 'direct' : 'unknown';
}

export function pageStatusLabel(page: RawImpactPage): string {
  return pageImpactCategory(page) === 'direct' ? 'Evidence 文件变化' : '影响未知';
}

export function pageTone(page: RawImpactPage): string {
  return pageImpactCategory(page) === 'direct' ? 'is-affected' : 'is-unknown';
}

export function referenceImpactMeta(
  reference: RawImpactReference,
): { label: string; tone: string } | null {
  if (reference.status === 'affected') {
    return { label: '直接文件变化', tone: 'is-affected' };
  }
  if (reference.status === 'unknown') {
    return { label: '影响未知', tone: 'is-unknown' };
  }
  return null;
}

export function lineDriftMeta(
  drift: RawImpactLineDrift | null | undefined,
): { label: string; tone: string } | null {
  if (!drift) return null;
  if (drift.status === 'out_of_bounds') {
    return { label: '行号越界', tone: 'is-affected' };
  }
  if (drift.status === 'symbol_missing') {
    return { label: '符号缺失', tone: 'is-affected' };
  }
  if (drift.status === 'drifted') {
    const delta = typeof drift.line_delta === 'number'
      ? ` (${drift.line_delta >= 0 ? '+' : ''}${drift.line_delta}行)`
      : '';
    return { label: '符号行号漂移' + delta, tone: 'is-drift' };
  }
  if (drift.status === 'shifted') {
    const delta = typeof drift.line_delta === 'number'
      ? ` (${drift.line_delta >= 0 ? '+' : ''}${drift.line_delta}行)`
      : '';
    return { label: '轻微偏移' + delta, tone: 'is-drift' };
  }
  if (drift.status === 'slice_changed') {
    return { label: '引用行内容变化', tone: 'is-changed' };
  }
  return null;
}

export function hasLineDriftWarning(page: RawImpactPage): boolean {
  return page.references.some(ref => isLineDriftWarning(ref.line_drift));
}

export function filterImpactPages(
  pages: RawImpactPage[],
  filter: ImpactPageFilter,
): RawImpactPage[] {
  if (filter === 'all') return pages;
  return pages.filter(page => {
    const category = pageImpactCategory(page);
    if (filter === 'direct') return category === 'direct';
    if (filter === 'line_drift') return hasLineDriftWarning(page);
    if (filter === 'unknown') return category === 'unknown';
    return true;
  });
}

export function freshnessLabel(key: WikiPageFreshness): string {
  return ({
    fresh: '最新',
    needs_revision_bump: '仅需更新版本号',
    stale_direct: '直接变更过期',
    unknown: '影响未知',
    untracked: '无 Raw 脚注',
  } as Record<WikiPageFreshness, string>)[key] ?? key;
}

export function buildUpdateJobGoal(
  analysis: RawRevisionImpact,
  selectedPaths: string[],
): string {
  const selectedSet = new Set(selectedPaths);
  const selectedPages = analysis.pages.filter(page => selectedSet.has(page.path));
  const driftPages = selectedPages
    .filter(page => hasLineDriftWarning(page))
    .map(page => page.path);

  const lines = [
    '根据 Raw Revision 影响分析更新选定的 Wiki 页面。',
    '以当前正式 Published Head 和当前 Raw Revision Set 为基线，重新核对相关 Evidence。',
    '对影响未知的页面先补充来源核验，不得将未知内容表述为已验证事实。',
    '本次影响分析绑定 Snapshot：' + analysis.snapshot_id,
    '选定页面：' + selectedPaths.join(', '),
  ];
  if (driftPages.length > 0) {
    lines.push('包含行号漂移告警页面（需重新校准精确行号 Locator）：' + driftPages.join(', '));
  }
  return lines.join('\n');
}
