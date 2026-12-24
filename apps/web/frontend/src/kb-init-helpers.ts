import type {
  KnowledgeBaseInitMode,
  KnowledgeBaseInitPreview,
  KnowledgeBaseInitRawSource,
} from './types';

export interface InitCapabilityRow {
  key: string;
  label: string;
  ok: boolean;
  needed: boolean;
  detail: string;
}

export function shortInitRevision(value: string | null | undefined): string {
  if (!value) return '未固定';
  return value.length > 22 ? value.slice(0, 14) + '…' + value.slice(-6) : value;
}

export function initSourceStatusLabel(status: KnowledgeBaseInitRawSource['status']): string {
  if (status === 'ready') return '已就绪';
  if (status === 'unauthorized') return '缺少 raw.read 授权';
  return '来源不可用';
}

export function defaultFileClassifications(
  files: string[],
  rawSourceIds: string[],
): Record<string, string[]> {
  const sortedSources = [...new Set(rawSourceIds)].sort();
  const mapping: Record<string, string[]> = {};
  for (const file of files) {
    mapping[file] = [...sortedSources];
  }
  return mapping;
}

export function initCapabilityRows(preview: KnowledgeBaseInitPreview): InitCapabilityRow[] {
  const { capabilities } = preview;
  const rows: InitCapabilityRow[] = [
    {
      key: 'git',
      label: 'Git 来源能力',
      ok: capabilities.git.available || !capabilities.git.needed,
      needed: capabilities.git.needed,
      detail: capabilities.git.message,
    },
    {
      key: 'document_parser',
      label: 'DOCX 文档解析',
      ok: capabilities.document_parser.available || !capabilities.document_parser.needed,
      needed: capabilities.document_parser.needed,
      detail: capabilities.document_parser.available
        ? `${capabilities.document_parser.message}（v${capabilities.document_parser.version ?? '1'}）`
        : capabilities.document_parser.message,
    },
    {
      key: 'code_intel',
      label: '代码图谱引擎',
      ok: capabilities.code_intel.available || !capabilities.code_intel.needed,
      needed: capabilities.code_intel.needed,
      detail: capabilities.code_intel.message,
    },
  ];

  for (const skillName of ['wiki-ingest', 'wiki-update', 'wiki-query', 'wiki-deepquery']) {
    const skill = capabilities.skills[skillName];
    if (!skill) continue;
    const needed = capabilities.default_runtime === 'trae-acp';
    rows.push({
      key: `skill:${skillName}`,
      label: `Skill: ${skillName}`,
      ok: skill.installed || !needed,
      needed,
      detail: skill.installed
        ? '已发现有效 Skill'
        : needed
          ? skill.message
          : `当前运行时 ${capabilities.default_runtime} 无需全局 TRAE Skill`,
    });
  }
  return rows;
}

export function evaluateInitSubmission(
  preview: KnowledgeBaseInitPreview | null,
  mode: KnowledgeBaseInitMode,
  ignoreExisting: boolean,
  selectedSourceIds: string[],
): { allowed: boolean; reason: string | null } {
  if (!preview) return { allowed: false, reason: '正在加载初始化预检信息。' };
  if (preview.initialized) {
    return { allowed: false, reason: '该知识库已完成初始化，无需重复执行。' };
  }
  if (mode === 'existing') {
    if (preview.existing_wiki.markdown_count <= 0) {
      return { allowed: false, reason: '配置目录中未发现 Markdown 页面，请切换为「全新初始化」模式。' };
    }
    if (preview.existing_wiki.error) {
      return { allowed: false, reason: preview.existing_wiki.error };
    }
    if (preview.existing_wiki.truncated) {
      return {
        allowed: false,
        reason: '已有 Wiki 文件超过 500 个，Web 预检列表已截断；为避免未分类文件触发隔离，请改用显式初始导入 API 提供完整文件分类。',
      };
    }
    if (preview.raw_sources.length === 0 && !preview.permissions.can_declassify) {
      return {
        allowed: false,
        reason: '无 Raw Source 的独立知识库（开放为 kb_readers）需要 kb.declassify 权限。',
      };
    }
    if (preview.permissions.missing_raw_read_sources.length > 0 && preview.raw_sources.length > 0) {
      return {
        allowed: false,
        reason: '缺少部分 Raw Source 的 raw.read 授权：' + preview.permissions.missing_raw_read_sources.join(', '),
      };
    }
    return { allowed: true, reason: null };
  }

  // scaffold mode
  if (preview.existing_wiki.markdown_count > 0 && !ignoreExisting) {
    return {
      allowed: false,
      reason: '目录中已存在 Markdown 页面；请切换为「导入已有 Wiki 目录」，或勾选忽略现有目录。',
    };
  }
  if (selectedSourceIds.length === 0 && !preview.permissions.can_declassify) {
    return {
      allowed: false,
      reason: '未绑定任何 Raw Source（开放为 kb_readers）需要 kb.declassify 权限。',
    };
  }
  const byId = new Map(preview.raw_sources.map(item => [item.id, item]));
  for (const id of selectedSourceIds) {
    const source = byId.get(id);
    if (!source) return { allowed: false, reason: `未找到来源 ${id}` };
    if (!source.has_raw_read) {
      return { allowed: false, reason: `缺少来源 ${id} 的 raw.read 授权。` };
    }
    if (source.status !== 'ready') {
      return { allowed: false, reason: `来源 ${id} 不可用：${source.message}` };
    }
  }
  return { allowed: true, reason: null };
}
