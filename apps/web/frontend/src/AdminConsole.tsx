import { useCallback, useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  KeyRound,
  Plus,
  RefreshCw,
  ShieldCheck,
} from 'lucide-react';
import {
  assignAdminKbRole,
  createAdminUser,
  fetchAdminAuditEvents,
  fetchAdminKbAccess,
  fetchAdminUsers,
  fetchAgentRuntimes,
  fetchSkillStatus,
  grantAdminRawRead,
  grantAdminSpecialPermission,
  resetAdminUserPassword,
  revokeAdminKbRole,
  revokeAdminRawRead,
  revokeAdminSpecialPermission,
  setAdminUserEnabled,
} from './api';
import type { SkillDiscovery } from './api';
import {
  ROLE_LABELS,
  SPECIAL_PERMISSION_LABELS,
  runtimeStatusLabel,
  summarizePrincipalAccess,
  validateNewUserInput,
} from './admin-helpers';
import type {
  AdminAuditEvent,
  AdminKbAccessMatrix,
  AdminUser,
  AgentRuntimesResponse,
} from './types';

interface AdminConsoleProps {
  knowledgeBaseId?: string;
  isSystemAdmin: boolean;
  currentUserId?: string;
}

export default function AdminConsole({
  knowledgeBaseId,
  isSystemAdmin,
  currentUserId,
}: AdminConsoleProps) {
  const [access, setAccess] = useState<AdminKbAccessMatrix | null>(null);
  const [users, setUsers] = useState<AdminUser[]>([]);
  const [runtimes, setRuntimes] = useState<AgentRuntimesResponse | null>(null);
  const [skills, setSkills] = useState<SkillDiscovery | null>(null);
  const [auditEvents, setAuditEvents] = useState<AdminAuditEvent[]>([]);
  const [auditLimit, setAuditLimit] = useState(25);
  const [loading, setLoading] = useState(true);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [auditReason, setAuditReason] = useState('Web 管理台调整权限');
  const [notice, setNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Create-user & password-reset form state
  const [newUsername, setNewUsername] = useState('');
  const [newDisplayName, setNewDisplayName] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [newIsAdmin, setNewIsAdmin] = useState(false);
  const [resetTargetId, setResetTargetId] = useState<string | null>(null);
  const [resetPassword, setResetPassword] = useState('');

  const loadAll = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
    setError(null);
    try {
      const [accessRes, usersRes, runtimesRes, skillsRes, eventsRes] = await Promise.all([
        knowledgeBaseId ? fetchAdminKbAccess(knowledgeBaseId, signal) : Promise.resolve(null),
        isSystemAdmin ? fetchAdminUsers(signal) : Promise.resolve([]),
        fetchAgentRuntimes(signal),
        fetchSkillStatus(signal),
        isSystemAdmin ? fetchAdminAuditEvents(auditLimit, signal) : Promise.resolve([]),
      ]);
      if (signal?.aborted) return;
      setAccess(accessRes);
      setUsers(usersRes);
      setRuntimes(runtimesRes);
      setSkills(skillsRes);
      setAuditEvents(eventsRes);
    } catch (cause) {
      if (!signal?.aborted) {
        setError(cause instanceof Error ? cause.message : '无法加载系统管理数据');
      }
    } finally {
      if (!signal?.aborted) setLoading(false);
    }
  }, [knowledgeBaseId, isSystemAdmin, auditLimit]);

  useEffect(() => {
    const controller = new AbortController();
    void loadAll(controller.signal);
    return () => controller.abort();
  }, [loadAll]);

  function effectiveReason(): string {
    return auditReason.trim() || 'Web 管理台调整权限';
  }

  async function runMutation(key: string, label: string, action: () => Promise<void>) {
    setBusyKey(key);
    setError(null);
    setNotice(null);
    try {
      await action();
      setNotice(label);
      await loadAll();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : '操作失败');
    } finally {
      setBusyKey(null);
    }
  }

  async function handleToggleRole(userId: string, role: string, active: boolean) {
    if (!knowledgeBaseId) return;
    const label = active ? `已撤销角色 ${role}` : `已授予角色 ${role}`;
    await runMutation(`role:${userId}:${role}`, label, async () => {
      if (active) {
        await revokeAdminKbRole(knowledgeBaseId, userId, role);
      } else {
        await assignAdminKbRole(knowledgeBaseId, userId, role, effectiveReason());
      }
    });
  }

  async function handleToggleRawRead(userId: string, sourceId: string, active: boolean) {
    if (!knowledgeBaseId) return;
    const label = active
      ? `已撤销 ${sourceId} 的 raw.read 授权`
      : `已授予 ${sourceId} 的 raw.read 授权`;
    await runMutation(`raw:${userId}:${sourceId}`, label, async () => {
      if (active) {
        await revokeAdminRawRead(knowledgeBaseId, userId, sourceId, effectiveReason());
      } else {
        await grantAdminRawRead(knowledgeBaseId, userId, sourceId, effectiveReason());
      }
    });
  }

  async function handleToggleSpecial(userId: string, permission: string, active: boolean) {
    if (!knowledgeBaseId) return;
    const label = active ? `已撤销特殊权限 ${permission}` : `已授予特殊权限 ${permission}`;
    await runMutation(`perm:${userId}:${permission}`, label, async () => {
      if (active) {
        await revokeAdminSpecialPermission(knowledgeBaseId, userId, permission, effectiveReason());
      } else {
        await grantAdminSpecialPermission(knowledgeBaseId, userId, permission, effectiveReason());
      }
    });
  }

  async function handleCreateUser(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const validationError = validateNewUserInput(newUsername, newPassword, effectiveReason());
    if (validationError) {
      setError(validationError);
      return;
    }
    await runMutation('create-user', `已创建本地账号 ${newUsername.trim()}`, async () => {
      await createAdminUser({
        username: newUsername.trim(),
        password: newPassword,
        display_name: newDisplayName.trim() || undefined,
        is_admin: newIsAdmin,
        reason: effectiveReason(),
      });
      setNewUsername('');
      setNewDisplayName('');
      setNewPassword('');
      setNewIsAdmin(false);
    });
  }

  async function handleToggleUserEnabled(user: AdminUser) {
    const nextEnabled = !user.enabled;
    if (!nextEnabled && user.user_id === currentUserId) {
      if (!window.confirm('确认停用当前正在使用的管理员账号？停用后当前会话会立即失效并退出登录。')) {
        return;
      }
    }
    await runMutation(
      `enable:${user.user_id}`,
      nextEnabled ? `已重新启用账号 ${user.username}` : `已停用账号 ${user.username}（现有会话已吊销）`,
      async () => {
        await setAdminUserEnabled(user.user_id, nextEnabled, effectiveReason());
      },
    );
  }

  async function handleResetPassword(user: AdminUser) {
    if (resetPassword.length < 12) {
      setError('新密码至少需要 12 个字符。');
      return;
    }
    await runMutation(
      `reset:${user.user_id}`,
      `已重置账号 ${user.username} 的密码并吊销其现有会话`,
      async () => {
        await resetAdminUserPassword(user.user_id, resetPassword, effectiveReason());
        setResetTargetId(null);
        setResetPassword('');
      },
    );
  }

  return (
    <main className="admin-console" aria-label="系统管理与权限">
      <header className="admin-console-header">
        <div>
          <span className="production-eyebrow"><ShieldCheck size={14} aria-hidden="true" /> ADMIN CONSOLE</span>
          <h1>系统管理与权限</h1>
          <p>
            {knowledgeBaseId
              ? <>管理当前知识库（<code>{knowledgeBaseId}</code>）的角色、Raw Source 授权{isSystemAdmin ? '、本地账号' : ''}及 Agent 运行时状态。</>
              : '管理本地账号、Agent 运行时及系统授权审计日志。'}
          </p>
        </div>
        <button
          type="button"
          className="icon-button"
          onClick={() => void loadAll()}
          disabled={loading}
          aria-label="刷新管理面板"
          title="刷新管理面板"
        >
          <RefreshCw size={16} aria-hidden="true" className={loading ? 'spin' : ''} />
        </button>
      </header>

      {error && <p className="production-notice is-error" role="alert"><AlertTriangle size={15} aria-hidden="true" /> {error}</p>}
      {notice && <p className="production-notice" role="status"><CheckCircle2 size={15} aria-hidden="true" /> {notice}</p>}

      {knowledgeBaseId && (
      <section className="admin-panel">
        <div className="admin-panel-heading">
          <h2>知识库授权矩阵 · <code>{knowledgeBaseId}</code></h2>
          <label className="admin-reason-field">
            <span>审计操作原因</span>
            <input
              type="text"
              value={auditReason}
              onChange={event => setAuditReason(event.target.value)}
              maxLength={200}
              placeholder="记录到授权审计日志的原因"
            />
          </label>
        </div>
        <p className="production-help">
          提示：即使是系统管理员，也必须显式授予对应 <code>raw.read</code> 权限后才能执行 Web Init、DeepQuery、知识生产或 MCP 源码读取。
        </p>

        {loading && !access ? (
          <p className="production-empty" role="status">正在加载权限矩阵…</p>
        ) : access && access.principals.length > 0 ? (
          <div className="admin-principal-list">
            {access.principals.map(principal => (
              <article key={principal.user_id} className={`admin-principal-card ${principal.enabled ? '' : 'is-disabled'}`}>
                <div className="admin-principal-top">
                  <div>
                    <strong>{principal.display_name}</strong>
                    <span className="admin-username">@{principal.username}</span>
                    {principal.is_admin && <span className="init-wizard-badge">系统管理员</span>}
                    {principal.user_id === currentUserId && <span className="init-wizard-badge">当前账号</span>}
                    {!principal.enabled && <span className="init-wizard-status is-error">已停用</span>}
                  </div>
                  <span className="admin-principal-summary">{summarizePrincipalAccess(principal)}</span>
                </div>

                <div className="admin-grant-group">
                  <span className="admin-grant-label">KB 角色</span>
                  <div className="admin-pill-row">
                    {access.available_roles.map(role => {
                      const active = principal.roles.includes(role);
                      return (
                        <button
                          key={role}
                          type="button"
                          className={`admin-toggle-pill ${active ? 'is-active' : ''}`}
                          aria-pressed={active}
                          aria-label={`${principal.username} ${ROLE_LABELS[role] ?? role}`}
                          disabled={busyKey !== null}
                          onClick={() => void handleToggleRole(principal.user_id, role, active)}
                        >
                          {ROLE_LABELS[role] ?? role}
                        </button>
                      );
                    })}
                  </div>
                </div>

                <div className="admin-grant-group">
                  <span className="admin-grant-label">Raw Source (<code>raw.read</code>)</span>
                  {access.configured_raw_sources.length === 0 ? (
                    <span className="admin-empty-inline">当前知识库未配置 Raw Source</span>
                  ) : (
                    <div className="admin-pill-row">
                      {access.configured_raw_sources.map(source => {
                        const active = principal.raw_sources.includes(source.id);
                        return (
                          <button
                            key={source.id}
                            type="button"
                            className={`admin-toggle-pill ${active ? 'is-active' : ''}`}
                            aria-pressed={active}
                            disabled={busyKey !== null}
                            onClick={() => void handleToggleRawRead(principal.user_id, source.id, active)}
                          >
                            {source.id} ({source.adapter})
                          </button>
                        );
                      })}
                    </div>
                  )}
                </div>

                {access.available_special_permissions.length > 0 && (
                <div className="admin-grant-group">
                  <span className="admin-grant-label">特殊权限</span>
                  <div className="admin-pill-row">
                    {access.available_special_permissions.map(permission => {
                      const active = principal.special_permissions.includes(permission);
                      return (
                        <button
                          key={permission}
                          type="button"
                          className={`admin-toggle-pill ${active ? 'is-active' : ''}`}
                          aria-pressed={active}
                          aria-label={`${principal.username} ${SPECIAL_PERMISSION_LABELS[permission] ?? permission}`}
                          disabled={busyKey !== null}
                          onClick={() => void handleToggleSpecial(principal.user_id, permission, active)}
                        >
                          {SPECIAL_PERMISSION_LABELS[permission] ?? permission}
                        </button>
                      );
                    })}
                  </div>
                </div>
                )}
              </article>
            ))}
          </div>
        ) : (
          <p className="production-empty">暂无本地账号。</p>
        )}
      </section>
      )}

      <div className="admin-two-col">
        {isSystemAdmin && (
        <section className="admin-panel">
          <div className="admin-panel-heading">
            <h2><Plus size={16} aria-hidden="true" /> 本地账号管理（{users.length} 个）</h2>
          </div>
          <form className="admin-create-user" onSubmit={event => void handleCreateUser(event)}>
            <div className="admin-form-grid">
              <label>
                <span>用户名</span>
                <input
                  type="text"
                  value={newUsername}
                  onChange={event => setNewUsername(event.target.value)}
                  placeholder="例如 alice.dev"
                  required
                />
              </label>
              <label>
                <span>显示名称（可选）</span>
                <input
                  type="text"
                  value={newDisplayName}
                  onChange={event => setNewDisplayName(event.target.value)}
                  placeholder="例如 Alice"
                />
              </label>
              <label>
                <span>初始密码（≥12 位）</span>
                <input
                  type="password"
                  value={newPassword}
                  onChange={event => setNewPassword(event.target.value)}
                  minLength={12}
                  required
                />
              </label>
            </div>
            <div className="admin-form-footer">
              <label className="admin-checkbox">
                <input
                  type="checkbox"
                  checked={newIsAdmin}
                  onChange={event => setNewIsAdmin(event.target.checked)}
                />
                <span>授予系统管理员权限</span>
              </label>
              <button
                type="submit"
                className="init-wizard-primary"
                disabled={busyKey !== null || !newUsername.trim() || newPassword.length < 12}
              >
                <Plus size={15} aria-hidden="true" />创建账号
              </button>
            </div>
          </form>

          <ul className="admin-user-list">
            {users.map(user => (
              <li key={user.user_id} className="admin-user-item">
                <div className="admin-user-row">
                  <div>
                    <strong>{user.display_name}</strong> <span>@{user.username}</span>
                    {user.is_admin && <span className="init-wizard-badge">管理员</span>}
                    {user.user_id === currentUserId && <span className="init-wizard-badge">当前</span>}
                  </div>
                  <div className="admin-user-actions">
                    <button
                      type="button"
                      className="init-wizard-secondary"
                      disabled={busyKey !== null}
                      aria-label={`重置 ${user.username} 密码`}
                      onClick={() => {
                        setResetTargetId(current => current === user.user_id ? null : user.user_id);
                        setResetPassword('');
                      }}
                    >
                      <KeyRound size={14} aria-hidden="true" />重置密码
                    </button>
                    <button
                      type="button"
                      className="init-wizard-secondary"
                      disabled={busyKey !== null}
                      aria-label={`${user.enabled ? '停用' : '启用'}账号 ${user.username}`}
                      onClick={() => void handleToggleUserEnabled(user)}
                    >
                      {user.enabled ? '停用账号' : '重新启用'}
                    </button>
                  </div>
                </div>
                {resetTargetId === user.user_id && (
                  <div className="admin-reset-row">
                    <input
                      type="password"
                      value={resetPassword}
                      onChange={event => setResetPassword(event.target.value)}
                      placeholder="输入新密码（≥12 位）"
                      minLength={12}
                      aria-label={`${user.username} 新密码`}
                    />
                    <button
                      type="button"
                      className="init-wizard-primary"
                      disabled={busyKey !== null || resetPassword.length < 12}
                      onClick={() => void handleResetPassword(user)}
                    >
                      确认重置
                    </button>
                  </div>
                )}
              </li>
            ))}
          </ul>
        </section>
        )}

        <section className="admin-panel">
          <div className="admin-panel-heading">
            <h2>Agent 运行时与环境状态</h2>
          </div>
          {runtimes && (
            <>
              <p className="production-help">默认 Runtime：<code>{runtimes.default_runtime}</code></p>
              <ul className="admin-runtime-list">
                {runtimes.runtimes.map(rt => (
                  <li key={rt.runtime_id}>
                    <div className="admin-runtime-top">
                      <strong>{rt.display_name}</strong>
                      <code>{rt.runtime_id}</code>
                    </div>
                    <div className="admin-runtime-badges">
                      <span className={`init-wizard-status ${rt.read_ready ? 'is-ready' : 'is-error'}`}>
                        只读: {runtimeStatusLabel(rt.read_status)}
                      </span>
                      <span className={`init-wizard-status ${rt.write_ready ? 'is-ready' : 'is-error'}`}>
                        写入: {runtimeStatusLabel(rt.write_status)}
                      </span>
                    </div>
                  </li>
                ))}
              </ul>
            </>
          )}
          {skills && (
            <div className="admin-skills-summary">
              <h3>全局 TRAE Skills 发现</h3>
              <ul>
                {skills.skills.map(item => (
                  <li key={item.name}>
                    <code>{item.name}</code>
                    <span className={`init-wizard-status ${item.installed ? 'is-ready' : 'is-error'}`}>
                      {item.installed ? '已发现' : item.status}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </section>
      </div>

      {isSystemAdmin && (
      <section className="admin-panel">
        <div className="admin-panel-heading">
          <h2>最近授权审计事件（最新 {auditEvents.length} 条）</h2>
          <label className="admin-reason-field">
            <span>显示条数</span>
            <select
              value={auditLimit}
              onChange={event => setAuditLimit(Number(event.target.value))}
              aria-label="审计日志显示条数"
            >
              <option value={25}>25 条</option>
              <option value={100}>100 条</option>
              <option value={500}>500 条</option>
            </select>
          </label>
        </div>
        {auditEvents.length === 0 ? (
          <p className="production-empty">暂无审计记录。</p>
        ) : (
          <div className="admin-audit-wrap">
            <table className="admin-audit-table">
              <thead>
                <tr>
                  <th>时间</th>
                  <th>操作者</th>
                  <th>动作</th>
                  <th>结果</th>
                  <th>目标</th>
                  <th>详情</th>
                  <th>原因</th>
                </tr>
              </thead>
              <tbody>
                {auditEvents.map(ev => (
                  <tr key={ev.event_id}>
                    <td><code>{ev.created_at.slice(0, 19).replace('T', ' ')}</code></td>
                    <td><code>{ev.actor_principal_id.slice(0, 18)}</code></td>
                    <td><code>{ev.action}</code></td>
                    <td><code>{ev.outcome}</code></td>
                    <td><code>{ev.target_id}</code></td>
                    <td><code>{ev.metadata && Object.keys(ev.metadata).length > 0 ? JSON.stringify(ev.metadata) : '—'}</code></td>
                    <td>{ev.reason ?? '—'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      )}
    </main>
  );
}
