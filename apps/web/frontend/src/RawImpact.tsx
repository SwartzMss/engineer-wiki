import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Clock3,
  FileWarning,
  GitBranch,
  Network,
  RefreshCw,
  Send,
} from 'lucide-react';
import {
  createProductionJob,
  fetchProductionJob,
  fetchRawRevisionImpact,
} from './api';
import type { ProductionJob } from './api';
import {
  buildUpdateJobGoal,
  codeIntelStatusLabel,
  filterImpactPages,
  formatPropagationStep,
  freshnessLabel,
  hasLineDriftWarning,
  lineDriftMeta,
  pageImpactCategory,
  pageStatusLabel,
  pageTone,
  referenceImpactMeta,
} from './raw-impact-helpers';
import type { ImpactPageFilter } from './raw-impact-helpers';
import type { RawImpactPage, RawRevisionImpact, WikiPageFreshness } from './types';

const MAX_SELECTED_PATHS = 500;
const FRESHNESS_ORDER: WikiPageFreshness[] = [
  'fresh',
  'needs_revision_bump',
  'stale_direct',
  'stale_transitive',
  'unknown',
  'untracked',
];

function idempotencyKey(): string {
  const random = globalThis.crypto?.randomUUID?.()
    ?? (Date.now().toString(36) + Math.random().toString(36));
  return 'raw-impact-' + random.replace(/[^A-Za-z0-9]/g, '').slice(0, 48);
}

function shortRevision(value: string | null | undefined): string {
  if (!value) return '未知';
  return value.length > 20 ? value.slice(0, 12) + '…' + value.slice(-6) : value;
}

function sourceStatusLabel(status: string): string {
  return ({
    changed: '引用文件发生变化',
    changed_unreferenced: '来源已更新，引用文件未变',
    unchanged: '未变化',
    unknown: '影响未知',
  } as Record<string, string>)[status] ?? status;
}

function jobStatusLabel(status: string): string {
  return ({
    queued: '排队中',
    claimed: '已领取',
    running: '生产中',
    validating: '核验中',
    freezing: '冻结中',
    cancel_requested: '正在取消',
    delivered: '已交付候选',
    interrupted: '中断待恢复',
    failed: '失败',
    cancelled: '已取消',
  } as Record<string, string>)[status] ?? status;
}

export default function RawImpactAnalysis({ knowledgeBaseId }: { knowledgeBaseId: string }) {
  const [analysis, setAnalysis] = useState<RawRevisionImpact | null>(null);
  const [selectedPaths, setSelectedPaths] = useState<string[]>([]);
  const [pageFilter, setPageFilter] = useState<ImpactPageFilter>('all');
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [jobError, setJobError] = useState<string | null>(null);
  const [job, setJob] = useState<ProductionJob | null>(null);

  const load = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const result = await fetchRawRevisionImpact(knowledgeBaseId, signal);
      if (signal?.aborted) return;
      setAnalysis(result);
      setPageFilter('all');
      setSelectedPaths(result.pages
        .filter(page => page.status === 'affected')
        .slice(0, MAX_SELECTED_PATHS)
        .map(page => page.path));
      setJob(null);
      setJobError(null);
    } catch (failure) {
      if (!signal?.aborted) {
        setError(failure instanceof Error ? failure.message : 'Raw Revision 影响分析失败');
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [knowledgeBaseId]);

  useEffect(() => {
    const controller = new AbortController();
    void load(controller.signal);
    return () => controller.abort();
  }, [load]);

  const selectedCount = selectedPaths.length;
  const pages = analysis?.pages ?? [];
  const filteredPages = useMemo(
    () => filterImpactPages(pages, pageFilter),
    [pages, pageFilter],
  );
  const filterCounts = useMemo(() => ({
    all: pages.length,
    direct: pages.filter(p => {
      const c = pageImpactCategory(p);
      return c === 'direct' || c === 'mixed';
    }).length,
    transitive: pages.filter(p => {
      const c = pageImpactCategory(p);
      return c === 'transitive' || c === 'mixed';
    }).length,
    line_drift: pages.filter(p => hasLineDriftWarning(p)).length,
    unknown: pages.filter(p => pageImpactCategory(p) === 'unknown').length,
  }), [pages]);

  const hasCurrentRevisions = !!analysis && analysis.sources.every(
    source => typeof source.current_revision === 'string' && source.current_revision.length > 0,
  );
  const selectedSet = useMemo(() => new Set(selectedPaths), [selectedPaths]);

  function togglePage(path: string, checked: boolean) {
    if (checked && !selectedPaths.includes(path) && selectedPaths.length >= MAX_SELECTED_PATHS) {
      setJobError('单个 Update Job 最多选择 500 个 Wiki 页面，请分批提交。');
      return;
    }
    setJobError(null);
    setSelectedPaths(current => checked
      ? current.includes(path) ? current : [...current, path]
      : current.filter(item => item !== path));
  }

  async function submitUpdate() {
    if (!analysis || selectedPaths.length === 0) return;
    if (!hasCurrentRevisions) {
      setJobError('至少一个 Raw Source 的当前 Revision 无法读取；请先恢复来源访问并重新分析。');
      return;
    }
    setSubmitting(true);
    setJobError(null);
    try {
      const result = await createProductionJob({
        contract_version: '1',
        idempotency_key: idempotencyKey(),
        knowledge_base_id: knowledgeBaseId,
        operation: 'update',
        expected_base_snapshot_id: analysis.snapshot_id,
        expected_base_release_sequence: analysis.release_sequence,
        expected_raw_revisions: Object.fromEntries(
          analysis.sources.map(source => [source.source_id, source.current_revision as string] as const),
        ),
        request: {
          goal: buildUpdateJobGoal(analysis, selectedPaths),
          selected_paths: selectedPaths,
        },
      });
      setJob(result);
    } catch (failure) {
      setJobError(failure instanceof Error ? failure.message : '创建 Update Job 失败');
    } finally {
      setSubmitting(false);
    }
  }

  async function refreshJob() {
    if (!job) return;
    setJobError(null);
    try {
      setJob(await fetchProductionJob(job.job_id));
    } catch (failure) {
      setJobError(failure instanceof Error ? failure.message : '读取 Update Job 状态失败');
    }
  }

  const transitivePageCount = analysis?.summary.transitive_affected_page_count ?? 0;
  const lineDriftCount = analysis?.summary.line_drift_warning_count ?? 0;
  const diagnostics = analysis?.diagnostics;

  return (
    <main className="workspace-content raw-impact">
      <header className="raw-impact-header">
        <div>
          <p className="workspace-eyebrow">SOURCE / REVISION / CODE INTEL / STALENESS</p>
          <h1>Raw Revision 影响分析</h1>
          <p>比较正式 Wiki 所引用的历史版本与当前本地 Raw Source，叠加代码调用链间接传播、行号漂移与孤儿页诊断；不会自动 fetch 远程仓库。</p>
        </div>
        <button type="button" className="icon-button" onClick={() => void load()} disabled={loading}>
          <RefreshCw size={15} className={loading ? 'spin' : ''} />重新分析
        </button>
      </header>

      {error && <p className="workspace-notice" role="alert">{error}</p>}
      {loading && !analysis ? (
        <p className="workspace-notice" role="status">正在固定当前 Raw Revision 并比较 Evidence…</p>
      ) : analysis && (
        <>
          <section className="raw-impact-summary" aria-label="影响分析摘要">
            <div><span>正式 Release</span><strong>#{analysis.release_sequence}</strong></div>
            <div><span>检查来源</span><strong>{analysis.summary.source_count}</strong></div>
            <div><span>受影响页面</span><strong>{analysis.summary.affected_page_count}</strong></div>
            <div><span>调用链间接影响</span><strong>{transitivePageCount}</strong></div>
            <div><span>行号漂移告警</span><strong>{lineDriftCount}</strong></div>
            <div><span>影响未知</span><strong>{analysis.summary.unknown_page_count}</strong></div>
          </section>

          <section className="raw-impact-sources" aria-labelledby="raw-impact-sources-title">
            <div className="raw-impact-section-heading">
              <div>
                <h2 id="raw-impact-sources-title"><GitBranch size={17} /> Raw Source 版本变化</h2>
                <p>只检查正式 Snapshot 已声明依赖且当前用户拥有 raw.read 权限的来源；Git Revision 来自本地 Clone。</p>
              </div>
              <span className={'raw-impact-status ' + (analysis.status === 'up_to_date' ? 'is-ok' : analysis.status === 'impact_unknown' ? 'is-unknown' : 'is-changed')}>
                {analysis.status === 'up_to_date' ? '当前版本一致' : analysis.status === 'impact_unknown' ? '存在未知影响' : analysis.status === 'no_raw_dependencies' ? '无 Raw 依赖' : '检测到版本变化'}
              </span>
            </div>
            {analysis.sources.length ? (
              <div className="raw-impact-source-list">
                {analysis.sources.map(source => (
                  <article key={source.source_id} className="raw-impact-source">
                    <div className="raw-impact-source-title">
                      <strong>{source.source_id}</strong>
                      <span className={'raw-impact-status ' + (source.status === 'unchanged' ? 'is-ok' : source.status === 'unknown' ? 'is-unknown' : 'is-changed')}>
                        {sourceStatusLabel(source.status)}
                      </span>
                    </div>
                    <dl>
                      <div><dt>Adapter</dt><dd>{source.adapter}</dd></div>
                      <div><dt>历史 Revision</dt><dd>{source.previous_revisions.map(shortRevision).join(', ') || '未记录'}</dd></div>
                      <div><dt>当前 Revision</dt><dd><code>{shortRevision(source.current_revision)}</code></dd></div>
                      <div><dt>变化文件</dt><dd>{source.changed_file_count === null ? '未知' : source.changed_file_count}</dd></div>
                    </dl>
                    {source.message && <p>{source.message}</p>}
                    {source.code_intel && (
                      <div className="raw-impact-code-intel">
                        <div className="raw-impact-code-intel-head">
                          <span><Network size={14} /> 代码图谱传播：{codeIntelStatusLabel(source.code_intel)}</span>
                          {source.code_intel.status === 'analyzed' && (
                            <small>
                              直接符号 {source.code_intel.directly_affected_symbol_count} ·
                              传播调用方 {source.code_intel.propagated_caller_count} ·
                              间接命中文件 {source.code_intel.propagated_file_count}
                            </small>
                          )}
                        </div>
                        {source.code_intel.affected_concepts.length > 0 && (
                          <div className="raw-impact-chip-row">
                            <span className="raw-impact-chip-label">受影响概念：</span>
                            {source.code_intel.affected_concepts.map(concept => (
                              <span key={concept.concept_id} className="raw-impact-chip is-concept">
                                {concept.name}
                              </span>
                            ))}
                          </div>
                        )}
                        {source.code_intel.unindexed_or_unknown_files.length > 0 && (
                          <div className="raw-impact-chip-row">
                            <span className="raw-impact-chip-label">未入图谱变更文件（保守不排除间接影响）：</span>
                            {source.code_intel.unindexed_or_unknown_files.slice(0, 8).map(filePath => (
                              <code key={filePath} className="raw-impact-chip is-unindexed">{filePath}</code>
                            ))}
                            {source.code_intel.unindexed_or_unknown_files.length > 8 && (
                              <small>等 {source.code_intel.unindexed_or_unknown_files.length} 个文件</small>
                            )}
                          </div>
                        )}
                      </div>
                    )}
                  </article>
                ))}
              </div>
            ) : <p className="raw-impact-empty">当前正式 Wiki 没有 Raw Source 依赖。</p>}
          </section>

          <section className="raw-impact-pages" aria-labelledby="raw-impact-pages-title">
            <div className="raw-impact-section-heading">
              <div>
                <h2 id="raw-impact-pages-title"><FileWarning size={17} /> 受影响的 Wiki 页面</h2>
                <p>默认勾选可确认受影响（含代码调用链间接影响）的页面；影响未知的页面需要人工判断后再选择。</p>
              </div>
              <span className="raw-impact-selected">已选 {selectedCount} / {MAX_SELECTED_PATHS} 个页面</span>
            </div>
            {pages.length > 0 && (
              <div className="raw-impact-filters" role="tablist" aria-label="受影响页面筛选">
                {(
                  [
                    ['all', '全部'],
                    ['direct', '直接变化'],
                    ['transitive', '调用链间接影响'],
                    ['line_drift', '行号漂移'],
                    ['unknown', '影响未知'],
                  ] as [ImpactPageFilter, string][]
                ).map(([key, label]) => (
                  <button
                    key={key}
                    type="button"
                    role="tab"
                    aria-selected={pageFilter === key}
                    className={'raw-impact-filter-pill' + (pageFilter === key ? ' is-active' : '')}
                    onClick={() => setPageFilter(key)}
                  >
                    {label} <span>{filterCounts[key]}</span>
                  </button>
                ))}
              </div>
            )}
            {analysis.summary.affected_page_count > MAX_SELECTED_PATHS && (
              <p className="review-form-note">受影响页面超过单个任务的 500 页上限，默认选择前 500 页；其余页面可分批提交。</p>
            )}
            {filteredPages.length ? (
              <div className="raw-impact-page-list">
                {filteredPages.map((page: RawImpactPage) => (
                  <article key={page.path} className="raw-impact-page">
                    <div className="raw-impact-page-top">
                      <label>
                        <input type="checkbox" checked={selectedSet.has(page.path)}
                          onChange={event => togglePage(page.path, event.target.checked)} />
                        <span>
                          <strong>{page.title}</strong>
                          <code>{page.path}</code>
                        </span>
                      </label>
                      <span className={'raw-impact-status ' + pageTone(page)}>
                        {pageStatusLabel(page)}
                      </span>
                    </div>
                    <div className="raw-impact-evidence-list">
                      {page.references.map((reference, index) => {
                        const refMeta = referenceImpactMeta(reference);
                        const driftMeta = lineDriftMeta(reference.line_drift);
                        const propPaths = reference.propagation_paths ?? [];
                        return (
                          <div key={reference.source_id + ':' + reference.previous_revision + ':' + reference.locator + ':' + index}
                            className={'raw-impact-evidence' + (reference.impact_kind === 'transitive_code_intel' ? ' is-transitive' : '')}>
                            <div>
                              <strong>{reference.source_id ?? '未分类来源'}</strong>
                              <code>{reference.locator ?? '缺少 Locator'}</code>
                              {refMeta && (
                                <span className={'raw-impact-badge ' + refMeta.tone}>{refMeta.label}</span>
                              )}
                              {driftMeta && (
                                <span className={'raw-impact-badge ' + driftMeta.tone}>{driftMeta.label}</span>
                              )}
                            </div>
                            {reference.statement_excerpt && (
                              <blockquote>{reference.statement_excerpt}</blockquote>
                            )}
                            <p>{reference.reason}</p>
                            {reference.line_drift?.message && (
                              <p className="raw-impact-drift-note">
                                <AlertTriangle size={13} /> {reference.line_drift.message}
                              </p>
                            )}
                            {propPaths.length > 0 && (
                              <div className="raw-impact-propagation" aria-label="代码调用链传播路径">
                                <span className="raw-impact-propagation-title">
                                  <Network size={13} /> 调用链传播路径
                                </span>
                                <ul>
                                  {propPaths.map((step, stepIdx) => (
                                    <li key={(step.symbol_id ?? step.target_file ?? 'step') + ':' + stepIdx}>
                                      <span>{formatPropagationStep(step)}</span>
                                      {step.call_site_locator && <code>{step.call_site_locator}</code>}
                                    </li>
                                  ))}
                                </ul>
                              </div>
                            )}
                            <small>旧 Revision：{shortRevision(reference.previous_revision)} · 当前：{shortRevision(reference.current_revision)}</small>
                          </div>
                        );
                      })}
                    </div>
                  </article>
                ))}
              </div>
            ) : pages.length > 0 ? (
              <div className="raw-impact-empty">当前筛选条件下没有匹配的页面。</div>
            ) : (
              <div className="raw-impact-empty">
                {analysis.status === 'up_to_date'
                  ? <><CheckCircle2 size={18} />所有可定位的 Evidence 均与当前 Raw Revision 一致。</>
                  : analysis.status === 'no_linked_evidence_changed'
                    ? <><CheckCircle2 size={18} />Raw Source 已更新，但所有可定位的 Evidence 文件内容保持不变。</>
                    : <>没有可定位的受影响页面。请检查来源分类和 Evidence 覆盖情况。</>}
              </div>
            )}
          </section>

          {diagnostics && (
            <section className="raw-impact-diagnostics" aria-labelledby="raw-impact-diagnostics-title">
              <div className="raw-impact-section-heading">
                <div>
                  <h2 id="raw-impact-diagnostics-title"><Activity size={17} /> Wiki 新鲜度与 Staleness 诊断</h2>
                  <p>展示全站页面新鲜度分布、文本引用行号漂移告警与未入索引的孤儿页面。</p>
                </div>
              </div>
              <div className="raw-impact-freshness-grid">
                {FRESHNESS_ORDER.map(key => (
                  <div key={key} className={'raw-impact-freshness-item is-' + key}>
                    <span>{freshnessLabel(key)}</span>
                    <strong>{diagnostics.freshness_counts[key] ?? 0}</strong>
                  </div>
                ))}
              </div>
              {diagnostics.line_drift_warnings.length > 0 && (
                <div className="raw-impact-diag-block">
                  <h3><AlertTriangle size={15} /> 行号漂移告警（{diagnostics.line_drift_warnings.length}）</h3>
                  <ul className="raw-impact-diag-list">
                    {diagnostics.line_drift_warnings.map((item, idx) => (
                      <li key={item.page_path + ':' + item.locator + ':' + idx}>
                        <div>
                          <strong>{item.page_title}</strong>
                          <code>{item.page_path}</code>
                          {item.locator && <code>{item.locator}</code>}
                        </div>
                        {item.message && <p>{item.message}</p>}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
              {diagnostics.orphan_pages.length > 0 && (
                <div className="raw-impact-diag-block">
                  <h3><FileWarning size={15} /> 未入索引孤儿页面（{diagnostics.orphan_pages.length}）</h3>
                  <ul className="raw-impact-diag-list">
                    {diagnostics.orphan_pages.map(item => (
                      <li key={item.path}>
                        <div>
                          <strong>{item.title}</strong>
                          <code>{item.path}</code>
                        </div>
                        <p>{item.reason}</p>
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </section>
          )}

          <section className="raw-impact-action">
            <div>
              <h2>将所选页面提交 Update</h2>
              <p>创建新的持久 Production Job；不会直接修改正式 Wiki。完成后仍需重新核验并进入审核中心。</p>
            </div>
            <button type="button" className="review-action-button is-approve"
              disabled={submitting || selectedCount === 0 || !hasCurrentRevisions || !!job}
              onClick={() => void submitUpdate()}>
              <Send size={16} />{submitting ? '提交中…' : '创建 Update Job'}
            </button>
            {!hasCurrentRevisions && (
              <p className="review-form-note">无法读取全部依赖来源的当前 Revision；为避免使用与分析不一致的 Raw 输入，暂不允许提交。</p>
            )}
          </section>
          {job && (
            <section className="raw-impact-job" role="status">
              <div>
                <strong>Update Job · {job.job_id}</strong>
                <span className="raw-impact-status is-changed">{jobStatusLabel(job.status)}</span>
              </div>
              <p>{job.message ?? '任务已持久化；候选交付后会进入审核中心。'}</p>
              <button type="button" className="review-action-button" onClick={() => void refreshJob()}>
                <RefreshCw size={15} />刷新任务状态
              </button>
              {job.status === 'delivered' && (
                <button type="button" className="review-inline-link"
                  onClick={() => {
                    const url = new URL(window.location.href);
                    url.searchParams.set('tab', 'review');
                    window.location.assign(url.toString());
                  }}>
                  前往审核中心查看新 Candidate
                </button>
              )}
            </section>
          )}
          {jobError && <p className="workspace-notice" role="alert">{jobError}</p>}
          <ul className="raw-impact-limitations">
            {analysis.limitations.map(item => <li key={item}>{item}</li>)}
          </ul>
          <p className="raw-impact-footnote"><Clock3 size={13} />检查时间：{new Date(analysis.checked_at).toLocaleString()}</p>
        </>
      )}
    </main>
  );
}
