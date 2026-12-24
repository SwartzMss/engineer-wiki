import { useEffect, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import {
  ArrowUp,
  ArrowUpRight,
  Check,
  ChevronDown,
  Copy,
  FileCode2,
  LoaderCircle,
  RefreshCw,
  SearchCode,
  ShieldCheck,
} from 'lucide-react';
import {
  ApiError,
  cancelDeepQueryRun,
  createDeepQueryRun,
  fetchDeepQueryEvents,
  fetchDeepQueryEvidencePreview,
  fetchDeepQueryRun,
  fetchDeepQuerySession,
  fetchDeepQueryStatus,
} from './api';
import type {
  DeepQueryCitation,
  DeepQueryEvent,
  DeepQueryEvidencePreview,
  DeepQueryResult,
  DeepQueryRun,
  DeepQuerySession,
  DeepQuerySessionSummary,
  DeepQueryStatus,
  QueryOutcome,
} from './api';
import type { ConversationPanelProps } from './ConversationWorkspace';
import { SafeMarkdown } from './SafeMarkdown';

const terminalStatuses = new Set<DeepQueryRun['execution_status']>([
  'completed', 'failed', 'cancelled', 'interrupted',
]);

const statusLabels: Record<DeepQueryRun['execution_status'], string> = {
  queued: '等待 Worker 接管',
  starting: '准备调查视图',
  running: '正在调查 Raw Source',
  cancel_requested: '正在取消',
  completed: '调查完成',
  failed: '调查失败',
  cancelled: '已取消',
  interrupted: '执行中断',
};

const outcomeLabels: Record<QueryOutcome, string> = {
  PASS: '证据充分',
  PARTIAL: '部分结论',
  BLOCKED: '调查受阻',
  FAIL: '调查失败',
};

function formatBytes(bytes: number): string {
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KB';
  return (bytes / (1024 * 1024)).toFixed(1) + ' MB';
}

function rawSourceRefLabel(source: DeepQueryResult['raw_sources'][number]): string {
  if (source.adapter !== 'git') return 'Filesystem';
  switch (source.ref_resolution) {
    case 'local_head':
      return source.requested_ref ? '本地 HEAD (' + source.requested_ref + ')' : '本地 HEAD（未指定 ref）';
    case 'local_branch':
      return '本地分支 ' + (source.requested_ref ?? '');
    case 'local_tag':
      return '本地标签 ' + (source.requested_ref ?? '');
    case 'sha':
      return '指定 Commit SHA';
    default:
      return source.requested_ref ? '本地 Git Ref ' + source.requested_ref : 'Git Revision';
  }
}

function citationLocator(citation: DeepQueryCitation): string {
  const range = citation.locator
    ? '#' + citation.locator
    : citation.line_start === null
      ? ''
      : '#L' + citation.line_start + '-L' + citation.line_end;
  return citation.source_id + '@' + citation.revision + ':' + citation.path + range;
}

function EvidenceItem({ citation, index, runId }: {
  citation: DeepQueryCitation;
  index: number;
  runId: string;
}) {
  const [copied, setCopied] = useState(false);
  const [preview, setPreview] = useState<DeepQueryEvidencePreview | null>(null);
  const [previewOpen, setPreviewOpen] = useState(false);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);

  async function togglePreview() {
    if (previewOpen) {
      setPreviewOpen(false);
      return;
    }
    if (preview) {
      setPreviewOpen(true);
      return;
    }
    setPreviewLoading(true);
    setPreviewError(null);
    try {
      const next = await fetchDeepQueryEvidencePreview(runId, citation.evidence_id);
      setPreview(next);
      setPreviewOpen(true);
    } catch (err) {
      setPreviewError(err instanceof Error ? err.message : '无法加载证据上下文');
    } finally {
      setPreviewLoading(false);
    }
  }

  async function copyLocator() {
    try {
      await navigator.clipboard.writeText(citationLocator(citation));
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    } catch {
      setCopied(false);
    }
  }

  return (
    <li className="deepquery-evidence-item">
      <div className="deepquery-evidence-topline">
        <span className="deepquery-evidence-number">证据 {index + 1}</span>
        <span className="deepquery-verified"><ShieldCheck size={13} aria-hidden="true" /> 服务端已验证</span>
        <button type="button" className="deepquery-copy" onClick={() => void copyLocator()}
          aria-label="复制证据定位" title="复制证据定位">
          {copied ? <Check size={14} /> : <Copy size={14} />}
          {copied ? '已复制' : '复制定位'}
        </button>
      </div>
      <code className="deepquery-evidence-path">{citation.path}</code>
      <div className="deepquery-evidence-meta">
        <span>Source：{citation.source_id}</span>
        <span>Revision：{citation.revision}</span>
        <span>{citation.locator
          ? '原文位置 ' + citation.locator
          : citation.line_start === null
            ? '文件级引用'
            : '行 ' + citation.line_start + '–' + citation.line_end}</span>
        {citation.content_type === 'document'
          ? <>
              <span>文档块：{citation.document_kind ?? '正文'}</span>
              {citation.parser_version && <span>解析器：{citation.parser_version}</span>}
            </>
          : <span>共 {citation.line_count} 行</span>}
      </div>
      <button type="button" className="deepquery-preview-toggle"
        onClick={() => void togglePreview()} disabled={previewLoading}
        aria-expanded={previewOpen}>
        {previewLoading ? <LoaderCircle size={14} className="spin" /> : <FileCode2 size={14} />}
        {previewLoading ? '正在读取' : previewOpen ? '收起证据上下文' : '查看证据上下文'}
      </button>
      {previewError && <p className="deepquery-error" role="alert">{previewError}</p>}
      {previewOpen && preview && <section className="deepquery-source-preview"
        aria-label="已验证的原文上下文">
        <header>
          <span><ShieldCheck size={13} /> Revision 固定 · 原文件 SHA-256 已验证</span>
          <code>{preview.path}</code>
        </header>
        <pre>{preview.preview_lines.map((line, lineIndex) => {
          const lineNumber = preview.preview_start + lineIndex;
          const cited = citation.locator !== null && citation.locator !== undefined
            ? true
            : citation.line_start !== null && citation.line_end !== null
              && lineNumber >= citation.line_start && lineNumber <= citation.line_end;
          return <span className={cited ? 'deepquery-source-line is-cited' : 'deepquery-source-line'}
            key={lineNumber}>
            <span className="deepquery-source-line-number">{lineNumber}</span>
            <span className="deepquery-source-line-content">{line || ' '}</span>
          </span>;
        })}</pre>
        {preview.preview_truncated && <p>部分超长行或上下文已截断；证据定位及文件摘要仍以服务端校验结果为准。</p>}
      </section>}
      <details className="deepquery-evidence-integrity">
        <summary>证据完整性信息</summary>
        <dl>
          <dt>Evidence ID</dt><dd><code>{citation.evidence_id}</code></dd>
          <dt>文件 SHA-256</dt><dd><code>{citation.file_sha256}</code></dd>
        </dl>
      </details>
    </li>
  );
}

export default function DeepQueryPanel({
  knowledgeBaseId,
  snapshotId,
  initialSessionId,
  question,
  setQuestion,
  onSessionSaved,
  setBusy,
  modeControl,
}: ConversationPanelProps & { knowledgeBaseId: string; snapshotId: string }) {
  const [status, setStatus] = useState<DeepQueryStatus | null>(null);
  const [statusLoading, setStatusLoading] = useState(true);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [selectedSessionId, setSelectedSessionId] = useState(initialSessionId);
  const [session, setSession] = useState<DeepQuerySession | null>(null);
  const [sessionLoading, setSessionLoading] = useState(false);
  const [sessionError, setSessionError] = useState<string | null>(null);
  const [events, setEvents] = useState<DeepQueryEvent[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [pollError, setPollError] = useState<string | null>(null);
  const transcript = useRef<HTMLDivElement>(null);
  const composer = useRef<HTMLTextAreaElement>(null);
  const stickToBottom = useRef(true);
  const latestRun = session?.runs.at(-1) ?? null;
  const active = !!latestRun && !terminalStatuses.has(latestRun.execution_status);
  const resultSnapshotChanged = !!session && session.snapshot_id !== snapshotId;
  const canContinue = !!latestRun && latestRun.execution_status === 'completed'
    && !!latestRun.query_result && !resultSnapshotChanged && !!status?.ready;
  const failureEvent = [...events].reverse().find(event => event.level === 'error');

  useEffect(() => {
    if (transcript.current && stickToBottom.current) transcript.current.scrollTop = transcript.current.scrollHeight;
  }, [session?.runs]);

  async function refreshStatus(signal?: AbortSignal) {
    setStatusLoading(true);
    setStatusError(null);
    try {
      const next = await fetchDeepQueryStatus(knowledgeBaseId, signal);
      if (!signal?.aborted) setStatus(next);
    } catch (err) {
      if (!signal?.aborted) {
        setStatusError(err instanceof Error ? err.message : '无法检查 DeepQuery 配置');
      }
    } finally {
      if (!signal?.aborted) setStatusLoading(false);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    void refreshStatus(controller.signal);
    return () => controller.abort();
  }, [knowledgeBaseId]);

  useEffect(() => {
    if (!selectedSessionId) {
      setSession(null);
      setSessionLoading(false);
      setSessionError(null);
      setEvents([]);
      return;
    }
    if (session?.session_id === selectedSessionId) {
      return;
    }
    const controller = new AbortController();
    setSession(null);
    setSessionLoading(true);
    setSessionError(null);
    setPollError(null);
    fetchDeepQuerySession(knowledgeBaseId, selectedSessionId, controller.signal)
      .then(async next => {
        if (controller.signal.aborted) return;
        setSession(next);
        const current = next.runs.at(-1);
        if (current) {
          try {
            setEvents(await fetchDeepQueryEvents(current.run_id, controller.signal));
          } catch {
            // The saved conversation is still readable if its event log is not.
          }
        }
      })
      .catch(err => {
        if (!controller.signal.aborted) {
          setSessionError(err instanceof Error ? err.message : '无法打开这条调查会话');
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setSessionLoading(false);
      });
    return () => controller.abort();
  }, [knowledgeBaseId, selectedSessionId]);

  function applyRunToSession(sessionId: string, next: DeepQueryRun) {
    setSession(current => {
      if (!current || current.session_id !== sessionId) return current;
      const runs = current.runs.map(item =>
        item.run_id === next.run_id
          ? {
              ...item,
              ...next,
              // Cancelled runs after raw.read revocation return a redacted payload without `request`.
              request: next.request ?? item.request,
            }
          : item,
      );
      return { ...current, runs };
    });
  }

  useEffect(() => {
    if (!session || !selectedSessionId || !latestRun || terminalStatuses.has(latestRun.execution_status)) return;
    const sessionId = session.session_id;
    const runId = latestRun.run_id;
    const controller = new AbortController();
    let timer: number | undefined;
    async function poll() {
      try {
        const [next, nextEvents] = await Promise.all([
          fetchDeepQueryRun(runId, controller.signal),
          fetchDeepQueryEvents(runId, controller.signal).catch(() => []),
        ]);
        if (controller.signal.aborted) return;
        applyRunToSession(sessionId, next);
        setEvents(nextEvents);
        setPollError(null);
        if (!terminalStatuses.has(next.execution_status)) {
          timer = window.setTimeout(poll, 1200);
        }
      } catch (err) {
        if (!controller.signal.aborted) {
          setPollError(err instanceof Error ? err.message : '暂时无法获取调查进度');
          const status = err instanceof ApiError ? err.status : undefined;
          if (status === 401 || status === 403 || status === 404) return;
          timer = window.setTimeout(poll, 3000);
        }
      }
    }
    void poll();
    return () => {
      controller.abort();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [session?.session_id, latestRun?.run_id, selectedSessionId]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const trimmed = question.trim();
    if (!trimmed || !status?.ready || statusLoading || submitting || active || sessionLoading) return;
    if (selectedSessionId && !canContinue) return;
    setSubmitting(true);
    setBusy(true);
    setError(null);
    setPollError(null);
    setEvents([]);
    stickToBottom.current = true;
    try {
      const created = await createDeepQueryRun(
        knowledgeBaseId,
        trimmed,
        'deepquery-' + crypto.randomUUID(),
        snapshotId,
        selectedSessionId ? latestRun?.run_id : undefined,
      );
      if (selectedSessionId && session && latestRun) {
        const nextSession = {
          ...session,
          updated_at: created.updated_at ?? new Date().toISOString(),
          latest_run_id: created.run_id,
          execution_status: created.execution_status,
          outcome: created.outcome,
          turn_count: session.turn_count + 1,
          runs: [...session.runs, created],
        };
        setSession(nextSession);
        onSessionSaved({ id: session.session_id, title: session.title,
          date: created.created_at ?? new Date().toISOString(), mode: 'deepquery' });
      } else {
        const now = created.created_at ?? new Date().toISOString();
        const summary: DeepQuerySessionSummary = {
          session_id: created.run_id,
          knowledge_base_id: knowledgeBaseId,
          snapshot_id: created.request.input.snapshot_id,
          title: trimmed,
          created_at: now,
          updated_at: created.updated_at ?? now,
          latest_run_id: created.run_id,
          execution_status: created.execution_status,
          outcome: created.outcome,
          turn_count: 1,
        };
        setSession({ ...summary, runs: [created] });
        setSelectedSessionId(created.run_id);
        onSessionSaved({ id: summary.session_id, title: summary.title, date: now, mode: 'deepquery' });
      }
      setQuestion('');
      setEvents(await fetchDeepQueryEvents(created.run_id).catch(() => []));
    } catch (err) {
      setError(err instanceof Error ? err.message : '无法创建 DeepQuery 调查');
    } finally {
      setSubmitting(false);
      setBusy(false);
    }
  }

  async function cancel() {
    if (!latestRun || !session || cancelling || terminalStatuses.has(latestRun.execution_status)) return;
    setCancelling(true);
    setBusy(true);
    setError(null);
    try {
      const next = await cancelDeepQueryRun(latestRun.run_id);
      applyRunToSession(session.session_id, next);
      if (next.message && !next.request) {
        setError(next.message);
      }
      setEvents(await fetchDeepQueryEvents(latestRun.run_id).catch(() => []));
    } catch (err) {
      setError(err instanceof Error ? err.message : '取消调查失败');
    } finally {
      setCancelling(false);
      setBusy(false);
    }
  }

  const sources = status?.raw_sources ?? [];

  return (
    <section className="reader-query-panel" aria-label="对话记录">
      <div className="conversation-panel-tools">
        <details className="deepquery-settings">
          <summary>来源与设置 <ChevronDown size={14} aria-hidden="true" /></summary>
          <div className="deepquery-settings-content">
            <div className="deepquery-settings-heading">
              <strong>调查来源</strong>
              <button type="button" className="deepquery-refresh" onClick={() => void refreshStatus()}
                disabled={statusLoading} title="重新检查 Skill 和 Raw Source 配置">
                <RefreshCw size={14} className={statusLoading ? 'spin' : ''} aria-hidden="true" />
                重新检查
              </button>
            </div>
            {statusError && <p className="deepquery-error" role="alert">{statusError}</p>}
            {status && <>
              <p className="deepquery-readiness-message">{status.message}</p>
              <div className="deepquery-source-list">
                {status.skill && <div className="deepquery-source-row">
                  <span className="deepquery-source-kind">Skill</span>
                  <strong>wiki-deepquery</strong>
                  <span data-state={status.skill.status}>{status.skill.status === 'available' ? '已发现' : status.skill.message}</span>
                </div>}
                {sources.map(source => <div className="deepquery-source-row" key={source.id}>
                  <span className="deepquery-source-kind">Raw</span>
                  <strong>{source.id}</strong>
                  <span>{source.adapter === 'git' ? 'Git' : 'Filesystem'}</span>
                  <span data-state={source.status}>{source.status === 'available' ? '可读取' : source.message}</span>
                  {source.ref && <code>{source.ref}</code>}
                </div>)}
                {sources.length === 0 && <p className="deepquery-empty-sources">尚未配置 Raw Source。</p>}
              </div>
              <p className="deepquery-readiness-note">{status.note}</p>
            </>}
          </div>
        </details>
      </div>
      <div className="chat-transcript" ref={transcript} aria-live="polite" onScroll={event => {
        const { scrollTop, clientHeight, scrollHeight } = event.currentTarget;
        stickToBottom.current = scrollHeight - clientHeight - scrollTop < 32;
      }}>
        {!selectedSessionId && <div className="chat-empty">
          <span className="chat-empty-icon"><SearchCode size={26} aria-hidden="true" /></span>
          <strong>从源码里找答案</strong>
          <p className="chat-empty-description">结合 Wiki 和源码核对实现细节，适合追踪调用链或排查问题。查阅代码和核对证据可能需要更长时间。</p>
          {status?.ready && !statusLoading && <div className="chat-suggestions">
            <button type="button" onClick={() => {
              setQuestion('应用从哪里启动？请梳理关键调用链，并给出对应的源码位置。');
              composer.current?.focus();
            }}>追踪启动流程 <ArrowUpRight size={15} aria-hidden="true" /></button>
          </div>}
        </div>}
        {sessionLoading && <p className="deepquery-loading" role="status">正在加载对话…</p>}
        {sessionError && <p className="deepquery-error" role="alert">{sessionError}</p>}
        {session?.runs.map((item, index) => {
          const itemResult = item.query_result;
          const itemActive = index === session.runs.length - 1
            && !terminalStatuses.has(item.execution_status);
          return <article className="deepquery-turn" key={item.run_id}>
            <div className="deepquery-user-message">{item.request.input.question}</div>
            <div className="deepquery-agent-message">
              {itemResult ? <>
                <div className="deepquery-result-status" data-outcome={itemResult.outcome}>
                  <strong>{outcomeLabels[itemResult.outcome]}</strong>
                </div>
                <article className="deepquery-answer markdown-body">
                  <SafeMarkdown markdown={itemResult.answer} />
                </article>
                {itemResult.citations.length > 0 && <details className="deepquery-evidence">
                  <summary>已验证证据 · {itemResult.citations.length} 条</summary>
                  <ol>{itemResult.citations.map((citation, citationIndex) =>
                    <EvidenceItem key={citation.evidence_id} citation={citation}
                      index={citationIndex} runId={item.run_id} />,
                  )}</ol>
                </details>}
                <details className="deepquery-snapshot-meta">
                  <summary>调查快照</summary>
                  <dl>
                    <dt>Wiki</dt><dd><code>{itemResult.wiki_snapshot_id}</code></dd>
                    <dt>Raw</dt><dd>{itemResult.raw_sources.map(source =>
                      source.source_id + ' · ' + rawSourceRefLabel(source) + ' · '
                        + (source.resolved_commit ?? source.revision) + ' · 已读取 '
                        + source.loaded_file_count + '/' + source.file_count + ' 个文件 · 已读取 '
                        + formatBytes(source.loaded_bytes) + ' / 总计 ' + formatBytes(source.total_bytes),
                    ).join('；')}</dd>
                  </dl>
                </details>
              </> : <>
                <div className="deepquery-run-state" data-status={item.execution_status}>
                  {itemActive && <LoaderCircle size={15} className="spin" aria-hidden="true" />}
                  {statusLabels[item.execution_status]}
                </div>
                {itemActive && <div className="deepquery-progress" role="status">
                  <span>{item.stage || statusLabels[item.execution_status]}</span>
                  {item.runner_available === false && <small>等待 DeepQuery Worker 接管</small>}
                </div>}
                {item.execution_status === 'failed' && <p className="deepquery-error">
                  {failureEvent?.message ?? '调查未能完成。请检查 Worker 日志后重试。'}
                </p>}
                {item.execution_status === 'interrupted' && <p className="deepquery-warning">Worker 中断，本次结果未发布。</p>}
                {itemActive && events.length > 0 && <details className="deepquery-timeline">
                  <summary>执行详情</summary>
                  <ol>{events.slice(-6).reverse().map(entry => <li key={entry.event_id}>
                    <time dateTime={entry.created_at}>{new Date(entry.created_at).toLocaleTimeString('zh-CN')}</time>
                    <span>{entry.message}</span>
                  </li>)}</ol>
                </details>}
              </>}
            </div>
          </article>;
        })}
      </div>

      {pollError && <p className="deepquery-error deepquery-inline-error" role="alert">{pollError}，正在重试…</p>}
      {error && <p className="deepquery-error deepquery-inline-error" role="alert">{error}</p>}
      {!status?.ready && !statusLoading && <p className="deepquery-inline-warning" role="status">
        {statusError ?? status?.message ?? '调查配置不可用，请检查来源与设置。'}
      </p>}
      {resultSnapshotChanged && <p className="deepquery-inline-warning" role="status">
        Wiki 快照已变化；可查看原记录，但继续追问请新建调查。
      </p>}
      <form className="chat-compose" onSubmit={event => void submit(event)}>
        <label className="visually-hidden" htmlFor="deepquery-question">深度对话问题</label>
        <textarea ref={composer} id="deepquery-question" value={question} maxLength={4000} rows={3}
          onChange={event => setQuestion(event.target.value)}
          disabled={active || submitting || sessionLoading || (!!selectedSessionId && !canContinue)}
          placeholder={selectedSessionId ? '继续追问…' : '调查代码、设计或实现细节…'} />
        <div className="chat-compose-actions">
          {modeControl}
          <button type="submit" className="chat-send"
            disabled={!status?.ready || statusLoading || submitting || sessionLoading || active
              || (!!selectedSessionId && !canContinue) || !question.trim()}>
            {submitting ? <LoaderCircle size={15} className="spin" aria-hidden="true" />
              : <ArrowUp size={16} aria-hidden="true" />}
            发送
          </button>
          {active && <button type="button" onClick={() => void cancel()}
            disabled={cancelling || latestRun?.execution_status === 'cancel_requested'}>
            {cancelling ? '正在取消' : '停止生成'}
          </button>}
        </div>
      </form>
    </section>
  );
}
