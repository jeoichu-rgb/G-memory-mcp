const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
for (const match of html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/g)) new vm.Script(match[1]);
const source = ['fmtUsd', 'loadOpenRouterUsage'].map(name => {
  return html.match(new RegExp('(?:async )?function ' + name + '\\([\\s\\S]*?\\n}'))[0];
}).join('\n');
const box = {}, sub = {};
let data = {ok: true, session_cost: 0.42, session_cost_estimated: true,
  total_credits: 30, balance_remaining: 26.05, usage_weekly: 1.58,
  usage: 3.92, limit: 10, limit_remaining: 9.56};
const context = vm.createContext({
  API_BASE: '', hdr: () => ({}), document: {getElementById: id => id === 'or-u-rows' ? box : sub},
  fetch: async () => ({json: async () => data}),
});
vm.runInContext(source, context);
(async () => {
  await context.loadOpenRouterUsage();
  assert.match(box.innerHTML, /本窗口 ≈\$0.42/);
  assert.match(box.innerHTML, /总额 \$30.00/);
  assert.match(box.innerHTML, /剩余 \$26.05/);
  assert.match(box.innerHTML, /本周 \$1.58/);
  assert.match(box.innerHTML, /width:13%/); // account spending, not window or key cap
  assert.doesNotMatch(box.innerHTML, /9.56|10.00|已用|上限/);
  data = {...data, session_cost: null, total_credits: null, balance_remaining: null,
    credits_error: 'management_key_required'};
  await context.loadOpenRouterUsage(true);
  assert.match(box.innerHTML, /本窗口 —/);
  assert.match(box.innerHTML, /总额 —/);
  assert.match(box.innerHTML, /剩余 —/);
  assert.doesNotMatch(box.innerHTML, /gfill|\$0.00/);
  assert.match(sub.textContent, /余额需配置管理密钥/);
  data = {...data, total_credits: 0, balance_remaining: 0, credits_error: null};
  await context.loadOpenRouterUsage();
  assert.match(box.innerHTML, /剩余 \$0.00/);
  assert.doesNotMatch(box.innerHTML, /NaN|Infinity/);
  console.log('OpenRouter card checks passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
