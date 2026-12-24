import test from 'node:test';
import assert from 'node:assert/strict';
import {
  buildUpdateJobGoal,
  codeIntelStatusLabel,
  filterImpactPages,
  formatPropagationStep,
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
  transitive_affected_reference_count: 0,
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

const transitivePage = {
  path: 'arch/entry.md',
  title: '启动入口',
  classification: 'raw_derived',
  status: 'affected',
  affected_reference_count: 1,
  direct_affected_reference_count: 0,
  transitive_affected_reference_count: 1,
  unknown_reference_count: 0,
  references: [{
    page_path: 'arch/entry.md',
    source_id: 'src',
    previous_revision: 'a'.repeat(40),
    current_revision: 'b'.repeat(40),
    locator: 'git.line_range(src/entry.py#L1-L4)',
    raw_path: 'src/entry.py',
    footnote_id: 'entry',
    statement_excerpt: 'Delegates to helper.',
    status: 'affected',
    impact_kind: 'transitive_code_intel',
    propagation_paths: [{
      kind: 'caller',
      symbol_id: 'src/entry.py::entry_boot',
      name: 'entry_boot',
      distance: 1,
      call_site_locator: 'git.line_range(src/entry.py#L4-L4)',
    }],
    reason: '调用链间接影响',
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

test('classifies direct, transitive, mixed, and unknown pages accurately', () => {
  assert.equal(pageImpactCategory(directPage), 'direct');
  assert.equal(pageStatusLabel(directPage), 'Evidence 文件变化');
  assert.equal(pageTone(directPage), 'is-affected');

  assert.equal(pageImpactCategory(transitivePage), 'transitive');
  assert.equal(pageStatusLabel(transitivePage), '调用链间接影响');
  assert.equal(pageTone(transitivePage), 'is-transitive');

  const mixedPage = {
    ...directPage,
    direct_affected_reference_count: 1,
    transitive_affected_reference_count: 1,
  };
  assert.equal(pageImpactCategory(mixedPage), 'mixed');
  assert.equal(pageStatusLabel(mixedPage), '直接 + 间接影响');
  assert.equal(pageTone(mixedPage), 'is-mixed');

  assert.equal(pageImpactCategory(unknownPage), 'unknown');
  assert.equal(pageStatusLabel(unknownPage), '影响未知');
});

test('formats reference badges, line-drift badges, and propagation steps', () => {
  assert.deepEqual(referenceImpactMeta(transitivePage.references[0]), {
    label: '调用链间接影响',
    tone: 'is-transitive',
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

  assert.equal(
    formatPropagationStep(transitivePage.references[0].propagation_paths[0]),
    '调用方 entry_boot · 1 跳',
  );
  assert.equal(
    formatPropagationStep({ kind: 'importer', target_file: 'src/helper.py', distance: 1 }),
    '导入依赖 src/helper.py · 1 跳',
  );
  assert.equal(codeIntelStatusLabel({ status: 'analyzed' }), '代码图谱已分析');
  assert.equal(freshnessLabel('needs_revision_bump'), '仅需更新版本号');
});

test('filters pages by direct, transitive, line_drift, and unknown', () => {
  const all = [directPage, transitivePage, unknownPage];
  assert.equal(filterImpactPages(all, 'all').length, 3);
  assert.deepEqual(filterImpactPages(all, 'direct').map(p => p.path), ['index.md']);
  assert.deepEqual(filterImpactPages(all, 'transitive').map(p => p.path), ['arch/entry.md']);
  assert.deepEqual(filterImpactPages(all, 'line_drift').map(p => p.path), ['index.md']);
  assert.deepEqual(filterImpactPages(all, 'unknown').map(p => p.path), ['modules/core.md']);
});

test('buildUpdateJobGoal includes transitive and line-drift guidance when applicable', () => {
  const goal = buildUpdateJobGoal(
    {
      snapshot_id: 'sha256:' + 'a'.repeat(64),
      pages: [directPage, transitivePage, unknownPage],
    },
    ['index.md', 'arch/entry.md'],
  );
  assert.match(goal, /Raw Revision 影响分析/);
  assert.match(goal, /code_intel.*arch\/entry\.md/);
  assert.match(goal, /行号漂移告警页面.*index\.md/);
});
