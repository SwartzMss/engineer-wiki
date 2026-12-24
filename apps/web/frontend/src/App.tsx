import { Component, useEffect, useState } from 'react';
import type { FormEvent, ReactNode } from 'react';
import { BookOpen, ClipboardCheck, ClipboardList, GitBranch, Network, RefreshCw, ShieldCheck } from 'lucide-react';
import {
  fetchAuthPrincipal,
  fetchAuthSession,
  fetchKnowledgeBases,
  login,
  logout,
  setUnauthorizedHandler,
} from './api';
import type { AuthSession } from './api';
import type { KnowledgeBaseCatalog } from './types';
import ReaderView from './Reader';
import ReviewCenter from './ReviewCenter';
import RawImpactAnalysis from './RawImpact';
import ProductionWorkspace from './ProductionWorkspace';
import AdminConsole from './AdminConsole';

class WorkspaceErrorBoundary extends Component<
  { children: ReactNode },
  { hasError: boolean; message: string }
> {
  constructor(props: { children: ReactNode }) {
    super(props);
    this.state = { hasError: false, message: '' };
  }

  static getDerivedStateFromError(error: unknown) {
    return {
      hasError: true,
      message: error instanceof Error ? error.message : '页面渲染出现异常',
    };
  }

  render() {
    if (this.state.hasError) {
      return (
        <main className="workspace-content">
          <section className="workspace-notice" role="alert">
            <h1>页面发生意外错误</h1>
            <p>{this.state.message}</p>
            <button
              type="button"
              className="init-wizard-primary"
              onClick={() => window.location.reload()}
            >
              重新加载页面
            </button>
          </section>
        </main>
      );
    }
    return this.props.children;
  }
}

function clearStatefulUrlParams() {
  const url = new URL(window.location.href);
  for (const key of ['kb', 'tab', 'candidate', 'path', 'session', 'verify', 'view']) {
    url.searchParams.delete(key);
  }
  url.hash = '';
  window.history.replaceState(null, '', url);
}

export default function App() {
  const [catalog, setCatalog] = useState<KnowledgeBaseCatalog | null>(null);
  const [auth, setAuth] = useState<AuthSession | null>(null);
  const [authLoading, setAuthLoading] = useState(true);
  const [kbRoles, setKbRoles] = useState<string[]>([]);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [loginPending, setLoginPending] = useState(false);
  const [loginError, setLoginError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState(() => new URLSearchParams(window.location.search).get('kb'));
  const [activeTab, setActiveTab] = useState<'reader' | 'review' | 'impact' | 'production' | 'admin'>(() => {
    const tab = new URLSearchParams(window.location.search).get('tab');
    return tab === 'review' || tab === 'impact' || tab === 'production' || tab === 'admin' ? tab : 'reader';
  });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const books = catalog?.knowledge_bases ?? [];
  const selected = books.find(book => book.knowledge_base_id === selectedId)
    ?? books.find(book => book.validation.status === 'ready') ?? books[0];
  const isSystemAdmin = Boolean(auth?.user?.is_admin);
  const canAccessAdmin = isSystemAdmin || kbRoles.includes('admin');
  const effectiveTab = activeTab === 'admin' && !canAccessAdmin ? 'reader' : activeTab;

  async function load(signal?: AbortSignal) {
    setLoading(true);
    setError(null);
    try {
      setCatalog(await fetchKnowledgeBases(signal));
    } catch (cause) {
      if (!signal?.aborted) setError(cause instanceof Error ? cause.message : '无法连接后端服务');
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }

  useEffect(() => {
    setUnauthorizedHandler(() => {
      setAuth({ authenticated: false });
      setCatalog(null);
      setKbRoles([]);
      setLoginError('登录会话已过期或被吊销，请重新登录。');
    });
    return () => setUnauthorizedHandler(null);
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void fetchAuthSession(controller.signal).then(session => {
      if (controller.signal.aborted) return;
      setAuth(session);
      if (session.authenticated) void load(controller.signal);
    }).catch(cause => {
      if (!controller.signal.aborted) {
        setError(cause instanceof Error ? cause.message : '无法检查登录状态');
      }
    }).finally(() => {
      if (!controller.signal.aborted) setAuthLoading(false);
    });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    if (!auth?.authenticated || isSystemAdmin || !selected?.knowledge_base_id) {
      setKbRoles([]);
      return;
    }
    const controller = new AbortController();
    void fetchAuthPrincipal(selected.knowledge_base_id, controller.signal)
      .then(info => {
        if (!controller.signal.aborted) setKbRoles(info.roles ?? []);
      })
      .catch(() => {
        if (!controller.signal.aborted) setKbRoles([]);
      });
    return () => controller.abort();
  }, [auth?.authenticated, isSystemAdmin, selected?.knowledge_base_id]);

  async function submitLogin(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setLoginPending(true);
    setLoginError(null);
    setError(null);
    try {
      const session = await login(username, password);
      setAuth(session);
      setPassword('');
      await load();
    } catch (cause) {
      setLoginError(cause instanceof Error ? cause.message : '登录失败');
    } finally {
      setLoginPending(false);
    }
  }

  async function signOut() {
    try {
      await logout();
      setAuth({ authenticated: false });
      setCatalog(null);
      setKbRoles([]);
      setSelectedId(null);
      setActiveTab('reader');
      setError(null);
      setLoginError(null);
      clearStatefulUrlParams();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '退出登录失败');
    }
  }

  if (authLoading) {
    return <main className="auth-shell"><p role="status">正在检查登录状态…</p></main>;
  }

  if (!auth?.authenticated) {
    return (
      <main className="auth-shell">
        <form className="auth-card" onSubmit={event => void submitLogin(event)}>
          <div className="workspace-brand">
            <span className="workspace-brand-mark"><Network size={20} aria-hidden="true" /></span>
            <strong>Engineer Wiki</strong>
          </div>
          <h1>登录工程知识库</h1>
          <p>使用管理员分配的本地账号登录。</p>
          <label htmlFor="wiki-username">用户名</label>
          <input id="wiki-username" name="username" autoComplete="username"
            value={username} onChange={event => setUsername(event.target.value)} required />
          <label htmlFor="wiki-password">密码</label>
          <input id="wiki-password" name="password" type="password" autoComplete="current-password"
            value={password} onChange={event => setPassword(event.target.value)} required />
          {(loginError || error) && (
            <p className="workspace-notice" role="alert">{loginError ?? error}</p>
          )}
          <button className="auth-submit" type="submit" disabled={loginPending || !username || !password}>
            {loginPending ? '正在登录…' : '登录'}
          </button>
        </form>
      </main>
    );
  }

  function selectTab(tab: 'reader' | 'review' | 'impact' | 'production' | 'admin') {
    const url = new URL(window.location.href);
    if (tab !== 'reader') url.searchParams.set('tab', tab);
    else url.searchParams.delete('tab');
    window.history.replaceState(window.history.state, '', url);
    setActiveTab(tab);
  }

  function selectBook(id: string) {
    const url = new URL(window.location.href);
    url.searchParams.set('kb', id);
    url.searchParams.delete('session');
    url.searchParams.delete('verify');
    url.searchParams.delete('candidate');
    url.searchParams.delete('path');
    url.hash = '';
    window.history.replaceState(null, '', url);
    setSelectedId(id);
  }

  return (
    <div className="wiki-workspace">
      <header className="workspace-header">
        <div className="workspace-brand">
          <span className="workspace-brand-mark"><Network size={20} aria-hidden="true" /></span>
          <strong>Engineer Wiki</strong>
        </div>
        {books.length > 1 ? (
          <select aria-label="知识库" value={selected?.knowledge_base_id} onChange={event => selectBook(event.target.value)}>
            {books.map(book => <option key={book.knowledge_base_id} value={book.knowledge_base_id}>{book.display_name}</option>)}
          </select>
        ) : selected && (
          <span className="workspace-book"><BookOpen size={16} aria-hidden="true" /> {selected.display_name}</span>
        )}
        {(selected || isSystemAdmin) && (
          <nav className="workspace-header-nav" aria-label="主导航">
            <div className="workspace-header-switch">
              {selected && (
                <>
                  <button type="button" aria-current={effectiveTab === 'reader' ? 'page' : undefined}
                    onClick={() => selectTab('reader')}>
                    <BookOpen size={16} aria-hidden="true" />知识阅读
                  </button>
                  <button type="button" aria-current={effectiveTab === 'review' ? 'page' : undefined}
                    onClick={() => selectTab('review')}>
                    <ClipboardCheck size={16} aria-hidden="true" />审核中心
                  </button>
                  <button type="button" aria-current={effectiveTab === 'impact' ? 'page' : undefined}
                    onClick={() => selectTab('impact')}>
                    <GitBranch size={16} aria-hidden="true" />影响分析
                  </button>
                  <button type="button" aria-current={effectiveTab === 'production' ? 'page' : undefined}
                    onClick={() => selectTab('production')}>
                    <ClipboardList size={16} aria-hidden="true" />知识生产
                  </button>
                </>
              )}
              {canAccessAdmin && (
                <button type="button" aria-current={effectiveTab === 'admin' ? 'page' : undefined}
                  onClick={() => selectTab('admin')}>
                  <ShieldCheck size={16} aria-hidden="true" />系统管理
                </button>
              )}
            </div>
          </nav>
        )}
        {auth.user && <span className="workspace-user">{auth.user.display_name}</span>}
        <button className="icon-button" onClick={() => void signOut()} aria-label="退出登录" title="退出登录">
          退出
        </button>
        {(!selected || books.length > 1) && (
          <button className="icon-button" onClick={() => void load()} disabled={loading} aria-label="刷新知识库列表" title="刷新知识库列表">
            <RefreshCw size={16} />
          </button>
        )}
      </header>
      {error && <p className="workspace-notice" role="alert">{error}</p>}
      <WorkspaceErrorBoundary>
        {effectiveTab === 'admin' && canAccessAdmin ? (
          <AdminConsole
            key={selected?.knowledge_base_id ?? 'system'}
            knowledgeBaseId={selected?.knowledge_base_id}
            isSystemAdmin={isSystemAdmin}
            currentUserId={auth.user?.user_id}
          />
        ) : selected ? (
          effectiveTab === 'review'
            ? <ReviewCenter key={selected.knowledge_base_id} knowledgeBaseId={selected.knowledge_base_id} />
            : effectiveTab === 'impact'
              ? <RawImpactAnalysis key={selected.knowledge_base_id} knowledgeBaseId={selected.knowledge_base_id} />
              : effectiveTab === 'production'
                ? (
                  <ProductionWorkspace
                    key={selected.knowledge_base_id}
                    knowledgeBaseId={selected.knowledge_base_id}
                    onOpenInit={() => selectTab('reader')}
                  />
                )
                : (
                  <ReaderView
                    key={selected.knowledge_base_id}
                    knowledgeBaseId={selected.knowledge_base_id}
                    onOpenProduction={() => selectTab('production')}
                    onOpenAdmin={canAccessAdmin ? () => selectTab('admin') : undefined}
                  />
                )
        ) : loading ? (
          <p className="workspace-notice" role="status">正在打开知识库…</p>
        ) : !error && (
          <section className="workspace-notice">
            <h1>{catalog?.config_status === 'invalid' ? '知识库配置有误' : '还没有可用的知识库'}</h1>
            {catalog && <p>配置文件 <code>{catalog.config_file}</code></p>}
            {catalog?.errors.map(item => <p key={item}>{item}</p>)}
          </section>
        )}
      </WorkspaceErrorBoundary>
    </div>
  );
}
