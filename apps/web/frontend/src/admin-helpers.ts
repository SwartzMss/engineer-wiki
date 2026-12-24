import type { AdminKbAccessPrincipal } from './types';

export const ROLE_LABELS: Record<string, string> = {
  reader: '读者 (reader)',
  producer: '生产 (producer)',
  reviewer: '审核 (reviewer)',
  publisher: '发布 (publisher)',
  admin: 'KB 管理 (admin)',
};

export const SPECIAL_PERMISSION_LABELS: Record<string, string> = {
  'kb.declassify': '全员可读授权 (kb.declassify)',
  'kb.dependency.reduce': '依赖降级批准 (kb.dependency.reduce)',
};

const USERNAME_RE = /^[a-zA-Z0-9][a-zA-Z0-9._-]{2,63}$/;

export function runtimeStatusLabel(status: string): string {
  if (status === 'available') return '就绪';
  if (status === 'not_configured') return '未配置';
  if (status === 'unsupported') return '不支持';
  return '未找到可执行文件';
}

export function validateNewUserInput(
  username: string,
  password: string,
  reason: string,
): string | null {
  const trimmedUser = username.trim();
  if (!USERNAME_RE.test(trimmedUser)) {
    return '用户名需为 3–64 位字母、数字、点、下划线或连字符，且以字母或数字开头。';
  }
  if (password.length < 12) {
    return '初始密码至少需要 12 个字符。';
  }
  if (!reason.trim()) {
    return '请填写创建账号的审计原因。';
  }
  return null;
}

export function summarizePrincipalAccess(principal: AdminKbAccessPrincipal): string {
  const parts: string[] = [];
  if (principal.is_admin) parts.push('系统管理员');
  if (principal.roles.length > 0) parts.push(`${principal.roles.length} 个角色`);
  if (principal.raw_sources.length > 0) parts.push(`${principal.raw_sources.length} 个 Raw 授权`);
  if (principal.special_permissions.length > 0) {
    parts.push(`${principal.special_permissions.length} 项特殊权限`);
  }
  return parts.length > 0 ? parts.join(' · ') : '尚未分配当前知识库权限';
}
