const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
const source=fs.readFileSync(process.argv[2],'utf8'),item=JSON.parse(fs.readFileSync(process.argv[3],'utf8'));
const take=(a,b)=>{const i=source.indexOf(a),j=source.indexOf(b,i);assert(i>=0&&j>i);return source.slice(i,j)};
const context=vm.createContext({Date});vm.runInContext(take('function registryArticleDateLabel(', '\nfunction registryDateEndBound(')+take('function registryArticleDateSummary(', '\nconst REGISTRY_SUMMARY_PRESENTATION'),context);
const actual=context.registryArticleDateSummary(item); const occ=context.registryOccurrenceDateSummary({publication_date:item.publication_date,publication_date_evidence:item.publication_date_evidence});
assert(actual.includes('Jul 2026')&&!actual.includes('2026-07-15'));assert(occ.includes('Jul 2026')&&!occ.includes('2026-07-15'));
assert.equal(context.registryArticleDateSummary({publication_date:'2026-11-05'}),'Published 2026-11-05');assert.equal(context.registryArticleDateSummary({}),'Date unknown');
console.log(JSON.stringify({article_card:actual,pdf_occurrence:occ,day:context.registryArticleDateSummary({publication_date:'2026-11-05'}),unknown:context.registryArticleDateSummary({})},null,2));
