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
  'switchSession', 'switchModel', 'handleWSMessage',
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
  document: {getElementById: id => ({
    modelSelect, devinKalButton: button, app: {classList: {add() {}}},
  })[id]},
  localStorage: {setItem() {}}, clearMessages() {}, renderSessions() {},
  renderContextBar() {}, closeMcpPanel() {}, showError() {},
  setTimeout() {},
  sessions: [
    {id: 'or-chat', runtime: 'openrouter', model: modelSelect.value},
    {id: 'd-chat', runtime: 'devin', model: 'devin:claude-opus-4-6-thinking'},
  ],
});
vm.runInContext(source, context);

function run(code) { vm.runInContext(code, context); }
function status(runtime, sessionId, enabled, revision = 1) {
  return {
    runtime, sessionId, enabled, revision, canToggle: true,
    ...(runtime === 'openrouter' ? {
      backendSessionId: runtime + '-backend', bindingId: runtime + '-binding',
    } : {}),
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
context.applyKeepaliveStatus({...orStatus, canToggle: undefined, bound: true});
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

for (const route of ['devin', 'openrouter']) {
  const model = context.sessions.find(session => session.runtime === route).model;
  const parentId = route + '-parent';
  const childId = route + '-forged';
  context.currentSessionId = parentId;
  context.setActiveModel(model);
  const parentStatus = status(route, parentId, true);
  context.applyKeepaliveStatus(parentStatus);

  context.handleWSMessage({event: 'session:forge_result', ok: false});
  assert.equal(context.currentSessionId, parentId);
  assert.equal(button.textContent, 'KAL 开');

  // The dropdown can be stale when the Forge result arrives.
  modelSelect.value = context.sessions.find(session => session.runtime !== route).model;
  const childStatus = {
    ...status(route, childId, false), requestId: undefined,
    ...(route === 'openrouter' ? {backendSessionId: 'forged-cc'} : {}),
  };
  sent.length = 0;
  context.handleWSMessage({
    event: 'session:forge_result', ok: true,
    sessionId: childId, model, keepaliveStatus: childStatus,
  });
  assert.equal(sent.length, 0);
  assert.equal(modelSelect.value, model);
  assert.equal(button.textContent, 'KAL 关');
  assert.equal(button.disabled, false);
  context.handleWSMessage({...parentStatus, event: route + ':keepalive_status'});
  assert.equal(button.textContent, 'KAL 关');
  run('toggleDevinKeepalive()');
  assert.equal(sent.at(-1).event, route + ':keepalive_toggle');
  assert.equal(sent.at(-1).sessionId, childId);
  assert.equal(sent.at(-1).enabled, true);
  if (route === 'openrouter') assert.equal(sent.at(-1).backendSessionId, 'forged-cc');

  // A gateway without status in the Forge reply still answers a fresh query.
  context.handleWSMessage({event: 'session:forge_result', ok: true, sessionId: 'legacy-child'});
  assert.equal(sent.at(-1).event, route + ':keepalive_status');
  assert.equal(sent.at(-1).sessionId, 'legacy-child');
}

assert.equal((html.match(/id="devinKalButton"/g) || []).length, 1);
run("setActiveModel('openrouter:openai/gpt-4o-2024-11-20')");
assert.equal(context.contextTotal, 128000);
assert.equal(sent.at(-1).event, 'openrouter:keepalive_status');
assert.ok(html.includes('>4o（1120）OR</option>'));
run("setActiveModel('openrouter:anthropic/claude-opus-4.6')");
assert.equal(context.contextTotal, 200000);
assert.ok(html.includes('onclick="toggleDevinKeepalive()" hidden disabled>KAL</button>'));
console.log('KAL model routing, session isolation, stale status rejection and frontend syntax passed');
