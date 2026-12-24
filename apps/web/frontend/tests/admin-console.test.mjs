import test from 'node:test';
import assert from 'node:assert/strict';
import {
  ROLE_LABELS,
  SPECIAL_PERMISSION_LABELS,
  runtimeStatusLabel,
  summarizePrincipalAccess,
  validateNewUserInput,
} from '../src/admin-helpers.ts';

test('runtimeStatusLabel maps readiness codes cleanly', () => {
  assert.equal(runtimeStatusLabel('available'), '就绪');
  assert.equal(runtimeStatusLabel('not_configured'), '未配置');
  assert.equal(runtimeStatusLabel('unsupported'), '不支持');
  assert.equal(runtimeStatusLabel('executable_not_found'), '未找到可执行文件');
});

test('validateNewUserInput enforces username format, password length, and audit reason', () => {
  assert.match(validateNewUserInput('ab', '123456789012', 'ok') ?? '', /用户名/);
  assert.match(validateNewUserInput('alice.dev', 'short', 'ok') ?? '', /12/);
  assert.match(validateNewUserInput('alice.dev', '123456789012', '   ') ?? '', /原因/);
  assert.equal(validateNewUserInput('alice.dev', 'correct horse battery', 'onboard'), null);
});

test('summarizePrincipalAccess summarizes roles, raw grants, and special permissions', () => {
  assert.equal(
    summarizePrincipalAccess({
      user_id: 'user_1',
      principal_id: 'principal_1',
      username: 'alice',
      display_name: 'Alice',
      is_admin: true,
      enabled: true,
      roles: ['reader', 'producer'],
      raw_sources: ['code-repo'],
      special_permissions: ['kb.declassify'],
    }),
    '系统管理员 · 2 个角色 · 1 个 Raw 授权 · 1 项特殊权限',
  );
  assert.equal(
    summarizePrincipalAccess({
      user_id: 'user_2',
      principal_id: 'principal_2',
      username: 'bob',
      display_name: 'Bob',
      is_admin: false,
      enabled: true,
      roles: [],
      raw_sources: [],
      special_permissions: [],
    }),
    '尚未分配当前知识库权限',
  );
  assert.ok(ROLE_LABELS.producer);
  assert.ok(SPECIAL_PERMISSION_LABELS['kb.declassify']);
});
