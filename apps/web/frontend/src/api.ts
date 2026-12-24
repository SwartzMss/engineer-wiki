import type {
  AdminAuditEvent,
  AdminKbAccessMatrix,
  AdminUser,
  AgentRuntimesResponse,
  GraphRequest,
  GraphResponse,
  KnowledgeBaseCatalog,
  KnowledgeBaseInitPreview,
  KnowledgeBaseInitRequestPayload,
  KnowledgeBaseInitResult,
  WikiSnapshot,
  SearchResponse,
  WikiPage,
  RawRevisionImpact,
} from './types';

let authCsrfToken: string | null = null;
let unauthorizedHandler: (() => void) | null = null;

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

export interface AuthUser {
  user_id: string;
  username: string;
  display_name: string;
  is_admin: boolean;
  enabled: boolean;
}

export interface AuthSession {
  authenticated: boolean;
  user?: AuthUser;
  csrf_token?: string;
}

export async function fetchAuthSession(signal?: AbortSignal): Promise<AuthSession> {
  const response = await fetch('/api/v1/auth/session', {
    signal, credentials: 'same-origin', cache: 'no-store',
  });
  if (!response.ok) throw await readApiError(response);
  const session = await response.json() as AuthSession;
  authCsrfToken = session.authenticated ? session.csrf_token ?? null : null;
  return session;
}

export async function login(username: string, password: string): Promise<AuthSession> {
  const response = await fetch('/api/v1/auth/login', {
    method: 'POST',
    credentials: 'same-origin',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  });
  if (!response.ok) throw await readApiError(response);
  const session = await response.json() as AuthSession;
  authCsrfToken = session.csrf_token ?? null;
  return session;
}

export async function logout(): Promise<void> {
  let csrf = authCsrfToken;
  if (!csrf) {
    const session = await fetchAuthSession();
    csrf = session.authenticated ? authCsrfToken : null;
  }
  if (!csrf) return;
  const response = await fetch('/api/v1/auth/logout', {
    method: 'POST',
    credentials: 'same-origin',
    cache: 'no-store',
    headers: { 'X-CSRF-Token': csrf },
  });
  if (!response.ok) throw await readApiError(response);
  authCsrfToken = null;
}

export class ApiError extends Error {
  code?: string;
  status?: number;

  constructor(message: string, code?: string, status?: number) {
    super(message);
    this.name = 'ApiError';
    this.code = code;
    this.status = status;
  }
}

export interface SkillStatus {
  name: 'wiki-query' | 'wiki-deepquery';
  status: 'available' | 'missing' | 'invalid' | 'conflict';
  installed: boolean;
  scopes: string[];
  fingerprint: string | null;
  description: string | null;
  message: string;
}

export interface SkillDiscovery {
  runtime: string;
  require_skills?: boolean;
  agent_load_state: 'unknown';
  skills: SkillStatus[];
  note: string;
}

export interface DeepQuerySourceStatus {
  id: string;
  adapter: 'git' | 'filesystem';
  location: string;
  ref: string | null;
  status: 'available' | 'invalid';
  message: string;
}

export interface DeepQueryStatus {
  knowledge_base_id: string;
  status: 'unconfigured' | 'invalid' | 'skill_missing' | 'ready';
  ready: boolean;
  skill: SkillStatus | null;
  raw_sources: DeepQuerySourceStatus[];
  message: string;
  revision_state: 'not_pinned';
  note: string;
}

export async function fetchDeepQueryStatus(
  knowledgeBaseId: string,
  signal?: AbortSignal,
): Promise<DeepQueryStatus> {
  const response = await fetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/deepquery-status',
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json() as DeepQueryStatus;
}

export async function fetchSkillStatus(signal?: AbortSignal): Promise<SkillDiscovery> {
  const response = await sessionFetch('/api/v1/skills', { signal, cache: 'no-store' });
  if (!response.ok) throw await readApiError(response);
  return await response.json() as SkillDiscovery;
}

async function readApiError(response: Response): Promise<ApiError> {
  try {
    const body = await response.json() as {
      detail?: { code?: string; message?: string; permission?: string; raw_source_id?: string }
        | Array<{ msg?: string; loc?: Array<string | number> }>
        | string;
    };
    if (typeof body.detail === 'string') {
      return new ApiError(body.detail, undefined, response.status);
    }
    if (Array.isArray(body.detail) && body.detail.length > 0) {
      const messages = body.detail
        .map(item => item?.msg)
        .filter((msg): msg is string => typeof msg === 'string' && msg.length > 0);
      if (messages.length > 0) {
        return new ApiError(messages.join('；'), 'VALIDATION_ERROR', response.status);
      }
    }
    if (body.detail && typeof body.detail === 'object' && !Array.isArray(body.detail)) {
      let message = body.detail.message;
      if (!message && body.detail.permission) {
        message = body.detail.raw_source_id
          ? `缺少权限 ${body.detail.permission}（来源 ${body.detail.raw_source_id}）`
          : `缺少所需权限：${body.detail.permission}`;
      }
      return new ApiError(
        message ?? ('请求失败：HTTP ' + response.status),
        body.detail.code,
        response.status,
      );
    }
  } catch {
    // Use the HTTP status below when the response is not JSON.
  }
  return new ApiError('请求失败：HTTP ' + response.status, undefined, response.status);
}

export async function fetchKnowledgeBases(signal?: AbortSignal): Promise<KnowledgeBaseCatalog> {
  const response = await fetch('/api/v1/knowledge-bases', { signal });
  if (!response.ok) throw await readApiError(response);
  return (await response.json()) as KnowledgeBaseCatalog;
}

export async function fetchRawRevisionImpact(
  knowledgeBaseId: string,
  signal?: AbortSignal,
): Promise<RawRevisionImpact> {
  const response = await sessionFetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/raw-impact',
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json() as RawRevisionImpact;
}

export async function fetchWikiSnapshot(
  knowledgeBaseId: string,
  signal?: AbortSignal,
): Promise<WikiSnapshot> {
  const response = await fetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/snapshot',
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return (await response.json()) as WikiSnapshot;
}

export async function fetchWikiPage(
  knowledgeBaseId: string,
  pageId: string,
  signal?: AbortSignal,
  snapshotId?: string,
  visibilityManifestId?: string,
): Promise<WikiPage> {
  const params = new URLSearchParams();
  if (snapshotId) params.set('snapshot_id', snapshotId);
  if (visibilityManifestId) params.set('visibility_manifest_id', visibilityManifestId);
  const queryString = params.toString();
  const query = queryString ? '?' + queryString : '';
  const response = await fetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/pages/' + encodeURIComponent(pageId) + query,
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return (await response.json()) as WikiPage;
}


export interface SearchRequest {
  query: string;
  snapshotId: string;
  visibilityManifestId?: string;
  limit?: number;
  offset?: number;
}

export async function fetchWikiSearch(
  knowledgeBaseId: string,
  request: SearchRequest,
  signal?: AbortSignal,
): Promise<SearchResponse> {
  const params = new URLSearchParams({
    q: request.query,
    snapshot_id: request.snapshotId,
    ...(request.visibilityManifestId ? { visibility_manifest_id: request.visibilityManifestId } : {}),
    limit: String(request.limit ?? 20),
    offset: String(request.offset ?? 0),
  });

  const response = await fetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/search?' + params.toString(),
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return (await response.json()) as SearchResponse;
}


export async function fetchWikiGraph(
  knowledgeBaseId: string,
  request: GraphRequest,
  signal?: AbortSignal,
): Promise<GraphResponse> {
  const params = new URLSearchParams({
    direction: request.direction ?? 'both',
    depth: String(request.depth ?? 1),
    limit: String(request.limit ?? 100),
    snapshot_id: request.snapshotId,
  });
  if (request.visibilityManifestId) params.set('visibility_manifest_id', request.visibilityManifestId);
  if (request.pageId) params.set('page_id', request.pageId);

  const response = await fetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/graph?' + params.toString(),
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return (await response.json()) as GraphResponse;
}


async function sessionFetch(url: string, options?: RequestInit): Promise<Response> {
  const method = (options?.method ?? 'GET').toUpperCase();
  const isMutation = !['GET', 'HEAD', 'OPTIONS'].includes(method);

  const runOnce = async (forceRefreshCsrf: boolean): Promise<Response> => {
    const headers = new Headers(options?.headers);
    if (isMutation) {
      let csrf = forceRefreshCsrf ? null : authCsrfToken;
      if (!csrf) {
        const session = await fetchAuthSession(options?.signal ?? undefined);
        csrf = session.authenticated ? authCsrfToken : null;
      }
      if (!csrf) {
        unauthorizedHandler?.();
        throw new ApiError('登录状态已失效，请重新登录', 'AUTHENTICATION_REQUIRED', 401);
      }
      headers.set('X-CSRF-Token', csrf);
    }
    if (options?.signal?.aborted) throw new DOMException('Aborted', 'AbortError');
    return await fetch(url, {
      ...options,
      headers,
      credentials: 'same-origin',
      cache: 'no-store',
    });
  };

  let response = await runOnce(false);
  if (response.status === 403 && isMutation) {
    try {
      const cloned = await response.clone().json() as { detail?: { code?: string } };
      if (cloned?.detail?.code === 'CSRF_INVALID') {
        response = await runOnce(true);
      }
    } catch {
      // Ignore non-JSON 403 bodies.
    }
  }
  if (response.status === 401 && !url.startsWith('/api/v1/auth/login')) {
    authCsrfToken = null;
    unauthorizedHandler?.();
  }
  return response;
}

export interface QueryCitation {
  page_id: string;
  snapshot_id?: string;
  visibility_manifest_id?: string;
}

export type QueryOutcome = 'PASS' | 'PARTIAL' | 'BLOCKED' | 'FAIL';

export interface QueryRun {
  run_id: string;
  wiki_snapshot_id?: string | null;
  visibility_manifest_id?: string | null;
  created_at?: string;
  request: { input: { question: string; snapshot_id: string; chat_id: string } };
  execution_status: 'queued' | 'starting' | 'running' | 'cancel_requested' | 'completed' | 'failed' | 'cancelled' | 'interrupted';
  stage: string;
  runner_available: boolean;
  message?: string;
  outcome: QueryOutcome | null;
  query_result: {
    outcome: QueryOutcome;
    answer: string;
    snapshot_id: string;
    visibility_manifest_id?: string;
    citations: QueryCitation[];
  } | null;
}

export async function createQueryRun(knowledgeBaseId: string, question: string, key: string, snapshotId: string, chatId: string): Promise<QueryRun> {
  const response = await sessionFetch('/api/v1/runs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      contract_version: '1', idempotency_key: key,
      knowledge_base_id: knowledgeBaseId, operation: 'query', input: { question, snapshot_id: snapshotId, chat_id: chatId },
    }),
  });
  if (!response.ok) throw await readApiError(response);
  return await response.json() as QueryRun;
}

export async function cancelQueryRun(runId: string): Promise<QueryRun> {
  const response = await sessionFetch('/api/v1/runs/' + encodeURIComponent(runId) + '/cancel', { method: 'POST' });
  if (!response.ok) throw await readApiError(response);
  return await response.json() as QueryRun;
}

export async function fetchHistoricalRunCitation(
  runId: string,
  pageId: string,
  signal?: AbortSignal,
): Promise<{
  run_id: string;
  knowledge_base_id: string;
  snapshot_id: string;
  visibility_manifest_id: string;
  page: Record<string, unknown>;
}> {
  const response = await sessionFetch(
    '/api/v1/runs/' + encodeURIComponent(runId) + '/citations/' + encodeURIComponent(pageId),
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json() as {
    run_id: string;
    knowledge_base_id: string;
    snapshot_id: string;
    visibility_manifest_id: string;
    page: Record<string, unknown>;
  };
}

export interface DeepQueryCitation {
  evidence_id: string;
  wiki_snapshot_id?: string;
  visibility_manifest_id?: string;
  source_id: string;
  revision: string;
  path: string;
  line_start: number | null;
  line_end: number | null;
  line_count: number;
  locator?: string | null;
  content_type?: 'text' | 'document';
  document_kind?: string | null;
  parser_version?: string | null;
  file_sha256: string;
  verified: true;
}

export interface DeepQueryResult {
  outcome: QueryOutcome;
  visibility_manifest_id?: string;
  answer: string;
  citations: DeepQueryCitation[];
  evidence_contract_version: number;
  wiki_snapshot_id: string;
  raw_snapshot_id: string;
  parent_run_id?: string | null;
  raw_sources: Array<{
    source_id: string;
    adapter: 'git' | 'filesystem';
    revision: string;
    requested_ref?: string | null;
    resolved_commit?: string;
    ref_resolution?: 'sha' | 'local_branch' | 'local_tag' | 'local_head';
    file_count: number;
    total_bytes: number;
    loaded_file_count: number;
    loaded_bytes: number;
  }>;
}

export interface DeepQueryRun {
  run_id: string;
  wiki_snapshot_id?: string | null;
  visibility_manifest_id?: string | null;
  operation: 'deepquery';
  request: { input: { question: string; snapshot_id: string; parent_run_id?: string | null } };
  created_at?: string;
  updated_at?: string;
  execution_status: QueryRun['execution_status'];
  stage: string;
  outcome: QueryOutcome | null;
  query_result: DeepQueryResult | null;
  runner_available?: boolean;
  message?: string;
}

export interface DeepQuerySessionSummary {
  session_id: string;
  knowledge_base_id: string;
  snapshot_id: string;
  title: string;
  created_at: string;
  updated_at: string;
  last_activity_at?: string;
  latest_run_id: string;
  execution_status: DeepQueryRun['execution_status'];
  outcome: QueryOutcome | null;
  turn_count: number;
}

export interface DeepQuerySession extends DeepQuerySessionSummary {
  runs: DeepQueryRun[];
}

export async function createDeepQueryRun(
  knowledgeBaseId: string,
  question: string,
  key: string,
  snapshotId: string,
  parentRunId?: string,
): Promise<DeepQueryRun> {
  const response = await sessionFetch('/api/v1/runs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      contract_version: '1',
      idempotency_key: key,
      knowledge_base_id: knowledgeBaseId,
      operation: 'deepquery',
      input: { question, snapshot_id: snapshotId, ...(parentRunId ? { parent_run_id: parentRunId } : {}) },
    }),
  });
  if (!response.ok) throw await readApiError(response);
  return await response.json() as DeepQueryRun;
}

export async function fetchDeepQueryRun(runId: string, signal?: AbortSignal): Promise<DeepQueryRun> {
  const response = await sessionFetch('/api/v1/runs/' + encodeURIComponent(runId), {
    signal, cache: 'no-store',
  });
  if (!response.ok) throw await readApiError(response);
  return await response.json() as DeepQueryRun;
}

export async function cancelDeepQueryRun(runId: string): Promise<DeepQueryRun> {
  const response = await sessionFetch('/api/v1/runs/' + encodeURIComponent(runId) + '/cancel', {
    method: 'POST',
  });
  if (!response.ok) throw await readApiError(response);
  return await response.json() as DeepQueryRun;
}

export interface DeepQueryEvent {
  event_id: number;
  run_id: string;
  cursor: number;
  event_type: string;
  stage: string;
  level: string;
  message: string;
  created_at: string;
}

export async function fetchDeepQueryEvents(
  runId: string,
  signal?: AbortSignal,
): Promise<DeepQueryEvent[]> {
  const response = await sessionFetch(
    '/api/v1/runs/' + encodeURIComponent(runId) + '/events?cursor=0&limit=100',
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  const body = await response.json() as { events: DeepQueryEvent[] };
  return body.events;
}

export async function fetchDeepQuerySessions(
  knowledgeBaseId: string,
  signal?: AbortSignal,
): Promise<DeepQuerySessionSummary[]> {
  const response = await sessionFetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/deepquery-sessions',
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return ((await response.json()) as { sessions: DeepQuerySessionSummary[] }).sessions;
}

export async function fetchDeepQuerySession(
  knowledgeBaseId: string,
  sessionId: string,
  signal?: AbortSignal,
): Promise<DeepQuerySession> {
  const response = await sessionFetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId)
      + '/deepquery-sessions/' + encodeURIComponent(sessionId),
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json() as DeepQuerySession;
}

export interface DeepQueryEvidencePreview {
  run_id: string;
  evidence_id: string;
  source_id: string;
  revision: string;
  path: string;
  line_start: number | null;
  line_end: number | null;
  locator?: string | null;
  content_type?: 'text' | 'document';
  document_kind?: string | null;
  file_sha256: string;
  preview_start: number;
  preview_end: number;
  preview_lines: string[];
  preview_truncated: boolean;
  verified: true;
}

export async function fetchDeepQueryEvidencePreview(
  runId: string,
  evidenceId: string,
  signal?: AbortSignal,
): Promise<DeepQueryEvidencePreview> {
  const response = await sessionFetch(
    '/api/v1/runs/' + encodeURIComponent(runId) + '/evidence/' + encodeURIComponent(evidenceId),
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json() as DeepQueryEvidencePreview;
}


export interface ChatSummary {
  chat_id: string;
  knowledge_base_id: string;
  snapshot_id: string;
  created_at: string;
  last_activity_at?: string;
  title?: string | null;
}

export interface ChatSession extends ChatSummary {
  active: boolean;
  can_continue: boolean;
  turns: Array<QueryRun & { turn: number; preview: string; failure_message?: string | null }>;
  runner_available?: boolean;
}

export async function fetchChatAvailability(knowledgeBaseId: string, signal: AbortSignal): Promise<boolean> {
  const response = await fetch('/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/chat-status', {
    signal, cache: 'no-store',
  });
  if (!response.ok) throw await readApiError(response);
  return ((await response.json()) as { runner_available: boolean }).runner_available;
}

export async function fetchChats(knowledgeBaseId: string, signal?: AbortSignal): Promise<ChatSummary[]> {
  const response = await sessionFetch('/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/chats', { signal, cache: 'no-store' });
  if (!response.ok) throw await readApiError(response);
  return ((await response.json()) as { chats: ChatSummary[] }).chats;
}

export async function createChat(knowledgeBaseId: string, snapshotId: string): Promise<ChatSession> {
  const response = await sessionFetch('/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/chats', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ snapshot_id: snapshotId }),
  });
  if (!response.ok) throw await readApiError(response);
  return await response.json() as ChatSession;
}

export interface ChatDelta extends ChatSession {
  after_turn: number;
  turn_count: number;
}

export async function fetchChat(chatId: string, signal?: AbortSignal, afterTurn = 0): Promise<ChatDelta> {
  const response = await sessionFetch('/api/v1/chats/' + encodeURIComponent(chatId) + '?after_turn=' + afterTurn, { signal, cache: 'no-store' });
  if (!response.ok) throw await readApiError(response);
  return await response.json() as ChatDelta;
}


export interface ProductionJob {
  job_id: string;
  knowledge_base_id: string;
  operation: 'ingest' | 'update' | 'import' | string;
  request: { goal: string; selected_paths: string[] };
  base_snapshot_id: string;
  base_release_sequence: number;
  status: string;
  cancel_requested_at?: string | null;
  active_attempt?: {
    attempt_id: string;
    attempt_no: number;
    status: string;
    error_message?: string | null;
    supervisor?: {
      state: 'unregistered' | 'running' | 'partially_stopped' | 'stopped';
      registered_processes: number;
      active_processes: number;
    };
  } | null;
  created_at: string;
  updated_at: string;
  delivered_at?: string | null;
  runner_available?: boolean;
  message?: string;
}

export interface CreateProductionJobPayload {
  contract_version: '1';
  idempotency_key: string;
  knowledge_base_id: string;
  operation: 'ingest' | 'update';
  request: { goal: string; selected_paths: string[] };
  expected_base_snapshot_id?: string;
  expected_base_release_sequence?: number;
  expected_raw_revisions?: Record<string, string>;
}

export async function createProductionJob(
  payload: CreateProductionJobPayload,
): Promise<ProductionJob> {
  const response = await sessionFetch('/api/v1/production-jobs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw await readApiError(response);
  return await response.json() as ProductionJob;
}

export async function fetchProductionJob(
  jobId: string,
  signal?: AbortSignal,
): Promise<ProductionJob> {
  const response = await sessionFetch(
    '/api/v1/production-jobs/' + encodeURIComponent(jobId),
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json() as ProductionJob;
}

export interface ProductionJobEvent {
  cursor: number;
  event_type: string;
  status: string;
  level: string;
  message: string;
  created_at: string;
}

export async function fetchProductionJobs(
  knowledgeBaseId: string,
  signal?: AbortSignal,
): Promise<ProductionJob[]> {
  const response = await sessionFetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/production-jobs',
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  const result = await response.json() as { jobs: ProductionJob[] };
  return result.jobs;
}

export async function fetchProductionJobEvents(
  jobId: string,
  signal?: AbortSignal,
): Promise<ProductionJobEvent[]> {
  const response = await sessionFetch(
    '/api/v1/production-jobs/' + encodeURIComponent(jobId) + '/events',
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  const result = await response.json() as { events: ProductionJobEvent[] };
  return result.events;
}

export async function cancelProductionJob(jobId: string): Promise<ProductionJob> {
  const response = await sessionFetch(
    '/api/v1/production-jobs/' + encodeURIComponent(jobId) + '/cancel',
    { method: 'POST' },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json() as ProductionJob;
}

export async function retryProductionJob(
  jobId: string,
  idempotencyKey: string,
): Promise<ProductionJob> {
  const response = await sessionFetch(
    '/api/v1/production-jobs/' + encodeURIComponent(jobId) + '/retry',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ idempotency_key: idempotencyKey }),
    },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json() as ProductionJob;
}

export type CandidateDecision = 'approve' | 'reject' | 'request_changes';

export interface ReviewCandidateSummary {
  candidate_id: string;
  job_id: string;
  knowledge_base_id: string;
  operation: 'ingest' | 'update' | 'import' | string;
  base_snapshot_id: string;
  base_release_sequence: number;
  candidate_snapshot_id: string;
  job_input_revision_set_id: string;
  candidate_evidence_revision_set_id: string;
  dependency_manifest_id: string;
  visibility_manifest_id: string;
  base_dependency_manifest_id?: string;
  base_visibility_manifest_id?: string;
  status: string;
  created_at: string;
}

export interface PublishableCandidateSummary {
  candidate_id: string;
  operation: 'ingest' | 'update' | 'import' | string;
  status: 'approved';
  base_snapshot_id: string;
  base_release_sequence: number;
  approval_id: string;
  approved_at: string;
  created_at: string;
}

export interface ReviewFinding {
  finding_id?: string;
  path?: string | null;
  source_id?: string | null;
  revision?: string | null;
  locator?: string | null;
  status?: string;
  failure_code?: string | null;
  criticality?: string;
  severity?: string;
  footnote_id?: string | null;
  statement_excerpt?: string | null;
  reason?: string;
  message?: string;
  [key: string]: unknown;
}

export interface ReviewReport {
  report_id?: string;
  report_type?: string;
  status?: string;
  outcome?: string;
  summary?: string | Record<string, unknown>;
  deterministic_status?: string;
  agent_load_state?: string;
  coverage?: {
    total?: number;
    verified?: number;
    unverified?: number;
    contradicted?: number;
  };
  findings?: ReviewFinding[];
  limitations?: string[];
  unknown_paths?: string[];
  [key: string]: unknown;
}

export interface CandidateDiffFile {
  path: string;
  change_type: 'added' | 'modified' | 'deleted' | string;
  base_sha256?: string | null;
  candidate_sha256?: string | null;
  diff?: string | null;
  diff_unavailable_reason?: string | null;
}

export interface CandidateDiff {
  summary: { added: number; modified: number; deleted: number };
  files: CandidateDiffFile[];
  truncated: boolean;
  diff_budget_bytes: number;
}

export interface ReviewDecisionRecord {
  decision_id: string;
  approval_id?: string | null;
  candidate_id: string;
  decision: CandidateDecision;
  principal_id: string;
  target_visibility_scope?: string | null;
  reason: string;
  report_summary: Record<string, unknown>;
  evidence_classifications: Array<{ finding_id: string; criticality: string }>;
  waivers: Array<{ finding_id: string; report_id: string; source_id: string; revision?: string; failure_code: string; reason: string; principal_id: string; created_at: string }>;
  ai_review_acknowledgements: string[];
  created_at: string;
}

export interface ReviewCandidateDetail {
  candidate: ReviewCandidateSummary;
  dependency_manifest: Record<string, unknown>;
  visibility_manifest: Record<string, unknown>;
  base_dependency_manifest: Record<string, unknown>;
  base_visibility_manifest: Record<string, unknown>;
  diff: CandidateDiff | null;
  review_round: Record<string, unknown>;
  reports: Record<string, ReviewReport>;
  decisions: ReviewDecisionRecord[];
}

export interface ReleaseHead {
  current_snapshot_id: string;
  current_visibility_manifest_id: string;
  release_sequence: number;
  status: string;
  updated_at: string;
  updated_by?: string;
}

export interface ReleaseRecord {
  release_id: string;
  knowledge_base_id: string;
  sequence: number;
  action: string;
  from_snapshot_id?: string | null;
  to_snapshot_id: string;
  target_visibility_manifest_id: string;
  rollback_target_release_id?: string | null;
  base_release_sequence?: number | null;
  candidate_id?: string | null;
  approval_id?: string | null;
  idempotency_key: string;
  actor_principal_id: string;
  reason: string;
  created_at: string;
}

export interface ReleaseHistory {
  knowledge_base_id: string;
  head: ReleaseHead | null;
  releases: ReleaseRecord[];
}

export interface ReviewDecisionPayload {
  contract_version: '1';
  idempotency_key: string;
  decision: CandidateDecision;
  reason: string;
  target_visibility_scope?: 'source_intersection' | 'kb_readers';
  evidence_classifications?: Array<{
    finding_id: string;
    criticality: 'critical' | 'non_critical' | 'unclassified';
  }>;
  waivers?: Array<{ finding_id: string; reason: string }>;
  ai_review_acknowledgements?: string[];
}

export interface PublishCandidatePayload {
  contract_version: '1';
  idempotency_key: string;
  approval_id: string;
  expected_current_snapshot_id: string;
  expected_current_release_sequence: number;
  reason: string;
}

export async function fetchReviewCandidates(
  knowledgeBaseId: string,
  signal?: AbortSignal,
): Promise<ReviewCandidateSummary[]> {
  const response = await sessionFetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/candidates?limit=100',
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return ((await response.json()) as { candidates: ReviewCandidateSummary[] }).candidates;
}

export async function fetchPublishableCandidates(
  knowledgeBaseId: string,
  signal?: AbortSignal,
): Promise<PublishableCandidateSummary[]> {
  const response = await sessionFetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/publishable-candidates?limit=100',
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return ((await response.json()) as { candidates: PublishableCandidateSummary[] }).candidates;
}

export async function fetchReviewCandidate(
  candidateId: string,
  signal?: AbortSignal,
): Promise<ReviewCandidateDetail> {
  const response = await sessionFetch(
    '/api/v1/candidates/' + encodeURIComponent(candidateId),
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json() as ReviewCandidateDetail;
}

export async function fetchReleaseHistory(
  knowledgeBaseId: string,
  signal?: AbortSignal,
): Promise<ReleaseHistory> {
  const response = await sessionFetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/releases?limit=500',
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json() as ReleaseHistory;
}

export async function submitCandidateReviewDecision(
  candidateId: string,
  payload: ReviewDecisionPayload,
): Promise<{
  decision_id: string;
  approval_id: string | null;
  candidate_id: string;
  decision: CandidateDecision;
  candidate_status: string;
  review_round_id: string;
  created_at: string;
}> {
  const response = await sessionFetch(
    '/api/v1/candidates/' + encodeURIComponent(candidateId) + '/review-decisions',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json();
}

export async function publishReviewCandidate(
  candidateId: string,
  payload: PublishCandidatePayload,
): Promise<{ release: ReleaseRecord; head: ReleaseHead; created: boolean }> {
  const response = await sessionFetch(
    '/api/v1/candidates/' + encodeURIComponent(candidateId) + '/publish',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json();
}

export async function fetchKnowledgeBaseInitPreview(
  knowledgeBaseId: string,
  signal?: AbortSignal,
): Promise<KnowledgeBaseInitPreview> {
  const response = await sessionFetch(
    '/api/v1/admin/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/init-preview',
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json() as KnowledgeBaseInitPreview;
}

export async function initializeKnowledgeBase(
  knowledgeBaseId: string,
  payload: KnowledgeBaseInitRequestPayload,
): Promise<KnowledgeBaseInitResult> {
  const response = await sessionFetch(
    '/api/v1/admin/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/init',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json() as KnowledgeBaseInitResult;
}

export async function fetchAgentRuntimes(signal?: AbortSignal): Promise<AgentRuntimesResponse> {
  const response = await sessionFetch('/api/v1/runtimes', { signal, cache: 'no-store' });
  if (!response.ok) throw await readApiError(response);
  return await response.json() as AgentRuntimesResponse;
}

export async function fetchAdminUsers(signal?: AbortSignal): Promise<AdminUser[]> {
  const response = await sessionFetch('/api/v1/admin/users', { signal, cache: 'no-store' });
  if (!response.ok) throw await readApiError(response);
  return ((await response.json()) as { users: AdminUser[] }).users;
}

export async function createAdminUser(payload: {
  username: string;
  password: string;
  display_name?: string;
  is_admin?: boolean;
  reason: string;
}): Promise<AdminUser> {
  const response = await sessionFetch('/api/v1/admin/users', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw await readApiError(response);
  return ((await response.json()) as { user: AdminUser }).user;
}

export async function setAdminUserEnabled(
  userId: string,
  enabled: boolean,
  reason: string,
): Promise<AdminUser> {
  const response = await sessionFetch('/api/v1/admin/users/' + encodeURIComponent(userId), {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled, reason }),
  });
  if (!response.ok) throw await readApiError(response);
  return ((await response.json()) as { user: AdminUser }).user;
}

export async function fetchAdminKbAccess(
  knowledgeBaseId: string,
  signal?: AbortSignal,
): Promise<AdminKbAccessMatrix> {
  const response = await sessionFetch(
    '/api/v1/admin/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/access',
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return await response.json() as AdminKbAccessMatrix;
}

export async function assignAdminKbRole(
  knowledgeBaseId: string,
  userId: string,
  role: string,
  reason: string,
): Promise<void> {
  const response = await sessionFetch(
    '/api/v1/admin/knowledge-bases/' + encodeURIComponent(knowledgeBaseId)
      + '/principals/' + encodeURIComponent(userId) + '/roles',
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role, reason }),
    },
  );
  if (!response.ok) throw await readApiError(response);
}

export async function revokeAdminKbRole(
  knowledgeBaseId: string,
  userId: string,
  role: string,
): Promise<void> {
  const response = await sessionFetch(
    '/api/v1/admin/knowledge-bases/' + encodeURIComponent(knowledgeBaseId)
      + '/principals/' + encodeURIComponent(userId) + '/roles/' + encodeURIComponent(role),
    { method: 'DELETE' },
  );
  if (!response.ok) throw await readApiError(response);
}

export async function grantAdminRawRead(
  knowledgeBaseId: string,
  userId: string,
  rawSourceId: string,
  reason: string,
): Promise<void> {
  const response = await sessionFetch(
    '/api/v1/admin/knowledge-bases/' + encodeURIComponent(knowledgeBaseId)
      + '/principals/' + encodeURIComponent(userId)
      + '/raw-sources/' + encodeURIComponent(rawSourceId),
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ reason }),
    },
  );
  if (!response.ok) throw await readApiError(response);
}

export async function revokeAdminRawRead(
  knowledgeBaseId: string,
  userId: string,
  rawSourceId: string,
  reason: string,
): Promise<void> {
  const response = await sessionFetch(
    '/api/v1/admin/knowledge-bases/' + encodeURIComponent(knowledgeBaseId)
      + '/principals/' + encodeURIComponent(userId)
      + '/raw-sources/' + encodeURIComponent(rawSourceId)
      + '?reason=' + encodeURIComponent(reason),
    { method: 'DELETE' },
  );
  if (!response.ok) throw await readApiError(response);
}

export async function grantAdminSpecialPermission(
  knowledgeBaseId: string,
  userId: string,
  permission: string,
  reason: string,
): Promise<void> {
  const response = await sessionFetch(
    '/api/v1/admin/knowledge-bases/' + encodeURIComponent(knowledgeBaseId)
      + '/principals/' + encodeURIComponent(userId) + '/permissions',
    {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ permission, reason }),
    },
  );
  if (!response.ok) throw await readApiError(response);
}

export async function revokeAdminSpecialPermission(
  knowledgeBaseId: string,
  userId: string,
  permission: string,
  reason: string,
): Promise<void> {
  const response = await sessionFetch(
    '/api/v1/admin/knowledge-bases/' + encodeURIComponent(knowledgeBaseId)
      + '/principals/' + encodeURIComponent(userId)
      + '/permissions/' + encodeURIComponent(permission)
      + '?reason=' + encodeURIComponent(reason),
    { method: 'DELETE' },
  );
  if (!response.ok) throw await readApiError(response);
}

export async function fetchAuthPrincipal(
  knowledgeBaseId?: string,
  signal?: AbortSignal,
): Promise<{ roles: string[]; knowledge_base_id: string | null }> {
  const suffix = knowledgeBaseId
    ? '?knowledge_base_id=' + encodeURIComponent(knowledgeBaseId)
    : '';
  const response = await sessionFetch('/api/v1/auth/principal' + suffix, {
    signal,
    cache: 'no-store',
  });
  if (!response.ok) throw await readApiError(response);
  return await response.json() as { roles: string[]; knowledge_base_id: string | null };
}

export async function resetAdminUserPassword(
  userId: string,
  password: string,
  reason: string,
): Promise<AdminUser> {
  const response = await sessionFetch(
    '/api/v1/admin/users/' + encodeURIComponent(userId) + '/password-reset',
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password, reason }),
    },
  );
  if (!response.ok) throw await readApiError(response);
  return ((await response.json()) as { user: AdminUser }).user;
}

export async function fetchAdminAuditEvents(
  limit = 25,
  signal?: AbortSignal,
): Promise<AdminAuditEvent[]> {
  const response = await sessionFetch(
    '/api/v1/admin/audit-events?limit=' + encodeURIComponent(String(limit)),
    { signal, cache: 'no-store' },
  );
  if (!response.ok) throw await readApiError(response);
  return ((await response.json()) as { events: AdminAuditEvent[] }).events;
}
