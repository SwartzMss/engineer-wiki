import type {
  RawImpactCodeIntelSummary,
  RawImpactLineDrift,
  RawImpactPage,
  RawImpactPropagationPath,
  RawImpactReference,
  RawRevisionImpact,
  WikiPageFreshness,
} from './types';

export type ImpactPageFilter = 'all' | 'direct' | 'transitive' | 'line_drift' | 'unknown';
export type PageImpactCategory = 'direct' | 'transitive' | 'mixed' | 'unknown';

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
  if (page.status !== 'affected') return 'unknown';
  const direct = page.direct_affected_reference_count
    ?? page.references.filter(ref => ref.status === 'affected' && ref.impact_kind !== 'transitive_code_intel').length;
  const transitive = page.transitive_affected_reference_count
    ?? page.references.filter(ref => ref.status === 'affected' && ref.impact_kind === 'transitive_code_intel').length;
  if (direct > 0 && transitive > 0) return 'mixed';
  if (transitive > 0 && direct === 0) return 'transitive';
  return 'direct';
}

export function pageStatusLabel(page: RawImpactPage): string {
  const category = pageImpactCategory(page);
  if (category === 'transitive') return '调用链间接影响';
  if (category === 'mixed') return '直接 + 间接影响';
  if (category === 'direct') return 'Evidence 文件变化';
  return '影响未知';
}

export function pageTone(page: RawImpactPage): string {
  const category = pageImpactCategory(page);
  if (category === 'transitive') return 'is-transitive';
  if (category === 'mixed') return 'is-mixed';
  if (category === 'direct') return 'is-affected';
  return 'is-unknown';
}

export function referenceImpactMeta(
  reference: RawImpactReference,
): { label: string; tone: string } | null {
  if (reference.status === 'affected') {
    if (reference.impact_kind === 'transitive_code_intel') {
      return { label: '调用链间接影响', tone: 'is-transitive' };
    }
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

export function codeIntelStatusLabel(ci: RawImpactCodeIntelSummary | undefined): string {
  if (!ci) return '未启用';
  return ({
    analyzed: '代码图谱已分析',
    skipped_no_historical_diff: 'Filesystem 无历史树',
    skipped_no_changed_files: '无变更文件',
    skipped: '未执行',
    unavailable: '图谱引擎不可用',
  } as Record<string, string>)[ci.status] ?? ci.status;
}

export function formatPropagationStep(step: RawImpactPropagationPath): string {
  const hops = `${step.distance} 跳`;
  if (step.kind === 'caller') {
    const symbol = step.name || step.symbol_id || '调用方符号';
    return `调用方 ${symbol} · ${hops}`;
  }
  const target = step.target_file || step.import_expr || '变更文件';
  return `导入依赖 ${target} · ${hops}`;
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
    if (filter === 'direct') return category === 'direct' || category === 'mixed';
    if (filter === 'transitive') return category === 'transitive' || category === 'mixed';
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
    stale_transitive: '调用链间接过期',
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
  const transitivePages = selectedPages
    .filter(page => {
      const cat = pageImpactCategory(page);
      return cat === 'transitive' || cat === 'mixed';
    })
    .map(page => page.path);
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
  if (transitivePages.length > 0) {
    lines.push('包含代码调用链间接影响页面（需结合 code_intel 核对上下游行为变化）：' + transitivePages.join(', '));
  }
  if (driftPages.length > 0) {
    lines.push('包含行号漂移告警页面（需重新校准精确行号 Locator）：' + driftPages.join(', '));
  }
  return lines.join('\n');
}
