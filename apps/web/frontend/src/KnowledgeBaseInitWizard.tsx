import { useCallback, useEffect, useMemo, useState } from 'react';
import type { FormEvent } from 'react';
import {
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  ClipboardList,
  FileWarning,
  GitBranch,
  Play,
  RefreshCw,
  ShieldCheck,
} from 'lucide-react';
import {
  ApiError,
  fetchKnowledgeBaseInitPreview,
  initializeKnowledgeBase,
} from './api';
import {
  defaultFileClassifications,
  evaluateInitSubmission,
  initCapabilityRows,
  initSourceStatusLabel,
  shortInitRevision,
} from './kb-init-helpers';
import type {
  KnowledgeBaseInitMode,
  KnowledgeBaseInitPreview,
  KnowledgeBaseInitResult,
} from './types';

interface KnowledgeBaseInitWizardProps {
  knowledgeBaseId: string;
  onInitialized: () => void;
  onOpenProduction?: () => void;
  onOpenAdmin?: () => void;
}

function makeInitIdempotencyKey(kbId: string): string {
  const token = globalThis.crypto?.randomUUID?.()
    ?? (Date.now().toString(36) + Math.random().toString(36));
  return ('web-init-' + kbId + '-' + token).replace(/[^A-Za-z0-9._:-]/g, '').slice(0, 96);
}

export default function KnowledgeBaseInitWizard({
  knowledgeBaseId,
  onInitialized,
  onOpenProduction,
  onOpenAdmin,
}: KnowledgeBaseInitWizardProps) {
  const [preview, setPreview] = useState<KnowledgeBaseInitPreview | null>(null);
  const [loading, setLoading] = useState(true);
  const [permissionDenied, setPermissionDenied] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [mode, setMode] = useState<KnowledgeBaseInitMode>('scaffold');
  const [selectedSources, setSelectedSources] = useState<string[]>([]);
  const [ignoreExisting, setIgnoreExisting] = useState(false);
  const [reason, setReason] = useState('Web 控制台完成知识库初始化');
  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState<KnowledgeBaseInitResult | null>(null);

  const loadPreview = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    setPermissionDenied(false);
    try {
      const data = await fetchKnowledgeBaseInitPreview(knowledgeBaseId, signal);
      if (signal?.aborted) return;
      setPreview(data);
      setMode(data.recommended_mode);
      setSelectedSources(
        data.raw_sources.filter(item => item.status === 'ready').map(item => item.id),
      );
      setIgnoreExisting(false);
    } catch (cause) {
      if (signal?.aborted) return;
      if (cause instanceof ApiError && (cause.status === 403 || cause.code === 'PERMISSION_DENIED')) {
        setPermissionDenied(true);
      } else {
        setError(cause instanceof Error ? cause.message : '无法加载知识库初始化预检信息');
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [knowledgeBaseId]);

  useEffect(() => {
    const controller = new AbortController();
    void loadPreview(controller.signal);
    return () => controller.abort();
  }, [loadPreview]);

  const capabilityRows = useMemo(
    () => (preview ? initCapabilityRows(preview) : []),
    [preview],
  );

  const submissionCheck = useMemo(
    () => evaluateInitSubmission(preview, mode, ignoreExisting, selectedSources),
    [preview, mode, ignoreExisting, selectedSources],
  );

  function toggleSource(sourceId: string) {
    setSelectedSources(current =>
      current.includes(sourceId)
        ? current.filter(item => item !== sourceId)
        : [...current, sourceId].sort(),
    );
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!preview || !submissionCheck.allowed || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      const idempotencyKey = makeInitIdempotencyKey(knowledgeBaseId);
      const payload = mode === 'existing'
        ? {
            contract_version: '1' as const,
            idempotency_key: idempotencyKey,
            mode: 'existing' as const,
            reason: reason.trim() || 'Web 控制台导入已有 Wiki 目录',
            file_classifications: defaultFileClassifications(
              preview.existing_wiki.files,
              preview.raw_sources.map(item => item.id),
            ),
          }
        : {
            contract_version: '1' as const,
            idempotency_key: idempotencyKey,
            mode: 'scaffold' as const,
            reason: reason.trim() || 'Web 控制台冷启动初始化知识库',
            selected_source_ids: selectedSources,
            ignore_existing: ignoreExisting,
          };
      const initRes = await initializeKnowledgeBase(knowledgeBaseId, payload);
      setResult(initRes);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '初始化知识库失败');
    } finally {
      setSubmitting(false);
    }
  }

  if (loading) {
    return (
      <section className="init-wizard" aria-busy="true">
        <p className="workspace-notice" role="status">正在执行知识库初始化预检…</p>
      </section>
    );
  }

  if (permissionDenied) {
    return (
      <section className="init-wizard init-wizard--notice" role="status">
        <div className="init-wizard-header">
          <div>
            <span className="init-wizard-eyebrow"><ShieldCheck size={14} aria-hidden="true" /> WIKI INIT</span>
            <h2>知识库尚未初始化</h2>
          </div>
        </div>
        <p>
          当前知识库尚未完成首次初始化（Head 未建立），普通阅读与问答处于关闭状态。
          请联系系统管理员或具备 <code>kb.import</code> 权限的维护者在此页面完成初始化。
        </p>
      </section>
    );
  }

  if (result) {
    const quarantined = result.status === 'quarantined' || result.visibility_mode === 'quarantined';
    return (
      <section className="init-wizard init-wizard--success" aria-live="polite">
        <div className="init-wizard-header">
          <div>
            <span className="init-wizard-eyebrow">
              {quarantined
                ? <><AlertTriangle size={14} aria-hidden="true" /> 快照已冻结（隔离状态）</>
                : <><CheckCircle2 size={14} aria-hidden="true" /> 初始化完成</>}
            </span>
            <h2>
              {preview?.display_name ?? knowledgeBaseId}
              {quarantined ? ' 已冻结但处于隔离状态（quarantined）' : ' 已建立正式快照'}
            </h2>
          </div>
        </div>
        <p className="init-wizard-lead">
          {quarantined
            ? `Release #${result.release_sequence} 包含未分类文件，当前处于隔离状态，普通读者暂不可访问；请补齐文件分类或权限后重新导入。`
            : `已完成确定性校验、检索索引与图谱预构建，并冻结为 Release #${result.release_sequence}。`}
        </p>
        <dl className="init-wizard-meta">
          <div><dt>初始化模式</dt><dd>{result.mode === 'scaffold' ? '全新基线初始化（scaffold）' : '导入已有目录（existing）'}</dd></div>
          <div><dt>Snapshot ID</dt><dd><code>{shortInitRevision(result.snapshot_id)}</code></dd></div>
          <div><dt>可见性策略</dt><dd><code>{result.visibility_mode}</code></dd></div>
        </dl>
        <div className="init-wizard-actions">
          <button type="button" className="init-wizard-primary" onClick={onInitialized}>
            <BookOpen size={15} aria-hidden="true" />进入知识阅读
          </button>
          {onOpenProduction && (
            <button type="button" className="init-wizard-secondary" onClick={onOpenProduction}>
              <ClipboardList size={15} aria-hidden="true" />前往发起首次 Ingest
            </button>
          )}
        </div>
      </section>
    );
  }

  return (
    <section className="init-wizard" aria-label="知识库初始化向导">
      <div className="init-wizard-header">
        <div>
          <span className="init-wizard-eyebrow"><GitBranch size={14} aria-hidden="true" /> WIKI INIT</span>
          <h2>初始化知识库 · {preview?.display_name ?? knowledgeBaseId}</h2>
          <p className="init-wizard-lead">
            在固定授权来源边界内完成轻量预检与首个不可变快照创建；不会修改或写入任何 Raw Source。
          </p>
        </div>
        <button
          type="button"
          className="icon-button"
          onClick={() => void loadPreview()}
          disabled={loading}
          aria-label="重新预检"
          title="重新预检"
        >
          <RefreshCw size={16} aria-hidden="true" />
        </button>
      </div>

      {error && <p className="init-wizard-alert is-error" role="alert">{error}</p>}

      {preview && preview.warnings.length > 0 && (
        <ul className="init-wizard-warnings" aria-label="预检提醒">
          {preview.warnings.map(item => (
            <li key={item}><FileWarning size={14} aria-hidden="true" /><span>{item}</span></li>
          ))}
        </ul>
      )}

      {preview && (
        <form className="init-wizard-form" onSubmit={event => void handleSubmit(event)}>
          <div className="init-wizard-section">
            <h3>1. 已登记 Raw Source 轻量发现（{preview.raw_sources.length} 个）</h3>
            {preview.raw_sources.length === 0 ? (
              <p className="init-wizard-muted">
                当前配置未声明外部 Raw Source，将初始化为独立知识库（需 <code>kb.declassify</code> 权限开放给 KB 读者）。
              </p>
            ) : (
              <ul className="init-wizard-source-list">
                {preview.raw_sources.map(source => (
                  <li key={source.id} className={`init-wizard-source is-${source.status}`}>
                    <div className="init-wizard-source-top">
                      <label className="init-wizard-source-check">
                        {mode === 'scaffold' && (
                          <input
                            type="checkbox"
                            checked={selectedSources.includes(source.id)}
                            disabled={source.status !== 'ready'}
                            onChange={() => toggleSource(source.id)}
                          />
                        )}
                        <strong>{source.id}</strong>
                        <span className="init-wizard-badge">{source.adapter}</span>
                        {source.ref && <span className="init-wizard-badge">ref: {source.ref}</span>}
                      </label>
                      <span className={`init-wizard-status is-${source.status}`}>
                        {initSourceStatusLabel(source.status)}
                      </span>
                    </div>
                    <p className="init-wizard-source-meta">
                      {source.status === 'ready' ? (
                        <>
                          Revision <code>{shortInitRevision(source.revision)}</code> ·
                          共 {source.file_count} 个文件 ·
                          代码图谱可索引 {source.code_intel_file_count} 个
                          {source.docx_count > 0 ? ` · DOCX ${source.docx_count} 个` : ''}
                        </>
                      ) : source.message}
                    </p>
                    {source.unsupported_formats.length > 0 && (
                      <p className="init-wizard-source-unsupported">
                        <AlertTriangle size={13} aria-hidden="true" />
                        暂不支持格式：
                        {source.unsupported_formats
                          .map(fmt => `${fmt.extension} ×${fmt.count}（如 ${fmt.sample_paths.slice(0, 2).join(', ')}）`)
                          .join('；')}
                      </p>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </div>

          <div className="init-wizard-section">
            <h3>2. 环境与解析能力检查（当前 Runtime: <code>{preview.capabilities.default_runtime}</code>）</h3>
            <div className="init-wizard-cap-grid">
              {capabilityRows.map(row => (
                <div key={row.key} className={`init-wizard-cap ${row.ok ? 'is-ok' : 'is-warn'}`}>
                  <div className="init-wizard-cap-head">
                    <strong>{row.label}</strong>
                    <span>{row.ok ? '就绪' : '待补齐'}</span>
                  </div>
                  <p>{row.detail}</p>
                </div>
              ))}
            </div>
          </div>

          <div className="init-wizard-section">
            <h3>3. 选择初始化方式</h3>
            <div className="init-wizard-modes" role="radiogroup" aria-label="初始化方式">
              <label className={`init-wizard-mode ${mode === 'scaffold' ? 'is-selected' : ''}`}>
                <input
                  type="radio"
                  name="init-mode"
                  value="scaffold"
                  checked={mode === 'scaffold'}
                  onChange={() => setMode('scaffold')}
                />
                <div>
                  <strong>全新冷启动初始化（推荐无现有 Wiki 时使用）</strong>
                  <p>在平台隔离区生成基线 <code>index.md</code> 并冻结为 Release #1，随后即可发起首次 Ingest。</p>
                </div>
              </label>
              <label className={`init-wizard-mode ${mode === 'existing' ? 'is-selected' : ''}`}>
                <input
                  type="radio"
                  name="init-mode"
                  value="existing"
                  checked={mode === 'existing'}
                  disabled={preview.existing_wiki.markdown_count === 0}
                  onChange={() => setMode('existing')}
                />
                <div>
                  <strong>
                    导入配置目录中的已有 Wiki（发现 {preview.existing_wiki.markdown_count} 个 Markdown 页面）
                  </strong>
                  <p>
                    保留已有人工页面，从 <code>{preview.configured_path}</code> 冻结首个不可变快照
                    {preview.existing_wiki.markdown_count === 0 ? '（当前目录为空或无 Markdown 文件）' : ''}。
                  </p>
                </div>
              </label>
            </div>

            {mode === 'scaffold' && preview.existing_wiki.markdown_count > 0 && (
              <label className="init-wizard-confirm">
                <input
                  type="checkbox"
                  checked={ignoreExisting}
                  onChange={event => setIgnoreExisting(event.target.checked)}
                />
                <span>
                  配置目录 <code>{preview.configured_path}</code> 已包含 {preview.existing_wiki.markdown_count} 个 Markdown 页面；
                  我确认忽略这些现有文件并生成全新基线 <code>index.md</code>。
                </span>
              </label>
            )}
          </div>

          <div className="init-wizard-section">
            <label className="init-wizard-field">
              <span>初始化审计原因</span>
              <input
                type="text"
                value={reason}
                onChange={event => setReason(event.target.value)}
                maxLength={500}
                required
              />
            </label>
          </div>

          {!submissionCheck.allowed && submissionCheck.reason && (
            <p className="init-wizard-alert is-warn" role="status">
              <AlertTriangle size={15} aria-hidden="true" /> {submissionCheck.reason}
            </p>
          )}

          <div className="init-wizard-actions">
            <button
              type="submit"
              className="init-wizard-primary"
              disabled={!submissionCheck.allowed || submitting}
            >
              <Play size={15} aria-hidden="true" />
              {submitting ? '正在初始化并冻结快照…' : '立即初始化知识库'}
            </button>
            {onOpenAdmin && (
              preview.permissions.missing_raw_read_sources.length > 0
              || (preview.raw_sources.length === 0 && !preview.permissions.can_declassify)
            ) && (
              <button type="button" className="init-wizard-secondary" onClick={onOpenAdmin}>
                <ShieldCheck size={15} aria-hidden="true" />前往系统管理授予权限
              </button>
            )}
          </div>
        </form>
      )}
    </section>
  );
}
