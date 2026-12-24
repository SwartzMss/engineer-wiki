import test from 'node:test';
import assert from 'node:assert/strict';
import {
  defaultFileClassifications,
  evaluateInitSubmission,
  initCapabilityRows,
  initSourceStatusLabel,
  shortInitRevision,
} from '../src/kb-init-helpers.ts';

function makePreview(overrides = {}) {
  return {
    knowledge_base_id: 'demo',
    display_name: 'Demo Wiki',
    configured_path: 'knowledge/wiki',
    initialized: false,
    head: null,
    recommended_mode: 'scaffold',
    can_initialize: true,
    blocking_reasons: [],
    permissions: {
      can_import: true,
      can_declassify: false,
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
      revision: 'a'.repeat(40),
      requested_ref: 'main',
      ref_resolution: 'local_branch',
      file_count: 10,
      total_bytes: 1024,
      docx_count: 0,
      code_intel_file_count: 8,
      unsupported_formats: [],
      message: '来源已就绪',
    }],
    capabilities: {
      git: { available: true, needed: true, message: 'Git 可用' },
      document_parser: { available: true, version: '1', needed: false, message: 'DOCX 解析器已就绪' },
      code_intel: { available: true, needed: true, message: '代码图谱引擎已就绪' },
      skills: {
        'wiki-ingest': { status: 'available', installed: true, message: '已发现' },
        'wiki-update': { status: 'missing', installed: false, message: '未安装' },
      },
      default_runtime: 'trae-acp',
    },
    warnings: [],
    ...overrides,
  };
}

test('shortInitRevision and initSourceStatusLabel format values cleanly', () => {
  assert.equal(shortInitRevision(null), '未固定');
  assert.equal(shortInitRevision('short-rev'), 'short-rev');
  assert.equal(shortInitRevision('a'.repeat(40)), 'aaaaaaaaaaaaaa…aaaaaa');
  assert.equal(initSourceStatusLabel('ready'), '已就绪');
  assert.equal(initSourceStatusLabel('unauthorized'), '缺少 raw.read 授权');
  assert.equal(initSourceStatusLabel('error'), '来源不可用');
});

test('defaultFileClassifications assigns deduplicated sorted source IDs per file', () => {
  const result = defaultFileClassifications(
    ['index.md', 'guides/start.md'],
    ['source-b', 'source-a', 'source-b'],
  );
  assert.deepEqual(result, {
    'index.md': ['source-a', 'source-b'],
    'guides/start.md': ['source-a', 'source-b'],
  });
});

test('initCapabilityRows summarizes core parsers and installed skills', () => {
  const rows = initCapabilityRows(makePreview());
  const byKey = new Map(rows.map(row => [row.key, row]));
  assert.equal(byKey.get('git')?.ok, true);
  assert.equal(byKey.get('document_parser')?.detail.includes('v1'), true);
  assert.equal(byKey.get('skill:wiki-ingest')?.ok, true);
  assert.equal(byKey.get('skill:wiki-update')?.ok, false);
});

test('evaluateInitSubmission enforces existing-wiki protection and raw/declassify checks', () => {
  const ready = makePreview();
  assert.equal(evaluateInitSubmission(ready, 'scaffold', false, ['code-repo']).allowed, true);

  // Without selected sources and without can_declassify -> blocked.
  const noDeclassify = evaluateInitSubmission(ready, 'scaffold', false, []);
  assert.equal(noDeclassify.allowed, false);
  assert.match(noDeclassify.reason ?? '', /kb\.declassify/);

  // Existing markdown blocks scaffold until ignoreExisting=true, while allowing existing mode.
  const withExisting = makePreview({
    recommended_mode: 'existing',
    existing_wiki: {
      directory_exists: true,
      markdown_count: 2,
      total_file_count: 2,
      files: ['index.md', 'arch.md'],
      truncated: false,
      error: null,
    },
  });
  assert.equal(evaluateInitSubmission(withExisting, 'scaffold', false, ['code-repo']).allowed, false);
  assert.equal(evaluateInitSubmission(withExisting, 'scaffold', true, ['code-repo']).allowed, true);
  assert.equal(evaluateInitSubmission(withExisting, 'existing', false, ['code-repo']).allowed, true);

  // Already initialized KB is blocked.
  const done = makePreview({ initialized: true });
  assert.equal(evaluateInitSubmission(done, 'scaffold', false, ['code-repo']).allowed, false);

  // Truncated existing wiki (>500 files) is blocked in existing mode to avoid silent quarantine.
  const truncated = makePreview({
    existing_wiki: {
      directory_exists: true,
      markdown_count: 501,
      total_file_count: 501,
      files: ['index.md'],
      truncated: true,
      error: null,
    },
  });
  assert.equal(evaluateInitSubmission(truncated, 'existing', false, ['code-repo']).allowed, false);

  // Non-TRAE runtime marks missing TRAE skills as ok (not required).
  const claudeRows = initCapabilityRows(makePreview({
    capabilities: {
      ...makePreview().capabilities,
      default_runtime: 'claude-acp',
    },
  }));
  const claudeUpdate = claudeRows.find(r => r.key === 'skill:wiki-update');
  assert.equal(claudeUpdate?.ok, true);
  assert.equal(claudeUpdate?.needed, false);
});
