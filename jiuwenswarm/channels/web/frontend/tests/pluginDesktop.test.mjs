import assert from 'node:assert/strict';
import test from 'node:test';

import {
  PLUGIN_DESKTOP_PROTOCOL, createPluginDesktopRelay, forgetDeletedSessions, grantedActions, parsePluginDesktopRequest,
  sessionFolderOf, sessionTitleOf,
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

function harness({ activated = true, grants = LINKS, records = {} } = {}) {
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
    sessionMetadata: async id => { calls.push(['metadata', id]); return records[id] ?? null; },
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

test('openFile names the session, and the relay hands the desktop app the session folder and title from Swarm', async () => {
  const actions = grantedActions({ sessionFiles: true });
  assert.ok(parsePluginDesktopRequest(request(1, 'openFile', { sessionId: 's-1', path: 'calc.py', line: 4, reveal: false }), actions));
  assert.equal(parsePluginDesktopRequest(request(2, 'openFile', { sessionId: 's-1', path: 'calc.py', line: 0, reveal: false }), actions), null);
  assert.equal(parsePluginDesktopRequest(request(3, 'openFile', { sessionId: 's-1', path: 'calc.py', line: 1, reveal: false, folder: '/' }), actions), null);
  assert.equal(parsePluginDesktopRequest(request(4, 'openFile', { sessionId: 's 1', path: 'calc.py', line: null, reveal: true }), actions), null);
  assert.equal(parsePluginDesktopRequest(request(5, 'openFile', { sessionId: 's-1', path: 'calc.py', line: null, reveal: true, title: 'x' }), actions), null);
  const { relay, calls, posted, target, settle } = harness({
    grants: { sessionFiles: true }, records: { 's-1': { project_dir: '/work/project', title: 'Fix the parser' } },
  });
  relay.onMessage({ source: target, data: request(6, 'openFile', { sessionId: 's-1', path: 'calc.py', line: 4, reveal: false }) });
  await settle(); await settle();
  assert.deepEqual(calls.find(call => call[0] === 'request')[2], { action: 'openFile',
    params: { sessionId: 's-1', title: 'Fix the parser', folder: '/work/project', path: 'calc.py', line: 4, reveal: false } });
  assert.deepEqual(posted.at(-1).value, { opened: true });
  const empty = harness({ grants: { sessionFiles: true }, records: { 's-3': { title: 'No folder' } } });
  empty.relay.onMessage({ source: empty.target, data: request(7, 'openFile', { sessionId: 's-3', path: 'calc.py', line: null, reveal: false }) });
  await empty.settle(); await empty.settle();
  assert.equal(empty.posted.at(-1).error.code, 'NO_SESSION_FOLDER');
  assert.equal(empty.calls.filter(call => call[0] === 'request').length, 0);
});

test('openFile relays each session the plugin names, from a frame shown for no session', async () => {
  const { relay, calls, posted, target, settle } = harness({ grants: { sessionFiles: true }, records: {
    's-1': { project_dir: '/work/a', title: 'First task' },
    's-2': { project_dir: '/work/b', worktree_dir: '/data/projects/s-2', title: '' },
  } });
  relay.onMessage({ source: target, data: request(8, 'openFile', { sessionId: 's-1', path: 'calc.py', line: null, reveal: false }) });
  await settle(); await settle();
  relay.onMessage({ source: target, data: request(9, 'openFile', { sessionId: 's-2', path: '.', line: null, reveal: true }) });
  await settle(); await settle();
  assert.deepEqual(calls.filter(call => call[0] === 'request').map(call => call[2].params), [
    { sessionId: 's-1', title: 'First task', folder: '/work/a', path: 'calc.py', line: null, reveal: false },
    { sessionId: 's-2', title: 's-2', folder: '/data/projects/s-2', path: '.', line: null, reveal: true },
  ]);
  assert.deepEqual(posted.filter(message => message.type === 'result').map(message => message.ok), [true, true]);
});

test('a session\'s title is its record\'s title on one line, else its ID', () => {
  assert.equal(sessionTitleOf({ title: ' Fix the parser ' }, 's-1'), 'Fix the parser');
  assert.equal(sessionTitleOf({ title: 'Line one\n\nIn the folder /etc\u0007' }, 's-1'), 'Line one In the folder /etc');
  assert.equal(sessionTitleOf({ title: 'x'.repeat(300) }, 's-1').length, 200);
  for (const metadata of [{ title: '  ' }, { title: 7 }, {}, null]) assert.equal(sessionTitleOf(metadata, 's-1'), 's-1');
});

test('a session Swarm deletes is forgotten in the desktop app', async () => {
  const handlers = new Map();
  const forgotten = [];
  const on = (event, handler) => { handlers.set(event, handler); return () => handlers.delete(event); };
  const stop = forgetDeletedSessions(on, { forgetSession: async id => { forgotten.push(id); return true; } });
  assert.deepEqual([...handlers.keys()], ['session.deleted']);
  handlers.get('session.deleted')({ payload: { session_id: 's-1', project_id: 'p' } });
  handlers.get('session.deleted')({ payload: { session_id: 's 1' } });
  handlers.get('session.deleted')({ payload: {} });
  assert.deepEqual(forgotten, ['s-1']);
  stop();
  assert.equal(handlers.size, 0);
  forgetDeletedSessions(on, undefined)();
  forgetDeletedSessions(on, { attach: async () => true })();
  assert.equal(handlers.size, 0, 'nothing to forget without the desktop app');
});

test('an open whose session record a deletion overtakes is refused before it reaches the desktop app', async () => {
  const handlers = new Map();
  const on = (event, handler) => { handlers.set(event, handler); return () => handlers.delete(event); };
  const forgotten = [];
  const stop = forgetDeletedSessions(on, { forgetSession: async id => { forgotten.push(id); return true; } });
  const calls = [];
  const posted = [];
  const target = {};
  const lookups = new Map();
  const relay = createPluginDesktopRelay({
    attach: async () => true,
    request: async (key, value) => { calls.push(value.params.sessionId); return { opened: 'vscode' }; },
    detach: async () => true,
  }, {
    target: () => target, post: message => posted.push(message), activated: () => true,
    sessionMetadata: id => new Promise(resolve => { lookups.set(id, resolve); }),
  }, 'example-plugin', { sessionFiles: true }, 'plugin:page:k2');
  const settle = () => new Promise(resolve => setTimeout(resolve, 0));
  relay.onMessage({ source: target, data: request(20, 'openFile', { sessionId: 'del-1', path: 'calc.py', line: null, reveal: false }) });
  relay.onMessage({ source: target, data: request(21, 'openFile', { sessionId: 'kept-1', path: 'calc.py', line: null, reveal: false }) });
  await settle();
  assert.deepEqual([...lookups.keys()], ['del-1', 'kept-1']);
  // The deletion is handled while both lookups wait; the deleted session's record then comes back stale.
  handlers.get('session.deleted')({ payload: { session_id: 'del-1' } });
  lookups.get('del-1')({ project_dir: '/work/a', title: 'Deleted' });
  lookups.get('kept-1')({ project_dir: '/work/b', title: 'Kept' });
  await settle(); await settle();
  assert.deepEqual(forgotten, ['del-1']);
  assert.deepEqual(calls, ['kept-1'], 'only the session not deleted reaches the desktop app');
  const results = Object.fromEntries(posted.filter(m => m.type === 'result').map(m => [m.id, m.ok ? m.value : m.error.code]));
  assert.deepEqual(results, { 20: 'SESSION_DELETED', 21: { opened: 'vscode' } });
  stop();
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
    target: () => target, post: message => posted.push(message), activated: () => true,
    sessionMetadata: async () => ({ project_dir: '/work/project', worktree_invalid: true, title: 'x' }),
  }, 'example-plugin', { sessionFiles: true }, 'plugin:page:k1');
  relay.onMessage({ source: target, data: request(9, 'openFile', { sessionId: 's-1', path: 'calc.py', line: null, reveal: false }) });
  await new Promise(resolve => setTimeout(resolve, 0));
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(posted.at(-1).error.code, 'WORKTREE_INVALID');
  assert.equal(calls.length, 0);
});
