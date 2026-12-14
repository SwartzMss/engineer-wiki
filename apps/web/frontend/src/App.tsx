import { useEffect, useState, type FormEvent } from 'react';
import { BookOpen, LogOut, Network, RefreshCw } from 'lucide-react';
import { fetchAuthSession, fetchKnowledgeBases, login, logout } from './api';
import type { AuthSession } from './api';
import type { KnowledgeBaseCatalog } from './types';
import ReaderView from './Reader';

export default function App() {
  const [auth, setAuth] = useState<AuthSession | null>(null);
  const [authLoading, setAuthLoading] = useState(true);
  const [authBusy, setAuthBusy] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [catalog, setCatalog] = useState<KnowledgeBaseCatalog | null>(null);
  const [selectedId, setSelectedId] = useState(() => new URLSearchParams(window.location.search).get('kb'));
  const [loading, setLoading] = useState(false);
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
    void (async () => {
      setAuthLoading(true);
      try {
        const session = await fetchAuthSession(controller.signal);
        if (controller.signal.aborted) return;
        setAuth(session);
        if (session.authenticated) await load(controller.signal);
      } catch (error) {
        if (!controller.signal.aborted) {
          setAuthError(error instanceof Error ? error.message : '无法验证账号会话');
        }
      } finally {
        if (!controller.signal.aborted) setAuthLoading(false);
      }
    })();
    return () => controller.abort();
  }, []);

  async function handleLogin(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setAuthBusy(true);
    setAuthError(null);
    try {
      const session = await login(username, password);
      setAuth(session);
      setPassword('');
      await load();
    } catch (error) {
      setAuthError(error instanceof Error ? error.message : '登录失败');
    } finally {
      setAuthBusy(false);
    }
  }

  async function handleLogout() {
    if (!auth?.csrf_token) return;
    setAuthBusy(true);
    setAuthError(null);
    try {
      await logout(auth.csrf_token);
      setAuth({ authenticated: false, setup_required: false });
      setCatalog(null);
      setSelectedId(null);
    } catch (error) {
      setAuthError(error instanceof Error ? error.message : '退出登录失败');
    } finally {
      setAuthBusy(false);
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
    return <main className="auth-screen"><p className="workspace-notice" role="status">正在验证 Engineer Wiki 账号…</p></main>;
  }

  if (!auth?.authenticated) {
    return (
      <main className="auth-screen">
        <section className="auth-card" aria-labelledby="auth-title">
          <div className="workspace-brand">
            <span className="workspace-brand-mark"><Network size={20} aria-hidden="true" /></span>
            <strong>Engineer Wiki</strong>
          </div>
          <h1 id="auth-title">{auth?.setup_required ? '初始化本地管理员' : '登录 Engineer Wiki'}</h1>
          {auth?.setup_required ? (
            <div className="auth-help">
              <p>当前实例尚未创建本地账号。请先在部署机器上运行管理员初始化命令：</p>
              <code>engineer-wiki-admin</code>
              <p>初始化完成后刷新此页面，再使用管理员用户名和密码登录。</p>
            </div>
          ) : (
            <form className="auth-form" onSubmit={handleLogin}>
              <label>
                用户名
                <input
                  autoComplete="username"
                  value={username}
                  onChange={event => setUsername(event.target.value)}
                  required
                  maxLength={128}
                />
              </label>
              <label>
                密码
                <input
                  type="password"
                  autoComplete="current-password"
                  value={password}
                  onChange={event => setPassword(event.target.value)}
                  required
                />
              </label>
              <button type="submit" disabled={authBusy || !username.trim() || !password}>
                {authBusy ? '正在登录…' : '登录'}
              </button>
            </form>
          )}
          {authError && <p className="auth-error" role="alert">{authError}</p>}
          {!authError && error && <p className="auth-error" role="alert">{error}</p>}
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
          <span>{auth.user?.display_name ?? auth.user?.username}</span>
          {auth.user?.is_admin && <small>管理员</small>}
          <button className="icon-button" onClick={() => void handleLogout()} disabled={authBusy} aria-label="退出登录" title="退出登录">
            <LogOut size={16} aria-hidden="true" />
          </button>
        </div>
        {(!selected || books.length > 1) && (
          <button className="icon-button" onClick={() => void load()} disabled={loading} aria-label="刷新知识库列表" title="刷新知识库列表">
            <RefreshCw size={16} />
          </button>
        )}
      </header>
      {authError && <p className="workspace-notice" role="alert">{authError}</p>}
      {error && <p className="workspace-notice" role="alert">{error}</p>}
      {selected ? (
        <ReaderView key={selected.knowledge_base_id} knowledgeBaseId={selected.knowledge_base_id} />
      ) : loading ? (
        <p className="workspace-notice" role="status">正在打开知识库…</p>
      ) : !error && (
        <section className="workspace-notice">
          <h1>{catalog?.config_status === 'invalid' ? '知识库配置有误' : '当前账号没有可访问的知识库'}</h1>
          {catalog && <p>配置文件 <code>{catalog.config_file}</code></p>}
          {catalog?.errors.map(error => <p key={error}>{error}</p>)}
        </section>
      )}
    </div>
  );
}
