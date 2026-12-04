import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../showcase/app.js', import.meta.url), 'utf8');
const extract = (name) => source.match(new RegExp(`(?:async )?function ${name}\\([^)]*\\) \\{[\\s\\S]*?\\n\\}`))?.[0];
const names = ['showMobileDetail', 'registryElement', 'safeSourceUrl', 'reviewedCheckedSourceUrl', 'resetRegistryArticleDetail', 'appendRegistryTags', 'appendPdfAppearances', 'appendRegistryPdfOccurrences', 'registryMetric', 'registryArticleDateLabel', 'registryArticleDateSummary', 'registryOccurrenceDateSummary', 'registrySummaryPresentation', 'loadRegistryArticle'];
const created = [];
const document = { createElement(tag) {
  const element = { tag, children: [], append(...items) { this.children.push(...items); },
    replaceChildren(...items) { this.children = [...items]; },
    setAttribute(name, value) { this[name] = value; }, removeAttribute(name) { delete this[name]; },
    get childElementCount() { return this.children.length; } };
  created.push(element);
  return element;
} };
const articleDetail = document.createElement('section');
const articleTitle = document.createElement('h2');
const articleMeta = document.createElement('dl');
const articleInfo = document.createElement('details');
const enrichment = document.createElement('div');
const appearancesSection = document.createElement('section');
const appearancesEl = document.createElement('ul');
const contentSection = document.createElement('section');
const originalLink = document.createElement('a');
const context = vm.createContext({ document, URL, console,
  state: { registry: { articleDetailRequestSequence: 0, evidenceNavigationSequence: 0 } },
  els: { registryArticleDetail: articleDetail, registryArticleTitle: articleTitle,
    registryArticleMeta: articleMeta, registryArticleInfo: articleInfo, registryEnrichment: enrichment,
    registryAppearances: appearancesEl, registryAppearancesSection: appearancesSection,
    registryContentSection: contentSection, registryOriginalLink: originalLink,
    registryContentTitle: document.createElement('h3'), registryMarkdown: document.createElement('div') },
  registryErrorMessage: (error) => String(error),
  appendInformationCheck: () => {},
});
vm.runInContext(source.match(/const REGISTRY_SUMMARY_PRESENTATION = \{[\s\S]*?\n\};/)?.[0], context);
for (const name of names) {
  const fn = extract(name);
  assert.ok(fn, `missing ${name}`);
  vm.runInContext(fn, context);
}
const text = (node) => [node.textContent, ...(node.children || []).map(text)].filter(Boolean).join(' ');
const rootTags = (node, label) => node.children.filter((child) => child.children?.[0]?.textContent === label);
const anchors = (node) => [...(node.tag === 'a' ? [{ label: node.textContent, href: node.href }] : []), ...(node.children || []).flatMap(anchors)];


const proof = { text: 'Jul 2026', source_date_precision: 'month', date_normalization: 'month_midpoint' };
for (const articleSource of ['pdf', 'registry']) {
  for (const [overrides, expected] of [
    [{}, 'Jul 2026 (normalized to 2026-07-15 for sorting) · source'],
    [{content_date_evidence: {}}, '2026-07 (normalized to 2026-07-15 for sorting) · source'],
    [{content_date_evidence: undefined}, '2026-07 (normalized to 2026-07-15 for sorting) · source'],
    [{content_date_evidence: {...proof, authority: 'human_override'}, content_date_authority: 'human_override'}, 'Jul 2026 (normalized to 2026-07-15 for sorting) · human_override'],
    [{content_date_precision: 'day', content_date_evidence: {authority: 'human_override'}, content_date_authority: 'human_override'}, '2026-07-15 · human_override'],
    [{content_date_precision: undefined, content_date_evidence: undefined}, '2026-07-15 · source'],
  ]) {
    const article = {title: 'Article', source_kind: articleSource, occurrences: [], publication_date: '2026-07-15',
      publication_date_evidence: proof, content_date: '2026-07-15', content_date_label: 'Published',
      content_date_precision: 'month', content_date_normalization: 'month_midpoint',
      content_date_authority: 'source', content_date_evidence: proof, ...overrides};
    context.registryFetch = async () => article;
    await context.loadRegistryArticle('article', articleSource);
    assert.equal(text(rootTags(articleMeta, 'Published')[0]), 'Published ' + expected);
    assert.match(context.registryArticleDateSummary(article), /Jul 2026 \(normalized to 2026-07-15 for sorting\)/);
  }
}
console.log('PASS month precision and legacy day dates in PDF and Registry details');
