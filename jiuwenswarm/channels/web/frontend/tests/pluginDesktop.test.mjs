import assert from 'node:assert/strict';
import test from 'node:test';

import {
  PLUGIN_DESKTOP_PROTOCOL, createPluginDesktopRelay, grantedActions, parsePluginDesktopRequest,
} from '../node_modules/.cache/plugin-desktop/pluginDesktop.mjs';

const request = (id, action, params) => ({ protocol: PLUGIN_DESKTOP_PROTOCOL, version: 1, type: 'request', id, action, params });
const LINKS = { externalLinks: ['https://sign-in.example.com'] };

test('only the actions the manifest grants are offered', () => {
  assert.deepEqual(grantedActions({}), []);
  assert.deepEqual(grantedActions(LINKS), ['openExternal']);
  assert.deepEqual(grantedActions({ ...LINKS, sessionFiles: true }), ['openExternal', 'openFile']);
});

test('parses openExternal field by field and refuses anything else', () => {
  const actions = grantedActions(LINKS);
  assert.ok(parsePluginDesktopRequest(request(1, 'openExternal', { url: 'https://sign-in.example.com/oauth/authorize?x=1' }), actions));
  assert.equal(parsePluginDesktopRequest(request(2, 'openExternal', { url: 'http://sign-in.example.com/' }), actions), null);
  assert.equal(parsePluginDesktopRequest(request(3, 'openExternal', { url: 'file:///etc/passwd' }), actions), null);
  assert.equal(parsePluginDesktopRequest(request(4, 'openExternal', { url: 'https://a/', extra: 1 }), actions), null);
  assert.equal(parsePluginDesktopRequest(request(5, 'openExternal', { url: 'https://a/' }), []), null, 'not granted');
  assert.equal(parsePluginDesktopRequest(request(0, 'openExternal', { url: 'https://a/' }), actions), null);
  assert.equal(parsePluginDesktopRequest({ ...request(6, 'openExternal', { url: 'https://a/' }), extra: 1 }), null);
});

function harness({ activated = true, grants = LINKS, folders = {} } = {}) {
  const calls = [];
  const posted = [];
  const target = {};
  let active = activated;
  const api = {
    attach: async (...args) => { calls.push(['attach', ...args]); return true; },
    request: async (key, value) => { calls.push(['request', key, value]); return { opened: true }; },
    detach: async key => { calls.push(['detach', key]); return true; },
  };
  const relay = createPluginDesktopRelay(api, {
    target: () => target, post: message => posted.push(message), activated: () => active,
    sessionFolder: async id => folders[id] ?? null,
  }, 'example-plugin', grants, 'plugin:page:k1');
  const settle = () => new Promise(resolve => setTimeout(resolve, 0));
  return { relay, calls, posted, target, settle, setActive: value => { active = value; } };
}

test('answers ready with the granted actions and relays a request the person started', async () => {
  const { relay, calls, posted, target, settle } = harness();
  relay.onMessage({ source: target, data: { protocol: PLUGIN_DESKTOP_PROTOCOL, version: 1, type: 'ready' } });
  await settle();
  assert.deepEqual(posted.at(-1), { protocol: PLUGIN_DESKTOP_PROTOCOL, version: 1, type: 'ready', actions: ['openExternal'] });
  relay.onMessage({ source: target, data: request(7, 'openExternal', { url: 'https://sign-in.example.com/x' }) });
  await settle();
  assert.deepEqual(calls.find(call => call[0] === 'request'), ['request', 'plugin:page:k1', { action: 'openExternal', params: { url: 'https://sign-in.example.com/x' } }]);
  assert.deepEqual(posted.at(-1), { protocol: PLUGIN_DESKTOP_PROTOCOL, version: 1, type: 'result', id: 7, ok: true, value: { opened: true } });
  relay.dispose();
  await settle();
  assert.deepEqual(calls.at(-1), ['detach', 'plugin:page:k1']);
});

test('relays openExternal without the parent page\'s user activation: the desktop asks the person', async () => {
  const { relay, calls, posted, target, settle } = harness({ activated: false });
  relay.onMessage({ source: target, data: request(8, 'openExternal', { url: 'https://sign-in.example.com/x' }) });
  await settle();
  assert.deepEqual(posted.at(-1), { protocol: PLUGIN_DESKTOP_PROTOCOL, version: 1, type: 'result', id: 8, ok: true, value: { opened: true } });
  assert.equal(calls.filter(call => call[0] === 'request').length, 1);
});

test('refuses a request from another source, or malformed', async () => {
  const { relay, calls, posted, target, settle } = harness();
  relay.onMessage({ source: {}, data: request(9, 'openExternal', { url: 'https://sign-in.example.com/x' }) });
  relay.onMessage({ source: target, data: request(10, 'evaluate', { code: '1' }) });
  await settle();
  assert.equal(posted.at(-1).error.code, 'SCHEMA_ERROR');
  assert.equal(calls.filter(call => call[0] === 'request').length, 0);
});

test('openFile names the session, and the relay hands the desktop app the session folder from Swarm', async () => {
  const actions = grantedActions({ sessionFiles: true });
  assert.ok(parsePluginDesktopRequest(request(1, 'openFile', { sessionId: 's-1', path: 'calc.py', line: 4, reveal: false }), actions));
  assert.equal(parsePluginDesktopRequest(request(2, 'openFile', { sessionId: 's-1', path: 'calc.py', line: 0, reveal: false }), actions), null);
  assert.equal(parsePluginDesktopRequest(request(3, 'openFile', { sessionId: 's-1', path: 'calc.py', line: 1, reveal: false, folder: '/' }), actions), null);
  assert.equal(parsePluginDesktopRequest(request(4, 'openFile', { sessionId: 's 1', path: 'calc.py', line: null, reveal: true }), actions), null);
  const { relay, calls, posted, target, settle } = harness({ grants: { sessionFiles: true }, folders: { 's-1': '/work/project' } });
  relay.onMessage({ source: target, data: request(5, 'openFile', { sessionId: 's-1', path: 'calc.py', line: 4, reveal: false }) });
  await settle(); await settle();
  assert.deepEqual(calls.find(call => call[0] === 'request')[2],
    { action: 'openFile', params: { folder: '/work/project', path: 'calc.py', line: 4, reveal: false } });
  relay.onMessage({ source: target, data: request(6, 'openFile', { sessionId: 's-2', path: 'calc.py', line: null, reveal: false }) });
  await settle(); await settle();
  assert.equal(posted.at(-1).error.code, 'NO_SESSION_FOLDER');
});
