import assert from 'node:assert/strict';
import test from 'node:test';

import {
  PLUGIN_DESKTOP_PROTOCOL, createPluginDesktopRelay, grantedActions, parsePluginDesktopRequest, sessionFolderOf,
} from '../node_modules/.cache/plugin-desktop/pluginDesktop.mjs';

const request = (id, action, params) => ({ protocol: PLUGIN_DESKTOP_PROTOCOL, version: 1, type: 'request', id, action, params });
const LINKS = { externalLinks: ['https://sign-in.example.com'] };

test('only the actions the manifest grants are offered', () => {
  assert.deepEqual(grantedActions({}), []);
  assert.deepEqual(grantedActions(LINKS), ['openExternal']);
  assert.deepEqual(grantedActions({ ...LINKS, sessionFiles: true }), ['openExternal', 'openFile']);
  assert.deepEqual(grantedActions({ commands: true }), ['cancelCommand', 'chooseFolder', 'runCommand']);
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

function harness({ activated = true, grants = LINKS, folders = {}, session } = {}) {
  let listener = null;
  const calls = [];
  const posted = [];
  const target = {};
  let active = activated;
  const api = {
    attach: async (...args) => { calls.push(['attach', ...args]); return true; },
    request: async (key, value) => { calls.push(['request', key, value]); return { opened: true }; },
    detach: async key => { calls.push(['detach', key]); return true; },
    onEvent: callback => { listener = callback; return () => { listener = null; }; },
  };
  const relay = createPluginDesktopRelay(api, {
    target: () => target, post: message => posted.push(message), activated: () => active,
    sessionFolder: async id => { calls.push(['folder', id]); return folders[id] ?? null; },
    ...(session === undefined ? {} : { session: () => session }),
  }, 'example-plugin', grants, 'plugin:page:k1');
  const settle = () => new Promise(resolve => setTimeout(resolve, 0));
  return { relay, calls, posted, target, settle, setActive: value => { active = value; }, fire: payload => listener?.(payload) };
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
  const { relay, calls, posted, target, settle } = harness({ grants: { sessionFiles: true }, folders: { 's-1': '/work/project' }, session: 's-1' });
  relay.onMessage({ source: target, data: request(5, 'openFile', { sessionId: 's-1', path: 'calc.py', line: 4, reveal: false }) });
  await settle(); await settle();
  assert.deepEqual(calls.find(call => call[0] === 'request')[2],
    { action: 'openFile', params: { folder: '/work/project', path: 'calc.py', line: 4, reveal: false } });
  const empty = harness({ grants: { sessionFiles: true }, session: 's-3' });
  empty.relay.onMessage({ source: empty.target, data: request(6, 'openFile', { sessionId: 's-3', path: 'calc.py', line: null, reveal: false }) });
  await empty.settle(); await empty.settle();
  assert.equal(empty.posted.at(-1).error.code, 'NO_SESSION_FOLDER');
});

test('openFile takes only the session the host shows the frame for', async () => {
  const other = harness({ grants: { sessionFiles: true }, folders: { 's-1': '/work/a', 's-2': '/work/b' }, session: 's-1' });
  other.relay.onMessage({ source: other.target, data: request(7, 'openFile', { sessionId: 's-2', path: 'calc.py', line: null, reveal: false }) });
  await other.settle(); await other.settle();
  assert.equal(other.posted.at(-1).error.code, 'SESSION_NOT_BOUND');
  assert.deepEqual(other.calls.filter(call => call[0] !== 'attach'), [], 'neither the folder nor the desktop is asked');
  for (const session of [undefined, null]) {
    const unbound = harness({ grants: { sessionFiles: true }, folders: { 's-1': '/work/a' }, session });
    unbound.relay.onMessage({ source: unbound.target, data: request(8, 'openFile', { sessionId: 's-1', path: 'calc.py', line: null, reveal: false }) });
    await unbound.settle(); await unbound.settle();
    assert.equal(unbound.posted.at(-1).error.code, 'SESSION_NOT_BOUND');
    assert.deepEqual(unbound.calls.filter(call => call[0] !== 'attach'), []);
  }
});

test('commands: the person starts one, cancel needs no input, and only this frame\'s events reach the frame', async () => {
  const actions = grantedActions({ commands: true });
  assert.ok(parsePluginDesktopRequest(request(1, 'chooseFolder', {}), actions));
  assert.ok(parsePluginDesktopRequest(request(2, 'runCommand', { folder: '/w', command: 'echo "a b"' }), actions));
  assert.equal(parsePluginDesktopRequest(request(3, 'runCommand', { folder: '/w', command: ' ' }), actions), null);
  assert.equal(parsePluginDesktopRequest(request(4, 'chooseFolder', { folder: '/' }), actions), null);
  const { relay, calls, posted, target, settle, fire, setActive } = harness({ grants: { commands: true }, activated: false });
  relay.onMessage({ source: target, data: request(5, 'runCommand', { folder: '/w', command: 'ls' }) });
  await settle();
  assert.equal(posted.at(-1).error.code, 'NO_USER_ACTIVATION');
  relay.onMessage({ source: target, data: request(6, 'cancelCommand', { commandId: 'c1-x' }) });
  await settle(); await settle();
  assert.deepEqual(calls.find(call => call[0] === 'request')[2], { action: 'cancelCommand', params: { commandId: 'c1-x' } });
  setActive(true);
  fire({ frameKey: 'plugin:page:k1', event: { type: 'command', commandId: 'c1-x', event: 'output', stream: 'stdout', chunk: 'a b\n' } });
  fire({ frameKey: 'other', event: { type: 'command', commandId: 'c9', event: 'output', stream: 'stdout', chunk: 'secret' } });
  assert.deepEqual(posted.at(-1), { protocol: PLUGIN_DESKTOP_PROTOCOL, version: 1, type: 'command', commandId: 'c1-x', event: 'output', stream: 'stdout', chunk: 'a b\n' });
  relay.dispose();
  fire({ frameKey: 'plugin:page:k1', event: { type: 'command', commandId: 'c1-x', event: 'exited', exitCode: 0, signal: null } });
  assert.equal(posted.at(-1).event, 'output', 'no event after dispose');
});

test('a session that works in a worktree of its project has its files in the worktree', () => {
  assert.equal(sessionFolderOf({ project_dir: '/work/project', worktree_dir: '/data/projects/s-1' }), '/data/projects/s-1');
  assert.equal(sessionFolderOf({ project_dir: ' /work/project ', worktree_dir: '' }), '/work/project');
  assert.equal(sessionFolderOf({ project_dir: '/work/project', worktree_dir: 7 }), '/work/project');
  assert.equal(sessionFolderOf({ project_dir: '  ' }), null);
  assert.equal(sessionFolderOf({}), null);
  assert.equal(sessionFolderOf(null), null);
});

test('a session whose worktree Swarm reports invalid is refused, without falling back to the project', async () => {
  assert.throws(() => sessionFolderOf({ project_dir: '/work/project', worktree_invalid: true, worktree_error: 'x' }), /WORKTREE_INVALID/);
  assert.equal(sessionFolderOf({ project_dir: '/work/project', worktree_invalid: false }), '/work/project');
  const calls = [];
  const posted = [];
  const target = {};
  const api = {
    attach: async () => true,
    request: async (key, value) => { calls.push(value); return { opened: 'vscode' }; },
    detach: async () => true,
  };
  const relay = createPluginDesktopRelay(api, {
    target: () => target, post: message => posted.push(message), activated: () => true, session: () => 's-1',
    sessionFolder: async () => sessionFolderOf({ project_dir: '/work/project', worktree_invalid: true }),
  }, 'example-plugin', { sessionFiles: true }, 'plugin:page:k1');
  relay.onMessage({ source: target, data: request(9, 'openFile', { sessionId: 's-1', path: 'calc.py', line: null, reveal: false }) });
  await new Promise(resolve => setTimeout(resolve, 0));
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(posted.at(-1).error.code, 'WORKTREE_INVALID');
  assert.equal(calls.length, 0);
});
