import { useCallback, useEffect, useMemo, useState } from 'react';
import type { FormEvent } from 'react';
import { Activity, Ban, ClipboardList, Play, RefreshCw } from 'lucide-react';
import {
  ApiError,
  cancelProductionJob,
  createProductionJob,
  fetchProductionJobEvents,
  fetchProductionJobs,
  retryProductionJob,
} from './api';
import type { ProductionJob, ProductionJobEvent } from './api';

const statusLabels: Record<string, string> = {
  queued: '排队中',
  claimed: '已领取',
  starting: '启动中',
  running: '执行中',
  validating: '校验中',
  cancel_requested: '正在取消',
  freezing: '冻结候选',
  completed: '已完成',
  delivered: '候选已交付',
  failed: '执行失败',
  cancelled: '已取消',
  interrupted: '执行中断',
};

const ACTIVE_STATUSES = new Set([
  'queued', 'claimed', 'starting', 'running', 'validating', 'freezing', 'cancel_requested',
]);

function formatTime(value?: string | null): string {
  if (!value) return '—';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function statusClass(status: string): string {
  if (['completed', 'delivered'].includes(status)) return 'production-status is-success';
  if (['failed', 'interrupted'].includes(status)) return 'production-status is-error';
  if (ACTIVE_STATUSES.has(status)) {
    return 'production-status is-active';
  }
  return 'production-status';
}

function operationLabel(operation: string): string {
  if (operation === 'ingest') return 'Ingest';
  if (operation === 'import') return 'Import';
  return 'Update';
}

export default function ProductionWorkspace({
  knowledgeBaseId,
  onOpenInit,
}: {
  knowledgeBaseId: string;
  onOpenInit?: () => void;
}) {
  const [jobs, setJobs] = useState<ProductionJob[]>([]);
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);
  const [events, setEvents] = useState<ProductionJobEvent[]>([]);
  const [operation, setOperation] = useState<'ingest' | 'update'>('update');
  const [goal, setGoal] = useState('');
  const [pathsText, setPathsText] = useState('');
  const [loading, setLoading] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [errorCode, setErrorCode] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const selectedJob = useMemo(
    () => jobs.find(job => job.job_id === selectedJobId) ?? jobs[0] ?? null,
    [jobs, selectedJobId],
  );
  const hasActiveJobs = useMemo(
    () => jobs.some(job => ACTIVE_STATUSES.has(job.status)),
    [jobs],
  );

  const loadJobs = useCallback(async (signal?: AbortSignal): Promise<boolean> => {
    try {
      const result = await fetchProductionJobs(knowledgeBaseId, signal);
      if (signal?.aborted) return false;
      setJobs(result);
      setSelectedJobId(current => current && result.some(job => job.job_id === current)
        ? current : result[0]?.job_id ?? null);
      setLoadError(null);
      return true;
    } catch (cause) {
      if (!signal?.aborted) {
        setLoadError(cause instanceof Error ? cause.message : '无法读取生产任务');
        if (cause instanceof ApiError && (cause.status === 401 || cause.status === 403)) {
          return false;
        }
      }
      return true;
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [knowledgeBaseId]);

  useEffect(() => {
    const controller = new AbortController();
    void loadJobs(controller.signal);
    return () => controller.abort();
  }, [loadJobs]);

  useEffect(() => {
    if (!hasActiveJobs) return;
    const controller = new AbortController();
    let timer: number | undefined;
    const poll = async () => {
      const shouldContinue = await loadJobs(controller.signal);
      if (!controller.signal.aborted && shouldContinue) {
        timer = window.setTimeout(() => void poll(), 4000);
      }
    };
    timer = window.setTimeout(() => void poll(), 4000);
    return () => {
      controller.abort();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [hasActiveJobs, loadJobs]);

  useEffect(() => {
    if (!selectedJob) {
      setEvents([]);
      return;
    }
    const controller = new AbortController();
    let timer: number | undefined;
    const jobId = selectedJob.job_id;
    const active = ACTIVE_STATUSES.has(selectedJob.status);
    const loadEvents = async () => {
      try {
        const result = await fetchProductionJobEvents(jobId, controller.signal);
        if (!controller.signal.aborted) {
          setEvents(result);
          if (active) timer = window.setTimeout(() => void loadEvents(), 4000);
        }
      } catch (cause) {
        if (!controller.signal.aborted) {
          setLoadError(cause instanceof Error ? cause.message : '无法读取任务事件');
          const status = cause instanceof ApiError ? cause.status : undefined;
          if (active && status !== 401 && status !== 403 && status !== 404) {
            timer = window.setTimeout(() => void loadEvents(), 4000);
          }
        }
      }
    };
    void loadEvents();
    return () => {
      controller.abort();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [selectedJob?.job_id, selectedJob?.status]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!goal.trim()) return;
    setSubmitting(true);
    setActionError(null);
    setErrorCode(null);
    setNotice(null);
    try {
      const created = await createProductionJob({
        contract_version: '1',
        idempotency_key: 'web-' + crypto.randomUUID(),
        knowledge_base_id: knowledgeBaseId,
        operation,
        request: {
          goal: goal.trim(),
          selected_paths: pathsText.split('\n').map(path => path.trim()).filter(Boolean),
        },
      });
      setGoal('');
      setPathsText('');
      setSelectedJobId(created.job_id);
      setNotice(created.runner_available === false
        ? '任务已创建并固定输入版本，等待 Production Worker 执行。'
        : '任务已提交，Production Worker 正在处理。');
      await loadJobs();
    } catch (cause) {
      setActionError(cause instanceof Error ? cause.message : '创建生产任务失败');
      setErrorCode(cause instanceof ApiError ? (cause.code ?? null) : null);
    } finally {
      setSubmitting(false);
    }
  }

  async function cancel(job: ProductionJob) {
    setActionError(null);
    setErrorCode(null);
    try {
      await cancelProductionJob(job.job_id);
      setNotice('已提交取消请求。');
      await loadJobs();
    } catch (cause) {
      setActionError(cause instanceof Error ? cause.message : '取消任务失败');
    }
  }

  async function retry(job: ProductionJob) {
    setRetrying(true);
    setActionError(null);
    setErrorCode(null);
    setNotice(null);
    try {
      await retryProductionJob(job.job_id, 'web-retry-' + crypto.randomUUID());
      setNotice('Supervisor 已确认旧进程停止，新的 Attempt 已排队。');
      await loadJobs();
    } catch (cause) {
      setActionError(cause instanceof Error ? cause.message : '安全重试失败');
    } finally {
      setRetrying(false);
    }
  }

  const canCancel = selectedJob && (
    ACTIVE_STATUSES.has(selectedJob.status)
    || selectedJob.status === 'interrupted'
  );
  const displayError = actionError ?? loadError;

  return (
    <main className="production-workspace">
      <header className="production-heading">
        <div>
          <span className="production-eyebrow"><Activity size={14} /> KNOWLEDGE PRODUCTION</span>
          <h1>知识生产</h1>
          <p>提交 Ingest / Update 任务。任务只生成待审核候选，不会直接修改正式 Wiki。</p>
        </div>
        <button className="icon-button" type="button" onClick={() => void loadJobs()} disabled={loading}>
          <RefreshCw size={16} /> 刷新
        </button>
      </header>

      {displayError && (
        <div className="production-notice is-error" role="alert">
          <span>{displayError}</span>
          {errorCode === 'KB_NOT_IMPORTED' && onOpenInit && (
            <button type="button" className="init-wizard-secondary" onClick={onOpenInit} style={{ marginInlineStart: '0.75rem' }}>
              前往初始化知识库
            </button>
          )}
        </div>
      )}
      {notice && <p className="production-notice" role="status">{notice}</p>}

      <div className="production-layout">
        <section className="production-panel production-create">
          <div className="production-panel-heading">
            <h2><Play size={17} /> 新建任务</h2>
            <span>输入目标与可选范围</span>
          </div>
          <form onSubmit={event => void submit(event)}>
            <label htmlFor="production-operation">任务类型</label>
            <select id="production-operation" value={operation}
              onChange={event => setOperation(event.target.value as 'ingest' | 'update')}>
              <option value="update">Update · 更新现有 Wiki</option>
              <option value="ingest">Ingest · 构建知识内容</option>
            </select>
            <label htmlFor="production-goal">任务目标</label>
            <textarea id="production-goal" rows={5} maxLength={4000} required
              placeholder="例如：梳理设备启动流程，补充关键模块职责和调用关系。"
              value={goal} onChange={event => setGoal(event.target.value)} />
            <label htmlFor="production-paths">限定页面路径（可选，每行一个）</label>
            <textarea id="production-paths" rows={4}
              placeholder={'例如：\narchitecture/startup.md\nmodules/power.md'}
              value={pathsText} onChange={event => setPathsText(event.target.value)} />
            <p className="production-help">提交时服务端会固定当前 Published Snapshot、Raw Revision Set 和 Skill 指纹。</p>
            <button className="production-submit" type="submit" disabled={submitting || !goal.trim()}>
              <Play size={15} /> {submitting ? '正在提交…' : '提交生产任务'}
            </button>
          </form>
        </section>

        <section className="production-panel production-queue">
          <div className="production-panel-heading">
            <h2><ClipboardList size={17} /> 任务记录</h2>
            <span>{jobs.length} 项</span>
          </div>
          {loading && jobs.length === 0 ? (
            <p className="production-empty" role="status">正在加载任务…</p>
          ) : jobs.length === 0 ? (
            <p className="production-empty">还没有生产任务。创建任务后，执行状态和事件会显示在这里。</p>
          ) : (
            <ul className="production-job-list">
              {jobs.map(job => (
                <li key={job.job_id}>
                  <button type="button" className="production-job-button"
                    aria-current={selectedJob?.job_id === job.job_id ? 'true' : undefined}
                    onClick={() => setSelectedJobId(job.job_id)}>
                    <span className="production-job-title">
                      <strong>{operationLabel(job.operation)}</strong>
                      <span className={statusClass(job.status)}>{statusLabels[job.status] ?? job.status}</span>
                    </span>
                    <span>{job.request.goal}</span>
                    <small>{formatTime(job.created_at)}</small>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>

      {selectedJob && (
        <section className="production-panel production-detail">
          <div className="production-panel-heading">
            <div>
              <h2>任务详情</h2>
              <span>{selectedJob.job_id}</span>
            </div>
            <div className="production-actions">
              {selectedJob.status === 'interrupted' && !selectedJob.cancel_requested_at && (
                <button type="button" className="production-retry"
                  onClick={() => void retry(selectedJob)}
                  disabled={retrying || selectedJob.active_attempt?.supervisor?.state === 'unregistered'}>
                  <RefreshCw size={15} /> {retrying ? '正在确认进程…' : '安全重试'}
                </button>
              )}
              {canCancel && (
                <button type="button" className="production-cancel"
                  onClick={() => void cancel(selectedJob)} disabled={selectedJob.status === 'cancel_requested'}>
                  <Ban size={15} /> {selectedJob.status === 'interrupted' ? '确认停止并取消' : '取消任务'}
                </button>
              )}
            </div>
          </div>
          <dl className="production-meta">
            <div><dt>状态</dt><dd><span className={statusClass(selectedJob.status)}>{statusLabels[selectedJob.status] ?? selectedJob.status}</span></dd></div>
            <div><dt>正式版本</dt><dd>Release #{selectedJob.base_release_sequence}</dd></div>
            <div><dt>创建时间</dt><dd>{formatTime(selectedJob.created_at)}</dd></div>
            <div><dt>更新时间</dt><dd>{formatTime(selectedJob.updated_at)}</dd></div>
            <div><dt>Attempt</dt><dd>{selectedJob.active_attempt?.attempt_no ?? '—'}</dd></div>
            <div><dt>候选交付</dt><dd>{formatTime(selectedJob.delivered_at)}</dd></div>
          </dl>
          {selectedJob.status === 'interrupted' && (
            <p className="production-supervisor-status" role="status">
              {selectedJob.cancel_requested_at
                ? '取消请求已记录；必须由 Supervisor 确认 Worker / ACP 进程树停止后才能完成取消。'
                : selectedJob.active_attempt?.supervisor?.state === 'unregistered'
                ? '未登记可验证的进程身份；为避免误杀其他进程，系统禁止自动重试。'
                : selectedJob.active_attempt?.supervisor?.state === 'stopped'
                  ? 'Supervisor 已确认本 Attempt 的进程树停止。'
                  : selectedJob.active_attempt?.supervisor?.state === 'partially_stopped'
                    ? '部分进程已确认停止，仍有进程需要核验。'
                    : '旧 Worker / ACP Agent 进程树尚未确认停止；重试时将先核验并按需终止。'}
              {selectedJob.active_attempt?.supervisor && (
                <span>（已登记 {selectedJob.active_attempt.supervisor.registered_processes} 个进程，活动 {selectedJob.active_attempt.supervisor.active_processes} 个）</span>
              )}
            </p>
          )}
          {selectedJob.active_attempt?.error_message && (
            <p className="production-notice is-error">{selectedJob.active_attempt.error_message}</p>
          )}
          <div className="production-events">
            <h3>执行事件</h3>
            {events.length === 0 ? <p className="production-empty">暂无事件记录。</p> : (
              <ol>
                {events.map(item => (
                  <li key={item.cursor}>
                    <time>{formatTime(item.created_at)}</time>
                    <div><strong>{item.event_type}</strong><p>{item.message}</p></div>
                  </li>
                ))}
              </ol>
            )}
          </div>
        </section>
      )}
    </main>
  );
}
