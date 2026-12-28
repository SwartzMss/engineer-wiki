import test from 'node:test';
import assert from 'node:assert/strict';
import {
  buildUpdateJobGoal,
  filterImpactPages,
  freshnessLabel,
  lineDriftMeta,
  pageImpactCategory,
  pageStatusLabel,
  pageTone,
  referenceImpactMeta,
} from '../src/raw-impact-helpers.ts';

const directPage = {
  path: 'index.md',
  title: '总览',
  classification: 'raw_derived',
  status: 'affected',
  affected_reference_count: 1,
  direct_affected_reference_count: 1,
  unknown_reference_count: 0,
  references: [{
    page_path: 'index.md',
    source_id: 'src',
    previous_revision: 'a'.repeat(40),
    current_revision: 'b'.repeat(40),
    locator: 'git.line_range(src/boot.py#L1-L2)',
    raw_path: 'src/boot.py',
    footnote_id: 'boot',
    statement_excerpt: 'Calls `compute_timeout()`.',
    status: 'affected',
    impact_kind: 'direct',
    line_drift: {
      status: 'drifted',
      line_delta: 16,
      suggested_line: 17,
      message: '符号已漂移至第 17 行',
    },
    reason: '文件变化',
  }],
};

const unknownPage = {
  path: 'modules/core.md',
  title: '核心模块',
  classification: 'raw_derived',
  status: 'unknown',
  affected_reference_count: 0,
  unknown_reference_count: 1,
  references: [{
    page_path: 'modules/core.md',
    source_id: 'src',
    previous_revision: null,
    current_revision: 'b'.repeat(40),
    locator: null,
    raw_path: null,
    footnote_id: null,
    statement_excerpt: null,
    status: 'unknown',
    reason: '缺少 Locator',
  }],
};

test('classifies direct and unknown pages accurately', () => {
  assert.equal(pageImpactCategory(directPage), 'direct');
  assert.equal(pageStatusLabel(directPage), 'Evidence 文件变化');
  assert.equal(pageTone(directPage), 'is-affected');

  assert.equal(pageImpactCategory(unknownPage), 'unknown');
  assert.equal(pageStatusLabel(unknownPage), '影响未知');
  assert.equal(pageTone(unknownPage), 'is-unknown');
});

test('formats reference badges and line-drift badges', () => {
  assert.deepEqual(referenceImpactMeta(directPage.references[0]), {
    label: '直接文件变化',
    tone: 'is-affected',
  });
  assert.deepEqual(lineDriftMeta(directPage.references[0].line_drift), {
    label: '符号行号漂移 (+16行)',
    tone: 'is-drift',
  });
  assert.deepEqual(lineDriftMeta({ status: 'out_of_bounds' }), {
    label: '行号越界',
    tone: 'is-affected',
  });
  assert.equal(lineDriftMeta({ status: 'aligned' }), null);
  assert.equal(freshnessLabel('needs_revision_bump'), '仅需更新版本号');
});

test('filters pages by direct, line_drift, and unknown', () => {
  const all = [directPage, unknownPage];
  assert.equal(filterImpactPages(all, 'all').length, 2);
  assert.deepEqual(filterImpactPages(all, 'direct').map(p => p.path), ['index.md']);
  assert.deepEqual(filterImpactPages(all, 'line_drift').map(p => p.path), ['index.md']);
  assert.deepEqual(filterImpactPages(all, 'unknown').map(p => p.path), ['modules/core.md']);
});

test('buildUpdateJobGoal includes line-drift guidance when applicable', () => {
  const goal = buildUpdateJobGoal(
    {
      snapshot_id: 'sha256:' + 'a'.repeat(64),
      pages: [directPage, unknownPage],
    },
    ['index.md'],
  );
  assert.match(goal, /Raw Revision 影响分析/);
  assert.match(goal, /行号漂移告警页面.*index\.md/);
});
