// Execute the unchanged article-detail date-rendering path with the native fixture response.
const fs = require('fs');
const vm = require('vm');
const source = fs.readFileSync(process.argv[2], 'utf8');
const article = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
function part(start, end) {
  const begin = source.indexOf(start), finish = source.indexOf(end, begin);
  if (begin < 0 || finish < 0) throw Error('actual frontend path changed');
  return source.slice(begin, finish);
}
const metric = part('function registryMetric(', '\nfunction registryDateEndBound(');
const prefix = part('async function loadRegistryArticle(', '    if (article.content_update?.change_note) {');
const actualDatePath = prefix + '  } catch (error) { throw error; }\n}\n';
const rendered = [];
const context = {
  article, console, encodeURIComponent,
  registryElement: (tag, _css, value) => ({tag, value, children: [], append(...nodes) { this.children.push(...nodes); }}),
  state: {registry: {evidenceNavigationSequence: 0, articleDetailRequestSequence: 0}},
  els: {registryArticlesPanel: {}, registryArticleTitle: {}, registryOriginalLink: {},
        registryArticleMeta: {append(...nodes) { rendered.push(...nodes); }}},
  showMobileDetail() {}, resetRegistryArticleDetail() {}, reviewedCheckedSourceUrl() { return ''; },
  safeSourceUrl(url) { return url || ''; }, async registryFetch() { return article; },
};
vm.createContext(context);
vm.runInContext(metric + '\n' + actualDatePath, context);
context.loadRegistryArticle('pdf-good', 'pdf').then(() => {
  const values = rendered.map(node => node.children.map(child => child.value));
  console.log(JSON.stringify(values, null, 2));
  const pub = values.find(([label]) => label === 'Publication date');
  const content = values.find(([label]) => label === 'Published');
  if (!pub || !pub[1].includes('Jul 2026') || pub[1].includes('2026-07-15')) throw Error('publication precision unexpected');
  if (!content || !content[1].includes('Jul 2026') || content[1].includes('2026-07-15')) throw Error('month midpoint is not labeled as sorting');
}).catch(error => { console.error(error); process.exitCode = 1; });
