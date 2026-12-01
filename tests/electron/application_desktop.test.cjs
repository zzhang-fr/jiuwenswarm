const test = require('node:test');
const assert = require('node:assert/strict');
const childProcess = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const desktop = require('../../jiuwenswarm/channels/desktop/electron/application_desktop.cjs');

const {
  createApplicationDesktop, commandEnvironment, editorUrl, externalUrl, insideFolder, linkPatterns, shellCommand,
} = desktop;

/** A link trust in memory, shaped as the desktop's file-backed one. */
function memoryTrust() {
  const kept = new Set();
  return { kept, has: (plugin, origin) => kept.has(`${plugin} ${origin}`), add: (plugin, origin) => kept.add(`${plugin} ${origin}`) };
}

/** A session consent store in memory, shaped as the desktop's file-backed one. */
function memoryConsent() {
  const kept = new Map();
  return {
    kept,
    has: (plugin, session, folder) => kept.get(`${plugin} ${session}`) === folder,
    add: (plugin, session, folder) => { kept.set(`${plugin} ${session}`, folder); },
    forgetSession: session => { for (const key of [...kept.keys()]) if (key.endsWith(` ${session}`)) kept.delete(key); },
  };
}

function fixture({
  answer = 1, checked = false, editors = ['vscode'], pick = null, linkTrust = memoryTrust(), messageBox = null,
  sessionConsent = memoryConsent(),
} = {}) {
  const spawned = [];
  const spawn = (...args) => { spawned.push(args); return childProcess.spawn(...args); };
  const handlers = new Map();
  const opened = [];
  const asked = [];
  const revealed = [];
  const folders = [];
  const sent = [];
  const dialogs = [];
  const owner = { isDestroyed: () => false, webContents: { mainFrame: {}, send: (channel, value) => sent.push({ channel, value }) } };
  const controller = createApplicationDesktop({
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler), removeHandler: channel => handlers.delete(channel) },
    shell: {
      openExternal: async url => { opened.push(url); },
      showItemInFolder: file => { revealed.push(file); },
      openPath: async target => { folders.push(target); return ''; },
    },
    app: { getApplicationNameForProtocol: protocol => (editors.includes(protocol.replace('://', '')) ? 'Editor' : '') },
    dialog: {
      showMessageBox: async (_window, options) => {
        asked.push(options);
        return messageBox ? messageBox(options) : { response: answer, checkboxChecked: checked };
      },
      showOpenDialog: async (_window, options) => { dialogs.push(options); return pick ? { canceled: false, filePaths: [pick] } : { canceled: true, filePaths: [] }; },
    },
    getMainWindow: () => owner,
    linkTrust,
    sessionConsent,
    spawn,
  });
  const trusted = { sender: owner.webContents, senderFrame: owner.webContents.mainFrame };
  const call = (name, ...args) => handlers.get(`desktop:plugin:${name}`)(trusted, ...args);
  return {
    handlers, call, owner, opened, asked, revealed, folders, sent, dialogs, controller, linkTrust, sessionConsent, spawned,
  };
}

const LINKS = { externalLinks: ['https://sign-in.example.com'] };
const open = url => ({ action: 'openExternal', params: { url } });

test('link origins are https only; an external address is https with no credentials', () => {
  assert.ok(linkPatterns(['https://sign-in.example.com', 'https://example.com:8443']));
  assert.equal(linkPatterns(['http://sign-in.example.com']), null);
  assert.equal(linkPatterns(['https://sign-in.example.com/path']), null);
  assert.ok(externalUrl('https://sign-in.example.com/oauth/authorize'));
  assert.equal(externalUrl('http://sign-in.example.com/'), null);
  assert.equal(externalUrl('https://u:p@sign-in.example.com/'), null);
  assert.equal(externalUrl('javascript:alert(1)'), null);
  assert.equal(externalUrl(`https://a/${'x'.repeat(5000)}`), null);
});

test('only the main window main frame may call the plugin desktop channels', () => {
  const { handlers, owner } = fixture();
  const attach = handlers.get('desktop:plugin:attach');
  assert.throws(() => attach({ sender: {}, senderFrame: {} }, 'k', 'p', LINKS), /Untrusted/);
  assert.throws(() => attach({ sender: owner.webContents, senderFrame: { child: true } }, 'k', 'p', LINKS), /Untrusted/);
});

test('a declared origin opens only once the person confirms the exact address', async () => {
  const declined = fixture({ answer: 1 });
  assert.equal(await declined.call('attach', 'f1', 'example-plugin', LINKS), true);
  assert.deepEqual(await declined.call('request', 'f1', open('https://sign-in.example.com/oauth/authorize?code=1')), { opened: false });
  assert.equal(declined.opened.length, 0);
  assert.equal(declined.asked.length, 1);
  assert.match(declined.asked[0].detail, /^https:\/\/sign-in\.example\.com\/oauth\/authorize\?code=1\n/);
  assert.equal(declined.asked[0].checkboxLabel, "Don't ask again for https://sign-in.example.com from this plugin");
  assert.equal(declined.asked[0].checkboxChecked, false);
  const agreed = fixture({ answer: 0 });
  await agreed.call('attach', 'f1', 'example-plugin', LINKS);
  assert.deepEqual(await agreed.call('request', 'f1', open('https://sign-in.example.com/a')), { opened: true });
  assert.deepEqual(await agreed.call('request', 'f1', open('https://sign-in.example.com/b')), { opened: true });
  assert.equal(agreed.asked.length, 2, 'asked again without the checkbox');
  assert.deepEqual(agreed.opened, ['https://sign-in.example.com/a', 'https://sign-in.example.com/b']);
});

test('"Don\'t ask again" is kept per plugin and declared origin', async () => {
  const linkTrust = memoryTrust();
  const first = fixture({ answer: 0, checked: true, linkTrust });
  await first.call('attach', 'f1', 'example-plugin', { externalLinks: ['https://sign-in.example.com', 'https://docs.example.com'] });
  await first.call('request', 'f1', open('https://sign-in.example.com/a'));
  assert.deepEqual([...linkTrust.kept], ['example-plugin https://sign-in.example.com']);
  const later = fixture({ answer: 1, linkTrust });
  await later.call('attach', 'f1', 'example-plugin', { externalLinks: ['https://sign-in.example.com', 'https://docs.example.com'] });
  assert.deepEqual(await later.call('request', 'f1', open('https://sign-in.example.com/b')), { opened: true });
  assert.equal(later.asked.length, 0);
  assert.deepEqual(await later.call('request', 'f1', open('https://docs.example.com/')), { opened: false }, 'another origin is asked');
  await later.call('attach', 'f2', 'other-plugin', LINKS);
  assert.deepEqual(await later.call('request', 'f2', open('https://sign-in.example.com/b')), { opened: false }, 'another plugin is asked');
  assert.equal(later.asked.length, 2);
});

test('an undeclared origin can open once confirmed but is never remembered', async () => {
  const linkTrust = memoryTrust();
  const { call, opened, asked } = fixture({ answer: 0, checked: true, linkTrust });
  await call('attach', 'f1', 'example-plugin', LINKS);
  assert.deepEqual(await call('request', 'f1', open('https://other.example/x')), { opened: true });
  assert.equal(asked[0].checkboxLabel, undefined);
  assert.equal(linkTrust.kept.size, 0);
  await call('request', 'f1', open('https://other.example/x'));
  assert.equal(asked.length, 2);
  assert.deepEqual(opened, ['https://other.example/x', 'https://other.example/x']);
});

test('a frame that detaches while the person answers records nothing and opens nothing', async () => {
  const linkTrust = memoryTrust();
  let answer;
  const waiting = new Promise(resolve => { answer = resolve; });
  const { call, opened } = fixture({ linkTrust, messageBox: () => waiting });
  await call('attach', 'f1', 'example-plugin', LINKS);
  const request = call('request', 'f1', open('https://sign-in.example.com/a'));
  await new Promise(resolve => setTimeout(resolve, 10));
  await call('detach', 'f1');
  answer({ response: 0, checkboxChecked: true });
  await assert.rejects(request, /FRAME_NOT_ATTACHED/);
  assert.equal(opened.length, 0);
  assert.equal(linkTrust.kept.size, 0);
});

test('the desktop keeps "Don\'t ask again" in its own file and reads it back', () => {
  const { createLinkTrust } = desktop;
  assert.equal(typeof createLinkTrust, 'function');
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'plugin-links-')), 'data', 'links.json');
  const trust = createLinkTrust(file);
  assert.equal(trust.has('example-plugin', 'https://sign-in.example.com'), false);
  trust.add('example-plugin', 'https://sign-in.example.com');
  assert.equal(createLinkTrust(file).has('example-plugin', 'https://sign-in.example.com'), true);
  assert.equal(createLinkTrust(file).has('other-plugin', 'https://sign-in.example.com'), false);
  assert.equal(createLinkTrust(file).has('__proto__', 'https://sign-in.example.com'), false);
  fs.writeFileSync(file, 'not json');
  assert.equal(createLinkTrust(file).has('example-plugin', 'https://sign-in.example.com'), false);
});

test('another https address opens only once the person agrees', async () => {
  const declined = fixture({ answer: 1 });
  await declined.call('attach', 'f1', 'example-plugin', LINKS);
  assert.deepEqual(await declined.call('request', 'f1', open('https://other.example/x')), { opened: false });
  assert.equal(declined.opened.length, 0);
  assert.match(declined.asked[0].detail, /https:\/\/other\.example\/x/);
  assert.match(declined.asked[0].detail, /example-plugin/);
  assert.equal(declined.asked[0].defaultId, 1);
  const agreed = fixture({ answer: 0 });
  await agreed.call('attach', 'f1', 'example-plugin', LINKS);
  assert.deepEqual(await agreed.call('request', 'f1', open('https://other.example/x')), { opened: true });
  assert.deepEqual(agreed.opened, ['https://other.example/x']);
});

test('an undeclared action, a malformed address or an unknown frame is refused', async () => {
  const { call, opened } = fixture();
  await call('attach', 'f1', 'example-plugin', {});
  await assert.rejects(call('request', 'f1', open('https://sign-in.example.com/')), /ACTION_NOT_DECLARED/);
  await call('attach', 'f2', 'example-plugin', LINKS);
  await assert.rejects(call('request', 'f2', open('http://sign-in.example.com/')), /SCHEMA_ERROR/);
  await assert.rejects(call('request', 'f2', { action: 'openExternal', params: { url: 'https://sign-in.example.com/', x: 1 } }), /SCHEMA_ERROR/);
  await assert.rejects(call('request', 'f2', { action: 'evaluate', params: {} }), /SCHEMA_ERROR/);
  await assert.rejects(call('request', 'f9', open('https://sign-in.example.com/')), /FRAME_NOT_ATTACHED/);
  assert.throws(() => call('attach', 'f3', 'example-plugin', { externalLinks: ['http://x'] }), /grant/);
  assert.equal(opened.length, 0);
  assert.equal(await call('detach', 'f2'), true);
  await assert.rejects(call('request', 'f2', open('https://sign-in.example.com/')), /FRAME_NOT_ATTACHED/);
});

function sessionFolder() {
  const base = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), 'plugin-files-')));
  const folder = path.join(base, 'project');
  fs.mkdirSync(path.join(folder, 'src'), { recursive: true });
  fs.writeFileSync(path.join(folder, 'src', 'calc.py'), 'print(1)\n');
  fs.writeFileSync(path.join(base, 'notes.txt'), 'outside\n');
  fs.symlinkSync(path.join(base, 'notes.txt'), path.join(folder, 'link.txt'));
  return { base, folder };
}

const FILES = { sessionFiles: true };
const file = (folder, p, line = null, reveal = false, sessionId = 's-1') => ({
  action: 'openFile', params: { sessionId, title: 'Fix the parser', folder, path: p, line, reveal },
});

test('an editor address opens a file at a line', () => {
  assert.equal(editorUrl('vscode', '/home/me/p/calc.py', 12, false), 'vscode://file/home/me/p/calc.py:12');
  assert.equal(editorUrl('zed', '/home/me/a b.py', null, false), 'zed://file/home/me/a%20b.py');
});

test('only a path inside the folder, links resolved, is found', async () => {
  const { base, folder } = sessionFolder();
  assert.equal((await insideFolder(folder, 'src/calc.py')).real, path.join(folder, 'src', 'calc.py'));
  assert.ok(await insideFolder(folder, path.join(folder, 'src', 'calc.py')), 'an absolute path inside');
  assert.equal(await insideFolder(folder, '../notes.txt'), null);
  assert.equal(await insideFolder(folder, path.join(base, 'notes.txt')), null);
  assert.equal(await insideFolder(folder, 'link.txt'), null, 'a link that leads out');
  assert.equal(await insideFolder(folder, 'old.py'), null, 'a missing file');
  assert.equal(await insideFolder('relative/folder', 'src/calc.py'), null);
});

test('a file of the session folder opens in the code editor at its line, or shows in the file manager', async () => {
  const { folder } = sessionFolder();
  const { call, opened, revealed } = fixture({ answer: 0, editors: ['zed', 'vscode'] });
  await call('attach', 'f1', 'example-plugin', FILES);
  assert.deepEqual(await call('request', 'f1', file(folder, 'src/calc.py', 3)), { opened: 'vscode' });
  assert.deepEqual(opened, [`vscode://file${path.join(folder, 'src', 'calc.py')}:3`]);
  assert.deepEqual(await call('request', 'f1', file(folder, 'src/calc.py', null, true)), { opened: 'folder' });
  assert.deepEqual(revealed, [path.join(folder, 'src', 'calc.py')]);
});

test('a folder of the session opens in the code editor as a file does, and nothing goes to openPath', async () => {
  const { folder } = sessionFolder();
  const { call, opened, revealed, folders } = fixture({ answer: 0, editors: ['zed', 'vscode'] });
  await call('attach', 'f1', 'example-plugin', FILES);
  assert.deepEqual(await call('request', 'f1', file(folder, 'src')), { opened: 'vscode' });
  assert.deepEqual(await call('request', 'f1', file(folder, '.')), { opened: 'vscode' });
  assert.deepEqual(opened, [`vscode://file${path.join(folder, 'src')}`, `vscode://file${folder}`]);
  await assert.rejects(call('request', 'f1', file(folder, 'src', 3)), /NOT_A_FILE/);
  assert.deepEqual(await call('request', 'f1', file(folder, 'src', null, true)), { opened: 'folder' });
  assert.deepEqual(revealed, [path.join(folder, 'src')]);
  assert.equal(folders.length, 0);
  const none = fixture({ answer: 0, editors: [] });
  await none.call('attach', 'f1', 'example-plugin', FILES);
  await assert.rejects(none.call('request', 'f1', file(folder, 'src')), /NO_CODE_EDITOR/);
  assert.equal(none.folders.length, 0);
});

test('a file outside the folder, no editor or an undeclared grant is refused', async () => {
  const { folder } = sessionFolder();
  const { call, opened, folders } = fixture({ answer: 0, editors: [] });
  await call('attach', 'f1', 'example-plugin', FILES);
  await assert.rejects(call('request', 'f1', file(folder, '../notes.txt')), /FILE_NOT_IN_SESSION_FOLDER/);
  await assert.rejects(call('request', 'f1', file(folder, '..')), /FILE_NOT_IN_SESSION_FOLDER/);
  await assert.rejects(call('request', 'f1', file(folder, 'src/calc.py')), /NO_CODE_EDITOR/);
  await assert.rejects(call('request', 'f1', file(folder, 'src/calc.py', 0)), /SCHEMA_ERROR/);
  await assert.rejects(call('request', 'f1', { action: 'openFile', params: { folder, path: 'src/calc.py', line: 1 } }), /SCHEMA_ERROR/);
  const params = file(folder, 'src/calc.py').params;
  for (const changed of [{ title: '' }, { title: 'a\nb' }, { title: 'x'.repeat(201) }, { title: 7 }, { sessionId: 's 1' }]) {
    await assert.rejects(call('request', 'f1', { action: 'openFile', params: { ...params, ...changed } }), /SCHEMA_ERROR/);
  }
  await assert.rejects(call('request', 'f1', file('relative/folder', 'src/calc.py')), /FILE_NOT_IN_SESSION_FOLDER/);
  await call('attach', 'f2', 'example-plugin', LINKS);
  await assert.rejects(call('request', 'f2', file(folder, 'src/calc.py')), /ACTION_NOT_DECLARED/);
  assert.throws(() => call('attach', 'f3', 'example-plugin', { sessionFiles: 'yes' }), /grant/);
  assert.equal(opened.length, 0);
  assert.equal(folders.length, 0);
});

test('a link the person clicked in Swarm\'s chat opens a file of the session folder at its line, with no dialog', async () => {
  const { folder } = sessionFolder();
  const { handlers, owner, opened, asked, revealed, folders, sessionConsent } = fixture({ editors: ['zed', 'vscode'] });
  const chat = handlers.get('desktop:chat:open-file');
  const trusted = { sender: owner.webContents, senderFrame: owner.webContents.mainFrame };
  assert.deepEqual(await chat(trusted, { folder, path: 'src/calc.py', line: 3 }), { opened: 'vscode' });
  assert.deepEqual(await chat(trusted, { folder, path: path.join(folder, 'src', 'calc.py'), line: null }), { opened: 'vscode' });
  assert.deepEqual(await chat(trusted, { folder, path: './src', line: null }), { opened: 'vscode' });
  assert.deepEqual(opened, [
    `vscode://file${path.join(folder, 'src', 'calc.py')}:3`, `vscode://file${path.join(folder, 'src', 'calc.py')}`,
    `vscode://file${path.join(folder, 'src')}`,
  ]);
  assert.equal(asked.length, 0, 'no consent dialog');
  assert.equal(sessionConsent.kept.size, 0, 'no consent kept');
  assert.equal(revealed.length + folders.length, 0);
});

test('a chat link outside the session folder, a folder at a line, no editor or malformed params open nothing', async () => {
  const { base, folder } = sessionFolder();
  const { handlers, owner, opened, folders } = fixture({ editors: ['vscode'] });
  const chat = handlers.get('desktop:chat:open-file');
  const trusted = { sender: owner.webContents, senderFrame: owner.webContents.mainFrame };
  for (const target of ['../notes.txt', path.join(base, 'notes.txt'), 'link.txt', 'old.py', '..']) {
    await assert.rejects(chat(trusted, { folder, path: target, line: null }), /FILE_NOT_IN_SESSION_FOLDER/, target);
  }
  await assert.rejects(chat(trusted, { folder: 'relative/folder', path: 'src/calc.py', line: null }), /FILE_NOT_IN_SESSION_FOLDER/);
  await assert.rejects(chat(trusted, { folder, path: 'src', line: 2 }), /NOT_A_FILE/);
  for (const params of [
    { folder, path: 'src/calc.py', line: 0 }, { folder, path: 'src/calc.py', line: '3' }, { folder, path: 'src/calc.py' },
    { folder, path: 'src/calc.py', line: null, reveal: true }, null, [folder],
  ]) {
    await assert.rejects(chat(trusted, params), /SCHEMA_ERROR/);
  }
  const none = fixture({ editors: [] });
  await assert.rejects(
    none.handlers.get('desktop:chat:open-file')(
      { sender: none.owner.webContents, senderFrame: none.owner.webContents.mainFrame }, { folder, path: 'src/calc.py', line: null }),
    /NO_CODE_EDITOR/,
  );
  assert.throws(() => chat({ sender: {}, senderFrame: {} }, { folder, path: 'src/calc.py', line: null }), /Untrusted/);
  assert.throws(() => chat({ sender: owner.webContents, senderFrame: { child: true } }, { folder, path: 'src/calc.py', line: null }), /Untrusted/);
  assert.equal(opened.length + none.opened.length + folders.length, 0);
});

test('the first open of a session asks the person; Allow opens and is kept for the plugin, session and folder', async () => {
  const { folder } = sessionFolder();
  const { call, opened, revealed, asked, sessionConsent } = fixture({ answer: 0 });
  await call('attach', 'f1', 'example-plugin', FILES);
  assert.deepEqual(await call('request', 'f1', file(folder, 'src/calc.py', 3)), { opened: 'vscode' });
  assert.equal(asked.length, 1);
  const [dialog] = asked;
  assert.deepEqual(dialog.buttons, ['Allow', 'Cancel']);
  assert.equal(dialog.defaultId, 1);
  assert.equal(dialog.cancelId, 1);
  assert.equal(dialog.noLink, true);
  assert.equal(dialog.checkboxLabel, undefined, 'no checkbox');
  assert.match(dialog.message, /example-plugin/);
  assert.match(dialog.detail, /^Fix the parser\n/);
  assert.ok(dialog.detail.includes(`In the folder ${folder}\n`));
  assert.match(dialog.detail, /You will not be asked again for this session\.$/);
  assert.deepEqual([...sessionConsent.kept], [['example-plugin s-1', folder]]);
  // The same consent covers a file at a line, a folder in the editor and either in the file manager.
  assert.deepEqual(await call('request', 'f1', file(folder, 'src/calc.py', 9)), { opened: 'vscode' });
  assert.deepEqual(await call('request', 'f1', file(folder, '.')), { opened: 'vscode' });
  assert.deepEqual(await call('request', 'f1', file(folder, 'src/calc.py', null, true)), { opened: 'folder' });
  assert.deepEqual(await call('request', 'f1', file(folder, 'src', null, true)), { opened: 'folder' });
  assert.equal(asked.length, 1, 'asked once for the session');
  assert.equal(opened.length, 3);
  assert.deepEqual(revealed, [path.join(folder, 'src', 'calc.py'), path.join(folder, 'src')]);
  assert.deepEqual(await call('request', 'f1', file(folder, 'src/calc.py', null, false, 's-2')), { opened: 'vscode' });
  assert.equal(asked.length, 2, 'another session is asked');
  await call('attach', 'f2', 'other-plugin', FILES);
  assert.deepEqual(await call('request', 'f2', file(folder, 'src/calc.py')), { opened: 'vscode' });
  assert.equal(asked.length, 3, 'another plugin is asked');
});

test('a consent kept from an earlier run opens at once; a request for the session in another folder asks again', async () => {
  const first = sessionFolder();
  const second = sessionFolder();
  const sessionConsent = memoryConsent();
  sessionConsent.add('example-plugin', 's-1', first.folder);
  const { call, opened, asked } = fixture({ answer: 0, sessionConsent });
  await call('attach', 'f1', 'example-plugin', FILES);
  assert.deepEqual(await call('request', 'f1', file(first.folder, 'src/calc.py')), { opened: 'vscode' });
  assert.equal(asked.length, 0);
  assert.deepEqual(await call('request', 'f1', file(second.folder, 'src/calc.py')), { opened: 'vscode' });
  assert.equal(asked.length, 1);
  assert.ok(asked[0].detail.includes(second.folder));
  assert.deepEqual([...sessionConsent.kept], [['example-plugin s-1', second.folder]], 'Allow replaces the folder');
  assert.deepEqual(await call('request', 'f1', file(first.folder, 'src/calc.py')), { opened: 'vscode' });
  assert.equal(asked.length, 2, 'the first folder is asked again');
  assert.equal(opened.length, 3);
});

test('Cancel keeps nothing and opens nothing; the next click asks again', async () => {
  const { folder } = sessionFolder();
  const { call, opened, revealed, asked, sessionConsent } = fixture({ answer: 1 });
  await call('attach', 'f1', 'example-plugin', FILES);
  assert.deepEqual(await call('request', 'f1', file(folder, 'src/calc.py', 3)), { opened: false });
  assert.deepEqual(await call('request', 'f1', file(folder, 'src/calc.py', null, true)), { opened: false });
  assert.equal(asked.length, 2);
  assert.equal(sessionConsent.kept.size, 0);
  assert.equal(opened.length, 0);
  assert.equal(revealed.length, 0);
});

test('a frame that detaches during the session consent records nothing and opens nothing', async () => {
  const { folder } = sessionFolder();
  let answer;
  const waiting = new Promise(resolve => { answer = resolve; });
  const { call, opened, revealed, sessionConsent } = fixture({ messageBox: () => waiting });
  await call('attach', 'f1', 'example-plugin', FILES);
  const request = call('request', 'f1', file(folder, 'src/calc.py', null, true));
  await new Promise(resolve => setTimeout(resolve, 10));
  await call('detach', 'f1');
  answer({ response: 0 });
  await assert.rejects(request, /FRAME_NOT_ATTACHED/);
  assert.equal(sessionConsent.kept.size, 0);
  assert.equal(opened.length, 0);
  assert.equal(revealed.length, 0);
});

test('a session deleted while the person answers records nothing and opens nothing; another session goes on', async () => {
  const { folder } = sessionFolder();
  const answers = [];
  const { call, opened, revealed, sessionConsent } = fixture({
    messageBox: () => new Promise(resolve => { answers.push(resolve); }),
  });
  await call('attach', 'f1', 'example-plugin', FILES);
  const deleted = call('request', 'f1', file(folder, 'src/calc.py', 3));
  const other = call('request', 'f1', file(folder, 'src/calc.py', null, true, 's-2'));
  await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(answers.length, 2);
  assert.equal(await call('forget-session', 's-1'), true);
  for (const answer of answers) answer({ response: 0 });
  await assert.rejects(deleted, /SESSION_DELETED/);
  assert.deepEqual(await other, { opened: 'folder' });
  assert.deepEqual([...sessionConsent.kept], [['example-plugin s-2', folder]]);
  assert.equal(opened.length, 0);
  assert.deepEqual(revealed, [path.join(folder, 'src', 'calc.py')]);
});

test('a frame that detaches or a session deleted after the consent, before the open, opens nothing', async () => {
  const { folder } = sessionFolder();
  for (const [leave, error] of [[call => call('detach', 'f1'), /FRAME_NOT_ATTACHED/],
    [call => call('forget-session', 's-1'), /SESSION_DELETED/]]) {
    for (const reveal of [false, true]) {
      // The consent is kept after the person's answer is checked; the frame or the session goes while the path is
      // resolved, the last await before the open.
      const sessionConsent = memoryConsent();
      const keep = sessionConsent.add;
      let calls;
      sessionConsent.add = (...args) => { keep(...args); leave(calls); };
      const { call, opened, revealed } = fixture({ answer: 0, sessionConsent });
      calls = call;
      await call('attach', 'f1', 'example-plugin', FILES);
      await assert.rejects(call('request', 'f1', file(folder, 'src/calc.py', null, reveal)), error);
      assert.equal(opened.length, 0);
      assert.equal(revealed.length, 0);
    }
  }
});

test('with a kept consent, a frame that detaches or a session deleted while the path is resolved opens nothing', async () => {
  const { folder } = sessionFolder();
  for (const [leave, error] of [[call => call('detach', 'f1'), /FRAME_NOT_ATTACHED/],
    [call => call('forget-session', 's-1'), /SESSION_DELETED/]]) {
    for (const reveal of [false, true]) {
      const sessionConsent = memoryConsent();
      sessionConsent.add('example-plugin', 's-1', folder);
      const { call, opened, revealed, asked } = fixture({ answer: 0, sessionConsent });
      // A consent that the deletion forgets would ask again; keep it so the remembered branch is the one taken.
      sessionConsent.forgetSession = () => {};
      await call('attach', 'f1', 'example-plugin', FILES);
      const request = call('request', 'f1', file(folder, 'src/calc.py', null, reveal));
      leave(call);
      await assert.rejects(request, error);
      assert.equal(asked.length, 0, 'the kept consent is used');
      assert.equal(opened.length, 0);
      assert.equal(revealed.length, 0);
    }
  }
});

test('the desktop keeps session consents in its own file; an unreadable file asks again', async () => {
  const { createSessionConsent } = desktop;
  assert.equal(typeof createSessionConsent, 'function');
  const { folder } = sessionFolder();
  const store = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'plugin-sessions-')), 'data', 'sessions.json');
  const consent = createSessionConsent(store);
  assert.equal(consent.has('example-plugin', 's-1', folder), false);
  consent.add('example-plugin', 's-1', folder);
  consent.add('example-plugin', 's-2', folder);
  consent.add('other-plugin', 's-1', folder);
  assert.deepEqual(JSON.parse(fs.readFileSync(store, 'utf8')),
    { version: 1, plugins: { 'example-plugin': { 's-1': folder, 's-2': folder }, 'other-plugin': { 's-1': folder } } });
  if (process.platform !== 'win32') assert.equal(fs.statSync(store).mode & 0o777, 0o600);
  assert.equal(createSessionConsent(store).has('example-plugin', 's-1', folder), true);
  assert.equal(createSessionConsent(store).has('example-plugin', 's-1', `${folder}-other`), false);
  assert.equal(createSessionConsent(store).has('example-plugin', 's-3', folder), false);
  assert.equal(createSessionConsent(store).has('__proto__', 's-1', folder), false);
  assert.equal(createSessionConsent(store).has('example-plugin', '__proto__', folder), false);
  createSessionConsent(store).forgetSession('s-1');
  assert.deepEqual(JSON.parse(fs.readFileSync(store, 'utf8')),
    { version: 1, plugins: { 'example-plugin': { 's-2': folder }, 'other-plugin': {} } });
  fs.writeFileSync(store, 'not json');
  const unreadable = createSessionConsent(store);
  assert.equal(unreadable.has('example-plugin', 's-2', folder), false);
  const { call, asked } = fixture({ answer: 0, sessionConsent: unreadable });
  await call('attach', 'f1', 'example-plugin', FILES);
  assert.deepEqual(await call('request', 'f1', file(folder, 'src/calc.py', null, false, 's-2')), { opened: 'vscode' });
  assert.equal(asked.length, 1, 'an unreadable file asks again');
  // A file that cannot be written keeps the consent for this run only.
  const blocked = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'plugin-sessions-')), 'file');
  fs.writeFileSync(blocked, '');
  const memoryOnly = createSessionConsent(path.join(blocked, 'sessions.json'));
  memoryOnly.add('example-plugin', 's-1', folder);
  assert.equal(memoryOnly.has('example-plugin', 's-1', folder), true);
  assert.equal(createSessionConsent(path.join(blocked, 'sessions.json')).has('example-plugin', 's-1', folder), false);
});

test('a deleted session is forgotten for every plugin', async () => {
  const { folder } = sessionFolder();
  const { call, asked, sessionConsent } = fixture({ answer: 0 });
  await call('attach', 'f1', 'example-plugin', FILES);
  await call('request', 'f1', file(folder, 'src/calc.py'));
  await call('request', 'f1', file(folder, 'src/calc.py', null, false, 's-2'));
  assert.equal(await call('forget-session', 's-1'), true);
  assert.deepEqual([...sessionConsent.kept.keys()], ['example-plugin s-2']);
  await call('request', 'f1', file(folder, 'src/calc.py'));
  assert.equal(asked.length, 3, 'the deleted session is asked again');
  assert.throws(() => call('forget-session', 's 1'), /Invalid session/);
});

const posix = { skip: process.platform === 'win32' ? 'POSIX shell' : false };
const COMMANDS = { commands: true };
const events = (sent, commandId) => sent.filter(item => item.value.event.commandId === commandId).map(item => item.value.event);
async function finished(sent, commandId) {
  for (let i = 0; i < 200; i += 1) {
    if (events(sent, commandId).some(event => event.event === 'exited' || event.event === 'error')) return events(sent, commandId);
    await new Promise(resolve => setTimeout(resolve, 25));
  }
  throw new Error(`command ${commandId} did not finish`);
}

test('the platform shell runs a command line as typed; the app keeps its own variables', () => {
  assert.deepEqual(shellCommand('echo "a b"', 'linux', { SHELL: '/bin/bash' }), { file: '/bin/bash', args: ['-lc', 'echo "a b"'], windowsVerbatimArguments: false });
  assert.deepEqual(shellCommand('echo "a b"', 'win32', {}), { file: 'cmd.exe', args: ['/d', '/s', '/c', '"echo "a b""'], windowsVerbatimArguments: true });
  assert.deepEqual(Object.keys(commandEnvironment({ PATH: '/bin', HOME: '/h', ANTHROPIC_API_KEY: 'x', ELECTRON_RUN_AS_NODE: '1', JIUWENSWARM_X: '1', GH_TOKEN: 't' })), ['PATH', 'HOME']);
});

test('a command runs only in a folder the person chose for the plugin, and streams its output and exit', posix, async () => {
  const { folder } = sessionFolder();
  const { call, sent, dialogs } = fixture({ pick: folder, answer: 0 });
  await call('attach', 'f1', 'example-plugin', COMMANDS);
  await assert.rejects(call('request', 'f1', { action: 'runCommand', params: { folder, command: 'echo hi' } }), /FOLDER_NOT_CHOSEN/);
  assert.deepEqual(await call('request', 'f1', { action: 'chooseFolder', params: {} }), { folder });
  assert.match(dialogs[0].title, /example-plugin/);
  const { commandId } = await call('request', 'f1', { action: 'runCommand', params: { folder, command: 'echo "a b" && echo done > "quoted name.txt"' } });
  const seen = await finished(sent, commandId);
  assert.deepEqual(seen[0], { type: 'command', commandId, event: 'started', command: 'echo "a b" && echo done > "quoted name.txt"' });
  assert.equal(seen.filter(event => event.event === 'output').map(event => event.chunk).join(''), 'a b\n');
  assert.deepEqual(seen.at(-1), { type: 'command', commandId, event: 'exited', exitCode: 0, signal: null });
  assert.equal(fs.readFileSync(path.join(folder, 'quoted name.txt'), 'utf8'), 'done\n');
  const failed = await call('request', 'f1', { action: 'runCommand', params: { folder, command: 'exit 3' } });
  assert.equal((await finished(sent, failed.commandId)).at(-1).exitCode, 3);
  // Another plugin has not been given the folder.
  await call('attach', 'f2', 'other-plugin', COMMANDS);
  await assert.rejects(call('request', 'f2', { action: 'runCommand', params: { folder, command: 'echo hi' } }), /FOLDER_NOT_CHOSEN/);
});

test('a cancelled command stops, and a frame that goes away stops its commands', posix, async () => {
  const { folder } = sessionFolder();
  const { call, sent } = fixture({ pick: folder, answer: 0 });
  await call('attach', 'f1', 'example-plugin', COMMANDS);
  await call('request', 'f1', { action: 'chooseFolder', params: {} });
  const { commandId } = await call('request', 'f1', { action: 'runCommand', params: { folder, command: 'sleep 30' } });
  assert.deepEqual(await call('request', 'f1', { action: 'cancelCommand', params: { commandId } }), { cancelled: true });
  const seen = await finished(sent, commandId);
  assert.ok(seen.some(event => event.event === 'cancelled'));
  assert.equal(seen.at(-1).signal, 'SIGTERM');
  const second = await call('request', 'f1', { action: 'runCommand', params: { folder, command: 'sleep 30' } });
  await call('detach', 'f1');
  assert.equal((await finished(sent, second.commandId)).at(-1).event, 'exited');
});

test('a cancelled dialog gives no folder; undeclared, malformed or excess commands are refused', posix, async () => {
  const { folder } = sessionFolder();
  const { call } = fixture();
  await call('attach', 'f1', 'example-plugin', COMMANDS);
  assert.deepEqual(await call('request', 'f1', { action: 'chooseFolder', params: {} }), { folder: null });
  await assert.rejects(call('request', 'f1', { action: 'chooseFolder', params: { folder } }), /SCHEMA_ERROR/);
  await assert.rejects(call('request', 'f1', { action: 'runCommand', params: { folder, command: '  ' } }), /SCHEMA_ERROR/);
  await assert.rejects(call('request', 'f1', { action: 'runCommand', params: { folder, command: 'x'.repeat(9000) } }), /SCHEMA_ERROR/);
  await assert.rejects(call('request', 'f1', { action: 'cancelCommand', params: { commandId: 'c1;rm' } }), /SCHEMA_ERROR/);
  assert.deepEqual(await call('request', 'f1', { action: 'cancelCommand', params: { commandId: 'c99' } }), { cancelled: false });
  await call('attach', 'f2', 'example-plugin', LINKS);
  await assert.rejects(call('request', 'f2', { action: 'chooseFolder', params: {} }), /ACTION_NOT_DECLARED/);
  const busy = fixture({ pick: folder, answer: 0 });
  await busy.call('attach', 'f1', 'example-plugin', COMMANDS);
  await busy.call('request', 'f1', { action: 'chooseFolder', params: {} });
  for (let i = 0; i < 4; i += 1) await busy.call('request', 'f1', { action: 'runCommand', params: { folder, command: 'sleep 30' } });
  await assert.rejects(busy.call('request', 'f1', { action: 'runCommand', params: { folder, command: 'sleep 30' } }), /TOO_MANY_COMMANDS/);
  busy.controller.closeAll('workspace_navigation');
});

test('a command runs only once the person confirms the exact command line and folder; Cancel is the default', posix, async () => {
  const { folder } = sessionFolder();
  const declined = fixture({ pick: folder, answer: 1 });
  await declined.call('attach', 'f1', 'example-plugin', COMMANDS);
  await declined.call('request', 'f1', { action: 'chooseFolder', params: {} });
  assert.deepEqual(await declined.call('request', 'f1', { action: 'runCommand', params: { folder, command: '  touch ran.txt ' } }), { commandId: null });
  assert.equal(declined.spawned.length, 0);
  assert.equal(fs.existsSync(path.join(folder, 'ran.txt')), false);
  const [asked] = declined.asked;
  assert.equal(asked.detail, `touch ran.txt\n\nIn the folder ${folder}\n\nAsked by the plugin example-plugin.`);
  assert.deepEqual([asked.buttons, asked.defaultId, asked.cancelId], [['Run', 'Cancel'], 1, 1]);
  assert.equal(asked.checkboxLabel, undefined, 'no "don\'t ask again"');
  const agreed = fixture({ pick: folder, answer: 0 });
  await agreed.call('attach', 'f1', 'example-plugin', COMMANDS);
  await agreed.call('request', 'f1', { action: 'chooseFolder', params: {} });
  const first = await agreed.call('request', 'f1', { action: 'runCommand', params: { folder, command: 'true' } });
  const second = await agreed.call('request', 'f1', { action: 'runCommand', params: { folder, command: 'true' } });
  assert.ok(first.commandId && second.commandId);
  assert.equal(agreed.asked.length, 2, 'every run is asked');
  assert.equal(agreed.spawned.length, 2);
  await finished(agreed.sent, second.commandId);
});

test('a frame that detaches while its command waits for the person starts nothing', posix, async () => {
  const { folder } = sessionFolder();
  let answer;
  const waiting = new Promise(resolve => { answer = resolve; });
  const { call, spawned } = fixture({ pick: folder, messageBox: () => waiting });
  await call('attach', 'f1', 'example-plugin', COMMANDS);
  await call('request', 'f1', { action: 'chooseFolder', params: {} });
  const run = call('request', 'f1', { action: 'runCommand', params: { folder, command: 'touch ran.txt' } });
  await new Promise(resolve => setTimeout(resolve, 20));
  await call('detach', 'f1');
  answer({ response: 0 });
  await assert.rejects(run, /FRAME_NOT_ATTACHED/);
  assert.equal(spawned.length, 0);
  assert.equal(fs.existsSync(path.join(folder, 'ran.txt')), false);
});

test('dispose removes the channels', () => {
  const { handlers, controller } = fixture();
  assert.equal(handlers.size, 5);
  controller.dispose();
  assert.equal(handlers.size, 0);
});
