import { useEffect, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import {
  AlertTriangle,
  Check,
  ClipboardCheck,
  FileDiff,
  History,
  RefreshCw,
  ShieldCheck,
  X,
} from 'lucide-react';
import {
  ApiError,
  createProductionJob,
  fetchProductionJob,
  fetchPublishableCandidates,
  fetchReleaseHistory,
  fetchReviewCandidate,
  fetchReviewCandidates,
  publishReviewCandidate,
  submitCandidateReviewDecision,
} from './api';
import PublisherQueue from './PublisherQueue';
import type {
  CandidateDecision,
  ProductionJob,
  ReleaseRecord,
  ReviewCandidateDetail,
  ReviewCandidateSummary,
  ReviewFinding,
  ReviewReport,
} from './api';

type Pane = 'review' | 'history';
type CandidateFilter = 'pending_review' | 'all' | 'approved' | 'changes_requested' | 'rejected' | 'stale';
type Criticality = 'critical' | 'non_critical' | 'unclassified';

function textValue(value: unknown, fallback = '—'): string {
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  return fallback;
}

function shortId(value: string | null | undefined, size = 14): string {
  if (!value) return '—';
  return value.length > size ? value.slice(0, size) + '…' : value;
}

function formatDate(value: string | null | undefined): string {
  if (!value) return '—';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function statusLabel(status: string): string {
  return ({
    pending_review: '待审核',
    approved: '已批准 · 待发布',
    published: '已发布',
    rejected: '已驳回',
    changes_requested: '要求修改',
    stale: '已过期',
    open: '进行中',
    PASS: '通过',
    PARTIAL: '部分通过',
    BLOCKED: '阻断',
    FAIL: '失败',
    UNKNOWN: '未知',
    NOT_RUN: '未执行',
    queued: '排队中',
    claimed: '已领取',
    running: '生产中',
    validating: '核验中',
    freezing: '冻结中',
    delivered: '已交付',
    interrupted: '中断待恢复',
    cancel_requested: '正在取消',
    cancelled: '已取消',
    failed: '失败',
  } as Record<string, string>)[status] ?? status;
}

function operationLabel(operation: string): string {
  return ({ ingest: '首次整理', update: '增量更新', import: '外部导入' } as Record<string, string>)[operation] ?? operation;
}

function decisionLabel(decision: string): string {
  return ({ approve: '批准', reject: '驳回', request_changes: '要求修改' } as Record<string, string>)[decision] ?? decision;
}

function actionLabel(action: string): string {
  return ({ initial_import: '首次导入', publish: '发布', rollback: '回滚' } as Record<string, string>)[action] ?? action;
}

function idempotencyKey(prefix: string): string {
  const random = globalThis.crypto?.randomUUID?.() ?? (Date.now().toString(36) + Math.random().toString(36));
  return prefix + '-' + random.replace(/[^A-Za-z0-9]/g, '').slice(0, 48);
}

function findings(report: ReviewReport | undefined): ReviewFinding[] {
  return Array.isArray(report?.findings) ? report.findings : [];
}

function reportSummary(report: ReviewReport | undefined): string {
  if (!report) return '报告缺失';
  if (typeof report.summary === 'string') return report.summary;
  if (report.summary && typeof report.summary === 'object') {
    const summary = report.summary as Record<string, unknown>;
    return Object.entries(summary).map(([key, value]) => key + '：' + textValue(value)).join(' · ');
  }
  return '未提供摘要';
}

function findingTitle(finding: ReviewFinding): string {
  return textValue(finding.message ?? finding.reason ?? finding.rule ?? finding.code, '未提供说明');
}

function reportTone(status: string | undefined): string {
  if (status === 'PASS') return 'is-pass';
  if (status === 'PARTIAL' || status === 'BLOCKED' || status === 'UNKNOWN' || status === 'NOT_RUN') return 'is-warning';
  if (status === 'FAIL' || status === 'ISSUES') return 'is-fail';
  return 'is-neutral';
}

function ReportCard({
  title,
  report,
  children,
}: {
  title: string;
  report: ReviewReport | undefined;
  children?: ReactNode;
}) {
  const status = report?.status ?? 'MISSING';
  return (
    <section className="review-report-card">
      <header className="review-report-heading">
        <h3>{title}</h3>
        <span className={'review-status ' + reportTone(status)}>{statusLabel(status)}</span>
      </header>
      <p className="review-report-summary">{reportSummary(report)}</p>
      {report?.report_id && <small className="review-report-id">报告 {shortId(report.report_id, 22)}</small>}
      {children}
    </section>
  );
}

export default function ReviewCenter({ knowledgeBaseId }: { knowledgeBaseId: string }) {
  const [pane, setPane] = useState<Pane>('review');
  const [accessMode, setAccessMode] = useState<'checking' | 'review' | 'publisher'>('checking');
  const [filter, setFilter] = useState<CandidateFilter>(() =>
    new URLSearchParams(window.location.search).has('candidate') ? 'all' : 'pending_review',
  );
  const [candidates, setCandidates] = useState<ReviewCandidateSummary[]>([]);
  const [releases, setReleases] = useState<ReleaseRecord[]>([]);
  const [head, setHead] = useState<{
    current_snapshot_id: string;
    current_visibility_manifest_id: string;
    release_sequence: number;
    status: string;
    updated_at: string;
    updated_by?: string;
  } | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(() =>
    new URLSearchParams(window.location.search).get('candidate'),
  );
  const [detail, setDetail] = useState<ReviewCandidateDetail | null>(null);
  const [reworkGoal, setReworkGoal] = useState('');
  const [reworkPaths, setReworkPaths] = useState<string[]>([]);
  const [reworkJob, setReworkJob] = useState<ProductionJob | null>(null);
  const [reworkJobSourceCandidateId, setReworkJobSourceCandidateId] = useState<string | null>(null);
  const [focusPath, setFocusPath] = useState(() => new URLSearchParams(window.location.search).get('path'));
  const [loading, setLoading] = useState(true);
  const [detailLoading, setDetailLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [actionPending, setActionPending] = useState(false);
  const [reason, setReason] = useState('');
  const [criticalities, setCriticalities] = useState<Record<string, Criticality>>({});
  const [waiverReasons, setWaiverReasons] = useState<Record<string, string>>({});
  const [aiAcknowledgements, setAiAcknowledgements] = useState<Record<string, boolean>>({});
  const [selectedDiffPath, setSelectedDiffPath] = useState<string | null>(null);
  const [detailRevision, setDetailRevision] = useState(0);

  async function refresh(signal?: AbortSignal) {
    setLoading(true);
    setError(null);
    try {
      let nextCandidates: ReviewCandidateSummary[];
      try {
        nextCandidates = await fetchReviewCandidates(knowledgeBaseId, signal);
      } catch (candidateError) {
        if (
          candidateError instanceof ApiError
          && (candidateError.status === 403 || candidateError.code === 'PERMISSION_DENIED')
        ) {
          // A 403 on the review list is not sufficient to assume Publisher access:
          // Candidate owners may still be allowed to open a directly linked detail.
          try {
            await fetchPublishableCandidates(knowledgeBaseId, signal);
            if (!signal?.aborted) setAccessMode('publisher');
            return;
          } catch (publishError) {
            if (publishError instanceof DOMException && publishError.name === 'AbortError') return;
            if (
              publishError instanceof ApiError
              && (publishError.status === 403 || publishError.code === 'PERMISSION_DENIED')
            ) {
              if (!signal?.aborted) {
                setAccessMode('review');
                setError(candidateError.message);
              }
              return;
            }
            throw publishError;
          }
        }
        throw candidateError;
      }
      const releaseHistory = await fetchReleaseHistory(knowledgeBaseId, signal);
      if (signal?.aborted) return;
      setAccessMode('review');
      setCandidates(nextCandidates);
      setReleases(releaseHistory.releases);
      setHead(releaseHistory.head);
      setSelectedId(current => current
        ?? nextCandidates.find(item => item.status === 'pending_review')?.candidate_id
        ?? nextCandidates[0]?.candidate_id ?? null);
    } catch (loadError) {
      if (loadError instanceof DOMException && loadError.name === 'AbortError') return;
      if (!signal?.aborted) {
        setAccessMode('review');
        setError(loadError instanceof Error ? loadError.message : '无法加载审核数据');
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    void refresh(controller.signal);
    return () => controller.abort();
  }, [knowledgeBaseId]);

  useEffect(() => {
    if (accessMode !== 'review' || !selectedId) {
      setDetail(null);
      return;
    }
    const controller = new AbortController();
    setDetailLoading(true);
    setDetail(null);
    setActionError(null);
    setReason('');
    setCriticalities({});
    setWaiverReasons({});
    setAiAcknowledgements({});
    setSelectedDiffPath(null);
    void fetchReviewCandidate(selectedId, controller.signal)
      .then(result => {
        if (controller.signal.aborted) return;
        if (result.candidate.knowledge_base_id !== knowledgeBaseId) {
          const url = new URL(window.location.href);
          url.searchParams.delete('candidate');
          url.searchParams.delete('path');
          window.history.replaceState(window.history.state, '', url);
          setSelectedId(null);
          setDetail(null);
          return;
        }
        setDetail(result);
        setCandidates(current => current.some(item => item.candidate_id === result.candidate.candidate_id)
          ? current : [result.candidate, ...current]);
        setSelectedDiffPath(result.diff?.files[0]?.path ?? null);
        const lastChangeRequest = [...result.decisions].reverse()
          .find(item => item.decision === 'request_changes');
        setReworkGoal(lastChangeRequest
          ? [
              '请基于当前正式 Wiki 生成一个全新的 Update Candidate，逐项处理以下审核意见。',
              '不得修改或复用旧 Candidate；新候选必须重新执行 Lint、Source Verification 和 AI Review。',
              '',
              '原 Candidate：' + result.candidate.candidate_id,
              '审核意见：' + lastChangeRequest.reason,
            ].join('\n')
          : '');
        setReworkPaths(result.diff?.files.map(file => file.path) ?? []);
        setReworkJob(null);
        setReworkJobSourceCandidateId(null);
      })
      .catch(loadError => {
        if (loadError instanceof DOMException && loadError.name === 'AbortError') return;
        if (!controller.signal.aborted) {
          setActionError(loadError instanceof Error ? loadError.message : '无法读取候选详情');
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setDetailLoading(false);
      });
    return () => controller.abort();
  }, [selectedId, knowledgeBaseId, detailRevision, accessMode]);

  useEffect(() => {
    if (!reworkJob || reworkJobSourceCandidateId !== selectedId || !reworkJob.runner_available
      || ['delivered', 'failed', 'cancelled', 'interrupted'].includes(reworkJob.status)) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const updated = await fetchProductionJob(reworkJob.job_id);
        if (cancelled) return;
        setReworkJob(updated);
        if (updated.status === 'delivered') {
          const nextCandidates = await fetchReviewCandidates(knowledgeBaseId);
          if (cancelled) return;
          setCandidates(nextCandidates);
          const nextCandidate = nextCandidates.find(item => item.job_id === updated.job_id);
          if (nextCandidate) {
            setNotice('新 Candidate 已交付并进入待审核：' + shortId(nextCandidate.candidate_id, 22));
            setFilter('all');
            setSelectedId(nextCandidate.candidate_id);
            const url = new URL(window.location.href);
            url.searchParams.set('candidate', nextCandidate.candidate_id);
            url.searchParams.delete('path');
            window.history.replaceState(window.history.state, '', url);
            setReworkJob(null);
            setReworkJobSourceCandidateId(null);
            return;
          }
          setActionError('生产任务已交付，但候选列表暂未返回该 Candidate。请刷新审核数据重试。');
          return;
        }
        if (updated.status === 'failed' || updated.status === 'cancelled' || updated.status === 'interrupted') {
          setActionError(updated.active_attempt?.error_message
            ?? '重新生产任务' + statusLabel(updated.status) + '。');
          return;
        }
        timer = setTimeout(poll, 2500);
      } catch (pollError) {
        if (!cancelled) {
          setActionError(pollError instanceof Error ? pollError.message : '读取重新生产任务状态失败');
        }
      }
    };
    timer = setTimeout(poll, 2000);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [reworkJob?.job_id, reworkJob?.runner_available,
    reworkJobSourceCandidateId, selectedId, knowledgeBaseId]);

  useEffect(() => {
    if (!focusPath || !detail) return;
    document.querySelector('.review-finding[data-review-focus="true"]')
      ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }, [focusPath, detail]);

  const visibleCandidates = useMemo(() => candidates.filter(candidate =>
    filter === 'all' || candidate.status === filter,
  ), [candidates, filter]);

  const sourceReport = detail?.reports?.source_verification;
  const aiReport = detail?.reports?.ai_review;
  const lintReport = detail?.reports?.lint;
  const sourceFindings = findings(sourceReport);
  const aiFindings = findings(aiReport);
  const candidate = detail?.candidate;
  const candidateReleases = candidate
    ? releases.filter(item => item.candidate_id === candidate.candidate_id)
    : [];
  const visibilityMode = textValue(detail?.visibility_manifest?.visibility_mode, '');
  const targetScope: 'source_intersection' | 'kb_readers' = visibilityMode === 'source_intersection'
    ? 'source_intersection' : 'kb_readers';
  const approval = [...(detail?.decisions ?? [])].reverse().find(item => item.decision === 'approve' && item.approval_id);
  const baseMatchesHead = !!candidate && !!head
    && head.current_snapshot_id === candidate.base_snapshot_id
    && head.release_sequence === candidate.base_release_sequence;
  const selectedDiff = detail?.diff?.files.find(item => item.path === selectedDiffPath)
    ?? detail?.diff?.files[0] ?? null;

  const approvalBlockers = useMemo(() => {
    if (!detail) return ['候选详情尚未加载'];
    const blockers: string[] = [];
    if (detail.candidate.status !== 'pending_review') blockers.push('候选当前状态不是待审核');
    if (!lintReport || lintReport.status !== 'PASS') blockers.push('确定性 Lint 未通过或报告缺失');
    if (!sourceReport) blockers.push('Source Verification 报告缺失');
    if (sourceReport) {
      if (sourceReport.status === 'FAIL') blockers.push('Source Verification 存在硬失败');
      if (sourceReport.unknown_paths?.length) blockers.push('存在未分类文件，必须先完成分类');
      const unverified = sourceFindings.filter(item => item.status === 'unverified');
      if (unverified.some(item => item.failure_code !== 'REVISION_UNAVAILABLE')) {
        blockers.push('存在不可 Waive 的 Evidence 失败（权限不足、临时错误或未知状态）');
      }
      const missingWaivers = unverified.filter(item => {
        const id = item.finding_id ?? '';
        const criticality = criticalities[id] ?? 'unclassified';
        return criticality !== 'non_critical' || !(waiverReasons[id] ?? '').trim();
      });
      if (missingWaivers.length) blockers.push('每条 REVISION_UNAVAILABLE 必须分类为非关键并填写逐项放行理由');
      if (sourceReport.status === 'BLOCKED' && unverified.length === 0) blockers.push('Source Verification 仍处于 BLOCKED');
      if (sourceFindings.some(item => item.status === 'contradicted')) blockers.push('存在与固定来源内容矛盾的 Evidence');
    }
    if (!aiReport || !['PASS', 'PARTIAL'].includes(aiReport.status ?? '') || aiReport.outcome !== 'PASS') {
      blockers.push('AI Review 未完成或未通过');
    } else {
      const blockingAi = aiFindings.filter(item => item.severity === 'blocker' || item.severity === 'major');
      if (blockingAi.length) blockers.push('AI Review 存在 blocker / major 问题');
      const unacknowledged = aiFindings.filter(item =>
        (item.severity === 'minor' || item.severity === 'info')
        && !(item.finding_id && aiAcknowledgements[item.finding_id]),
      );
      if (unacknowledged.length) blockers.push('AI Review 的 minor / info Finding 必须逐条确认');
    }
    if (visibilityMode === 'quarantined' || !visibilityMode) blockers.push('候选可见性处于隔离或未知状态');
    return blockers;
  }, [detail, lintReport, sourceReport, aiReport, sourceFindings, aiFindings, criticalities, waiverReasons, aiAcknowledgements, visibilityMode]);

  async function decide(decision: CandidateDecision) {
    if (!detail || !candidate || !reason.trim()) {
      setActionError('请填写审核意见或决策理由。');
      return;
    }
    setActionPending(true);
    setActionError(null);
    setNotice(null);
    try {
      const payload = {
        contract_version: '1' as const,
        idempotency_key: idempotencyKey('review'),
        decision,
        reason: reason.trim(),
        ...(decision === 'approve' ? {
          target_visibility_scope: targetScope,
          evidence_classifications: sourceFindings
            .filter(item => item.status === 'unverified' && item.finding_id)
            .map(item => ({
              finding_id: item.finding_id as string,
              criticality: criticalities[item.finding_id as string] ?? 'unclassified',
            })),
          waivers: sourceFindings
            .filter(item => item.status === 'unverified'
              && item.failure_code === 'REVISION_UNAVAILABLE'
              && item.finding_id
              && (criticalities[item.finding_id] ?? 'unclassified') === 'non_critical'
              && (waiverReasons[item.finding_id] ?? '').trim())
            .map(item => ({
              finding_id: item.finding_id as string,
              reason: waiverReasons[item.finding_id as string].trim(),
            })),
          ai_review_acknowledgements: aiFindings
            .filter(item => item.finding_id && aiAcknowledgements[item.finding_id])
            .map(item => item.finding_id as string),
        } : {}),
      };
      const result = await submitCandidateReviewDecision(candidate.candidate_id, payload);
      setNotice('已记录' + decisionLabel(decision) + '决定。决定记录 ' + shortId(result.decision_id, 20));
      setReason('');
      setFilter('all');
      await refresh();
      setDetailRevision(value => value + 1);
    } catch (actionFailure) {
      setActionError(actionFailure instanceof Error ? actionFailure.message : '提交审核决定失败');
    } finally {
      setActionPending(false);
    }
  }

  async function startRework() {
    if (!candidate || candidate.status !== 'changes_requested' || !reworkGoal.trim()) {
      setActionError('请填写新的生产目标。');
      return;
    }
    setActionPending(true);
    setActionError(null);
    setNotice(null);
    try {
      const job = await createProductionJob({
        contract_version: '1',
        idempotency_key: idempotencyKey('rework'),
        knowledge_base_id: knowledgeBaseId,
        operation: 'update',
        request: {
          goal: reworkGoal.trim(),
          selected_paths: reworkPaths,
        },
      });
      setReworkJob(job);
      setReworkJobSourceCandidateId(candidate.candidate_id);
      setNotice(job.message ?? '已创建新的 Update 任务 ' + shortId(job.job_id, 22));
    } catch (actionFailure) {
      setActionError(actionFailure instanceof Error ? actionFailure.message : '创建重新生产任务失败');
    } finally {
      setActionPending(false);
    }
  }

  async function refreshReworkJob() {
    if (!reworkJob) return;
    setActionPending(true);
    setActionError(null);
    try {
      const updated = await fetchProductionJob(reworkJob.job_id);
      setReworkJob(updated);
      if (updated.status === 'delivered') {
        const nextCandidates = await fetchReviewCandidates(knowledgeBaseId);
        setCandidates(nextCandidates);
        const nextCandidate = nextCandidates.find(item => item.job_id === updated.job_id);
        if (nextCandidate) {
          setNotice('新 Candidate 已交付并进入待审核：' + shortId(nextCandidate.candidate_id, 22));
          setFilter('all');
          setSelectedId(nextCandidate.candidate_id);
          setReworkJob(null);
          setReworkJobSourceCandidateId(null);
        } else {
          setActionError('任务已交付，但候选列表暂未返回该 Candidate。');
        }
      }
    } catch (refreshError) {
      setActionError(refreshError instanceof Error ? refreshError.message : '刷新重新生产任务失败');
    } finally {
      setActionPending(false);
    }
  }

  async function publish() {
    if (!detail || !candidate || !approval?.approval_id || !baseMatchesHead || !reason.trim()) {
      setActionError('发布前请确认批准记录、正式基线和发布理由。');
      return;
    }
    setActionPending(true);
    setActionError(null);
    setNotice(null);
    try {
      const result = await publishReviewCandidate(candidate.candidate_id, {
        contract_version: '1',
        idempotency_key: idempotencyKey('publish'),
        approval_id: approval.approval_id,
        expected_current_snapshot_id: candidate.base_snapshot_id,
        expected_current_release_sequence: candidate.base_release_sequence,
        reason: reason.trim(),
      });
      setNotice('发布成功，Release #' + result.release.sequence + '。');
      setReason('');
      await refresh();
      setDetailRevision(value => value + 1);
      setPane('history');
    } catch (actionFailure) {
      setActionError(actionFailure instanceof Error ? actionFailure.message : '发布失败');
    } finally {
      setActionPending(false);
    }
  }

  function openCandidate(candidateId: string) {
    const url = new URL(window.location.href);
    url.searchParams.set('tab', 'review');
    url.searchParams.set('candidate', candidateId);
    url.searchParams.delete('path');
    window.history.replaceState(window.history.state, '', url);
    setSelectedId(candidateId);
    setFocusPath(null);
    setFilter('all');
    setPane('review');
  }

  function renderFinding(finding: ReviewFinding, index: number, kind: 'lint' | 'source' | 'ai') {
    const id = finding.finding_id ?? kind + '-' + index;
    const path = textValue(finding.path, '未关联页面');
    const status = textValue(finding.status ?? finding.severity, '未分类');
    return (
      <li className="review-finding" key={id} data-status={status.toLowerCase()}
        data-review-focus={kind === 'source' && focusPath && finding.path === focusPath ? 'true' : undefined}>
        <div className="review-finding-main">
          <strong>{path}</strong>
          <span className="review-finding-state">{statusLabel(status)}</span>
        </div>
        <p>{findingTitle(finding)}</p>
        {kind === 'source' && finding.statement_excerpt && (
          <blockquote className="review-evidence-statement">
            <strong>对应 Wiki 陈述{finding.footnote_id ? ' · 脚注 ' + finding.footnote_id : ''}</strong>
            <p>{finding.statement_excerpt}</p>
          </blockquote>
        )}
        {kind === 'source' && (
          <dl className="review-evidence-meta">
            <div><dt>Source</dt><dd>{textValue(finding.source_id)}</dd></div>
            <div><dt>Revision</dt><dd><code>{shortId(textValue(finding.revision, ''), 22)}</code></dd></div>
            <div><dt>Locator</dt><dd>{textValue(finding.locator)}</dd></div>
            <div><dt>失败类型</dt><dd>{textValue(finding.failure_code)}</dd></div>
          </dl>
        )}
        {kind === 'source' && finding.status === 'unverified' && candidate?.status === 'pending_review' && finding.finding_id && (
          <div className="review-evidence-controls">
            <label>
              Evidence 关键性
              <select
                value={criticalities[finding.finding_id] ?? 'unclassified'}
                onChange={event => setCriticalities(current => ({
                  ...current, [finding.finding_id as string]: event.target.value as Criticality,
                }))}
              >
                <option value="unclassified">未分类（默认阻断）</option>
                <option value="critical">关键</option>
                <option value="non_critical">非关键</option>
              </select>
            </label>
            {finding.failure_code === 'REVISION_UNAVAILABLE'
              && (criticalities[finding.finding_id] ?? 'unclassified') === 'non_critical' && (
              <label className="review-waiver-reason">
                非关键 Evidence 放行理由
                <textarea
                  rows={2}
                  value={waiverReasons[finding.finding_id] ?? ''}
                  onChange={event => setWaiverReasons(current => ({
                    ...current, [finding.finding_id as string]: event.target.value,
                  }))}
                  placeholder="说明为何该历史 Revision 不可恢复仍可接受"
                />
              </label>
            )}
            {finding.failure_code !== 'REVISION_UNAVAILABLE' && (
              <small className="review-blocked-note">此类失败不可通过 Waiver 放行，必须修复来源访问或重新核验。</small>
            )}
          </div>
        )}
        {kind === 'ai' && (finding.severity === 'minor' || finding.severity === 'info') && candidate?.status === 'pending_review' && finding.finding_id && (
          <label className="review-ai-ack">
            <input
              type="checkbox"
              checked={!!aiAcknowledgements[finding.finding_id]}
              onChange={event => setAiAcknowledgements(current => ({
                ...current, [finding.finding_id as string]: event.target.checked,
              }))}
            />
            我已阅读并确认此项
          </label>
        )}
        {kind === 'ai' && (finding.severity === 'blocker' || finding.severity === 'major') && (
          <small className="review-blocked-note">阻断批准：需要修改候选并重新运行审核。</small>
        )}
      </li>
    );
  }

  const operation = candidate ? operationLabel(candidate.operation) : '';
  const canReview = candidate?.status === 'pending_review';
  const canPublish = candidate?.status === 'approved' && !!approval?.approval_id && baseMatchesHead;

  if (accessMode === 'publisher') {
    return <PublisherQueue knowledgeBaseId={knowledgeBaseId} />;
  }

  return (
    <main className="workspace-content review-center" aria-labelledby="review-center-title">
      <header className="workspace-panel-heading review-center-heading">
        <div>
          <h1 id="review-center-title">知识审核中心</h1>
          <p>审核不可变候选版本，核验报告、Evidence 与发布目标；所有决定保留在版本历史中。</p>
        </div>
        <button className="icon-button" type="button" onClick={() => void refresh()} disabled={loading}
          title="刷新审核数据" aria-label="刷新审核数据">
          <RefreshCw size={16} className={loading ? 'spin' : ''} />
        </button>
      </header>

      <div className="review-center-tabs" role="tablist" aria-label="审核中心视图">
        <button type="button" role="tab" aria-selected={pane === 'review'} onClick={() => setPane('review')}>
          <ClipboardCheck size={16} aria-hidden="true" /> 候选审核
        </button>
        <button type="button" role="tab" aria-selected={pane === 'history'} onClick={() => setPane('history')}>
          <History size={16} aria-hidden="true" /> 发布历史 <span>{releases.length}</span>
        </button>
      </div>

      {error && <p className="workspace-notice" role="alert">{error}</p>}
      {notice && <p className="review-notice" role="status"><Check size={16} />{notice}</p>}
      {actionError && <p className="workspace-notice" role="alert">{actionError}</p>}

      {pane === 'history' ? (
        <section className="review-history" aria-labelledby="review-history-title">
          <div className="review-section-heading">
            <div>
              <h2 id="review-history-title">发布记录</h2>
              <p>Release 是追加式事件；回滚也会生成新的序号，不覆盖历史。</p>
            </div>
            {head && <span className="review-head-pill">当前版本 · #{head.release_sequence}</span>}
          </div>
          {loading ? <p className="workspace-notice" role="status">正在加载发布历史…</p> : releases.length ? (
            <ol className="review-release-list">
              {releases.map(release => (
                <li key={release.release_id} className="review-release-item">
                  <span className="review-release-sequence">#{release.sequence}</span>
                  <div className="review-release-content">
                    <div className="review-release-title">
                      <strong>{actionLabel(release.action)}</strong>
                      <time dateTime={release.created_at}>{formatDate(release.created_at)}</time>
                    </div>
                    <p>{release.reason}</p>
                    <dl className="review-release-meta">
                      <div><dt>发布人</dt><dd>{shortId(release.actor_principal_id, 18)}</dd></div>
                      <div><dt>Snapshot</dt><dd><code>{shortId(release.to_snapshot_id, 24)}</code></dd></div>
                      {release.approval_id && <div><dt>Approval</dt><dd><code>{shortId(release.approval_id, 20)}</code></dd></div>}
                      {release.candidate_id && <div><dt>Candidate</dt><dd><button type="button" className="review-inline-link"
                        onClick={() => openCandidate(release.candidate_id as string)}>{shortId(release.candidate_id, 20)} · 查看审核记录</button></dd></div>}
                    </dl>
                  </div>
                </li>
              ))}
            </ol>
          ) : <p className="review-empty">暂无发布记录。</p>}
        </section>
      ) : (
        <div className="review-layout">
          <aside className="review-queue" aria-label="候选列表">
            <div className="review-queue-heading">
              <h2>候选列表</h2>
              <select aria-label="候选状态筛选" value={filter} onChange={event => setFilter(event.target.value as CandidateFilter)}>
                <option value="pending_review">待审核</option>
                <option value="all">全部状态</option>
                <option value="approved">已批准</option>
                <option value="changes_requested">要求修改</option>
                <option value="rejected">已驳回</option>
                <option value="stale">已过期</option>
              </select>
            </div>
            {loading ? <p className="review-empty">正在加载候选…</p> : visibleCandidates.length ? (
              <ul className="review-candidate-list">
                {visibleCandidates.map(item => (
                  <li key={item.candidate_id}>
                    <button type="button" className="review-candidate-button"
                      aria-current={selectedId === item.candidate_id ? 'true' : undefined}
                      onClick={() => openCandidate(item.candidate_id)}>
                      <span className={'review-status ' + reportTone(item.status === 'pending_review' ? 'PARTIAL' : item.status === 'approved' ? 'PASS' : item.status === 'rejected' ? 'FAIL' : 'UNKNOWN')}>
                        {statusLabel(item.status)}
                      </span>
                      <strong>{operationLabel(item.operation)} · {shortId(item.candidate_id, 20)}</strong>
                      <small>基线 Release #{item.base_release_sequence}</small>
                      <time dateTime={item.created_at}>{formatDate(item.created_at)}</time>
                    </button>
                  </li>
                ))}
              </ul>
            ) : <p className="review-empty">{filter === 'pending_review' ? '当前没有待审核候选。' : '没有符合筛选条件的候选。'}</p>}
          </aside>

          <section className="review-detail" aria-label="候选审核详情">
            {detailLoading ? <p className="workspace-notice" role="status">正在读取候选、Diff 和核验报告…</p>
              : !detail || !candidate ? <div className="review-empty review-detail-empty">
                <ShieldCheck size={30} />
                <strong>选择一个候选开始审核</strong>
                <p>候选详情会展示版本差异、质量报告、Evidence 核验和历史决定。</p>
              </div> : (
              <>
                <header className="review-detail-heading">
                  <div>
                    <span className={'review-status ' + reportTone(candidate.status === 'pending_review' ? 'PARTIAL' : candidate.status === 'approved' ? 'PASS' : 'UNKNOWN')}>
                      {statusLabel(candidate.status)}
                    </span>
                    <h2>{operation} Candidate</h2>
                    <p>{candidate.candidate_id}</p>
                  </div>
                  <div className="review-detail-actions">
                    <button className="icon-button" type="button" onClick={() => setDetailRevision(value => value + 1)}
                      title="重新读取候选" aria-label="重新读取候选">
                      <RefreshCw size={16} />
                    </button>
                  </div>
                </header>

                <div className="review-version-grid">
                  <div><span>基线 Snapshot</span><code>{shortId(candidate.base_snapshot_id, 26)}</code></div>
                  <div><span>候选 Snapshot</span><code>{shortId(candidate.candidate_snapshot_id, 26)}</code></div>
                  <div><span>基线 Release</span><strong>#{candidate.base_release_sequence}</strong></div>
                  <div><span>Production Job</span><code>{shortId(candidate.job_id, 24)}</code></div>
                  <div><span>发布目标</span><strong>{visibilityMode === 'source_intersection' ? '具备全部 Raw 权限的读者' : visibilityMode === 'kb_readers' ? '全部知识库读者' : '隔离 / 未知'}</strong></div>
                </div>

                <section className="review-section" aria-labelledby="review-diff-title">
                  <div className="review-section-heading">
                    <div><h3 id="review-diff-title"><FileDiff size={17} /> 候选 Diff</h3>
                      <p>对比固定基线与候选 Snapshot；非 Markdown 或超限文件会明确标记无法展示。</p></div>
                    {detail.diff && <span className="review-diff-counts">新增 {detail.diff.summary.added} · 修改 {detail.diff.summary.modified} · 删除 {detail.diff.summary.deleted}</span>}
                  </div>
                  {detail.diff?.files.length ? (
                    <div className="review-diff-layout">
                      <nav className="review-diff-files" aria-label="变更文件">
                        {detail.diff.files.map(file => (
                          <button type="button" key={file.path}
                            aria-current={selectedDiff?.path === file.path ? 'true' : undefined}
                            onClick={() => setSelectedDiffPath(file.path)}>
                            <span data-change={file.change_type}>{file.change_type === 'added' ? '+' : file.change_type === 'deleted' ? '−' : '~'}</span>
                            <code>{file.path}</code>
                          </button>
                        ))}
                        {detail.diff.truncated && <small>文件列表或文本 Diff 达到展示上限。</small>}
                      </nav>
                      <div className="review-diff-content">
                        {selectedDiff?.diff ? <pre>{selectedDiff.diff}</pre>
                          : <p>{selectedDiff?.diff_unavailable_reason ?? '该文件没有可展示的文本 Diff。'}</p>}
                      </div>
                    </div>
                  ) : <p className="review-empty">基线与候选没有文件差异，或 Diff 不可用。</p>}
                </section>

                {focusPath && (
                  <p className="review-focus-trace" role="status">
                    Reader 追溯路径：<code>{focusPath}</code>。对应的 Source Verification Finding 已高亮。
                  </p>
                )}

                <section className="review-section" aria-labelledby="review-reports-title">
                  <div className="review-section-heading">
                    <div><h3 id="review-reports-title"><ShieldCheck size={17} /> 质量与证据报告</h3>
                      <p>Lint、来源核验和 AI Review 是不同检查，不能互相替代。</p></div>
                  </div>
                  <div className="review-report-grid">
                    <ReportCard title="确定性 Lint" report={lintReport}>
                      {!!findings(lintReport).length && <ul className="review-findings">
                        {findings(lintReport).map((item, index) => renderFinding(item, index, 'lint'))}
                      </ul>}
                      {!!lintReport?.limitations?.length && <ul className="review-limitations">
                        {lintReport.limitations.map((item, index) => <li key={index}>{item}</li>)}
                      </ul>}
                    </ReportCard>
                    <ReportCard title="Source Verification · Evidence" report={sourceReport}>
                      {sourceReport?.coverage && <div className="review-coverage">
                        <span>总计 <strong>{sourceReport.coverage.total ?? 0}</strong></span>
                        <span>已核验 <strong>{sourceReport.coverage.verified ?? 0}</strong></span>
                        <span>未核验 <strong>{sourceReport.coverage.unverified ?? 0}</strong></span>
                        <span>矛盾 <strong>{sourceReport.coverage.contradicted ?? 0}</strong></span>
                      </div>}
                      {!!sourceFindings.length && <ul className="review-findings">
                        {sourceFindings.map((item, index) => renderFinding(item, index, 'source'))}
                      </ul>}
                      {!sourceFindings.length && <p className="review-empty">报告未发现需要逐条展示的 Evidence Finding。</p>}
                    </ReportCard>
                    <ReportCard title="独立 AI Review" report={aiReport}>
                      {aiReport?.outcome && <p className="review-report-outcome">复核结论：{statusLabel(aiReport.outcome)}</p>}
                      {!!aiFindings.length && <ul className="review-findings">
                        {aiFindings.map((item, index) => renderFinding(item, index, 'ai'))}
                      </ul>}
                      {!aiFindings.length && <p className="review-empty">没有 AI Review Finding。</p>}
                    </ReportCard>
                    <ReportCard title="Agent Runtime" report={detail.reports.agent_runtime}>
                      <p>Skill 加载状态：{textValue(detail.reports.agent_runtime?.agent_load_state, '未知')}</p>
                    </ReportCard>
                  </div>
                </section>

                <section className="review-section review-visibility-section" aria-labelledby="review-visibility-title">
                  <div className="review-section-heading">
                    <div><h3 id="review-visibility-title">依赖与可见性边界</h3>
                      <p>批准不会自动扩大 Raw Source 的访问范围。</p></div>
                  </div>
                  <dl className="review-release-meta">
                    <div><dt>Visibility Manifest</dt><dd><code>{shortId(candidate.visibility_manifest_id, 26)}</code></dd></div>
                    <div><dt>Dependency Manifest</dt><dd><code>{shortId(candidate.dependency_manifest_id, 26)}</code></dd></div>
                    <div><dt>Raw Source IDs</dt><dd>{Array.isArray(detail.dependency_manifest.raw_source_ids)
                      ? (detail.dependency_manifest.raw_source_ids as unknown[]).map(item => textValue(item)).join('、') || '无'
                      : '未提供'}</dd></div>
                    <div><dt>目标读者范围</dt><dd>{textValue(detail.visibility_manifest.target_scope, targetScope)}</dd></div>
                  </dl>
                </section>

                <section className="review-section review-decision-history" aria-labelledby="review-decisions-title">
                  <div className="review-section-heading">
                    <div><h3 id="review-decisions-title"><History size={17} /> 审核历史</h3>
                      <p>每条决定绑定本 Candidate 的版本和报告集合，旧意见不会被新候选覆盖。</p></div>
                  </div>
                  {detail.decisions.length ? <ol className="review-decision-list">
                    {detail.decisions.map(item => (
                      <li key={item.decision_id}>
                        <div><strong>{decisionLabel(item.decision)}</strong><time dateTime={item.created_at}>{formatDate(item.created_at)}</time></div>
                        <p>{item.reason}</p>
                        <small>审核人 {item.principal_id} · 决定 {shortId(item.decision_id, 20)}
                          {item.approval_id ? ' · Approval ' + shortId(item.approval_id, 20) : ''}
                          {item.target_visibility_scope ? ' · 目标范围 ' + item.target_visibility_scope : ''}</small>
                        <div className="review-decision-report-bindings">
                          {Object.entries(item.report_summary ?? {}).map(([reportType, value]) => {
                            const report = value && typeof value === 'object'
                              ? value as Record<string, unknown> : {};
                            return <span key={reportType}>
                              {reportType} · {statusLabel(textValue(report.status))} · {shortId(textValue(report.report_id, ''), 18)}
                            </span>;
                          })}
                        </div>
                        {item.evidence_classifications.length > 0 && (
                          <small>Evidence 分类：{item.evidence_classifications.map(value =>
                            value.criticality + ' (' + shortId(value.finding_id, 18) + ')',
                          ).join('、')}</small>
                        )}
                        {item.ai_review_acknowledgements.length > 0 && (
                          <small>AI Review 已逐项确认：{item.ai_review_acknowledgements.map(value =>
                            shortId(value, 20),
                          ).join('、')}</small>
                        )}
                        {item.waivers.length > 0 && <ul className="review-waiver-history">
                          {item.waivers.map(waiver => <li key={waiver.finding_id}>
                            Waiver · {waiver.source_id} / {waiver.revision}：{waiver.reason}
                          </li>)}
                        </ul>}
                      </li>
                    ))}
                  </ol> : <p className="review-empty">该候选尚无审核决定。</p>}
                </section>

                {canReview && (
                  <section className="review-decision-form" aria-labelledby="review-decision-form-title">
                    <div className="review-section-heading">
                      <div><h3 id="review-decision-form-title">提交审核决定</h3>
                        <p>要求修改会保留当前候选及意见；修改后的新候选必须重新核验和审核。</p></div>
                    </div>
                    {approvalBlockers.length > 0 && (
                      <div className="review-approval-blockers" role="status">
                        <strong><AlertTriangle size={16} /> 当前批准门禁</strong>
                        <ul>{approvalBlockers.map(item => <li key={item}>{item}</li>)}</ul>
                      </div>
                    )}
                    <label className="review-reason-label">
                      审核意见 / 决策理由
                      <textarea rows={3} value={reason} onChange={event => setReason(event.target.value)}
                        placeholder="说明审核结论、发现的问题或批准依据。该理由会写入不可变审核记录。" />
                    </label>
                    <div className="review-decision-actions">
                      <button type="button" className="review-action-button is-request"
                        disabled={actionPending || !reason.trim()} onClick={() => void decide('request_changes')}>
                        <AlertTriangle size={16} /> 要求修改
                      </button>
                      <button type="button" className="review-action-button is-reject"
                        disabled={actionPending || !reason.trim()} onClick={() => void decide('reject')}>
                        <X size={16} /> 驳回
                      </button>
                      <button type="button" className="review-action-button is-approve"
                        disabled={actionPending || !reason.trim() || approvalBlockers.length > 0}
                        onClick={() => void decide('approve')}>
                        <Check size={16} /> {actionPending ? '提交中…' : '批准'}
                      </button>
                    </div>
                    <p className="review-form-note">服务端会在提交时重新核验候选绑定、报告完整性、当前 Raw 授权和发布范围；前端展示不替代后端门禁。</p>
                  </section>
                )}

                {!!candidateReleases.length && (
                  <section className="review-section review-candidate-releases" aria-labelledby="review-candidate-releases-title">
                    <div className="review-section-heading">
                      <div>
                        <h3 id="review-candidate-releases-title"><History size={17} /> 关联发布记录</h3>
                        <p>以下 Release 事件明确引用当前 Candidate；回滚事件仍保留在全量发布历史中。</p>
                      </div>
                    </div>
                    <ol className="review-release-list">
                      {candidateReleases.map(release => (
                        <li key={release.release_id} className="review-release-item">
                          <span className="review-release-sequence">#{release.sequence}</span>
                          <div className="review-release-content">
                            <div className="review-release-title">
                              <strong>{actionLabel(release.action)}</strong>
                              <time dateTime={release.created_at}>{formatDate(release.created_at)}</time>
                            </div>
                            <p>{release.reason}</p>
                            <dl className="review-release-meta">
                              <div><dt>发布人</dt><dd>{shortId(release.actor_principal_id, 18)}</dd></div>
                              <div><dt>Snapshot</dt><dd><code>{shortId(release.to_snapshot_id, 24)}</code></dd></div>
                              {release.approval_id && <div><dt>Approval</dt><dd><code>{shortId(release.approval_id, 20)}</code></dd></div>}
                            </dl>
                          </div>
                        </li>
                      ))}
                    </ol>
                  </section>
                )}

                {candidate.status === 'changes_requested' && (
                  <section className="review-decision-form review-rework-form" aria-labelledby="review-rework-title">
                    <div className="review-section-heading">
                      <div>
                        <h3 id="review-rework-title">根据审核意见重新生产</h3>
                        <p>创建新的 Update Job，以当前正式 Head 为基线；原 Candidate 和审核意见保持不变。</p>
                      </div>
                      <span className="review-status is-warning">新候选重新核验</span>
                    </div>
                    {detail.decisions.filter(item => item.decision === 'request_changes').slice(-1).map(item => (
                      <blockquote className="review-rework-reason" key={item.decision_id}>
                        <strong>上次审核意见 · {item.principal_id}</strong>
                        <p>{item.reason}</p>
                      </blockquote>
                    ))}
                    <label className="review-reason-label">
                      新一轮生产目标
                      <textarea rows={5} value={reworkGoal} onChange={event => setReworkGoal(event.target.value)}
                        placeholder="说明如何根据审核意见修订 Wiki。旧候选不会被覆盖。" />
                    </label>
                    {!!detail.diff?.files.length && (
                      <fieldset className="review-rework-paths">
                        <legend>本轮需要处理的文件（默认选择旧候选涉及的文件；不选表示交由 Skill 全库判断）</legend>
                        {detail.diff.files.map(file => (
                          <label key={file.path}>
                            <input type="checkbox" checked={reworkPaths.includes(file.path)}
                              onChange={event => setReworkPaths(current => event.target.checked
                                ? [...current, file.path] : current.filter(path => path !== file.path))} />
                            <code>{file.path}</code>
                            <span>{file.change_type}</span>
                          </label>
                        ))}
                      </fieldset>
                    )}
                    <button type="button" className="review-action-button is-approve"
                      disabled={actionPending || !reworkGoal.trim()
                        || (!!reworkJob && !['failed', 'cancelled'].includes(reworkJob.status))}
                      onClick={() => void startRework()}>
                      <RefreshCw size={16} /> {actionPending ? '创建中…' : '创建新的 Update Job'}
                    </button>
                    {reworkJob && reworkJobSourceCandidateId === candidate.candidate_id && (
                      <div className="review-rework-job" role="status">
                        <div>
                          <strong>生产任务 · {shortId(reworkJob.job_id, 24)}</strong>
                          <span className={'review-status ' + reportTone(reworkJob.status === 'delivered' ? 'PASS' : reworkJob.status === 'failed' ? 'FAIL' : 'PARTIAL')}>
                            {statusLabel(reworkJob.status)}
                          </span>
                        </div>
                        <p>{reworkJob.message ?? (reworkJob.runner_available
                          ? 'Worker 正在处理新候选。完成后会自动进入待审核列表。'
                          : '任务已排队，但当前没有在线 Production Worker。')}</p>
                        {reworkJob.runner_available === false && (
                          <p className="review-form-note">启动 Production Worker 后，点击刷新任务状态即可继续。</p>
                        )}
                        <button type="button" className="review-action-button"
                          disabled={actionPending} onClick={() => void refreshReworkJob()}>
                          <RefreshCw size={15} /> 刷新任务状态
                        </button>
                      </div>
                    )}
                  </section>
                )}

                {candidate.status === 'approved' && (
                  <section className="review-decision-form review-publish-form" aria-labelledby="review-publish-title">
                    <div className="review-section-heading">
                      <div><h3 id="review-publish-title">发布候选</h3>
                        <p>批准和发布是两个独立操作；发布方需要额外的 kb.publish 权限。</p></div>
                      <span className="review-status is-pass">已批准</span>
                    </div>
                    {!baseMatchesHead && <p className="review-blocked-note">正式 Head 已变化。该候选的基线不再是当前版本，不能发布；需要基于当前 Head 重新生产并审核。</p>}
                    <label className="review-reason-label">
                      发布理由
                      <textarea rows={2} value={reason} onChange={event => setReason(event.target.value)}
                        placeholder="说明本次发布的原因。" />
                    </label>
                    <button type="button" className="review-action-button is-approve"
                      disabled={actionPending || !reason.trim() || !canPublish}
                      onClick={() => void publish()}>
                      <Check size={16} /> {actionPending ? '发布中…' : '发布到正式 Wiki'}
                    </button>
                  </section>
                )}
              </>
            )}
          </section>
        </div>
      )}
    </main>
  );
}
