// Run with node tests/test_chat_session_usage.js.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const html = fs.readFileSync(path.join(__dirname, '..', 'chat.html'), 'utf8');
for (const match of html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/g)) new vm.Script(match[1]);
const names = ['handleWSMessage', 'finalizeMessage', 'clearMessages', 'switchSession',
  'applyUsageUpdate', 'updateContextFromSession', 'renderContextBar', 'fmtTokens',
  'isOpenRouterModel', 'isDevinModel', 'setActiveModel'];
const source = names.map(name => {
  const match = html.match(new RegExp('function ' + name + '\\([\\s\\S]*?\\n}'));
  assert.ok(match, name);
  return match[0];
}).join('\n');
const elements = {
  contextText: {}, contextFill: {style: {}}, messages: {},
  modelSelect: {}, effortSelect: {}, app: {classList: {add() {}}},
  sendBtn: {classList: {remove() {}}},
};
const scope = vm.createContext({
  document: {getElementById: id => elements[id]},
  currentSessionId: 'or-a', contextUsed: 0, contextTotal: 128000,
  contextSessionCost: null, contextCostSessionId: null, compactionCount: 0,
  currentBubble: null, currentAssistantRow: null, currentTextNode: null,
  OPENROUTER_MODEL_PREFIX: 'openrouter:', DEVIN_MODEL_PREFIX: 'devin:',
  OPENROUTER_CONTEXT_TOKENS: 200000, DEVIN_CONTEXT_TOKENS: 200000,
  SUBSCRIPTION_CONTEXT_TOKENS: 200000,
  sessions: [{id: 'or-a', model: 'openrouter:openai/gpt-4o-2024-11-20'},
    {id: 'or-b', model: 'openrouter:openai/gpt-4o-2024-11-20'}],
  localStorage: {setItem() {}}, wsSend() {}, resetDevinKeepaliveControl() {},
  refreshKeepaliveControl() {}, renderSessions() {}, showTyping() {},
});
vm.runInContext(source, scope);
scope.renderHistory = () => scope.clearMessages();
const label = () => elements.contextText.textContent;
const reply = {
  event: 'message:complete', sessionId: 'or-a', runtime: 'openrouter',
  cost: 0.1, session_usage: {total_cost: 5.25}, context_window: 128000,
  turn_usage: {input_tokens: 90000}, context_size: {input_tokens: 7700},
};
scope.handleWSMessage(reply);
assert.equal(label(), '7.7k / 128.0k · $5.2500');

scope.handleWSMessage({...reply, event: 'system:usage', session_usage: {total_cost: 5.3},
  context_size: {input_tokens: 8000, cache_read_input_tokens: 1000, output_tokens: 50}});
assert.equal(label(), '9.0k / 128.0k · $5.3000');
scope.setActiveModel('openrouter:openai/gpt-4o-2024-11-20');
assert.match(label(), /\$5.3000$/); // model/KAL repaint must retain the total
scope.handleWSMessage({event: 'system:usage', usage: {input_tokens: 9500}});
assert.equal(label(), '9.5k / 128.0k · $5.3000'); // partial update must retain cost

scope.switchSession('or-b');
assert.doesNotMatch(label(), /\$/); // no previous session's cost while loading
scope.handleWSMessage({...reply, session_usage: {total_cost: 999}});
scope.handleWSMessage({...reply, event: 'system:usage', session_usage: {total_cost: 999}});
assert.doesNotMatch(label(), /999|\$/); // reject delayed old-session messages
scope.handleWSMessage({event: 'session:history', sessionId: 'or-b',
  messages: [], session_usage: {total_cost: 0}});
assert.match(label(), /\$0.0000$/); // a fresh window is an explicit zero

scope.switchSession('or-a');
scope.handleWSMessage({event: 'session:history', sessionId: 'or-a',
  messages: [], session_usage: {total_cost: 5.3}});
assert.match(label(), /\$5.3000$/); // reconnect restores the server's persisted total
scope.handleWSMessage({event: 'session:history', sessionId: 'or-b',
  messages: [], session_usage: {total_cost: 99}});
assert.match(label(), /\$5.3000$/);
console.log('Chat session totals, repaint, history restore and stale-event isolation passed');
