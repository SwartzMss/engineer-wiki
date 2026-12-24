import { createElement, useEffect, useId, useState } from 'react';

let mermaidConfigured = false;
let renderSeq = 0;
const MAX_MERMAID_SOURCE_LENGTH = 50_000;

function scrubSvgStyles(svgHtml: string): string {
  // Inline SVG <style> rules apply to the host document; block @import and external url(...).
  return svgHtml.replace(
    /<style\b[^>]*>([\s\S]*?)<\/style>/gi,
    (_full, css: string) => {
      const cleaned = css
        .replace(/@import\b[^;]*;?/gi, '')
        .replace(/url\(\s*(['"]?)\s*(?!#)[^)]*\1\s*\)/gi, 'none');
      return `<style>${cleaned}</style>`;
    },
  );
}

export function MermaidDiagram({ source }: { source: string }) {
  const id = useId().replace(/[^a-zA-Z0-9_-]/g, '');
  const [svg, setSvg] = useState('');
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setSvg('');
    setFailed(false);

    if (
      source.length > MAX_MERMAID_SOURCE_LENGTH
      || /^\s*%%\s*\{/m.test(source)
      || /^\s*---(?:\r?\n|$)/.test(source)
    ) {
      setFailed(true);
      return () => {
        cancelled = true;
      };
    }

    const seq = ++renderSeq;
    void (async () => {
      const [{ default: mermaid }, { default: DOMPurify }] = await Promise.all([
        import('mermaid'),
        import('dompurify'),
      ]);

      if (!mermaidConfigured) {
        mermaid.initialize({
          startOnLoad: false,
          securityLevel: 'strict',
          theme: 'dark',
          maxTextSize: MAX_MERMAID_SOURCE_LENGTH,
          maxEdges: 500,
          suppressErrorRendering: true,
          secure: [
            'secure',
            'securityLevel',
            'startOnLoad',
            'maxTextSize',
            'maxEdges',
            'suppressErrorRendering',
            'themeCSS',
            'themeVariables',
            'flowchart',
          ],
          flowchart: { htmlLabels: false, useMaxWidth: true },
          sequence: { useMaxWidth: true },
        });
        mermaidConfigured = true;
      }

      const result = await mermaid.render(`wiki-mermaid-${id}-${seq}`, source);
      const rawSafeSvg = DOMPurify.sanitize(result.svg, {
        USE_PROFILES: { svg: true, svgFilters: true },
        FORBID_TAGS: ['foreignObject', 'script', 'iframe', 'a', 'image'],
        FORBID_ATTR: ['onload', 'onclick', 'onerror', 'href', 'xlink:href'],
        ALLOW_DATA_ATTR: false,
        RETURN_TRUSTED_TYPE: false,
      });
      const safeSvg = rawSafeSvg ? scrubSvgStyles(rawSafeSvg) : '';
      if (!cancelled && safeSvg) setSvg(safeSvg);
      else if (!cancelled) setFailed(true);
    })().catch(() => {
      if (!cancelled) setFailed(true);
    });

    return () => {
      cancelled = true;
    };
  }, [source, id]);

  if (failed) {
    return createElement(
      'div',
      { className: 'wiki-mermaid wiki-mermaid--error', role: 'group' },
      createElement('p', null, 'Mermaid 图表无法渲染，已保留原始代码。'),
      createElement('pre', null, createElement('code', null, source)),
    );
  }

  return createElement(
    'figure',
    { className: 'wiki-mermaid' },
    svg
      ? createElement('div', {
          className: 'wiki-mermaid-svg',
          role: 'img',
          'aria-label': 'Mermaid 图表',
          dangerouslySetInnerHTML: { __html: svg },
        })
      : createElement('div', { className: 'wiki-mermaid-loading', role: 'status' }, '正在渲染 Mermaid 图表…'),
  );
}
