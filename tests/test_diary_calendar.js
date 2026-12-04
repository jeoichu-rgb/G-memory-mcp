const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '..', 'diary-calendar.html'), 'utf8');
for (const match of html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/g)) new vm.Script(match[1]);
const source = html.match(/async function createDiary\([\s\S]*?\n}/)[0];

(async () => {
  const elements = {
    'nd-title': {value: '日记'}, 'nd-content': {value: '正文'},
    'nd-mood': {value: ''}, 'nd-st': {},
  };
  const requests = [];
  let refreshes = 0;
  const scope = vm.createContext({
    selDate: '2026-12-01', curYear: 2026, curMonth: 11,
    API_BASE: 'https://example.test', todayStr: () => '2026-12-04', hdr: () => ({}),
    document: {getElementById: id => elements[id]},
    fetch: async (url, options) => {
      requests.push({url, body: JSON.parse(options.body)});
      return {json: async () => ({status: 'ok'})};
    },
    loadAllDiaries: async () => { refreshes++; },
  });
  vm.runInContext(source, scope);
  await scope.createDiary();
  assert.equal(requests[0].body.date, '2026-12-01');
  assert.equal(scope.selDate, '2026-12-01');
  assert.equal(scope.curYear, 2026);
  assert.equal(scope.curMonth, 11);
  assert.equal(refreshes, 1);

  elements['nd-title'].value = '没有选择日期';
  elements['nd-content'].value = '正文';
  scope.selDate = null;
  await scope.createDiary();
  assert.equal(requests[1].body.date, '2026-12-04');

  elements['nd-title'].value = '保存期间切换日期';
  elements['nd-content'].value = '正文';
  scope.selDate = '2026-11-30';
  let finish;
  scope.fetch = (url, options) => {
    requests.push({url, body: JSON.parse(options.body)});
    return new Promise(resolve => { finish = () => resolve({json: async () => ({status: 'ok'})}); });
  };
  const pending = scope.createDiary();
  scope.selDate = '2026-12-02';
  finish();
  await pending;
  assert.equal(requests[2].body.date, '2026-11-30');
  assert.equal(scope.selDate, '2026-12-02');
  console.log('Diary calendar selected-date saves, refresh and in-flight date changes passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
