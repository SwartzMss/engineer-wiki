export type CheckStatus = 'ok' | 'warning' | 'error';
export type ValidationStatus = 'ready' | 'attention';
export type ConfigStatus = 'loaded' | 'missing' | 'invalid';

export interface ResourceCheck {
  resource: string;
  locator: string;
  status: CheckStatus;
  message: string;
  access_mode?: string | null;
}

export interface KnowledgeBaseValidation {
  status: ValidationStatus;
  checks: ResourceCheck[];
  error_count: number;
  warning_count: number;
}

export interface KnowledgeBase {
  knowledge_base_id: string;
  display_name: string;
  path: string;
  raw_sources?: RawSourceConfig[];
  validation: KnowledgeBaseValidation;
}

export interface RawSourceConfig {
  id: string;
  adapter: 'git' | 'filesystem';
  location: string;
  ref?: string | null;
}

export interface KnowledgeBaseCatalog {
  config_status: ConfigStatus;
  config_file: string;
  errors: string[];
  knowledge_bases: KnowledgeBase[];
}

export interface RawImpactPropagationPath {
  kind: 'caller' | 'importer';
  symbol_id?: string;
  name?: string;
  target_file?: string;
  import_expr?: string | null;
  distance: number;
  call_site_locator?: string | null;
}

export interface RawImpactLineDrift {
  status: 'aligned' | 'shifted' | 'drifted' | 'symbol_missing' | 'out_of_bounds' | 'slice_changed' | 'not_checked';
  cited_line_start?: number | null;
  cited_line_end?: number | null;
  current_total_lines?: number | null;
  checked_symbols?: string[];
  missing_symbols?: string[];
  suggested_line?: number | null;
  line_delta?: number | null;
  cited_slice_changed?: boolean | null;
  message?: string | null;
}

export interface RawImpactReference {
  page_path: string;
  source_id: string | null;
  previous_revision: string | null;
  current_revision: string | null;
  locator: string | null;
  raw_path: string | null;
  footnote_id: string | null;
  statement_excerpt: string | null;
  status: 'affected' | 'unaffected' | 'unknown';
  impact_kind?: 'direct' | 'transitive_code_intel' | 'none' | 'unknown';
  propagation_paths?: RawImpactPropagationPath[];
  line_drift?: RawImpactLineDrift | null;
  reason: string;
}

export type WikiPageFreshness =
  | 'fresh'
  | 'needs_revision_bump'
  | 'stale_direct'
  | 'stale_transitive'
  | 'unknown'
  | 'untracked';

export interface RawImpactPage {
  path: string;
  title: string;
  classification: string;
  references: RawImpactReference[];
  status: 'affected' | 'unknown';
  freshness?: WikiPageFreshness;
  affected_reference_count: number;
  direct_affected_reference_count?: number;
  transitive_affected_reference_count?: number;
  unknown_reference_count: number;
}

export interface RawImpactCodeIntelConcept {
  concept_id: string;
  name: string;
  status: string;
  matched_files: string[];
}

export interface RawImpactCodeIntelSummary {
  status: string;
  reason?: string | null;
  index_stats?: {
    files: number;
    symbols: number;
    call_edges_resolved: number;
    call_edges_unresolved: number;
    cache_hit: boolean;
  } | null;
  directly_affected_symbol_count: number;
  propagated_caller_count: number;
  propagated_file_count: number;
  affected_concepts: RawImpactCodeIntelConcept[];
  unindexed_or_unknown_files: string[];
}

export interface RawImpactSource {
  source_id: string;
  adapter: 'git' | 'filesystem';
  previous_revisions: string[];
  current_revision: string | null;
  status: 'changed' | 'changed_unreferenced' | 'unchanged' | 'unknown';
  changed_file_count: number | null;
  affected_reference_count: number;
  transitive_affected_reference_count?: number;
  unknown_reference_count: number;
  code_intel?: RawImpactCodeIntelSummary;
  message: string | null;
}

export interface RawImpactLineDriftWarning {
  page_path: string;
  page_title: string;
  source_id: string | null;
  locator: string | null;
  status: RawImpactLineDrift['status'];
  missing_symbols: string[];
  suggested_line: number | null;
  line_delta: number | null;
  message: string | null;
}

export interface RawImpactOrphanPage {
  path: string;
  title: string;
  reason: string;
}

export interface RawImpactDiagnostics {
  freshness_counts: Record<WikiPageFreshness, number>;
  line_drift_warnings: RawImpactLineDriftWarning[];
  orphan_pages: RawImpactOrphanPage[];
}

export interface RawRevisionImpact {
  knowledge_base_id: string;
  snapshot_id: string;
  release_sequence: number;
  checked_at: string;
  status: 'no_raw_dependencies' | 'up_to_date' | 'changes_detected' | 'impact_unknown' | 'no_linked_evidence_changed';
  summary: {
    source_count: number;
    changed_source_count: number;
    unknown_source_count: number;
    affected_page_count: number;
    transitive_affected_page_count?: number;
    unknown_page_count: number;
    unaffected_reference_count: number;
    line_drift_warning_count?: number;
    orphan_page_count?: number;
    needs_revision_bump_page_count?: number;
    code_intel_enabled?: boolean;
  };
  sources: RawImpactSource[];
  pages: RawImpactPage[];
  diagnostics?: RawImpactDiagnostics;
  limitations: string[];
}



export interface WikiPageSummary {
  page_id: string;
  title: string;
  path: string;
}

export interface ReaderWarning {
  message: string;
}

export interface WikiSnapshot {
  knowledge_base_id: string;
  display_name: string;
  snapshot_id: string;
  visibility_manifest_id: string;
  release_sequence: number;
  page_count: number;
  hidden_page_count: number;
  warning_count: number;
  pages: WikiPageSummary[];
  warnings: ReaderWarning[];
}

export interface WikiPage extends WikiPageSummary {
  knowledge_base_id: string;
  snapshot_id: string;
  visibility_manifest_id: string;
  release_sequence: number;
  markdown: string;
}

export interface SearchResult {
  page_id: string;
  title: string;
  path: string;
  snippet: string;
  matched_fields: Array<'title' | 'body'>;
}

export interface SearchResponse {
  knowledge_base_id: string;
  snapshot_id: string;
  visibility_manifest_id: string;
  release_sequence: number;
  query: string;
  total: number;
  limit: number;
  offset: number;
  results: SearchResult[];
}

export type GraphDirection = 'outgoing' | 'incoming' | 'both';

export interface GraphNode {
  page_id: string;
  title: string;
  path: string;
}

export interface GraphEdge {
  source_page_id: string;
  target_page_id: string;
  link_text: string;
  target_path: string;
  anchor: string | null;
}

export interface GraphWarning {
  page_id: string | null;
  target: string | null;
  reason: string;
}

export type GraphTruncationReason = 'node_limit' | 'link_limit' | 'edge_limit' | 'warning_limit';

export interface GraphResponse {
  knowledge_base_id: string;
  snapshot_id: string;
  visibility_manifest_id: string;
  release_sequence: number;
  nodes: GraphNode[];
  edges: GraphEdge[];
  warnings: GraphWarning[];
  truncated: boolean;
  truncation_reasons: GraphTruncationReason[];
  total_pages: number;
  indexed_edge_count: number;
}

export interface GraphRequest {
  pageId?: string;
  direction?: GraphDirection;
  depth?: 1 | 2;
  limit?: number;
  snapshotId: string;
  visibilityManifestId?: string;
}

export type KnowledgeBaseInitMode = 'scaffold' | 'existing';

export interface KnowledgeBaseInitUnsupportedFormat {
  extension: string;
  count: number;
  sample_paths: string[];
  source_id?: string;
}

export interface KnowledgeBaseInitRawSource {
  id: string;
  adapter: 'git' | 'filesystem';
  ref: string | null;
  status: 'ready' | 'unauthorized' | 'error';
  has_raw_read: boolean;
  revision: string | null;
  requested_ref: string | null;
  ref_resolution: string | null;
  file_count: number;
  total_bytes: number;
  docx_count: number;
  code_intel_file_count: number;
  unsupported_formats: KnowledgeBaseInitUnsupportedFormat[];
  message: string;
}

export interface KnowledgeBaseInitExistingWiki {
  directory_exists: boolean;
  markdown_count: number;
  total_file_count: number;
  files: string[];
  truncated: boolean;
  error: string | null;
}

export interface KnowledgeBaseInitCapabilityItem {
  available: boolean;
  needed: boolean;
  version?: string;
  message: string;
}

export interface KnowledgeBaseInitSkillItem {
  status: string;
  installed: boolean;
  message: string;
}

export interface KnowledgeBaseInitPreview {
  knowledge_base_id: string;
  display_name: string;
  configured_path: string;
  initialized: boolean;
  head: {
    current_snapshot_id: string;
    status: string;
    release_sequence: number;
    visibility_mode: string | null;
  } | null;
  recommended_mode: KnowledgeBaseInitMode;
  can_initialize: boolean;
  blocking_reasons: string[];
  permissions: {
    can_import: boolean;
    can_declassify: boolean;
    missing_raw_read_sources: string[];
  };
  existing_wiki: KnowledgeBaseInitExistingWiki;
  raw_sources: KnowledgeBaseInitRawSource[];
  capabilities: {
    git: KnowledgeBaseInitCapabilityItem;
    document_parser: KnowledgeBaseInitCapabilityItem;
    code_intel: KnowledgeBaseInitCapabilityItem;
    skills: Record<string, KnowledgeBaseInitSkillItem>;
    default_runtime: string;
  };
  warnings: string[];
}

export interface KnowledgeBaseInitRequestPayload {
  contract_version: '1';
  idempotency_key: string;
  mode: KnowledgeBaseInitMode;
  reason: string;
  selected_source_ids?: string[];
  file_classifications?: Record<string, string[]>;
  ignore_existing?: boolean;
}

export interface KnowledgeBaseInitResult {
  knowledge_base_id: string;
  snapshot_id: string;
  dependency_manifest_id: string;
  visibility_manifest_id: string;
  visibility_mode: string;
  status: string;
  release_sequence: number;
  created: boolean;
  no_op: boolean;
  mode: KnowledgeBaseInitMode;
  pinned_sources?: Array<{
    id: string;
    adapter: 'git' | 'filesystem';
    revision: string;
    file_count: number;
    docx_count: number;
  }>;
  unsupported_formats?: KnowledgeBaseInitUnsupportedFormat[];
}

export interface AgentRuntimeItem {
  runtime_id: string;
  display_name: string;
  description: string;
  protocol: string;
  require_skills: boolean;
  supports_write: boolean;
  read_ready: boolean;
  read_status: string;
  write_ready: boolean;
  write_status: string;
}

export interface AgentRuntimesResponse {
  default_runtime: string;
  runtimes: AgentRuntimeItem[];
}

export interface AdminUser {
  user_id: string;
  username: string;
  display_name: string;
  is_admin: boolean;
  enabled: boolean;
  created_at: string;
  last_login_at: string | null;
}

export interface AdminKbAccessPrincipal {
  user_id: string;
  principal_id: string;
  username: string;
  display_name: string;
  is_admin: boolean;
  enabled: boolean;
  roles: string[];
  raw_sources: string[];
  special_permissions: string[];
}

export interface AdminKbAccessMatrix {
  knowledge_base_id: string;
  configured_raw_sources: Array<{
    id: string;
    adapter: 'git' | 'filesystem';
    ref: string | null;
  }>;
  available_roles: string[];
  available_special_permissions: string[];
  principals: AdminKbAccessPrincipal[];
}

export interface AdminAuditEvent {
  event_id: string;
  actor_principal_id: string;
  action: string;
  target_type: string;
  target_id: string;
  outcome: string;
  reason: string | null;
  metadata?: Record<string, unknown>;
  created_at: string;
}
