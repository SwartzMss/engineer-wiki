import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { BookOpen, ClipboardCheck, ClipboardList, GitBranch, Network, RefreshCw, ShieldCheck } from 'lucide-react';
import { fetchAuthSession, fetchKnowledgeBases, login, logout } from './api';
import type { AuthSession } from './api';
import type { KnowledgeBaseCatalog } from './types';
import ReaderView from './Reader';
import ReviewCenter from './ReviewCenter';
import RawImpactAnalysis from './RawImpact';
import ProductionWorkspace from './ProductionWorkspace';
import AdminConsole from './AdminConsole';

export default function App() {
  const [catalog, setCatalog] = useState<KnowledgeBaseCatalog | null>(null);
  const [auth, setAuth] = useState<AuthSession | null>(null);
  const [authLoading, setAuthLoading] = useState(true);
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

  async function load(signal?: AbortSignal) {
    setLoading(true);
    setError(null);
    try {
      setCatalog(await fetchKnowledgeBases(signal));
    } catch (error) {
      if (!signal?.aborted) setError(error instanceof Error ? error.message : '无法连接后端服务');
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    void fetchAuthSession(controller.signal).then(session => {
      if (controller.signal.aborted) return;
      setAuth(session);
      if (session.authenticated) void load(controller.signal);
    }).catch(error => {
      if (!controller.signal.aborted) {
        setError(error instanceof Error ? error.message : '无法检查登录状态');
      }
    }).finally(() => {
      if (!controller.signal.aborted) setAuthLoading(false);
    });
    return () => controller.abort();
  }, []);

  async function submitLogin(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setLoginPending(true);
    setLoginError(null);
    try {
      const session = await login(username, password);
      setAuth(session);
      setPassword('');
      await load();
    } catch (error) {
      setLoginError(error instanceof Error ? error.message : '登录失败');
    } finally {
      setLoginPending(false);
    }
  }

  async function signOut() {
    try {
      await logout();
      setAuth({ authenticated: false });
      setCatalog(null);
      setSelectedId(null);
      setError(null);
    } catch (error) {
      setError(error instanceof Error ? error.message : '退出登录失败');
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
          {loginError && <p className="workspace-notice" role="alert">{loginError}</p>}
          <button className="auth-submit" type="submit" disabled={loginPending || !username || !password}>
            {loginPending ? '正在登录…' : '登录'}
          </button>
        </form>
      </main>
    );
  }

  const books = catalog?.knowledge_bases ?? [];
  const selected = books.find(book => book.knowledge_base_id === selectedId)
    ?? books.find(book => book.validation.status === 'ready') ?? books[0];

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
        {selected && (
          <nav className="workspace-header-nav" aria-label="主导航">
            <div className="workspace-header-switch">
              <button type="button" aria-current={activeTab === 'reader' ? 'page' : undefined}
                onClick={() => selectTab('reader')}>
                <BookOpen size={16} aria-hidden="true" />知识阅读
              </button>
              <button type="button" aria-current={activeTab === 'review' ? 'page' : undefined}
                onClick={() => selectTab('review')}>
                <ClipboardCheck size={16} aria-hidden="true" />审核中心
              </button>
              <button type="button" aria-current={activeTab === 'impact' ? 'page' : undefined}
                onClick={() => selectTab('impact')}>
                <GitBranch size={16} aria-hidden="true" />影响分析
              </button>
              <button type="button" aria-current={activeTab === 'production' ? 'page' : undefined}
                onClick={() => selectTab('production')}>
                <ClipboardList size={16} aria-hidden="true" />知识生产
              </button>
              {auth.user?.is_admin && (
                <button type="button" aria-current={activeTab === 'admin' ? 'page' : undefined}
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
      {selected ? (
        activeTab === 'admin' && auth.user?.is_admin
          ? <AdminConsole key={selected.knowledge_base_id} knowledgeBaseId={selected.knowledge_base_id} />
          : activeTab === 'review'
            ? <ReviewCenter key={selected.knowledge_base_id} knowledgeBaseId={selected.knowledge_base_id} />
            : activeTab === 'impact'
              ? <RawImpactAnalysis key={selected.knowledge_base_id} knowledgeBaseId={selected.knowledge_base_id} />
              : activeTab === 'production'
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
                    onOpenAdmin={auth.user?.is_admin ? () => selectTab('admin') : undefined}
                  />
                )
      ) : loading ? (
        <p className="workspace-notice" role="status">正在打开知识库…</p>
      ) : !error && (
        <section className="workspace-notice">
          <h1>{catalog?.config_status === 'invalid' ? '知识库配置有误' : '还没有可用的知识库'}</h1>
          {catalog && <p>配置文件 <code>{catalog.config_file}</code></p>}
          {catalog?.errors.map(error => <p key={error}>{error}</p>)}
        </section>
      )}
    </div>
  );
}
