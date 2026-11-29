const test = require('node:test');
const assert = require('node:assert/strict');
const { createApplicationDesktop, externalUrl, linkPatterns } = require('../../jiuwenswarm/channels/desktop/electron/application_desktop.cjs');

function fixture({ answer = 1 } = {}) {
  const handlers = new Map();
  const opened = [];
  const asked = [];
  const owner = { isDestroyed: () => false, webContents: { mainFrame: {} } };
  const controller = createApplicationDesktop({
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler), removeHandler: channel => handlers.delete(channel) },
    shell: { openExternal: async url => { opened.push(url); } },
    dialog: { showMessageBox: async (_window, options) => { asked.push(options); return { response: answer }; } },
    getMainWindow: () => owner,
  });
  const trusted = { sender: owner.webContents, senderFrame: owner.webContents.mainFrame };
  const call = (name, ...args) => handlers.get(`desktop:plugin:${name}`)(trusted, ...args);
  return { handlers, call, owner, opened, asked, controller };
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

test('a declared origin goes to the system browser at once', async () => {
  const { call, opened, asked } = fixture();
  assert.equal(await call('attach', 'f1', 'example-plugin', LINKS), true);
  assert.deepEqual(await call('request', 'f1', open('https://sign-in.example.com/oauth/authorize?code=1')), { opened: true });
  assert.deepEqual(opened, ['https://sign-in.example.com/oauth/authorize?code=1']);
  assert.equal(asked.length, 0);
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
