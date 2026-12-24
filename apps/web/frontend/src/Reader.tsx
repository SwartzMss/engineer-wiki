import ConversationWorkspace from './ConversationWorkspace';
import KnowledgeBaseInitWizard from './KnowledgeBaseInitWizard';
import { useEffect, useMemo, useRef, useState } from 'react';
import type { MouseEvent } from 'react';
import { SafeMarkdown } from './SafeMarkdown';
import { resolveWikiAssetUrl } from './wiki-assets';
import type { Components } from 'react-markdown';
import {
  FileText,
  RefreshCw,
  X,
} from 'lucide-react';
import { ApiError, fetchReleaseHistory, fetchWikiPage, fetchWikiSnapshot } from './api';
import type { ReleaseRecord } from './api';
import type { WikiSnapshot, WikiPage, WikiPageSummary } from './types';

interface ReaderProps {
  knowledgeBaseId: string;
  onOpenProduction?: () => void;
  onOpenAdmin?: () => void;
}

function pageFromUrl(): string | null {
  return new URLSearchParams(window.location.hash.slice(1)).get('page');
}

function escapesWikiRoot(href: string, currentPath: string): boolean {
  const normalizedHref = href.replace(/\\/g, '/');
  const rawPath = normalizedHref.split(/[?#]/, 1)[0];
  if (!rawPath) return false;
  let depth = rawPath.startsWith('/')
    ? 0
    : currentPath.split('/').slice(0, -1).length;
  const segments = rawPath.replace(/^\/+/, '').split('/');
  for (const segment of segments) {
    const normalized = segment.replace(/%2e/gi, '.');
    if (normalized === '.') continue;
    if (normalized === '..') {
      if (depth === 0) return true;
      depth -= 1;
    } else if (segment !== '') {
      depth += 1;
    }
  }
  return false;
}

function resolveWikiTarget(
  href: string,
  currentPath: string,
  pagesByPath: Map<string, WikiPageSummary>,
): WikiPageSummary | null {
  try {
    const base = new URL(currentPath.split('/').map(encodeURIComponent).join('/'), 'https://wiki.local/');
    const target = new URL(href, base);
    if (target.origin !== 'https://wiki.local' || escapesWikiRoot(href, currentPath)) return null;
    const path = decodeURIComponent(target.pathname.replace(/^\/+/, ''));
    return pagesByPath.get(path) ?? null;
  } catch {
    return null;
  }
}

function WikiImage({
  src,
  alt,
  title,
  knowledgeBaseId,
  page,
}: {
  src?: string;
  alt?: string;
  title?: string;
  knowledgeBaseId: string;
  page: WikiPage;
}) {
  const imageUrl = resolveWikiAssetUrl(
    src,
    page.path,
    knowledgeBaseId,
    page.page_id,
    page.snapshot_id,
    page.visibility_manifest_id,
  );
  const [failedUrl, setFailedUrl] = useState<string | null>(null);

  if (!imageUrl) {
    return <span className="wiki-image-placeholder">{alt || '仅支持当前 Wiki 目录内的图片'}</span>;
  }
  if (failedUrl === imageUrl) {
    return <span className="wiki-image-placeholder">{alt || '图片资源暂不可用'}</span>;
  }
  return (
    <img
      className="wiki-image"
      src={imageUrl}
      alt={alt || ''}
      title={title}
      loading="lazy"
      decoding="async"
      onError={() => setFailedUrl(imageUrl)}
    />
  );
}

function MarkdownContent({
  page,
  pages,
  knowledgeBaseId,
  onNavigate,
  onScrollToAnchor,
}: {
  page: WikiPage;
  pages: WikiPageSummary[];
  knowledgeBaseId: string;
  onNavigate: (pageId: string) => void;
  onScrollToAnchor: (anchorId: string) => void;
}) {
  const pagesByPath = useMemo(() => new Map(pages.map((item) => [item.path, item])), [pages]);
  const components: Components = {
    a: ({ href, children }) => {
      if (!href) return <span>{children}</span>;
      if (href.startsWith('#')) {
        const anchorId = href.slice(1);
        const handleAnchorClick = (event: MouseEvent<HTMLAnchorElement>) => {
          event.preventDefault();
          if (anchorId) onScrollToAnchor(anchorId);
        };
        return <a href={href} onClick={handleAnchorClick}>{children}</a>;
      }
      if (/^(https?:\/\/|mailto:)/i.test(href)) {
        return <a href={href} target="_blank" rel="noreferrer noopener">{children}</a>;
      }
      const target = resolveWikiTarget(href, page.path, pagesByPath);
      if (!target) {
        return <span className="wiki-link-unavailable" title="目标不在当前 Wiki 快照中">{children}</span>;
      }
      const handleClick = (event: MouseEvent<HTMLAnchorElement>) => {
        event.preventDefault();
        onNavigate(target.page_id);
      };
      return <a href={'#page=' + encodeURIComponent(target.page_id)} onClick={handleClick}>{children}</a>;
    },
    img: ({ src, alt, title }) => (
      <WikiImage
        src={src}
        alt={alt}
        title={title}
        knowledgeBaseId={knowledgeBaseId}
        page={page}
      />
    ),
  };

  return (
    <div className="markdown-body">
      <SafeMarkdown markdown={page.markdown} components={components} />
    </div>
  );
}


export default function ReaderView({ knowledgeBaseId, onOpenProduction, onOpenAdmin }: ReaderProps) {
  const articleDialog = useRef<HTMLDialogElement>(null);
  const [snapshot, setSnapshot] = useState<WikiSnapshot | null>(null);
  const [auditRelease, setAuditRelease] = useState<ReleaseRecord | null>(null);
  const [page, setPage] = useState<WikiPage | null>(null);
  const [selectedPageId, setSelectedPageId] = useState(pageFromUrl);
  const [snapshotLoading, setSnapshotLoading] = useState(true);
  const [pageLoading, setPageLoading] = useState(false);
  const [snapshotError, setSnapshotError] = useState<string | null>(null);
  const [snapshotErrorCode, setSnapshotErrorCode] = useState<string | null>(null);
  const [pageError, setPageError] = useState<string | null>(null);
  const loadSnapshot = async (signal?: AbortSignal) => {
    setSnapshotLoading(true);
    setSnapshotError(null);
    setSnapshotErrorCode(null);
    try {
      const result = await fetchWikiSnapshot(knowledgeBaseId, signal);
      setSnapshot(result);
      setSelectedPageId((current) =>
        current && result.pages.some((item) => item.page_id === current)
          ? current
          : null,
      );
    } catch (error) {
      if (error instanceof DOMException && error.name === 'AbortError') return;
      setSnapshot(null);
      setSelectedPageId(null);
      setSnapshotError(error instanceof Error ? error.message : '无法读取 Wiki 快照');
      setSnapshotErrorCode(error instanceof ApiError ? (error.code ?? null) : null);
    } finally {
      if (!signal?.aborted) setSnapshotLoading(false);
    }
  };

  useEffect(() => {
    const controller = new AbortController();
    void loadSnapshot(controller.signal);
    return () => controller.abort();
  }, [knowledgeBaseId]);

  useEffect(() => {
    if (!snapshot) {
      setAuditRelease(null);
      return;
    }
    const controller = new AbortController();
    setAuditRelease(null);
    void fetchReleaseHistory(knowledgeBaseId, controller.signal)
      .then(history => {
        if (controller.signal.aborted) return;
        const release = history.releases.find(item =>
          item.action === 'publish'
          && item.to_snapshot_id === snapshot.snapshot_id
          && !!item.candidate_id,
        );
        setAuditRelease(release ?? null);
      })
      .catch(() => {
        if (!controller.signal.aborted) setAuditRelease(null);
      });
    return () => controller.abort();
  }, [knowledgeBaseId, snapshot?.snapshot_id]);

  useEffect(() => {
    const restoreView = () => {
      const url = new URL(window.location.href);
      if (url.searchParams.get('view') === 'graph') {
        url.searchParams.set('view', 'chat');
        window.history.replaceState(window.history.state, '', url);
      }
      setSelectedPageId(pageFromUrl());
    };
    restoreView();
    window.addEventListener('popstate', restoreView);
    return () => window.removeEventListener('popstate', restoreView);
  }, []);

  useEffect(() => {
    if (!snapshot || !selectedPageId) {
      setPage(null);
      return;
    }
    const controller = new AbortController();
    setPageLoading(true);
    setPageError(null);
    setPage(null);
    void fetchWikiPage(
      knowledgeBaseId, selectedPageId, controller.signal,
      snapshot.snapshot_id, snapshot.visibility_manifest_id,
    )
      .then((result) => {
        if (controller.signal.aborted) return;
        if (snapshot && (
          result.snapshot_id !== snapshot.snapshot_id
          || result.visibility_manifest_id !== snapshot.visibility_manifest_id
        )) {
          setPageError('Wiki 快照已变化，正在刷新快照…');
          void loadSnapshot();
          return;
        }
        setPage(result);
      })
      .catch((error: unknown) => {
        if (error instanceof DOMException && error.name === 'AbortError') return;
        if (error instanceof ApiError && error.code === 'snapshot_changed') {
          setPageError('Wiki 快照已变化，正在刷新快照…');
          void loadSnapshot();
          return;
        }
        setPageError(error instanceof Error ? error.message : '无法读取 Wiki 页面');
      })
      .finally(() => {
        if (!controller.signal.aborted) setPageLoading(false);
      });
    return () => controller.abort();
  }, [knowledgeBaseId, selectedPageId, snapshot?.snapshot_id, snapshot?.visibility_manifest_id]);

  const handleNavigate = (pageId: string) => {
    setSelectedPageId(pageId);
    window.history.replaceState(null, '', '#page=' + encodeURIComponent(pageId));
  };

  useEffect(() => {
    const dialog = articleDialog.current;
    if (!dialog) return;
    if (snapshot && selectedPageId && !dialog.open) dialog.showModal();
    if (!selectedPageId && dialog.open) dialog.close();
  }, [snapshot, selectedPageId]);

  function openAuditTrace() {
    if (!auditRelease?.candidate_id || !page) return;
    const url = new URL(window.location.href);
    url.searchParams.set('kb', knowledgeBaseId);
    url.searchParams.set('tab', 'review');
    url.searchParams.set('candidate', auditRelease.candidate_id);
    url.searchParams.set('path', page.path);
    url.hash = '';
    window.location.assign(url.toString());
  }

  function closeArticle() {
    if (!selectedPageId) return;
    setSelectedPageId(null);
    const url = new URL(window.location.href);
    url.hash = '';
    window.history.replaceState(null, '', url);
  }

  function scrollToAnchor(anchorId: string) {
    const dialog = articleDialog.current;
    if (!dialog) return;
    let decoded = anchorId;
    try {
      decoded = decodeURIComponent(anchorId);
    } catch {
      // Keep raw fragment if percent-decoding fails.
    }
    const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
      ? CSS.escape(decoded)
      : decoded.replace(/([^\w-])/g, '\\$1');
    const target = dialog.querySelector('#' + escaped)
      ?? dialog.querySelector(`[name="${escaped}"]`);
    target?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }

  return (
    <>
      <main className={`workspace-content${snapshotErrorCode === 'KB_NOT_IMPORTED' ? '' : ' workspace-content--chat'}`}>
        {snapshotErrorCode !== 'KB_NOT_IMPORTED' && (
          <header className="workspace-panel-heading workspace-page-heading conversation-heading">
            <h1 id="conversation-heading">对话</h1>
            <button className="icon-button" type="button" onClick={() => void loadSnapshot()}
              disabled={snapshotLoading} title="更新快照" aria-label="重新验证快照">
              <RefreshCw size={16} aria-hidden="true" className={snapshotLoading ? 'spin' : ''} />
            </button>
          </header>
        )}
        {snapshotErrorCode === 'KB_NOT_IMPORTED' ? (
          <KnowledgeBaseInitWizard
            knowledgeBaseId={knowledgeBaseId}
            onInitialized={() => void loadSnapshot()}
            onOpenProduction={onOpenProduction}
            onOpenAdmin={onOpenAdmin}
          />
        ) : snapshotError ? (
          <p className="workspace-notice" role="alert">{snapshotError}</p>
        ) : snapshot ? (
          <ConversationWorkspace knowledgeBaseId={knowledgeBaseId} snapshotId={snapshot.snapshot_id}
            pages={snapshot.pages} onNavigate={handleNavigate} />
        ) : <p className="workspace-notice" role="status">正在加载知识库…</p>}
        <dialog ref={articleDialog} className="workspace-article-dialog" aria-labelledby="article-dialog-title" onClose={closeArticle}>
          <header className="workspace-panel-heading">
            <strong id="article-dialog-title"><FileText size={17} aria-hidden="true" /> Wiki 正文</strong>
            <form method="dialog"><button className="icon-button" type="submit" aria-label="关闭正文"><X size={20} /></button></form>
          </header>
          {pageLoading ? <p className="workspace-notice" role="status">正在读取页面…</p> : pageError ? (
            <p className="workspace-notice" role="alert">{pageError}</p>
          ) : page && snapshot && (
            <article className="reader-article">
              {auditRelease?.candidate_id && (
                <aside className="reader-audit-trace" aria-label="发布审核追溯">
                  <div>
                    <strong>正式版本 · Release #{auditRelease.sequence}</strong>
                    <span>Candidate {auditRelease.candidate_id}</span>
                  </div>
                  <button type="button" className="review-inline-link" onClick={openAuditTrace}>
                    查看审核与 Evidence 追溯
                  </button>
                </aside>
              )}
              {page.markdown.trimStart().split(/\r?\n/, 1)[0]?.trimEnd() !== '# ' + page.title && <h1>{page.title}</h1>}
              <MarkdownContent
                page={page}
                pages={snapshot.pages}
                knowledgeBaseId={knowledgeBaseId}
                onNavigate={handleNavigate}
                onScrollToAnchor={scrollToAnchor}
              />
            </article>
          )}
        </dialog>
      </main>
    </>
  );
}
