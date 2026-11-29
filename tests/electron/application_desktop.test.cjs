const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const desktop = require('../../jiuwenswarm/channels/desktop/electron/application_desktop.cjs');

const { createApplicationDesktop, externalUrl, linkPatterns } = desktop;

/** A link trust in memory, shaped as the desktop's file-backed one. */
function memoryTrust() {
  const kept = new Set();
  return { kept, has: (plugin, origin) => kept.has(`${plugin} ${origin}`), add: (plugin, origin) => kept.add(`${plugin} ${origin}`) };
}

function fixture({ answer = 1, checked = false, linkTrust = memoryTrust(), messageBox = null } = {}) {
  const handlers = new Map();
  const opened = [];
  const asked = [];
  const owner = { isDestroyed: () => false, webContents: { mainFrame: {} } };
  const controller = createApplicationDesktop({
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler), removeHandler: channel => handlers.delete(channel) },
    shell: { openExternal: async url => { opened.push(url); } },
    dialog: {
      showMessageBox: async (_window, options) => {
        asked.push(options);
        return messageBox ? messageBox(options) : { response: answer, checkboxChecked: checked };
      },
    },
    getMainWindow: () => owner,
    linkTrust,
  });
  const trusted = { sender: owner.webContents, senderFrame: owner.webContents.mainFrame };
  const call = (name, ...args) => handlers.get(`desktop:plugin:${name}`)(trusted, ...args);
  return { handlers, call, owner, opened, asked, controller, linkTrust };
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

test('dispose removes the channels', () => {
  const { handlers, controller } = fixture();
  assert.equal(handlers.size, 3);
  controller.dispose();
  assert.equal(handlers.size, 0);
});
