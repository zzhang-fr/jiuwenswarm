import assert from 'node:assert/strict';
import test, { after } from 'node:test';
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { I18nextProvider } from 'react-i18next';
import { JSDOM } from 'jsdom';

// The chat.processing_status handler of the real useWebSocket hook, over an in-memory WebSocket
// (bundle: scripts/test-permission-answer-transport.mjs). Reserved DOM origin only; no network.
const dom = new JSDOM('<div id="root"></div>', { url: 'https://consumed-send.invalid', pretendToBeVisual: true });
class MemoryWebSocket {
  static OPEN = 1;
  static instance;
  constructor(url) {
    assert.equal(new URL(url).hostname, 'consumed-send.invalid');
    this.readyState = 0;
    this.requests = [];
    this.listeners = new Map();
    MemoryWebSocket.instance = this;
    queueMicrotask(() => { this.readyState = 1; this.onopen?.(); });
  }
  addEventListener(name, handler) {
    this.listeners.set(name, [...(this.listeners.get(name) ?? []), handler]);
  }
  send(raw) { this.requests.push(JSON.parse(raw)); }
  receive(frame) { this.onmessage?.({ data: JSON.stringify(frame) }); }
  close(code = 1000, reason = '') {
    this.readyState = 3;
    const event = { code, reason, wasClean: true };
    this.onclose?.(event);
    for (const handler of this.listeners.get('close') ?? []) handler(event);
  }
}
for (const [key, value] of Object.entries({
  window: dom.window, document: dom.window.document, navigator: dom.window.navigator,
  localStorage: dom.window.localStorage, HTMLElement: dom.window.HTMLElement, Node: dom.window.Node,
  Event: dom.window.Event, CustomEvent: dom.window.CustomEvent, IS_REACT_ACT_ENVIRONMENT: true,
  requestAnimationFrame: dom.window.requestAnimationFrame.bind(dom.window),
  cancelAnimationFrame: dom.window.cancelAnimationFrame.bind(dom.window),
  fetch: () => { throw new Error('Unexpected HTTP request'); }, WebSocket: MemoryWebSocket,
})) Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
after(() => dom.window.close());

const cache = '../node_modules/.cache/permission-answer-transport';
const { useWebSocket } = await import(`${cache}/hooks/useWebSocket.js`);
const { useChatStore, useSessionStore } = await import(`${cache}/stores/index.js`);
const { default: i18n } = await import(`${cache}/i18n/index.js`);
const { webClient } = await import(`${cache}/services/webClient.js`);
const { setMultiModelCollaborationEnabled } = await import(`${cache}/features/multiModelCollaboration/featureConfig.js`);

const sessionId = 'consumed-send';
async function mounted(run) {
  setMultiModelCollaborationEnabled(false);
  useChatStore.getState().ensureRuntime(sessionId);
  useChatStore.getState().setActiveSessionId(sessionId);
  useSessionStore.getState().ensureRuntime(sessionId);
  useSessionStore.getState().setMode(sessionId, 'agent');
  const observed = {};
  function Host() {
    observed.api = useWebSocket({ activeSessionId: sessionId });
    return null;
  }
  const root = createRoot(document.getElementById('root'));
  try {
    await act(async () => root.render(createElement(I18nextProvider, { i18n }, createElement(Host))));
    await run({ observed, socket: MemoryWebSocket.instance });
  } finally {
    await act(async () => root.unmount());
    await webClient.disconnect();
    useChatStore.getState().removeRuntime(sessionId);
    useSessionStore.getState().removeRuntime(sessionId);
  }
}

const sends = socket => socket.requests.filter(request => request.method === 'chat.send');
async function send(observed, socket, content) {
  await act(async () => { void observed.api.sendMessage(content, sessionId); });
  const request = sends(socket).at(-1);
  assert.equal(request.params.content, content);
  await act(async () => socket.receive({ type: 'res', id: request.id, ok: true, payload: { accepted: true } }));
  return request;
}
const close = (socket, payload) => act(async () => socket.receive({
  type: 'event', event: 'chat.processing_status', payload: { session_id: sessionId, is_processing: false, ...payload },
}));
const runtime = () => useChatStore.getState().getRuntime(sessionId);

test('a consumed close of the send the chat waits on frees the chat and sends the queued message once', async () => mounted(async ({ observed, socket }) => {
  const first = await send(observed, socket, 'first');
  useChatStore.getState().addToTaskQueue(sessionId, 'queued');
  assert.equal(runtime().isProcessing, true);

  // The Gateway's close for a send a plugin consumed; no turn and no processing_status true follow.
  await close(socket, { consumed: true, request_id: first.id });

  assert.deepEqual(sends(socket).map(request => request.params.content), ['first', 'queued']);
  assert.equal(runtime().taskQueue.length, 0);
  // The queued message is now the send the chat waits on.
  assert.equal(runtime().isProcessing, true);

  // The same close again belongs to a send the chat no longer waits on.
  await close(socket, { consumed: true, request_id: first.id });
  assert.equal(sends(socket).length, 2);
  assert.equal(runtime().isProcessing, true);
}));

test('a close without consumed while a local send waits keeps the queue parked', async () => mounted(async ({ observed, socket }) => {
  const first = await send(observed, socket, 'first');
  useChatStore.getState().addToTaskQueue(sessionId, 'queued');

  // The close of an earlier turn that the local send interrupts: the new turn is about to start.
  await close(socket, { request_id: 'an-earlier-turn' });

  assert.deepEqual(sends(socket).map(request => request.params.content), ['first']);
  assert.equal(runtime().taskQueue.length, 1);
  assert.ok(first.id);
}));

test('a consumed close of an older send leaves the newer send waiting and the queue parked', async () => mounted(async ({ observed, socket }) => {
  const first = await send(observed, socket, 'first');
  await send(observed, socket, 'second');
  useChatStore.getState().addToTaskQueue(sessionId, 'queued');

  // The second send's turn has not announced itself yet.
  await close(socket, { consumed: true, request_id: first.id });

  assert.deepEqual(sends(socket).map(request => request.params.content), ['first', 'second']);
  assert.equal(runtime().taskQueue.length, 1);
  assert.equal(runtime().isProcessing, true);
}));
