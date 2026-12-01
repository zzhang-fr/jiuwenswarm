import assert from 'node:assert/strict';
import test from 'node:test';

import {
  chatFileErrorCode, chatFileLinkHandler, parseChatFileLink,
} from '../node_modules/.cache/chat-file-links/chatFileLinks.mjs';

test('a chat link that is a path names a file of the session, with an optional line', () => {
  assert.deepEqual(parseChatFileLink('src/calc.py'), { path: 'src/calc.py', line: null });
  assert.deepEqual(parseChatFileLink('./README.md'), { path: './README.md', line: null });
  assert.deepEqual(parseChatFileLink('src/calc.py:12'), { path: 'src/calc.py', line: 12 });
  assert.deepEqual(parseChatFileLink('src/calc.py:12:4'), { path: 'src/calc.py', line: 12 });
  assert.deepEqual(parseChatFileLink('src/calc.py#L12'), { path: 'src/calc.py', line: 12 });
  assert.deepEqual(parseChatFileLink('src/calc.py#L12C4'), { path: 'src/calc.py', line: 12 });
  assert.deepEqual(parseChatFileLink('src/calc.py#L12-L20'), { path: 'src/calc.py', line: 12 });
  assert.deepEqual(parseChatFileLink('README.md#L3'), { path: 'README.md', line: 3 });
  assert.deepEqual(parseChatFileLink('/home/me/project/src/calc.py:7'), { path: '/home/me/project/src/calc.py', line: 7 });
  assert.deepEqual(parseChatFileLink('docs/My%20notes.md'), { path: 'docs/My notes.md', line: null });
  assert.deepEqual(parseChatFileLink('src/'), { path: 'src/', line: null });
});

test('a Windows path with its drive names a file of the session, with an optional line', () => {
  assert.deepEqual(parseChatFileLink('C:\\proj\\src\\calc.py'), { path: 'C:\\proj\\src\\calc.py', line: null });
  assert.deepEqual(parseChatFileLink('C:%5Cproj%5Csrc%5Ccalc.py:12'), { path: 'C:\\proj\\src\\calc.py', line: 12 });
  assert.deepEqual(parseChatFileLink('c:/proj/src/calc.py:12:4'), { path: 'c:/proj/src/calc.py', line: 12 });
  assert.deepEqual(parseChatFileLink('D:\\proj\\README.md#L3'), { path: 'D:\\proj\\README.md', line: 3 });
  for (const href of ['C:calc.py', 'C:\\proj\\a:b.py', 'C:/a.py?x=1', 'CC:/a.py', 'C:\\a.py:0']) {
    assert.equal(parseChatFileLink(href), null, href);
  }
});

test('a link with a scheme, a query, another fragment or a bad line is not a file of the session', () => {
  for (const href of [
    'mailto:me@example.com', 'vscode://file/etc/passwd', 'file:///etc/passwd', '//example.com/a', 'src/calc.py?x=1',
    'src/calc.py#section', 'src/calc.py:0', 'src/calc.py:abc', 'src/calc.py:12:', '#L12', ':12', '%E0%A4%A', '',
    `src/${'x'.repeat(5000)}.py`, 'src/a%00b.py',
  ]) {
    assert.equal(parseChatFileLink(href), null, href);
  }
});

test('the error code is the desktop app\'s, after Electron\'s remote-method text', () => {
  const remote = new Error("Error invoking remote method 'desktop:chat:open-file': Error: FILE_NOT_IN_SESSION_FOLDER");
  assert.equal(chatFileErrorCode(remote), 'FILE_NOT_IN_SESSION_FOLDER');
  assert.equal(chatFileErrorCode(new Error('NO_SESSION_FOLDER')), 'NO_SESSION_FOLDER');
  assert.equal(chatFileErrorCode(new Error('socket closed')), 'OPEN_FAILED');
  assert.equal(chatFileErrorCode('x'), 'OPEN_FAILED');
});

function harness({ metadata = { project_dir: '/home/me/project' }, open = async () => ({ opened: 'vscode' }), session = 's-1' } = {}) {
  const calls = { open: [], other: [], failed: [], metadata: [] };
  const handler = chatFileLinkHandler({
    openChatFile: async (...args) => { calls.open.push(args); return open(...args); },
    activeSessionId: () => session,
    sessionMetadata: async (sessionId) => {
      calls.metadata.push(sessionId);
      if (metadata instanceof Error) throw metadata;
      return metadata;
    },
    openOther: (href) => calls.other.push(href),
    failed: (code) => calls.failed.push(code),
  });
  return { handler, calls };
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

test('a file link opens in the session\'s folder: the worktree when the session has one, else the project', async () => {
  const project = harness();
  assert.equal(project.handler('src/calc.py#L12'), true);
  await settle();
  assert.deepEqual(project.calls.metadata, ['s-1']);
  assert.deepEqual(project.calls.open, [['/home/me/project', 'src/calc.py', 12]]);
  assert.deepEqual(project.calls.other, []);
  assert.deepEqual(project.calls.failed, []);
  const worktree = harness({ metadata: { project_dir: '/home/me/project', worktree_dir: '/home/me/wt/s-1' } });
  worktree.handler('README.md');
  await settle();
  assert.deepEqual(worktree.calls.open, [['/home/me/wt/s-1', 'README.md', null]]);
});

test('any other link opens in a new window, as the chat does without the handler', async () => {
  const { handler, calls } = harness();
  assert.equal(handler('mailto:me@example.com'), true);
  await settle();
  assert.deepEqual(calls.other, ['mailto:me@example.com']);
  assert.deepEqual(calls.open, []);
  assert.deepEqual(calls.metadata, []);
  const none = harness({ session: null });
  none.handler('src/calc.py');
  await settle();
  assert.deepEqual(none.calls.other, ['src/calc.py']);
});

test('a Windows path opens in the session\'s folder, and with no session opens nothing', async () => {
  const project = harness({ metadata: { project_dir: 'C:\\proj' } });
  project.handler('C:%5Cproj%5Csrc%5Ccalc.py:12');
  await settle();
  assert.deepEqual(project.calls.open, [['C:\\proj', 'C:\\proj\\src\\calc.py', 12]]);
  assert.deepEqual(project.calls.other, []);
  const none = harness({ session: null });
  none.handler('C:\\proj\\src\\calc.py');
  await settle();
  assert.deepEqual(none.calls.other, []);
  assert.deepEqual(none.calls.open, []);
  assert.deepEqual(none.calls.failed, ['NO_SESSION_FOLDER']);
});

test('a session with no folder, an invalid worktree or a refused open tells the person and opens nothing more', async () => {
  const noFolder = harness({ metadata: { title: 'Chat' } });
  noFolder.handler('src/calc.py');
  await settle();
  assert.deepEqual(noFolder.calls.open, []);
  assert.deepEqual(noFolder.calls.failed, ['NO_SESSION_FOLDER']);
  const invalid = harness({ metadata: { project_dir: '/p', worktree_dir: '/w', worktree_invalid: true } });
  invalid.handler('src/calc.py');
  await settle();
  assert.deepEqual(invalid.calls.open, []);
  assert.deepEqual(invalid.calls.failed, ['WORKTREE_INVALID']);
  const refused = harness({
    open: async () => { throw new Error("Error invoking remote method 'desktop:chat:open-file': Error: FILE_NOT_IN_SESSION_FOLDER"); },
  });
  refused.handler('../outside.txt');
  await settle();
  assert.deepEqual(refused.calls.failed, ['FILE_NOT_IN_SESSION_FOLDER']);
  const lost = harness({ metadata: new Error('socket closed') });
  lost.handler('src/calc.py');
  await settle();
  assert.deepEqual(lost.calls.failed, ['OPEN_FAILED']);
  for (const run of [noFolder, invalid, refused, lost]) assert.deepEqual(run.calls.other, []);
});
