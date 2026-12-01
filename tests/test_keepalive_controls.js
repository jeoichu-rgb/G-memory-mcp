// Run with node tests/test_keepalive_controls.js.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '..', 'chat.html'), 'utf8');
for (const match of html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/g)) {
  new vm.Script(match[1]);
}
const names = [
  'isOpenRouterModel', 'isDevinModel', 'setActiveModel',
  'selectedKeepaliveRuntime', 'resetDevinKeepaliveControl',
  'refreshKeepaliveControl', 'applyKeepaliveStatus', 'toggleDevinKeepalive',
  'switchSession', 'switchModel',
];
const source = names.map(name => {
  const match = html.match(new RegExp('function ' + name + '\\([\\s\\S]*?\\n}'));
  assert.ok(match, name + ' should exist');
  return match[0];
}).join('\n');
const button = {
  hidden: true, disabled: true, textContent: 'KAL', attributes: {},
  setAttribute(name, value) { this.attributes[name] = value; },
  getAttribute(name) { return this.attributes[name]; },
};
const modelSelect = {value: 'openrouter:anthropic/claude-opus-4.6'};
const sent = [];
const context = vm.createContext({
  currentSessionId: 'or-chat', keepaliveControl: null, keepaliveRequestId: 0,
  OPENROUTER_MODEL_PREFIX: 'openrouter:', DEVIN_MODEL_PREFIX: 'devin:',
  OPENROUTER_CONTEXT_TOKENS: 200000, DEVIN_CONTEXT_TOKENS: 200000,
  SUBSCRIPTION_CONTEXT_TOKENS: 200000,
  ws: {readyState: 1}, WebSocket: {OPEN: 1},
  wsSend: (event, payload) => sent.push({event, ...payload}),
  document: {getElementById: id => id === 'modelSelect' ? modelSelect : button},
  localStorage: {setItem() {}}, clearMessages() {}, renderSessions() {},
  renderContextBar() {},
  sessions: [
    {id: 'or-chat', runtime: 'openrouter', model: modelSelect.value},
    {id: 'd-chat', runtime: 'devin', model: 'devin:claude-opus-4-6-thinking'},
  ],
});
button.classList = {add() {}};
vm.runInContext(source, context);

function run(code) { vm.runInContext(code, context); }
function status(runtime, sessionId, enabled, revision = 1) {
  return {
    runtime, sessionId, enabled, revision,
    ...(runtime === 'devin' ? {canToggle: true} : {
      bound: true, backendSessionId: runtime + '-backend', bindingId: runtime + '-binding',
    }),
    requestId: context.keepaliveRequestId,
  };
}

run('refreshKeepaliveControl()');
assert.equal(button.hidden, false);
assert.equal(button.disabled, true);
assert.equal(sent.at(-1).event, 'openrouter:keepalive_status');
const orStatus = status('openrouter', 'or-chat', true);
context.applyKeepaliveStatus(status('devin', 'or-chat', false));
context.applyKeepaliveStatus({...orStatus, sessionId: 'old-chat'});
assert.equal(button.disabled, true);
context.applyKeepaliveStatus(orStatus);
assert.equal(button.textContent, 'KAL 开');
run('toggleDevinKeepalive()');
assert.equal(sent.at(-1).event, 'openrouter:keepalive_toggle');
assert.equal(sent.at(-1).sessionId, 'or-chat');
assert.equal(sent.at(-1).backendSessionId, 'openrouter-backend');
assert.equal(sent.at(-1).bindingId, 'openrouter-binding');
assert.equal(sent.at(-1).enabled, false);

sent.length = 0;
run("switchSession('d-chat')");
assert.deepEqual(sent.map(message => message.event), ['session:switch', 'devin:keepalive_status']);
assert.equal(button.disabled, true);
const beforeStatus = sent.length;
run('toggleDevinKeepalive()');
assert.equal(sent.length, beforeStatus);
context.applyKeepaliveStatus({...orStatus, requestId: context.keepaliveRequestId});
assert.equal(button.disabled, true);
context.applyKeepaliveStatus(status('devin', 'd-chat', false));
assert.equal(button.textContent, 'KAL 关');
assert.equal(button.disabled, false);
run('toggleDevinKeepalive()');
assert.equal(sent.at(-1).event, 'devin:keepalive_toggle');
assert.equal(sent.at(-1).backendSessionId, undefined);
assert.equal(sent.at(-1).bindingId, undefined);
assert.equal(sent.at(-1).enabled, true);

run('refreshKeepaliveControl()');
const oldRequest = status('devin', 'd-chat', true, 1);
run('refreshKeepaliveControl()');
context.applyKeepaliveStatus(oldRequest);
assert.equal(button.disabled, true);
context.applyKeepaliveStatus(status('devin', 'd-chat', false, 3));
context.applyKeepaliveStatus({...status('devin', 'd-chat', true, 2), requestId: undefined});
assert.equal(button.textContent, 'KAL 关');
context.applyKeepaliveStatus({...status('devin', 'd-chat', false, 3), canToggle: false});
assert.equal(button.disabled, true);

sent.length = 0;
modelSelect.value = 'openrouter:anthropic/claude-opus-4.6';
run('switchModel()');
assert.deepEqual(sent.map(message => message.event), ['config:model', 'openrouter:keepalive_status']);
assert.equal(button.disabled, true);
run("setActiveModel('devin:claude-opus-4-6-thinking')");
assert.equal(sent.at(-1).event, 'devin:keepalive_status');
run("setActiveModel('claude-sonnet-4-6')");
assert.equal(button.hidden, true);

run('currentSessionId = null');
run("setActiveModel('devin:claude-opus-4-6-thinking')");
assert.equal(sent.at(-1).event, 'devin:keepalive_status');
assert.equal(sent.at(-1).sessionId, null);
context.applyKeepaliveStatus(status('devin', null, false));
assert.equal(button.disabled, false);
run('toggleDevinKeepalive()');
assert.equal(sent.at(-1).event, 'devin:keepalive_toggle');
assert.equal(sent.at(-1).sessionId, null);
assert.equal(sent.at(-1).enabled, true);

assert.equal((html.match(/id="devinKalButton"/g) || []).length, 1);
assert.ok(html.includes('onclick="toggleDevinKeepalive()" hidden disabled>KAL</button>'));
console.log('KAL model routing, session isolation, stale status rejection and frontend syntax passed');
