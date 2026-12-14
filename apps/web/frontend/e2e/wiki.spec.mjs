import { test, expect } from '@playwright/test';

const kb = 'demo';
const original = 'a'.repeat(64);
const overview = { page_id: 'overview', title: '演示总览', path: 'index.md' };
const core = { page_id: 'core', title: '核心模块', path: 'modules/core.md' };
const pages = [overview, core];

async function fixture(page, { authenticated = true } = {}) {
  const state = {
    snapshot: original, chats: [], runs: [], deepRuns: [], deepEvents: [],
    reads: [], retiredViewRequests: [], online: true, deepqueryReady: true, authenticated,
  };
  const session = (chat, after = 0) => {
    const turns = state.runs.filter(run => run.request.input.chat_id === chat.chat_id);
    const last = turns.at(-1);
    const active = !!last && ['queued', 'running', 'cancel_requested'].includes(last.execution_status);
    return {
      ...chat, active, can_continue: !last || last.execution_status === 'completed',
      runner_available: true, after_turn: after, turn_count: turns.length, turns: turns.slice(after),
    };
  };
  await page.route('**/api/v1/**', async route => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const method = route.request().method();
    const send = json => route.fulfill({ json });
    const base = '/api/v1/knowledge-bases/demo';
    const user = {
      user_id: 'user-' + 'a'.repeat(32), username: 'wiki.admin',
      display_name: 'Wiki Admin', is_admin: true, enabled: true,
    };
    if (path === '/api/v1/auth/session') return send({
      authenticated: state.authenticated, ...(state.authenticated ? { user } : {}),
    });
    if (path === '/api/v1/auth/login' && method === 'POST') {
      state.authenticated = true;
      return send({ authenticated: true, user });
    }
    if (path === '/api/v1/auth/logout' && method === 'POST') {
      state.authenticated = false;
      return send({ authenticated: false });
    }
    if (path === '/api/v1/session') return send({ status: 'ready' });
    if (path === '/api/v1/skills') return send({
      runtime: 'trae-acp', agent_load_state: 'unknown',
      skills: [
        { name: 'wiki-query', status: 'available', installed: true, scopes: ['trae-cn-global'],
          fingerprint: 'a'.repeat(64), description: '只在 Wiki 中查询', message: '已发现' },
        { name: 'wiki-deepquery', status: 'missing', installed: false, scopes: [],
          fingerprint: null, description: null, message: '未安装' },
      ],
      note: '仅检查文件，不代表 Agent 已加载。',
    });
    if (path === '/api/v1/knowledge-bases') return send({
      config_status: 'loaded', config_file: 'config.yaml', errors: [],
      knowledge_bases: [{
        knowledge_base_id: kb, display_name: '演示知识库', path: 'examples/wiki',
        validation: { status: 'ready', checks: [], error_count: 0, warning_count: 0 },
      }],
    });
    if (path === base + '/deepquery-status') return send({
      knowledge_base_id: kb,
      status: state.deepqueryReady ? 'ready' : 'skill_missing',
      ready: state.deepqueryReady,
      skill: { name: 'wiki-deepquery', status: state.deepqueryReady ? 'available' : 'missing',
        installed: state.deepqueryReady, scopes: ['trae-cn-global'], fingerprint: 'b'.repeat(64),
        description: '使用 Wiki 和 Raw Source 调查', message: state.deepqueryReady ? '已发现' : '未安装' },
      raw_sources: [{ id: 'source-code', adapter: 'git', location: 'source-code', ref: 'main',
        status: 'available', message: '路径已授权且可读取' }],
      message: state.deepqueryReady ? 'Skill 文件和授权来源路径均可用' : 'wiki-deepquery Skill 不可用',
      revision_state: 'not_pinned', note: '仅预检，不代表 Agent 已加载 Skill。',
    });
    const deepSessions = base + '/deepquery-sessions';
    if (path === deepSessions || path.startsWith(deepSessions + '/')) {
      const sessions = state.deepRuns.filter(run => !run.request.input.parent_run_id).map(root => {
        const runs = [root];
        for (const run of state.deepRuns) {
          if (run.request.input.parent_run_id === runs.at(-1).run_id) runs.push(run);
        }
        const latest = runs.at(-1);
        return {
          session_id: root.run_id, knowledge_base_id: kb,
          snapshot_id: root.request.input.snapshot_id, title: root.request.input.question,
          created_at: '2026-12-05T09:00:00Z', updated_at: '2026-12-05T09:00:00Z',
          latest_run_id: latest.run_id, execution_status: latest.execution_status,
          outcome: latest.outcome, turn_count: runs.length, runs,
        };
      });
      if (path === deepSessions) return send({ sessions: sessions.map(({ runs, ...summary }) => summary) });
      const sessionId = path.slice(deepSessions.length + 1);
      return send(sessions.find(item => item.session_id === sessionId));
    }
    if (path === base + '/snapshot') return send({
      knowledge_base_id: kb, display_name: '演示知识库', snapshot_id: state.snapshot,
      page_count: 2, hidden_page_count: 0, warning_count: 0, pages, warnings: [],
    });
    if (path === base + '/assets') {
      return route.fulfill({
        status: 200,
        contentType: 'image/png',
        body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADUlEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC', 'base64'),
      });
    }
    if (path.startsWith(base + '/pages/')) {
      const item = pages.find(candidate => path.endsWith('/' + candidate.page_id));
      return send({
        ...item, knowledge_base_id: kb, snapshot_id: state.snapshot,
        markdown: item === overview
          ? '# 演示总览\n\n这里是演示入口。[阅读核心模块](modules/core.md)'
          : '# 核心模块\n\n启动流程：初始化后开始处理任务。\n\n![模块图](../assets/core.png)\n\n~~~mermaid\nflowchart TD\n  A[初始化] --> B[处理任务]\n~~~',
      });
    }
    if (path === base + '/graph' || path === base + '/search') {
      state.retiredViewRequests.push(path);
    }
    if (path === base + '/chat-status') return send({ runner_available: state.online });
    if (path === base + '/chats') {
      if (method === 'GET') return send({ chats: state.chats });
      const chat = {
        chat_id: 'chat-' + (state.chats.length + 1), knowledge_base_id: kb,
        snapshot_id: route.request().postDataJSON().snapshot_id,
        created_at: '2026-01-01T00:00:00Z', title: '',
      };
      state.chats.unshift(chat);
      return send(session(chat));
    }
    if (path.startsWith('/api/v1/chats/')) {
      const chat = state.chats.find(item => path.endsWith('/' + item.chat_id));
      const after = Number(url.searchParams.get('after_turn') || 0);
      state.reads.push(after);
      return send(session(chat, after));
    }
    if (path === '/api/v1/runs' && method === 'POST') {
      const request = route.request().postDataJSON();
      if (request.operation === 'deepquery') {
        const run = {
          run_id: 'deep-run-' + (state.deepRuns.length + 1), operation: 'deepquery', request,
          execution_status: 'queued', stage: 'awaiting_runner', runner_available: true,
          outcome: null, query_result: null,
        };
        state.deepRuns.push(run);
        state.deepEvents.push([]);
        return send(run);
      }
      const chat = state.chats.find(item => item.chat_id === request.input.chat_id);
      const previous = state.runs.filter(run => run.request.input.chat_id === chat.chat_id);
      const run = {
        run_id: 'run-' + (state.runs.length + 1), request, turn: previous.length + 1,
        created_at: '2026-12-05T10:00:00Z',
        preview: '', failure_message: null, execution_status: 'queued', stage: 'queued',
        runner_available: true, outcome: null, query_result: null,
      };
      state.runs.push(run);
      chat.last_activity_at = run.created_at;
      if (!chat.title) chat.title = request.input.question;
      return send(run);
    }
    if (path.endsWith('/events')) {
      const id = path.split('/').at(-2);
      const index = state.deepRuns.findIndex(item => item.run_id === id);
      return send({ run_id: id, events: state.deepEvents[index] ?? [], next_cursor: 0, has_more: false });
    }
    if (path.includes('/evidence/')) {
      const parts = path.split('/');
      const runId = parts.at(-3);
      const evidenceId = parts.at(-1);
      return send({
        run_id: runId, evidence_id: evidenceId, source_id: 'source-code',
        revision: 'd'.repeat(40), path: 'src/startup.c', line_start: 12, line_end: 18,
        file_sha256: 'f'.repeat(64), preview_start: 9, preview_end: 21,
        preview_lines: ['line 9', 'line 10', 'line 11', 'int main(void) {',
          '  return 0;', '}', 'line 15', 'line 16', 'line 17', 'line 18',
          'line 19', 'line 20', 'line 21'],
        preview_truncated: false, verified: true,
      });
    }
    if (path.startsWith('/api/v1/runs/') && method === 'GET') {
      const id = path.split('/').at(-1);
      const run = state.deepRuns.find(item => item.run_id === id);
      return run ? send(run) : route.fulfill({ status: 404, json: { detail: 'run not found' } });
    }
    if (path.endsWith('/cancel')) {
      const id = path.split('/').at(-2);
      const run = state.runs.find(item => item.run_id === id)
        ?? state.deepRuns.find(item => item.run_id === id);
      Object.assign(run, { execution_status: 'cancelled', stage: 'cancelled', preview: '' });
      return send(run);
    }
    return route.fulfill({ status: 404, json: { detail: 'unexpected API: ' + path } });
  });
  return state;
}

test('Local account gate supports login and logout', async ({ page }) => {
  await fixture(page, { authenticated: false });
  await page.goto('/');
  await expect(page.getByRole('heading', { name: 'Engineer Wiki' })).toBeVisible();
  await page.getByLabel('用户名').fill('wiki.admin');
  await page.getByLabel('密码').fill('correct horse battery staple');
  await page.getByRole('button', { name: '登录' }).click();
  await expect(page.getByRole('heading', { name: '对话', exact: true })).toBeVisible();
  await page.getByRole('button', { name: '退出登录' }).click();
  await expect(page.getByRole('heading', { name: 'Engineer Wiki' })).toBeVisible();
});

async function openWorkspace(page) {
  await page.goto('/');
  await expect(page.getByRole('heading', { name: '对话', exact: true })).toBeVisible();
  await expect(page.getByRole('combobox', { name: '对话模式' })).toHaveValue('query');
}

test('Workspace retires the graph view and keeps legacy article links usable', async ({ page }) => {
  const state = await fixture(page);
  await openWorkspace(page);
  await expect(page.getByRole('link', { name: '页面关系', exact: true })).toHaveCount(0);
  await expect(page.getByRole('heading', { name: '页面关系图' })).toHaveCount(0);
  await expect(page.getByRole('dialog')).toHaveCount(0);

  await page.goto('/?kb=demo&view=graph#page=overview');
  await expect(page).toHaveURL(/\?kb=demo&view=chat#page=overview$/);
  await page.getByRole('link', { name: '阅读核心模块' }).click();
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByRole('heading', { name: '核心模块' })).toBeVisible();
  await expect(dialog.getByRole('img', { name: '模块图' })).toBeVisible();
  await expect(dialog.getByRole('img', { name: '模块图' })).toHaveAttribute('src', /\/assets\?/);
  await expect(dialog.locator('.wiki-mermaid svg')).toBeVisible({ timeout: 15000 });
  await page.reload();
  await expect(dialog.getByRole('heading', { name: '核心模块' })).toBeVisible();
  await page.getByRole('button', { name: '关闭正文' }).click();
  await expect(page.getByRole('heading', { name: '对话', exact: true })).toBeVisible();
  expect(state.retiredViewRequests).toEqual([]);
});

test('Chat renders Markdown, retains history, cancels follow-up and rejects stale snapshot', async ({ page }) => {
  const state = await fixture(page);
  await openWorkspace(page);
  await expect(page.locator('.chat-skill-status')).toHaveCount(0);
  const input = page.getByLabel('问题', { exact: true });
  const mode = page.getByRole('combobox', { name: '对话模式' });
  await input.fill('介绍模块');
  await mode.selectOption('deepquery');
  await expect(mode).toBeFocused();
  await expect(page.getByLabel('深度对话问题')).toHaveValue('介绍模块');
  await mode.selectOption('query');
  await expect(input).toHaveValue('介绍模块');
  await page.getByRole('button', { name: '发送', exact: true }).click();
  await expect.poll(() => state.runs.length).toBe(1);
  await expect(page.getByRole('button', { name: '停止生成' })).toBeVisible();
  Object.assign(state.runs[0], {
    execution_status: 'completed', stage: 'completed', outcome: 'PASS',
    query_result: {
      outcome: 'PASS',
      answer: '## 模块职责\n\n**初始化**',
      snapshot_id: original,
      citations: [{ page_id: 'core' }],
    },
  });
  await expect(page.locator('.chat-markdown h2')).toHaveText('模块职责');
  await expect(page.getByRole('status', { name: '回答状态：回答完成（PASS）' })).toBeVisible();
  await expect(page).toHaveURL(/session=chat-1/);
  await expect(input).toHaveValue('');
  await input.fill('还没发送的追问');
  await page.reload();
  await expect(input).toHaveValue('还没发送的追问');
  await page.getByRole('button', { name: '用深度模式核查' }).click();
  const deepInput = page.getByLabel('深度对话问题');
  await expect(deepInput).toHaveValue('介绍模块');
  expect(state.deepRuns).toHaveLength(0);
  await page.reload();
  await expect(deepInput).toHaveValue('介绍模块');
  await page.getByRole('button', { name: /介绍模块/ }).click();
  await expect(input).toHaveValue('还没发送的追问');
  await expect(page.locator('.reader-query-citations')).toContainText('核心模块');
  await page.locator('.reader-query-citations').getByRole('button', { name: '核心模块' }).click();
  await expect(page.locator('.reader-article h1')).toHaveText('核心模块');
  await page.getByRole('button', { name: '关闭正文' }).click();
  await input.fill('继续追问');
  await page.getByRole('button', { name: '发送', exact: true }).click();
  await expect.poll(() => state.runs.length).toBe(2);
  await page.getByRole('button', { name: '停止生成' }).click();
  await expect(page.getByText('已取消', { exact: true })).toBeVisible();
  await expect.poll(() => state.reads.includes(1)).toBe(true);
  await expect(page.locator('.chat-markdown h2')).toHaveText('模块职责');
  await expect(input).toBeDisabled();

  state.snapshot = 'b'.repeat(64);
  await page.getByRole('button', { name: '重新验证快照' }).click();
  await expect(page.getByText('Wiki 快照已变化，历史回答仅供参考，请新建会话。')).toBeVisible();
  await expect(page.locator('.reader-query-citations').getByRole('button', { name: '核心模块' })).toBeDisabled();
  await page.getByRole('button', { name: '新建会话' }).click();
  await expect(input).toBeEnabled();
  const history = page.getByRole('complementary', { name: '历史会话' });
  const sessionButton = history.getByRole('button', { name: /介绍模块/ });
  await sessionButton.click();
  await expect(sessionButton).toHaveAttribute('aria-current', 'true');
  await expect(page.locator('.chat-markdown h2')).toHaveText('模块职责');
  await expect(input).toBeDisabled();
});

test('Chat displays every query outcome independently from execution status', async ({ page }) => {
  const state = await fixture(page);
  await openWorkspace(page);

  const input = page.getByLabel('问题', { exact: true });
  const send = page.getByRole('button', { name: '发送', exact: true });
  const cases = [
    { outcome: 'PASS', label: '回答完成', detail: '已绑定可核对的 Wiki 页面引用', citations: [{ page_id: 'core' }] },
    { outcome: 'PARTIAL', label: '部分回答', detail: '当前 Wiki 资料不足以完整回答', citations: [{ page_id: 'core' }] },
    { outcome: 'BLOCKED', label: '无法回答', detail: '查询受到限制，未能完成', citations: [] },
    { outcome: 'FAIL', label: '查询失败', detail: '未能生成有效的查询结果', citations: [] },
  ];

  for (const [index, scenario] of cases.entries()) {
    await expect(input).toBeEnabled();
    await input.fill('验证查询结果状态：' + scenario.outcome);
    await expect(send).toBeEnabled();
    await send.click();
    await expect.poll(() => state.runs.length).toBe(index + 1);
    Object.assign(state.runs[index], {
      execution_status: 'completed',
      stage: 'completed',
      outcome: scenario.outcome,
      query_result: {
        outcome: scenario.outcome,
        answer: '测试结果：' + scenario.outcome,
        snapshot_id: original,
        citations: [...scenario.citations],
      },
    });

    const status = page.getByRole('status', {
      name: `回答状态：${scenario.label}（${scenario.outcome}）`,
    });
    await expect(status).toBeVisible();
    await expect(status).toContainText(scenario.detail);
  }
});

test('Narrow workspace exposes chat directly and prevents submitting while offline', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const state = await fixture(page);
  state.online = false;
  await openWorkspace(page);
  await page.reload();
  await expect(page.getByRole('combobox', { name: '对话模式' })).toHaveValue('query');
  const historyToggle = page.getByRole('button', { name: '历史会话', exact: true });
  await expect(historyToggle).toHaveAttribute('aria-expanded', 'false');
  await historyToggle.click();
  await expect(page.getByRole('complementary', { name: '历史会话' }).getByText('暂无历史会话')).toBeVisible();
  await historyToggle.click();
  await expect(page.getByText('对话服务离线。启动 TRAE Query Worker 后即可发送。')).toBeVisible();
  await page.getByLabel('问题', { exact: true }).fill('测试问题');
  const send = page.getByRole('button', { name: '发送', exact: true });
  await expect(send).toBeDisabled();
  expect(state.runs).toHaveLength(0);
  state.online = true;
  await expect(send).toBeEnabled({ timeout: 7000 });
});


test('DeepQuery runs as a separate investigation and displays verified Raw evidence', async ({ page }) => {
  const state = await fixture(page);
  await openWorkspace(page);
  await expect(page.getByText(/从 Wiki 里找答案/)).toBeVisible();
  const mode = page.getByRole('combobox', { name: '对话模式' });
  await mode.selectOption('deepquery');
  await expect(mode).toHaveValue('deepquery');
  await expect(page.getByRole('heading', { name: '对话', exact: true })).toBeVisible();
  await expect(page.getByRole('complementary', { name: '历史会话' })).toHaveCount(1);
  await expect(page.getByText(/查阅代码和核对证据可能需要更长时间/)).toBeVisible();
  await page.getByRole('button', { name: '追踪启动流程' }).click();
  await expect(page.getByLabel('深度对话问题')).toHaveValue(/关键调用链/);
  await expect(page.locator('.deepquery-source-list')).toBeHidden();
  await page.getByText('来源与设置', { exact: true }).click();
  await expect(page.locator('.deepquery-source-list')).toBeVisible();
  await expect(page.locator('.deepquery-source-list')).toContainText('source-code');
  await expect(page.locator('.deepquery-source-list')).toContainText('Git');

  await page.getByText('来源与设置', { exact: true }).click();
  await page.getByLabel('深度对话问题').fill('分析启动流程，并给出源码证据');
  await page.getByRole('button', { name: '发送', exact: true }).click();
  await expect.poll(() => state.deepRuns.length).toBe(1);
  const run = state.deepRuns[0];
  Object.assign(run, {
    execution_status: 'completed',
    stage: 'finished',
    outcome: 'PASS',
    query_result: {
      outcome: 'PASS',
      answer: '## 启动流程\n\n启动入口位于 **startup.c**。',
      evidence_contract_version: 1,
      wiki_snapshot_id: original,
      raw_snapshot_id: 'c'.repeat(64),
      raw_sources: [{
        source_id: 'source-code', adapter: 'git', revision: 'd'.repeat(40),
        file_count: 1, total_bytes: 42, loaded_file_count: 1, loaded_bytes: 42,
      }],
      citations: [{
        evidence_id: 'e'.repeat(64), source_id: 'source-code', revision: 'd'.repeat(40),
        path: 'src/startup.c', line_start: 12, line_end: 18, line_count: 120,
        file_sha256: 'f'.repeat(64), verified: true,
        preview_start: 9, preview_end: 21,
        preview_lines: ['line 9', 'line 10', 'line 11', 'int main(void) {',
          '  return 0;', '}', 'line 15', 'line 16', 'line 17', 'line 18',
          'line 19', 'line 20', 'line 21'],
        preview_truncated: false,
      }],
    },
  });
  state.deepEvents[0].push({
    event_id: 1, run_id: run.run_id, cursor: 1, event_type: 'run.completed',
    stage: 'finished', level: 'info', message: 'DeepQuery 已结束。',
    created_at: '2026-12-05T09:00:00Z',
  });

  await expect(page.locator('.deepquery-answer h2')).toHaveText('启动流程');
  await expect(page.locator('.deepquery-result-status')).toContainText('证据充分');
  await expect(page.locator('.deepquery-evidence-item')).toBeHidden();
  await page.getByText('已验证证据 · 1 条', { exact: true }).click();
  await expect(page.locator('.deepquery-evidence-item')).toContainText('服务端已验证');
  await expect(page.locator('.deepquery-evidence-item')).toContainText('src/startup.c');
  await expect(page.locator('.deepquery-evidence-item')).toContainText('行 12–18');
  await expect(page.locator('.deepquery-evidence-item')).toContainText('d'.repeat(40));
  await page.getByRole('button', { name: '查看证据上下文' }).click();
  await expect(page.locator('.deepquery-source-preview')).toContainText('Revision 固定');
  await expect(page.locator('.deepquery-source-preview')).toContainText('int main(void) {');
  await expect(page.locator('.deepquery-source-line.is-cited')).toHaveCount(7);
  await page.getByText('证据完整性信息').click();
  await expect(page.locator('.deepquery-evidence-integrity')).toContainText('e'.repeat(64));
  await expect(page.locator('.deepquery-snapshot-meta')).toContainText(original);

  await page.getByLabel('深度对话问题').fill('刚才提到的入口由谁调用？');
  await page.getByRole('button', { name: '发送', exact: true }).click();
  await expect.poll(() => state.deepRuns.length).toBe(2);
  const followup = state.deepRuns[1];
  expect(followup.request.input.parent_run_id).toBe(run.run_id);
  Object.assign(followup, {
    execution_status: 'completed',
    stage: 'finished',
    outcome: 'PARTIAL',
    query_result: {
      outcome: 'PARTIAL',
      answer: '调用关系仍需进一步核实。',
      citations: [],
      evidence_contract_version: 1,
      wiki_snapshot_id: original,
      raw_snapshot_id: 'a'.repeat(64),
      parent_run_id: run.run_id,
      raw_sources: [],
    },
  });
  const answers = page.locator('.deepquery-turn .deepquery-answer');
  await expect(answers.last()).toContainText('调用关系仍需进一步核实。');
  state.chats.push({
    chat_id: 'query-history', knowledge_base_id: kb, snapshot_id: original,
    title: '已有普通会话', created_at: '2026-12-04T09:00:00Z',
  });
  await page.reload();
  await page.getByRole('complementary', { name: '历史会话' })
    .getByRole('button', { name: /分析启动流程，并给出源码证据/ }).click();
  await expect(page.getByRole('button', { name: /已有普通会话/ })).toBeVisible();
  await expect(page.getByRole('combobox', { name: '对话模式' })).toHaveCount(0);
  await expect(page.getByText('深度 · 新建会话可切换')).toBeVisible();
  await expect(answers).toHaveCount(2);
  await expect(answers.first()).toContainText('启动入口位于');
  await expect(answers.last()).toContainText('调用关系仍需进一步核实。');
  await page.getByRole('button', { name: /已有普通会话/ }).click();
  await expect(page.getByText('普通 · 新建会话可切换')).toBeVisible();
  await expect(page.getByRole('button', { name: /分析启动流程，并给出源码证据/ })).toBeVisible();
  await page.getByRole('button', { name: '新建会话' }).click();
  await expect(page.getByRole('combobox', { name: '对话模式' })).toHaveValue('query');
});

test('DeepQuery stays unavailable when preflight does not find the Skill', async ({ page }) => {
  const state = await fixture(page);
  state.deepqueryReady = false;
  await openWorkspace(page);
  await page.goto('/?view=deepquery');
  await expect(page.getByRole('combobox', { name: '对话模式' })).toHaveValue('deepquery');
  await expect(page.getByRole('status').filter({ hasText: 'wiki-deepquery Skill 不可用' })).toBeVisible();
  await expect(page.getByRole('button', { name: '发送', exact: true })).toBeDisabled();
  await page.getByLabel('深度对话问题').fill('分析启动流程');
  await expect(page.getByRole('button', { name: '发送', exact: true })).toBeDisabled();
  expect(state.deepRuns).toHaveLength(0);
});

test('A short landscape viewport preserves room for the answer and composer', async ({ page }) => {
  await page.setViewportSize({ width: 844, height: 390 });
  await fixture(page);
  await page.goto('/?view=deepquery');
  await expect(page.getByRole('button', { name: '历史会话', exact: true })).toHaveAttribute('aria-expanded', 'false');
  const transcript = await page.locator('.chat-transcript').boundingBox();
  const send = await page.getByRole('button', { name: '发送', exact: true }).boundingBox();
  expect(transcript.height).toBeGreaterThanOrEqual(90);
  expect(send.y + send.height).toBeLessThanOrEqual(390);
});
