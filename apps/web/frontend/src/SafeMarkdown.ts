import { createElement, isValidElement } from 'react';
import ReactMarkdown from 'react-markdown';
import type { Components } from 'react-markdown';
import rehypeSanitize from 'rehype-sanitize';
import remarkGfm from 'remark-gfm';
import { MermaidDiagram } from './MermaidDiagram.ts';

const baseComponents: Components = {
  a: ({ href, children }) => {
    // Agent text has no reliable base path; citations are separate controls.
    if (!href || !/^(https?:\/\/|mailto:)/i.test(href)) {
      return createElement('span', null, children);
    }
    return createElement('a', { href, target: '_blank', rel: 'noreferrer noopener' }, children);
  },
  img: ({ alt }) => createElement('span', { className: 'wiki-image-placeholder' }, alt || '图片资源暂不可用'),
  code: ({ className, children }) => {
    if (/(?:^|\s)language-mermaid(?:\s|$)/.test(className ?? '')) {
      return createElement(MermaidDiagram, {
        source: String(children).replace(/\n$/, ''),
      });
    }
    return createElement('code', { className }, children);
  },
  pre: ({ children }) => {
    const isMermaidChild = (item: unknown): boolean =>
      isValidElement<{ className?: string }>(item)
      && (
        item.type === MermaidDiagram
        || /(?:^|\s)language-mermaid(?:\s|$)/.test(item.props?.className ?? '')
      );
    const child = Array.isArray(children)
      ? children.find(isMermaidChild)
      : (isMermaidChild(children) ? children : undefined);
    if (isValidElement(child)) return child;
    return createElement('pre', null, children);
  },
};

export function SafeMarkdown({ markdown, components = {} }: {
  markdown: string;
  components?: Components;
}) {
  return createElement(ReactMarkdown, {
    remarkPlugins: [remarkGfm],
    rehypePlugins: [rehypeSanitize],
    // Never interpret raw HTML. Reader image overrides can only point to validated Wiki assets.
    skipHtml: true,
    components: { ...baseComponents, ...components },
    children: markdown,
  });
}
