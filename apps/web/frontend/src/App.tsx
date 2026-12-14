import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { BookOpen, LockKeyhole, LogOut, Network, RefreshCw } from 'lucide-react';
import {
  fetchAuthSession,
  fetchKnowledgeBases,
  loginLocalAccount,
  logoutLocalAccount,
} from './api';
import type { AuthSession } from './api';
import type { KnowledgeBaseCatalog } from './types';
import ReaderView from './Reader';

export default function App() {
  const [auth, setAuth] = useState<AuthSession | null>(null);
  const [authLoading, setAuthLoading] = useState(true);
  const [catalog, setCatalog] = useState<KnowledgeBaseCatalog | null>(null);
  const [selectedId, setSelectedId] = useState(() => new URLSearchParams(window.location.search).get('kb'));
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [loginError, setLoginError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function loadCatalog(signal?: AbortSignal) {
    setLoading(true);
    setError(null);
    try {
      setCatalog(await fetchKnowledgeBases(signal));
    } catch (loadError) {
      if (!signal?.aborted) setError(loadError instanceof Error ? loadError.message : '无法连接后端服务');
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      try {
        const session = await fetchAuthSession(controller.signal);
        if (controller.signal.aborted) return;
        setAuth(session);
        if (session.authenticated) await loadCatalog(controller.signal);
      } catch (loadError) {
        if (!controller.signal.aborted) {
          setAuth({ authenticated: false });
          setLoginError(loadError instanceof Error ? loadError.message : '无法检查登录状态');
        }
      } finally {
        if (!controller.signal.aborted) setAuthLoading(false);
      }
    })();
    return () => controller.abort();
  }, []);

  async function submitLogin(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSubmitting(true);
    setLoginError(null);
    try {
      const session = await loginLocalAccount(username, password);
      setAuth(session);
      setPassword('');
      await loadCatalog();
    } catch (loginFailure) {
      setLoginError(loginFailure instanceof Error ? loginFailure.message : '登录失败');
    } finally {
      setSubmitting(false);
    }
  }

  async function logout() {
    setError(null);
    try {
      await logoutLocalAccount();
      setAuth({ authenticated: false });
      setCatalog(null);
      setSelectedId(null);
    } catch (logoutError) {
      setError(logoutError instanceof Error ? logoutError.message : '退出登录失败');
    }
  }

  const books = catalog?.knowledge_bases ?? [];
  const selected = books.find(book => book.knowledge_base_id === selectedId)
    ?? books.find(book => book.validation.status === 'ready') ?? books[0];

  function selectBook(id: string) {
    const url = new URL(window.location.href);
    url.searchParams.set('kb', id);
    url.searchParams.delete('session');
    url.searchParams.delete('verify');
    url.hash = '';
    window.history.replaceState(null, '', url);
    setSelectedId(id);
  }

  if (authLoading) {
    return <main className="auth-gate"><p className="workspace-notice" role="status">正在验证账号会话…</p></main>;
  }

  if (!auth?.authenticated) {
    return (
      <main className="auth-gate">
        <section className="auth-card" aria-labelledby="auth-title">
          <div className="auth-brand-mark"><Network size={22} aria-hidden="true" /></div>
          <h1 id="auth-title">Engineer Wiki</h1>
          <p className="auth-subtitle">使用本地账号登录知识工作台</p>
          <form className="auth-form" onSubmit={event => void submitLogin(event)}>
            <label htmlFor="auth-username">用户名</label>
            <input
              id="auth-username"
              name="username"
              autoComplete="username"
              value={username}
              onChange={event => setUsername(event.target.value)}
              required
              maxLength={64}
            />
            <label htmlFor="auth-password">密码</label>
            <input
              id="auth-password"
              name="password"
              type="password"
              autoComplete="current-password"
              value={password}
              onChange={event => setPassword(event.target.value)}
              required
              maxLength={1024}
            />
            {loginError && <p className="auth-error" role="alert">{loginError}</p>}
            <button className="auth-submit" type="submit" disabled={submitting || !username || !password}>
              <LockKeyhole size={16} aria-hidden="true" />
              {submitting ? '正在登录…' : '登录'}
            </button>
          </form>
          <p className="auth-footnote">账号由 Engineer Wiki 管理员创建；系统不开放自助注册。</p>
        </section>
      </main>
    );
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
        <div className="workspace-account">
          <span title={auth.user?.username}>{auth.user?.display_name ?? auth.user?.username}</span>
          <button className="icon-button" onClick={() => void logout()} aria-label="退出登录" title="退出登录">
            <LogOut size={16} />
          </button>
        </div>
        {(!selected || books.length > 1) && (
          <button className="icon-button" onClick={() => void loadCatalog()} disabled={loading} aria-label="刷新知识库列表" title="刷新知识库列表">
            <RefreshCw size={16} />
          </button>
        )}
      </header>
      {error && <p className="workspace-notice" role="alert">{error}</p>}
      {selected ? (
        <ReaderView key={selected.knowledge_base_id} knowledgeBaseId={selected.knowledge_base_id} />
      ) : loading ? (
        <p className="workspace-notice" role="status">正在打开知识库…</p>
      ) : !error && (
        <section className="workspace-notice">
          <h1>{catalog?.config_status === 'invalid' ? '知识库配置有误' : '当前账号没有可访问的知识库'}</h1>
          {catalog && <p>配置文件 <code>{catalog.config_file}</code></p>}
          {catalog?.errors.map(item => <p key={item}>{item}</p>)}
          {!catalog?.errors.length && <p>请联系管理员分配 Knowledge Base 的 reader 或更高角色。</p>}
        </section>
      )}
    </div>
  );
}
