import { test, expect } from '@playwright/test';

const kb = 'demo';
const original = 'a'.repeat(64);
const overview = { page_id: 'overview', title: '演示总览', path: 'index.md' };
const core = { page_id: 'core', title: '核心模块', path: 'modules/core.md' };
const pages = [overview, core];

async function fixture(page, {
  authenticated = true,
  auditTrace = false,
  richImpact = false,
  unimported = false,
  admin = false,
  nonTraeRuntime = false,
} = {}) {
  const candidateId = 'candidate_' + '1'.repeat(32);
  const approvalId = 'approval_' + '2'.repeat(32);
  const baseSnapshotId = original;
  const candidateSnapshotId = 'sha256:' + 'b'.repeat(64);
  const candidate = {
    candidate_id: candidateId, job_id: 'job_' + '3'.repeat(32), knowledge_base_id: kb,
    operation: 'update', base_snapshot_id: baseSnapshotId, base_release_sequence: 1,
    candidate_snapshot_id: candidateSnapshotId, job_input_revision_set_id: 'c'.repeat(64),
    candidate_evidence_revision_set_id: 'd'.repeat(64), dependency_manifest_id: 'e'.repeat(64),
    visibility_manifest_id: 'f'.repeat(64), base_dependency_manifest_id: '1'.repeat(64),
    base_visibility_manifest_id: '2'.repeat(64), status: 'pending_review',
    created_at: '2026-12-16T00:00:00Z',
  };
  const aiFindingId = 'ai_finding_' + '3'.repeat(64);
  const reviewDetail = {
    candidate,
    dependency_manifest: { raw_source_ids: ['source-a'], path_dependencies: [] },
    visibility_manifest: {
      visibility_mode: 'source_intersection', target_scope: 'kb_readers_with_all_raw_grants',
      raw_source_ids: ['source-a'], classification_status: 'complete',
    },
    base_dependency_manifest: { raw_source_ids: [], path_dependencies: [] },
    base_visibility_manifest: { visibility_mode: 'kb_readers' },
    diff: {
      summary: { added: 0, modified: 1, deleted: 0 },
      files: [{
        path: 'index.md', change_type: 'modified', base_sha256: 'a'.repeat(64),
        candidate_sha256: 'b'.repeat(64),
        diff: '--- base/index.md\\n+++ candidate/index.md\\n@@ -1 +1 @@\\n-# Old\\n+# Updated Wiki\\n',
        diff_unavailable_reason: null,
      }],
      truncated: false, diff_budget_bytes: 524288,
    },
    review_round: { review_round_id: 'review_round_' + '4'.repeat(32), round_number: 1, status: 'open', policy_version: '1' },
    reports: {
      lint: { report_id: 'report_' + '5'.repeat(32), report_type: 'lint', status: 'PASS',
        deterministic_status: 'PASS', summary: { errors: 0, warnings: 0 }, findings: [], limitations: [] },
      source_verification: { report_id: 'report_' + '6'.repeat(32), report_type: 'source_verification',
        status: 'BLOCKED', summary: 'One historical Evidence revision is unavailable.',
        coverage: { total: 1, verified: 0, unverified: 1, contradicted: 0 },
        findings: [{
          finding_id: 'finding_' + '4'.repeat(64), path: 'index.md', source_id: 'source-a',
          revision: 'sha256:' + 'a'.repeat(64),
          locator: 'filesystem.line_range(README.md#L1-L1)',
          status: 'unverified', failure_code: 'REVISION_UNAVAILABLE',
          criticality: 'unclassified', reason: 'The exact historical revision is unavailable.',
          footnote_id: 'startup',
          statement_excerpt: 'The startup manager initializes the service graph.[^startup]',
        }],
        unknown_paths: [] },
      ai_review: { report_id: 'report_' + '7'.repeat(32), report_type: 'ai_review',
        status: 'PARTIAL', outcome: 'PASS', summary: 'Independent review completed.',
        findings: [{ finding_id: aiFindingId, severity: 'minor', path: 'index.md', message: 'Minor wording suggestion.' }] },
      agent_runtime: { report_id: 'report_' + '8'.repeat(32), report_type: 'agent_runtime',
        status: 'UNKNOWN', agent_load_state: 'unknown', summary: 'Skill load event is not observable.' },
    },
    decisions: [],
  };
  const releaseHead = {
    current_snapshot_id: baseSnapshotId, current_visibility_manifest_id: '2'.repeat(64),
    release_sequence: 1, status: 'published', updated_at: '2026-12-15T00:00:00Z',
    updated_by: 'user-test',
  };
  const initialRelease = {
    release_id: 'release_' + '9'.repeat(32), knowledge_base_id: kb, sequence: 1,
    action: 'initial_import', from_snapshot_id: null, to_snapshot_id: baseSnapshotId,
    target_visibility_manifest_id: '2'.repeat(64), rollback_target_release_id: null,
    base_release_sequence: null, candidate_id: null, approval_id: null,
    idempotency_key: 'initial-import-001', actor_principal_id: 'user-test',
    reason: 'Initial test import', created_at: '2026-12-15T00:00:00Z',
  };
  const state = {
    snapshot: original, chats: [], runs: [], deepRuns: [], deepEvents: [],
    reads: [], retiredViewRequests: [], online: true, deepqueryReady: true,
    authenticated,
    admin,
    initialized: !unimported,
    initRequest: null,
    adminUsers: [
      {
        user_id: 'user_' + 'a'.repeat(32),
        username: 'wiki.admin',
        display_name: 'Wiki Admin',
        is_admin: true,
        enabled: true,
        created_at: '2026-12-15T00:00:00Z',
        last_login_at: '2026-12-24T00:00:00Z',
      },
    ],
    adminRoles: ['reader'],
    adminRawGrants: [],
    adminSpecialPermissions: [],
    adminAuditEvents: [],
    reviewCandidates: [candidate],
    reviewDetail,
    releaseHead,
    releases: [initialRelease],
    reviewDecisionRequest: null,
    publishRequest: null,
    productionJobRequest: null,
    productionJob: null,
    productionJobs: [],
    productionJobEvents: [],
    productionJobPolls: 0,
    rawImpactRequest: null,
    reworkCandidate: null,
    reworkCandidateDetail: null,
    approvalId,
    aiFindingId,
  };
  if (auditTrace) {
    state.reviewDetail.candidate.status = 'published';
    state.reviewDetail.candidate.candidate_snapshot_id = original;
    state.reviewCandidates[0].status = 'published';
    state.reviewCandidates[0].candidate_snapshot_id = original;
    state.reviewDetail.reports.source_verification.findings[0].path = 'modules/core.md';
    state.releaseHead.current_snapshot_id = original;
    state.releaseHead.release_sequence = 2;
    state.releases.unshift({
      release_id: 'release_' + '8'.repeat(32), knowledge_base_id: kb, sequence: 2,
      action: 'publish', from_snapshot_id: baseSnapshotId, to_snapshot_id: original,
      target_visibility_manifest_id: state.reviewDetail.candidate.visibility_manifest_id,
      rollback_target_release_id: null, base_release_sequence: 1, candidate_id: candidateId,
      approval_id: approvalId, idempotency_key: 'publish-audit-test',
      actor_principal_id: 'user-test', reason: 'Publish reviewed candidate',
      created_at: '2026-12-16T00:20:00Z',
    });
  }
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
    if (path === '/api/v1/auth/session') return send(state.authenticated
      ? { authenticated: true, user: { user_id: 'user_' + 'a'.repeat(32), username: state.admin ? 'wiki.admin' : 'wiki.reader',
          display_name: state.admin ? 'Wiki Admin' : 'Wiki Reader', is_admin: state.admin, enabled: true }, csrf_token: 'test-csrf' }
      : { authenticated: false });
    if (path === '/api/v1/auth/login' && method === 'POST') {
      state.authenticated = true;
      return send({ authenticated: true, user: { user_id: 'user_' + 'a'.repeat(32), username: state.admin ? 'wiki.admin' : 'wiki.reader',
        display_name: state.admin ? 'Wiki Admin' : 'Wiki Reader', is_admin: state.admin, enabled: true }, csrf_token: 'test-csrf' });
    }
    if (path === '/api/v1/auth/logout' && method === 'POST') {
      state.authenticated = false;
      return send({ authenticated: false });
    }
    if (path === '/api/v1/auth/principal') return send({
      principal: { principal_id: 'principal_' + 'a'.repeat(32) },
      knowledge_base_id: url.searchParams.get('knowledge_base_id'),
      roles: state.admin ? ['admin'] : ['reader'],
    });
    if (path === '/api/v1/session') return send({ status: 'ready' });
    if (path === '/api/v1/skills') return send({
      runtime: nonTraeRuntime ? 'claude-acp' : 'trae-acp',
      require_skills: !nonTraeRuntime,
      agent_load_state: 'unknown',
      skills: [
        { name: 'wiki-query', status: nonTraeRuntime ? 'missing' : 'available', installed: !nonTraeRuntime, scopes: nonTraeRuntime ? [] : ['trae-cn-global'],
          fingerprint: nonTraeRuntime ? null : 'a'.repeat(64), description: '只在 Wiki 中查询', message: nonTraeRuntime ? '未安装' : '已发现' },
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
    if (path === base + '/production-jobs' && method === 'GET') {
      return send({ knowledge_base_id: kb, jobs: state.productionJobs });
    }
    if (path === base + '/candidates') return send({
      knowledge_base_id: kb, candidates: state.reviewCandidates,
    });
    if (path === base + '/raw-impact') {
      if (richImpact) {
        return send({
          knowledge_base_id: kb,
          snapshot_id: original,
          release_sequence: 1,
          checked_at: '2026-12-24T01:00:00Z',
          status: 'changes_detected',
          summary: {
            source_count: 1, changed_source_count: 1, unknown_source_count: 0,
            affected_page_count: 2, transitive_affected_page_count: 1,
            unknown_page_count: 0, unaffected_reference_count: 0,
            line_drift_warning_count: 1, orphan_page_count: 1,
            needs_revision_bump_page_count: 1, code_intel_enabled: true,
          },
          sources: [{
            source_id: 'source-a', adapter: 'git', previous_revisions: ['a'.repeat(40)],
            current_revision: 'b'.repeat(40), status: 'changed', changed_file_count: 2,
            affected_reference_count: 2, transitive_affected_reference_count: 1, unknown_reference_count: 0,
            code_intel: {
              status: 'analyzed',
              directly_affected_symbol_count: 2,
              propagated_caller_count: 1,
              propagated_file_count: 1,
              affected_concepts: [{ concept_id: 'concept:boot', name: 'Startup Core', status: 'verified', matched_files: ['src/entry.py'] }],
              unindexed_or_unknown_files: ['config/settings.yaml'],
            },
            message: '存在直接变更的 Evidence 文件及通过代码调用图传播命中的间接关联 Evidence。',
          }],
          pages: [
            {
              path: 'index.md', title: '演示总览', classification: 'raw_derived',
              status: 'affected', freshness: 'stale_direct',
              affected_reference_count: 1, direct_affected_reference_count: 1,
              transitive_affected_reference_count: 0, unknown_reference_count: 0,
              references: [{
                page_path: 'index.md', source_id: 'source-a', previous_revision: 'a'.repeat(40),
                current_revision: 'b'.repeat(40), locator: 'git.line_range(src/boot.py#L1-L2)',
                raw_path: 'src/boot.py', footnote_id: 'boot',
                statement_excerpt: '调用 `compute_timeout()` 初始化启动。',
                status: 'affected', impact_kind: 'direct', propagation_paths: [],
                line_drift: {
                  status: 'drifted', cited_line_start: 1, cited_line_end: 2, current_total_lines: 20,
                  checked_symbols: ['compute_timeout'], missing_symbols: ['compute_timeout'],
                  suggested_line: 17, line_delta: 16, cited_slice_changed: true,
                  message: '符号 compute_timeout 已从 L1-L2 漂移至第 17 行（偏移 +16 行），建议核对 Locator。',
                },
                reason: 'Evidence 引用的 Raw 文件在新 Revision 中发生变化。',
              }],
            },
            {
              path: 'arch/entry.md', title: '启动入口', classification: 'raw_derived',
              status: 'affected', freshness: 'stale_transitive',
              affected_reference_count: 1, direct_affected_reference_count: 0,
              transitive_affected_reference_count: 1, unknown_reference_count: 0,
              references: [{
                page_path: 'arch/entry.md', source_id: 'source-a', previous_revision: 'a'.repeat(40),
                current_revision: 'b'.repeat(40), locator: 'git.line_range(src/entry.py#L1-L4)',
                raw_path: 'src/entry.py', footnote_id: 'entry',
                statement_excerpt: '入口编排调用下游超时计算。',
                status: 'affected', impact_kind: 'transitive_code_intel',
                propagation_paths: [{
                  kind: 'caller', symbol_id: 'src/entry.py::entry_boot', name: 'entry_boot',
                  distance: 1, call_site_locator: 'git.line_range(src/entry.py#L4-L4)',
                }],
                line_drift: { status: 'aligned' },
                reason: '直接引用的 Raw 文件内容未变，但代码调用图传播显示其调用或导入了本次变更的符号/文件（间接影响）。',
              }],
            },
          ],
          diagnostics: {
            freshness_counts: {
              fresh: 0, needs_revision_bump: 1, stale_direct: 1,
              stale_transitive: 1, unknown: 0, untracked: 1,
            },
            line_drift_warnings: [{
              page_path: 'index.md', page_title: '演示总览', source_id: 'source-a',
              locator: 'git.line_range(src/boot.py#L1-L2)', status: 'drifted',
              missing_symbols: ['compute_timeout'], suggested_line: 17, line_delta: 16,
              message: '符号 compute_timeout 已从 L1-L2 漂移至第 17 行（偏移 +16 行），建议核对 Locator。',
            }],
            orphan_pages: [{
              path: 'orphan/stray.md', title: '未入索引页',
              reason: '未从入口页 index.md 通过相对链接可达（孤儿页面）。',
            }],
          },
          limitations: ['Git 以文件级 Blob SHA 比较。'],
        });
      }
      return send({
      knowledge_base_id: kb,
      snapshot_id: original,
      release_sequence: 1,
      checked_at: '2026-12-16T01:00:00Z',
      status: 'changes_detected',
      summary: {
        source_count: 1, changed_source_count: 1, unknown_source_count: 0,
        affected_page_count: 1, unknown_page_count: 1, unaffected_reference_count: 0,
      },
      sources: [{
        source_id: 'source-a', adapter: 'git', previous_revisions: ['a'.repeat(40)],
        current_revision: 'b'.repeat(40), status: 'changed', changed_file_count: 2,
        affected_reference_count: 1, unknown_reference_count: 1,
        message: '至少一条已引用 Evidence 的 Raw 文件发生变化。',
      }],
      pages: [
        {
          path: 'index.md', title: '演示总览', classification: 'raw_derived',
          status: 'affected', affected_reference_count: 1, unknown_reference_count: 0,
          references: [{
            page_path: 'index.md', source_id: 'source-a', previous_revision: 'a'.repeat(40),
            current_revision: 'b'.repeat(40), locator: 'git.line_range(src/boot.cpp#L1-L2)',
            raw_path: 'src/boot.cpp', footnote_id: 'boot',
            statement_excerpt: '启动管理器初始化服务图。',
            status: 'affected', reason: 'Evidence 引用的 Raw 文件在新 Revision 中发生变化。',
          }],
        },
        {
          path: 'modules/core.md', title: '核心模块', classification: 'raw_derived',
          status: 'unknown', affected_reference_count: 0, unknown_reference_count: 1,
          references: [{
            page_path: 'modules/core.md', source_id: 'source-a', previous_revision: null,
            current_revision: 'b'.repeat(40), locator: null, raw_path: null,
            footnote_id: null, statement_excerpt: null,
            status: 'unknown', reason: '页面声明依赖该 Raw Source，但没有可定位的 Evidence Revision / Locator。',
          }],
        },
      ],
      limitations: ['Git 以文件级 Blob SHA 比较。'],
      });
    }
    if (path === base + '/releases') return send({
      knowledge_base_id: kb, head: state.releaseHead, releases: state.releases,
    });
    if (path === '/api/v1/candidates/' + state.reviewDetail.candidate.candidate_id && method === 'GET') {
      return send(state.reviewDetail);
    }
    if (state.reworkCandidate && path === '/api/v1/candidates/' + state.reworkCandidate.candidate_id && method === 'GET') {
      return send(state.reworkCandidateDetail);
    }
    if (path === '/api/v1/production-jobs' && method === 'POST') {
      const request = route.request().postDataJSON();
      state.productionJobRequest = request;
      state.productionJob = {
        job_id: 'job_' + 'c'.repeat(32), knowledge_base_id: kb, operation: request.operation,
        request: request.request, base_snapshot_id: state.releaseHead.current_snapshot_id,
        base_release_sequence: state.releaseHead.release_sequence, status: 'queued',
        active_attempt_id: 'attempt_' + 'd'.repeat(32), attempt_generation: 1,
        lease_generation: 1, cancel_requested_at: null,
        active_attempt: {
          attempt_id: 'attempt_' + 'd'.repeat(32), attempt_no: 1, status: 'running',
          error_message: null,
        },
        created_at: '2026-12-16T00:30:00Z', updated_at: '2026-12-16T00:30:00Z',
        delivered_at: null, runner_available: true, message: '新一轮 Update Job 已排队。',
      };
      state.productionJobs.unshift(state.productionJob);
      state.productionJobEvents = [{
        cursor: 1, event_type: 'job_queued', status: 'queued', level: 'info',
        message: '生产任务已排队，等待 Worker 领取。',
        created_at: '2026-12-16T00:30:00Z',
      }];
      state.reworkCandidate = {
        ...state.reviewDetail.candidate,
        candidate_id: 'candidate_' + '5'.repeat(32),
        job_id: state.productionJob.job_id,
        base_snapshot_id: state.releaseHead.current_snapshot_id,
        base_release_sequence: state.releaseHead.release_sequence,
        candidate_snapshot_id: 'sha256:' + '6'.repeat(64),
        status: 'pending_review',
        created_at: '2026-12-16T00:31:00Z',
      };
      state.reworkCandidateDetail = {
        ...state.reviewDetail,
        candidate: state.reworkCandidate,
        decisions: [],
        review_round: {
          review_round_id: 'review_round_' + '7'.repeat(32),
          round_number: 1, status: 'open', policy_version: '1',
        },
      };
      return send(state.productionJob);
    }
    if (state.productionJob
      && path === '/api/v1/production-jobs/' + state.productionJob.job_id && method === 'GET') {
      state.productionJobPolls += 1;
      if (state.productionJob.status !== 'delivered') {
        state.productionJob.status = 'delivered';
        state.productionJob.updated_at = '2026-12-16T00:32:00Z';
        state.productionJob.delivered_at = '2026-12-16T00:32:00Z';
        state.productionJobs = state.productionJobs.map(job =>
          job.job_id === state.productionJob.job_id ? state.productionJob : job);
        state.productionJobEvents.push({
          cursor: 2, event_type: 'candidate_delivered', status: 'delivered', level: 'info',
          message: 'Candidate 已冻结并交付审核中心。',
          created_at: '2026-12-16T00:32:00Z',
        });
        state.reviewCandidates.push(state.reworkCandidate);
      }
      return send(state.productionJob);
    }
    if (state.productionJob
      && path === '/api/v1/production-jobs/' + state.productionJob.job_id + '/events'
      && method === 'GET') {
      return send({
        events: state.productionJobEvents,
        next_cursor: state.productionJobEvents.at(-1)?.cursor ?? 0,
        has_more: false,
      });
    }
    if (state.productionJob
      && path === '/api/v1/production-jobs/' + state.productionJob.job_id + '/cancel'
      && method === 'POST') {
      state.productionJob.status = 'cancel_requested';
      state.productionJob.updated_at = '2026-12-16T00:33:00Z';
      state.productionJob.cancel_requested_at = state.productionJob.updated_at;
      state.productionJobs = state.productionJobs.map(job =>
        job.job_id === state.productionJob.job_id ? state.productionJob : job);
      state.productionJobEvents.push({
        cursor: state.productionJobEvents.length + 1,
        event_type: 'cancel_requested', status: 'cancel_requested', level: 'warning',
        message: '用户请求取消生产任务。',
        created_at: state.productionJob.updated_at,
      });
      return send(state.productionJob);
    }
    if (path.endsWith('/review-decisions') && method === 'POST') {
      const request = route.request().postDataJSON();
      state.reviewDecisionRequest = request;
      const decision = {
        decision_id: 'decision_' + 'a'.repeat(32),
        approval_id: request.decision === 'approve' ? state.approvalId : null,
        candidate_id: state.reviewDetail.candidate.candidate_id,
        decision: request.decision, principal_id: 'user-test',
        target_visibility_scope: request.target_visibility_scope ?? 'kb_readers',
        reason: request.reason, report_summary: {}, evidence_classifications: [],
        waivers: [], ai_review_acknowledgements: request.ai_review_acknowledgements ?? [],
        created_at: '2026-12-16T00:10:00Z',
      };
      state.reviewDetail.decisions.push(decision);
      state.reviewDetail.candidate.status = request.decision === 'approve'
        ? 'approved' : request.decision === 'reject' ? 'rejected' : 'changes_requested';
      state.reviewCandidates[0].status = state.reviewDetail.candidate.status;
      return send({
        decision_id: decision.decision_id, approval_id: decision.approval_id,
        candidate_id: decision.candidate_id, decision: decision.decision,
        candidate_status: state.reviewDetail.candidate.status,
        review_round_id: state.reviewDetail.review_round.review_round_id,
        created_at: decision.created_at,
      });
    }
    if (path.endsWith('/publish') && method === 'POST') {
      state.publishRequest = route.request().postDataJSON();
      const release = {
        release_id: 'release_' + 'b'.repeat(32), knowledge_base_id: kb, sequence: 2,
        action: 'publish', from_snapshot_id: state.releaseHead.current_snapshot_id,
        to_snapshot_id: state.reviewDetail.candidate.candidate_snapshot_id,
        target_visibility_manifest_id: state.reviewDetail.candidate.visibility_manifest_id,
        rollback_target_release_id: null, base_release_sequence: 1,
        candidate_id: state.reviewDetail.candidate.candidate_id,
        approval_id: state.publishRequest.approval_id,
        idempotency_key: state.publishRequest.idempotency_key,
        actor_principal_id: 'user-test', reason: state.publishRequest.reason,
        created_at: '2026-12-16T00:15:00Z',
      };
      state.releases.unshift(release);
      state.releaseHead = {
        ...state.releaseHead, current_snapshot_id: release.to_snapshot_id,
        current_visibility_manifest_id: release.target_visibility_manifest_id,
        release_sequence: 2, updated_at: release.created_at, updated_by: 'user-test',
      };
      state.reviewDetail.candidate.status = 'published';
      state.reviewCandidates[0].status = 'published';
      return send({ release, head: state.releaseHead, created: true });
    }
    if (path === '/api/v1/runtimes' && method === 'GET') {
      return send({
        default_runtime: 'trae-acp',
        runtimes: [
          {
            runtime_id: 'trae-acp', display_name: 'TRAE CLI (ACP)', description: 'Default TRAE runtime',
            protocol: 'acp-v1', require_skills: true, supports_write: true,
            read_ready: true, read_status: 'available', write_ready: true, write_status: 'available',
          },
          {
            runtime_id: 'custom-acp', display_name: 'Custom ACP Command', description: 'Custom runtime',
            protocol: 'acp-v1', require_skills: false, supports_write: true,
            read_ready: false, read_status: 'not_configured', write_ready: false, write_status: 'not_configured',
          },
        ],
      });
    }
    if (path === '/api/v1/admin/users' && method === 'GET') {
      return send({ users: state.adminUsers });
    }
    if (path === '/api/v1/admin/users' && method === 'POST') {
      const body = route.request().postDataJSON();
      const created = {
        user_id: 'user_' + 'b'.repeat(32),
        username: body.username,
        display_name: body.display_name || body.username,
        is_admin: Boolean(body.is_admin),
        enabled: true,
        created_at: '2026-12-24T10:00:00Z',
        last_login_at: null,
      };
      state.adminUsers.push(created);
      state.adminAuditEvents.unshift({
        event_id: 'audit_user_create', actor_principal_id: 'principal_' + 'a'.repeat(32),
        action: 'user.create', target_type: 'user', target_id: created.user_id,
        outcome: 'changed', reason: body.reason, created_at: '2026-12-24T10:00:00Z',
      });
      return route.fulfill({ status: 201, json: { user: created } });
    }
    if (path.startsWith('/api/v1/admin/users/') && path.endsWith('/password-reset') && method === 'POST') {
      const targetId = path.split('/').at(-2);
      const user = state.adminUsers.find(u => u.user_id === targetId) ?? state.adminUsers[0];
      state.adminAuditEvents.unshift({
        event_id: 'audit_pw_reset', actor_principal_id: 'principal_' + 'a'.repeat(32),
        action: 'user.password_reset', target_type: 'user', target_id: targetId,
        outcome: 'changed', reason: route.request().postDataJSON().reason, created_at: '2026-12-24T10:02:00Z',
      });
      return send({ user, sessions_revoked: true });
    }
    if (path === '/api/v1/admin/audit-events' && method === 'GET') {
      return send({ events: state.adminAuditEvents });
    }
    if (path === '/api/v1/admin/knowledge-bases/demo/access' && method === 'GET') {
      return send({
        knowledge_base_id: kb,
        configured_raw_sources: [{ id: 'code-repo', adapter: 'git', ref: 'main' }],
        available_roles: ['admin', 'producer', 'publisher', 'reader', 'reviewer'],
        available_special_permissions: ['kb.declassify', 'kb.dependency.reduce'],
        principals: state.adminUsers.map(u => ({
          user_id: u.user_id,
          principal_id: 'principal_' + u.user_id.replace(/^user_/, ''),
          username: u.username,
          display_name: u.display_name,
          is_admin: u.is_admin,
          enabled: u.enabled,
          roles: u.username === 'wiki.admin' ? state.adminRoles : [],
          raw_sources: u.username === 'wiki.admin' ? state.adminRawGrants : [],
          special_permissions: u.username === 'wiki.admin' ? state.adminSpecialPermissions : [],
        })),
      });
    }
    if (path.startsWith('/api/v1/admin/knowledge-bases/demo/principals/') && path.endsWith('/raw-sources/code-repo') && method === 'PUT') {
      if (!state.adminRawGrants.includes('code-repo')) state.adminRawGrants.push('code-repo');
      state.adminAuditEvents.unshift({
        event_id: 'audit_raw_grant', actor_principal_id: 'principal_' + 'a'.repeat(32),
        action: 'raw.grant', target_type: 'raw_source', target_id: 'demo/code-repo',
        outcome: 'changed', reason: route.request().postDataJSON().reason, created_at: '2026-12-24T10:01:00Z',
      });
      return send({ granted: true, knowledge_base_id: kb, raw_source_id: 'code-repo', permission: 'raw.read' });
    }
    if (path === '/api/v1/admin/knowledge-bases/demo/init-preview' && method === 'GET') {
      return send({
        knowledge_base_id: kb,
        display_name: '演示知识库',
        configured_path: 'examples/wiki',
        initialized: state.initialized,
        head: state.initialized ? {
          current_snapshot_id: state.snapshot,
          status: 'published',
          release_sequence: 1,
          visibility_mode: 'source_intersection',
        } : null,
        recommended_mode: 'scaffold',
        can_initialize: !state.initialized,
        blocking_reasons: [],
        permissions: {
          can_import: true,
          can_declassify: true,
          missing_raw_read_sources: [],
        },
        existing_wiki: {
          directory_exists: false,
          markdown_count: 0,
          total_file_count: 0,
          files: [],
          truncated: false,
          error: null,
        },
        raw_sources: [{
          id: 'code-repo',
          adapter: 'git',
          ref: 'main',
          status: 'ready',
          has_raw_read: true,
          revision: 'c'.repeat(40),
          requested_ref: 'main',
          ref_resolution: 'local_branch',
          file_count: 14,
          total_bytes: 20480,
          docx_count: 1,
          code_intel_file_count: 9,
          unsupported_formats: [{ extension: '.pdf', count: 1, sample_paths: ['docs/spec.pdf'] }],
          message: '来源已就绪，已轻量固定当前版本。',
        }],
        capabilities: {
          git: { available: true, needed: true, message: 'Git 可用' },
          document_parser: { available: true, version: '1', needed: true, message: 'DOCX 解析器已就绪' },
          code_intel: { available: true, needed: true, message: '代码图谱引擎已就绪' },
          skills: {
            'wiki-ingest': { status: 'available', installed: true, message: '已发现' },
            'wiki-update': { status: 'available', installed: true, message: '已发现' },
            'wiki-query': { status: 'available', installed: true, message: '已发现' },
            'wiki-deepquery': { status: 'available', installed: true, message: '已发现' },
          },
          default_runtime: 'trae-acp',
        },
        warnings: ['来源 code-repo 轻量发现暂不支持的格式（.pdf），不会阻断初始化，但不会参与内容解析。'],
      });
    }
    if (path === '/api/v1/admin/knowledge-bases/demo/init' && method === 'POST') {
      state.initRequest = route.request().postDataJSON();
      state.initialized = true;
      return route.fulfill({
        status: 201,
        json: {
          knowledge_base_id: kb,
          snapshot_id: state.snapshot,
          dependency_manifest_id: 'e'.repeat(64),
          visibility_manifest_id: 'f'.repeat(64),
          visibility_mode: 'source_intersection',
          status: 'published',
          release_sequence: 1,
          created: true,
          no_op: false,
          mode: state.initRequest.mode,
        },
      });
    }
    if (path === base + '/snapshot') {
      if (!state.initialized) {
        return route.fulfill({
          status: 409,
          json: { detail: { code: 'KB_NOT_IMPORTED', message: '知识库尚未显式导入，普通读取已关闭。' } },
        });
      }
      return send({
        knowledge_base_id: kb, display_name: '演示知识库', snapshot_id: state.snapshot,
        page_count: 2, hidden_page_count: 0, warning_count: 0, pages, warnings: [],
      });
    }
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
          : '# 核心模块\n\n启动流程：初始化后开始处理任务。[^fn1]\n\n![模块图](../assets/core.png)\n\n~~~mermaid\nflowchart TD\n  A[初始化] --> B[处理任务]\n~~~\n\n[^fn1]: source=source-code; revision=' + 'd'.repeat(40) + '; locator=git.line_range(src/startup.c#L1-L2)',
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
    if (path.includes('/citations/')) {
      const parts = path.split('/');
      const runId = parts.at(-3);
      const pageId = parts.at(-1);
      const run = state.runs.find(item => item.run_id === runId);
      if (!run) return route.fulfill({ status: 404, json: { detail: 'run not found' } });
      return send({
        run_id: runId, knowledge_base_id: kb,
        snapshot_id: run.query_result.snapshot_id,
        visibility_manifest_id: 'e'.repeat(64),
        page: {
          page_id: pageId, title: '核心模块（历史版本）',
          path: 'docs/core.md', markdown: '# 核心模块（历史版本）\\n历史正文',
        },
      });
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

async function openWorkspace(page) {
  await page.goto('/');
  await expect(page.getByRole('heading', { name: '对话', exact: true })).toBeVisible();
  await expect(page.getByRole('combobox', { name: '对话模式' })).toHaveValue('query');
}

test('Production workspace submits Ingest jobs, shows events and requests cancellation', async ({ page }) => {
  const state = await fixture(page);
  await page.goto('/?kb=demo&tab=production');

  await expect(page.getByRole('heading', { name: '知识生产' })).toBeVisible();
  await expect(page.locator('.production-empty')).toContainText('还没有生产任务');

  await page.getByLabel('任务类型').selectOption('ingest');
  await page.getByLabel('任务目标').fill('构建启动模块的工程知识，并保留源码证据。');
  await page.getByLabel('限定页面路径（可选，每行一个）')
    .fill('architecture/startup.md\nmodules/boot.md');
  await page.getByRole('button', { name: '提交生产任务' }).click();

  await expect.poll(() => state.productionJobRequest?.operation).toBe('ingest');
  expect(state.productionJobRequest.request.goal).toContain('构建启动模块');
  expect(state.productionJobRequest.request.selected_paths).toEqual([
    'architecture/startup.md', 'modules/boot.md',
  ]);
  expect(state.productionJobRequest.knowledge_base_id).toBe('demo');
  expect(state.productionJobRequest.idempotency_key).toMatch(/^web-/);

  await expect(page.getByRole('status')).toContainText('Production Worker 正在处理');
  await expect(page.locator('.production-job-button')).toContainText('排队中');
  await expect(page.locator('.production-detail')).toContainText('Release #1');
  await expect(page.locator('.production-detail')).toContainText('Attempt');
  await expect(page.locator('.production-events')).toContainText('生产任务已排队');

  await page.getByRole('button', { name: '取消任务' }).click();
  await expect.poll(() => state.productionJob?.status).toBe('cancel_requested');
  await expect(page.locator('.production-job-button')).toContainText('正在取消');
  await expect(page.locator('.production-events')).toContainText('用户请求取消生产任务');
});

test('Raw Revision impact analysis submits only selected pages as a new Update Job', async ({ page }) => {
  const state = await fixture(page);
  await page.goto('/?kb=demo&tab=impact');

  await expect(page.getByRole('heading', { name: 'Raw Revision 影响分析' })).toBeVisible();
  await expect(page.locator('.raw-impact-source-title')).toContainText('source-a');
  const affectedPage = page.locator('.raw-impact-page').filter({ hasText: '演示总览' });
  const unknownPage = page.locator('.raw-impact-page').filter({ hasText: '核心模块' });
  await expect(affectedPage.locator('input[type="checkbox"]')).toBeChecked();
  await expect(unknownPage.locator('input[type="checkbox"]')).not.toBeChecked();
  await unknownPage.locator('input[type="checkbox"]').check();

  await page.getByRole('button', { name: '创建 Update Job' }).click();
  await expect.poll(() => state.productionJobRequest?.operation).toBe('update');
  expect(state.productionJobRequest.request.selected_paths).toContain('index.md');
  expect(state.productionJobRequest.request.selected_paths).toContain('modules/core.md');
  expect(state.productionJobRequest.expected_base_snapshot_id).toBe(state.snapshot);
  expect(state.productionJobRequest.expected_base_release_sequence).toBe(1);
  expect(state.productionJobRequest.expected_raw_revisions).toEqual({ 'source-a': 'b'.repeat(40) });
  expect(state.productionJobRequest.request.goal).toContain('Raw Revision 影响分析');
  await expect(page.getByText(/Update Job · job_/)).toBeVisible();
});

test('Raw Revision impact visualizes transitive code-intel propagation, line drift, filters, and staleness diagnostics', async ({ page }) => {
  await fixture(page, { richImpact: true });
  await page.goto('/?kb=demo&tab=impact');

  await expect(page.locator('.raw-impact-code-intel')).toContainText('代码图谱已分析');
  await expect(page.locator('.raw-impact-code-intel')).toContainText('Startup Core');
  await expect(page.locator('.raw-impact-code-intel')).toContainText('config/settings.yaml');

  const transitivePage = page.locator('.raw-impact-page').filter({ hasText: '启动入口' });
  await expect(transitivePage).toContainText('调用链间接影响');
  await expect(transitivePage.locator('.raw-impact-propagation')).toContainText('调用方 entry_boot · 1 跳');

  const directPage = page.locator('.raw-impact-page').filter({ hasText: '演示总览' });
  await expect(directPage).toContainText('符号行号漂移 (+16行)');

  await page.getByRole('tab', { name: /调用链间接影响/ }).click();
  await expect(page.locator('.raw-impact-page')).toHaveCount(1);
  await expect(page.locator('.raw-impact-page')).toContainText('启动入口');

  await page.getByRole('tab', { name: /行号漂移/ }).click();
  await expect(page.locator('.raw-impact-page')).toHaveCount(1);
  await expect(page.locator('.raw-impact-page')).toContainText('演示总览');

  await expect(page.locator('.raw-impact-diagnostics')).toContainText('Wiki 新鲜度与 Staleness 诊断');
  await expect(page.locator('.raw-impact-diagnostics')).toContainText('未入索引孤儿页面');
  await expect(page.locator('.raw-impact-diagnostics')).toContainText('orphan/stray.md');
});

test('Review Center resubmits a fresh Update Candidate after request changes', async ({ page }) => {
  const state = await fixture(page);
  await page.goto('/?kb=demo&tab=review');
  await expect(page.getByRole('heading', { name: '知识审核中心' })).toBeVisible();
  await expect(page.getByText(state.reviewDetail.candidate.candidate_id, { exact: true })).toBeVisible();

  await page.getByLabel('审核意见 / 决策理由').fill('请补充启动模块的证据，并修正对应说明。');
  await page.getByRole('button', { name: '要求修改' }).click();
  await expect.poll(() => state.reviewDecisionRequest?.decision).toBe('request_changes');
  await expect(page.getByRole('heading', { name: '根据审核意见重新生产' })).toBeVisible();
  await expect(page.getByLabel('新一轮生产目标')).toHaveValue(/请补充启动模块的证据/);
  await page.locator('.review-rework-paths input').first().check();

  await page.getByRole('button', { name: '创建新的 Update Job' }).click();
  await expect.poll(() => state.productionJobRequest?.operation).toBe('update');
  await expect.poll(() => state.productionJobPolls).toBeGreaterThan(0);
  expect(state.productionJobRequest.request.goal).toContain('请补充启动模块的证据');
  expect(state.productionJobRequest.request.selected_paths).toContain('index.md');
  await expect.poll(() => state.productionJob?.status).toBe('delivered');
  expect(state.reviewCandidates.some(item => item.candidate_id === 'candidate_' + '5'.repeat(32))).toBe(true);
  await expect(page.locator('.review-detail-heading'))
    .toContainText('candidate_' + '5'.repeat(32), { timeout: 15000 });
  expect(state.reviewDetail.candidate.status).toBe('changes_requested');
  expect(state.reviewDetail.decisions[0].candidate_id).toBe(state.reviewDetail.candidate.candidate_id);
  expect(state.reviewCandidates.some(item => item.candidate_id === 'candidate_' + '5'.repeat(32))).toBe(true);
});

test('Reader opens the published Candidate audit trail and focuses the matching Evidence path', async ({ page }) => {
  const state = await fixture(page, { auditTrace: true });
  await page.goto('/#page=core');
  await expect(page.getByRole('dialog')).toBeVisible();
  await expect(page.getByRole('button', { name: '查看审核与 Evidence 追溯' })).toBeVisible();
  await page.getByRole('button', { name: '查看审核与 Evidence 追溯' }).click();

  await expect(page.getByRole('heading', { name: '知识审核中心' })).toBeVisible();
  await expect(page.getByText(state.reviewDetail.candidate.candidate_id)).toBeVisible();
  await expect(page.locator('.review-finding[data-review-focus="true"]'))
    .toContainText('The startup manager initializes the service graph.');
  await expect(page.locator('.review-focus-trace')).toContainText('modules/core.md');
  await expect(page.getByRole('heading', { name: '关联发布记录' })).toBeVisible();
  await expect(page.locator('.review-candidate-releases')).toContainText('Publish reviewed candidate');
});

test('Review Center inspects reports, records an approval and publishes the bound candidate', async ({ page }) => {
  const state = await fixture(page);
  await page.goto('/?kb=demo&tab=review');
  await expect(page.getByRole('heading', { name: '知识审核中心' })).toBeVisible();
  await expect(page.getByRole('heading', { name: '候选 Diff' })).toBeVisible();
  await expect(page.getByText('Independent review completed.')).toBeVisible();
  await expect(page.getByText('Minor wording suggestion.')).toBeVisible();
  await expect(page.getByText('The startup manager initializes the service graph.[^startup]')).toBeVisible();

  await page.getByLabel('Evidence 关键性').selectOption('non_critical');
  await page.getByLabel('非关键 Evidence 放行理由').fill('该条历史 Revision 暂不可恢复，但此项为非关键背景描述。');
  await page.getByRole('checkbox', { name: '我已阅读并确认此项' }).check();
  await page.getByLabel('审核意见 / 决策理由').fill('已检查 Diff、Lint、Evidence 和 AI Review，批准该候选。');
  await page.getByRole('button', { name: '批准' }).click();
  await expect.poll(() => state.reviewDecisionRequest?.decision).toBe('approve');
  expect(state.reviewDecisionRequest.target_visibility_scope).toBe('source_intersection');
  expect(state.reviewDecisionRequest.ai_review_acknowledgements).toContain(state.aiFindingId);
  expect(state.reviewDecisionRequest.evidence_classifications[0].criticality).toBe('non_critical');
  expect(state.reviewDecisionRequest.waivers[0].reason).toContain('非关键背景描述');
  await expect(page.getByRole('heading', { name: '发布候选' })).toBeVisible();

  await page.getByLabel('发布理由').fill('审核完成，发布到正式知识库。');
  await page.getByRole('button', { name: '发布到正式 Wiki' }).click();
  await expect.poll(() => state.publishRequest?.approval_id).toBe(state.approvalId);
  await expect(page.getByRole('tab', { name: /发布历史/ })).toHaveAttribute('aria-selected', 'true');
  await expect(page.getByText('发布到正式知识库。')).toBeVisible();
  expect(state.releaseHead.release_sequence).toBe(2);
});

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
  const historicalCitation = page.locator('.reader-query-citations').getByRole('button', { name: /核心模块/ });
  await expect(historicalCitation).toBeEnabled();
  await historicalCitation.click();
  await expect(page.getByRole('heading', { name: '核心模块（历史版本）' })).toBeVisible();
  await expect(page.getByText('历史正文')).toBeVisible();
  await page.getByRole('button', { name: '关闭历史页面' }).click();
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


test('Workspace requires a local account before loading private knowledge bases', async ({ page }) => {
  const state = await fixture(page, { authenticated: false });
  await page.goto('/');
  await expect(page.getByRole('heading', { name: '登录工程知识库' })).toBeVisible();
  await page.getByLabel('用户名').fill('wiki.reader');
  await page.getByLabel('密码').fill('correct horse battery staple');
  await page.getByRole('button', { name: '登录' }).click();
  await expect(page.getByRole('heading', { name: '对话', exact: true })).toBeVisible();
  expect(state.authenticated).toBe(true);
});

test('Cold-start Web Init wizard previews sources and initializes unimported KB', async ({ page }) => {
  const state = await fixture(page, { unimported: true });
  await page.goto('/');
  await expect(page.getByRole('heading', { name: /初始化知识库 · 演示知识库/ })).toBeVisible();
  await expect(page.locator('.init-wizard')).toContainText('code-repo');
  await expect(page.locator('.init-wizard')).toContainText('docs/spec.pdf');
  await expect(page.locator('.init-wizard')).toContainText('Git 来源能力');

  await page.getByRole('button', { name: '立即初始化知识库' }).click();
  await expect(page.getByRole('heading', { name: /演示知识库 已建立正式快照/ })).toBeVisible();
  expect(state.initRequest).toMatchObject({
    contract_version: '1',
    mode: 'scaffold',
    selected_source_ids: ['code-repo'],
  });

  await page.getByRole('button', { name: '进入知识阅读' }).click();
  await expect(page.getByRole('combobox', { name: '对话模式' })).toBeVisible();
});

test('System admin console manages raw.read grants, users, and runtime status', async ({ page }) => {
  const state = await fixture(page, { admin: true });
  await page.goto('/?tab=admin');
  await expect(page.getByRole('heading', { name: '系统管理与权限' })).toBeVisible();
  await expect(page.locator('.admin-console')).toContainText('TRAE CLI (ACP)');

  const rawGrantBtn = page.getByRole('button', { name: 'code-repo (git)' });
  await expect(rawGrantBtn).toHaveAttribute('aria-pressed', 'false');
  await rawGrantBtn.click();
  await expect(rawGrantBtn).toHaveAttribute('aria-pressed', 'true');
  expect(state.adminRawGrants).toContain('code-repo');

  await page.getByLabel('用户名').fill('alice.dev');
  await page.getByLabel('显示名称（可选）').fill('Alice Dev');
  await page.getByLabel('初始密码（≥12 位）').fill('correct horse battery staple');
  await page.getByRole('button', { name: '创建账号' }).click();
  await expect(page.locator('.admin-console')).toContainText('@alice.dev');
  await expect(page.locator('.admin-audit-table')).toContainText('user.create');

  // Verify inline password reset works and is recorded in the audit table.
  await page.getByRole('button', { name: '重置 alice.dev 密码' }).click();
  await page.getByLabel('alice.dev 新密码').fill('brand new secure passphrase');
  await page.getByRole('button', { name: '确认重置' }).click();
  await expect(page.locator('.admin-audit-table')).toContainText('user.password_reset');
});

test('Reader GFM footnote anchor stays inside modal and non-TRAE runtime can send Wiki Query', async ({ page }) => {
  const state = await fixture(page, { nonTraeRuntime: true });
  await page.goto('/#page=core');
  const dialog = page.getByRole('dialog');
  await expect(dialog.getByRole('heading', { name: '核心模块' })).toBeVisible();

  // Clicking a GFM footnote anchor must NOT close the article dialog.
  const footnoteRef = dialog.locator('a[href^="#user-content-fn"]').first();
  await expect(footnoteRef).toBeVisible();
  await footnoteRef.click();
  await expect(dialog).toBeVisible();
  await expect(page).toHaveURL(/#page=core$/);

  await page.getByRole('button', { name: '关闭正文' }).click();
  // Even though wiki-query TRAE skill is missing, non-TRAE runtime (`require_skills: false`) stays enabled.
  const input = page.getByLabel('问题', { exact: true });
  await input.fill('非 TRAE 运行时测试问题');
  const send = page.getByRole('button', { name: '发送', exact: true });
  await expect(send).toBeEnabled();
  await send.click();
  await expect.poll(() => state.runs.length).toBe(1);
});
