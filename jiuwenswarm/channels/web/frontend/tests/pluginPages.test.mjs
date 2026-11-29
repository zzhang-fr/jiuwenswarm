import assert from 'node:assert/strict';
import test from 'node:test';

import {
  PLUGIN_PAGES_PROTOCOL, createPluginPagesRelay, frameRectToWindow, parsePluginPageRequest,
} from '../node_modules/.cache/plugin-pages/pluginPages.mjs';
import { normalizeApplicationPluginManifest } from '../node_modules/.cache/plugin-pages/manifest.mjs';
import * as pluginPages from '../node_modules/.cache/plugin-pages/pluginPages.mjs';

const request = (id, action, params) => ({ protocol: PLUGIN_PAGES_PROTOCOL, version: 1, type: 'request', id, action, params });

test('parses each action field by field and refuses anything else', () => {
  assert.ok(parsePluginPageRequest(request(1, 'open', { pageId: 'app:mock:mail', url: 'http://127.0.0.1:9/mock/mail/' })));
  assert.ok(parsePluginPageRequest(request(2, 'place', { pageId: 'a', x: -4, y: 0.5, width: 300, height: 200 })));
  assert.ok(parsePluginPageRequest(request(3, 'navigate', { pageId: 'a', move: 'back' })));
  for (const action of ['show', 'hide', 'capture', 'close']) assert.ok(parsePluginPageRequest(request(4, action, { pageId: 'a' })));
  assert.equal(parsePluginPageRequest(request(5, 'open', { pageId: 'a', url: 'javascript:alert(1)' })), null);
  assert.equal(parsePluginPageRequest(request(6, 'place', { pageId: 'a', x: 0, y: 0, width: -1, height: 1 })), null);
  assert.equal(parsePluginPageRequest(request(7, 'show', { pageId: 'a', extra: true })), null);
  assert.equal(parsePluginPageRequest(request(8, 'navigate', { pageId: 'a', move: 'home' })), null);
  assert.equal(parsePluginPageRequest(request(0, 'show', { pageId: 'a' })), null);
  assert.equal(parsePluginPageRequest(request(9, 'evaluate', { pageId: 'a' })), null);
  assert.equal(parsePluginPageRequest({ ...request(10, 'show', { pageId: 'a' }), extra: 1 }), null);
  assert.equal(parsePluginPageRequest(request(11, 'show', { pageId: 'bad id' })), null);
});

test('maps a frame rectangle into the window and clips it to the frame', () => {
  const frame = { x: 72, y: 0, width: 1528, height: 1000 };
  assert.deepEqual(frameRectToWindow({ x: 100, y: 50, width: 400, height: 300 }, frame), { x: 172, y: 50, width: 400, height: 300 });
  assert.deepEqual(frameRectToWindow({ x: -20, y: 900, width: 100, height: 300 }, frame), { x: 72, y: 900, width: 80, height: 100 });
  assert.deepEqual(frameRectToWindow({ x: 2000, y: 0, width: 10, height: 10 }, frame).width, 0);
});

function harness() {
  const posted = [];
  const calls = [];
  let listener = null;
  const source = {};
  const api = {
    attach: async (...args) => { calls.push(['attach', ...args]); return true; },
    request: async (key, value) => {
      calls.push(['request', key, value]);
      if (value.params.pageId === 'missing') throw new Error("Error invoking remote method 'desktop:pages:request': Error: PAGE_NOT_FOUND");
      return { pageId: value.params.pageId };
    },
    detach: async key => { calls.push(['detach', key]); return true; },
    onEvent: callback => { listener = callback; return () => { listener = null; }; },
  };
  let box = { x: 72, y: 10, width: 1000, height: 800 };
  let seen;
  const relay = createPluginPagesRelay(api, {
    box: () => box, visible: () => (seen === undefined ? box : seen), target: () => source, post: message => posted.push(message),
  }, 'example-plugin', ['http://127.0.0.1'], 'example-plugin:page:k1');
  const settle = () => new Promise(resolve => setTimeout(resolve, 0));
  return {
    relay, posted, calls, source, emit: payload => listener?.(payload), setBox: next => { box = next; },
    setVisible: next => { seen = next; }, settle,
  };
}

test('relays requests only from its frame, with rectangles in window coordinates', async () => {
  const { relay, posted, calls, source, settle } = harness();
  relay.onMessage({ source: {}, data: request(1, 'show', { pageId: 'a' }) });
  relay.onMessage({ source, data: { protocol: 'other', type: 'request', id: 1 } });
  await settle();
  assert.deepEqual(posted, []);
  relay.onMessage({ source, data: request(2, 'place', { pageId: 'a', x: 10, y: 20, width: 300, height: 200 }) });
  await settle(); await settle();
  assert.deepEqual(calls.at(-1), ['request', 'example-plugin:page:k1', { action: 'place', params: { pageId: 'a', rect: { x: 82, y: 30, width: 300, height: 200 } } }]);
  assert.deepEqual(posted.at(-1), { protocol: PLUGIN_PAGES_PROTOCOL, version: 1, type: 'result', id: 2, ok: true, value: { pageId: 'a' } });
  relay.onMessage({ source, data: request(3, 'show', { pageId: 'missing' }) });
  await settle(); await settle();
  assert.deepEqual(posted.at(-1).error.code, 'PAGE_NOT_FOUND');
  relay.onMessage({ source, data: request(4, 'show', { pageId: 'a', bad: 1 }) });
  await settle();
  assert.deepEqual(posted.at(-1), { protocol: PLUGIN_PAGES_PROTOCOL, version: 1, type: 'result', id: 4, ok: false, error: { code: 'SCHEMA_ERROR', message: 'SCHEMA_ERROR' } });
});

test('answers ready once attached, and only to its frame', async () => {
  const { relay, posted, source, settle } = harness();
  relay.onMessage({ source: {}, data: { protocol: PLUGIN_PAGES_PROTOCOL, version: 1, type: 'ready' } });
  relay.onMessage({ source, data: { protocol: PLUGIN_PAGES_PROTOCOL, version: 1, type: 'ready', extra: 1 } });
  await settle();
  assert.deepEqual(posted, []);
  relay.onMessage({ source, data: { protocol: PLUGIN_PAGES_PROTOCOL, version: 1, type: 'ready' } });
  await settle();
  assert.deepEqual(posted, [{ protocol: PLUGIN_PAGES_PROTOCOL, version: 1, type: 'ready' }]);
});

test('a new document in the frame attaches the frame again, which closes the pages of the one before', async () => {
  const { relay, calls, source, settle } = harness();
  relay.onMessage({ source, data: { protocol: PLUGIN_PAGES_PROTOCOL, version: 1, type: 'ready' } });
  relay.onMessage({ source, data: { protocol: PLUGIN_PAGES_PROTOCOL, version: 1, type: 'ready' } });
  await settle(); await settle();
  assert.deepEqual(calls.filter(call => call[0] === 'attach').length, 2);
});

test('places pages again when the frame moves, forwards its events, and detaches when disposed', async () => {
  const { relay, posted, calls, source, emit, setBox, settle } = harness();
  relay.onMessage({ source, data: request(1, 'place', { pageId: 'a', x: 0, y: 0, width: 100, height: 100 }) });
  await settle(); await settle();
  setBox({ x: 300, y: 10, width: 1000, height: 800 });
  relay.frameChanged();
  await settle(); await settle();
  assert.deepEqual(calls.at(-1)[2].params.rect, { x: 300, y: 10, width: 100, height: 100 });
  emit({ frameKey: 'other', event: { type: 'closed', pageId: 'a', reason: 'closed' } });
  emit({ frameKey: 'example-plugin:page:k1', event: { type: 'state', pageId: 'a', url: 'http://127.0.0.1/x', title: 'X', loading: false, canGoBack: false, canGoForward: false } });
  assert.deepEqual(posted.at(-1), { protocol: PLUGIN_PAGES_PROTOCOL, version: 1, type: 'state', pageId: 'a', url: 'http://127.0.0.1/x', title: 'X', loading: false, canGoBack: false, canGoForward: false });
  relay.dispose();
  await settle(); await settle();
  assert.deepEqual(calls.at(-1), ['detach', 'example-plugin:page:k1']);
});

test('the manifest keeps a plugin frame\'s declared page origins', () => {
  const [plugin] = normalizeApplicationPluginManifest({ api_version: 1, plugins: [{
    plugin_id: 'p', plugin_version: '1', id: 'p-page', nav_key: 'app:p', title: 'P', render_mode: 'iframe', position: 1,
    desktop_pages: ['http://127.0.0.1', 3],
  }] });
  assert.deepEqual(plugin.desktop_pages, ['http://127.0.0.1']);
});

test('follows a frame that moves without resizing, and sends nothing when nothing moved', async () => {
  const { relay, calls, source, setBox, settle } = harness();
  relay.onMessage({ source, data: request(1, 'place', { pageId: 'a', x: 0, y: 0, width: 100, height: 100 }) });
  await settle(); await settle();
  const before = calls.length;
  relay.frameChanged();
  await settle(); await settle();
  assert.equal(calls.length, before, 'a scroll that moves nothing sends nothing');
  setBox({ x: 72, y: -40, width: 1000, height: 800 });
  relay.frameChanged();
  await settle(); await settle();
  assert.deepEqual(calls.at(-1)[2].params.rect, { x: 72, y: -40, width: 100, height: 100 });
});

test('draws a page only over the part of the frame in view, hides it out of view and places it again on return', async () => {
  const { relay, calls, source, setVisible, settle } = harness();
  setVisible({ x: 72, y: 60, width: 1000, height: 750 });
  relay.onMessage({ source, data: request(1, 'place', { pageId: 'a', x: 0, y: 0, width: 100, height: 100 }) });
  await settle(); await settle();
  assert.deepEqual(calls.at(-1)[2].params.rect, { x: 72, y: 60, width: 100, height: 50 });
  setVisible(null);
  relay.frameChanged();
  await settle(); await settle();
  assert.deepEqual(calls.at(-1)[2].params.rect, { x: 72, y: 10, width: 0, height: 0 });
  setVisible(undefined);
  relay.frameChanged();
  await settle(); await settle();
  assert.deepEqual(calls.at(-1)[2].params.rect, { x: 72, y: 10, width: 100, height: 100 });
});

test('intersects rectangles', () => {
  const { intersectRects } = pluginPages;
  assert.equal(typeof intersectRects, 'function');
  assert.deepEqual(intersectRects({ x: 0, y: 0, width: 10, height: 10 }, { x: 5, y: 5, width: 10, height: 10 }), { x: 5, y: 5, width: 5, height: 5 });
  assert.equal(intersectRects({ x: 0, y: 0, width: 10, height: 10 }, { x: 10, y: 0, width: 5, height: 5 }), null);
});
