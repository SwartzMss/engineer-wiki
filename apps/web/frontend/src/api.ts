import type {
  GraphRequest,
  GraphResponse,
  KnowledgeBaseCatalog,
  WikiSnapshot,
  SearchResponse,
  WikiPage,
} from './types';

export class ApiError extends Error {
  code?: string;

  constructor(message: string, code?: string) {
    super(message);
    this.name = 'ApiError';
    this.code = code;
  }
}

export interface AuthSession {
  authenticated: boolean;
  setup_required: boolean;
  user?: {
    username: string;
    display_name: string;
    is_admin: boolean;
  };
  csrf_token?: string;
}

export async function fetchAuthSession(signal?: AbortSignal): Promise<AuthSession> {
  const response = await fetch('/api/v1/auth/session', {
    signal, credentials: 'same-origin', cache: 'no-store',
  });
  if (!response.ok) throw await readApiError(response);
  return await response.json() as AuthSession;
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
  return await response.json() as AuthSession;
}

export async function logout(csrfToken: string): Promise<void> {
  const response = await fetch('/api/v1/auth/logout', {
    method: 'POST',
    credentials: 'same-origin',
    cache: 'no-store',
    headers: { 'X-CSRF-Token': csrfToken },
  });
  if (!response.ok) throw await readApiError(response);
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
  runtime: 'trae-acp';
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
  const response = await fetch('/api/v1/skills', { signal, cache: 'no-store' });
  if (!response.ok) throw await readApiError(response);
  return await response.json() as SkillDiscovery;
}

async function readApiError(response: Response): Promise<ApiError> {
  try {
    const body = await response.json() as {
      detail?: { code?: string; message?: string } | string;
    };
    if (typeof body.detail === 'string') return new ApiError(body.detail);
    if (body.detail?.message) return new ApiError(body.detail.message, body.detail.code);
  } catch {
    // Use the HTTP status below when the response is not JSON.
  }
  return new ApiError('请求失败：HTTP ' + response.status);
}

export async function fetchKnowledgeBases(signal?: AbortSignal): Promise<KnowledgeBaseCatalog> {
  const response = await fetch('/api/v1/knowledge-bases', { signal });
  if (!response.ok) throw await readApiError(response);
  return (await response.json()) as KnowledgeBaseCatalog;
}

export async function fetchWikiSnapshot(
  knowledgeBaseId: string,
  signal?: AbortSignal,
): Promise<WikiSnapshot> {
  const response = await fetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/snapshot',
    { signal },
  );
  if (!response.ok) throw await readApiError(response);
  return (await response.json()) as WikiSnapshot;
}

export async function fetchWikiPage(
  knowledgeBaseId: string,
  pageId: string,
  signal?: AbortSignal,
): Promise<WikiPage> {
  const response = await fetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/pages/' + encodeURIComponent(pageId),
    { signal },
  );
  if (!response.ok) throw await readApiError(response);
  return (await response.json()) as WikiPage;
}


export interface SearchRequest {
  query: string;
  snapshotId: string;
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
    limit: String(request.limit ?? 20),
    offset: String(request.offset ?? 0),
  });

  const response = await fetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/search?' + params.toString(),
    { signal },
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
  if (request.pageId) params.set('page_id', request.pageId);

  const response = await fetch(
    '/api/v1/knowledge-bases/' + encodeURIComponent(knowledgeBaseId) + '/graph?' + params.toString(),
    { signal },
  );
  if (!response.ok) throw await readApiError(response);
  return (await response.json()) as GraphResponse;
}


// Serialize first-use identity creation in a browser profile, including across
// tabs when Web Locks is available. Never silently retry a POST on identity loss.
let sessionReady: Promise<void> | undefined;

async function openBrowserSession(): Promise<void> {
  const open = async () => {
    const response = await fetch('/api/v1/session', { cache: 'no-store', credentials: 'same-origin' });
    if (!response.ok) throw await readApiError(response);
  };
  if (typeof navigator !== 'undefined' && navigator.locks) {
    await navigator.locks.request('engineer-wiki-browser-identity', open);
  } else {
    await open();
  }
}

async function sessionFetch(url: string, options?: RequestInit): Promise<Response> {
  sessionReady ??= openBrowserSession().catch(error => {
    sessionReady = undefined;
    throw error;
  });
  await sessionReady;
  if (options?.signal?.aborted) throw new DOMException('Aborted', 'AbortError');
  const response = await fetch(url, { ...options, credentials: 'same-origin', cache: 'no-store' });
  return response;
}

export interface QueryCitation {
  page_id: string;
}

export type QueryOutcome = 'PASS' | 'PARTIAL' | 'BLOCKED' | 'FAIL';

export interface QueryRun {
  run_id: string;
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

export interface DeepQueryCitation {
  evidence_id: string;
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
