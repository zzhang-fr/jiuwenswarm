const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const {
  createApplicationPages, allowedUrl, parseOriginPattern, pagePartition,
} = require('../../jiuwenswarm/channels/desktop/electron/application_pages.cjs');

function fixture() {
  const handlers = new Map();
  const partitions = [];
  const sent = [];
  let raised = 0;
  class Contents extends EventEmitter {
    constructor() {
      super();
      this.url = '';
      this.destroyed = false;
      this.history = [];
      this.navigationHistory = {
        canGoBack: () => this.history.length > 1, canGoForward: () => false,
        goBack: () => { this.history.pop(); this.url = this.history.at(-1); this.emit('did-navigate'); },
        goForward: () => {},
      };
    }
    async loadURL(url) { this.url = url; this.history.push(url); this.emit('did-navigate'); }
    getURL() { return this.url; }
    getTitle() { return `Title of ${this.url}`; }
    isLoading() { return false; }
    reload() { this.reloaded = true; }
    isDestroyed() { return this.destroyed; }
    close() { this.destroyed = true; }
    setWindowOpenHandler(handler) { this.openHandler = handler; }
    async capturePage() { return { isEmpty: () => false, getSize: () => ({ width: 10, height: 20 }), toDataURL: () => 'data:image/png;base64,cGFnZQ==' }; }
  }
  class View {
    constructor(options) {
      this.options = options;
      this.webContents = new Contents();
      this.bounds = null;
      this.visible = true;
    }
    setBounds(bounds) { this.bounds = bounds; }
    setVisible(visible) { this.visible = visible; }
  }
  const children = [];
  const owner = {
    destroyed: false,
    isDestroyed() { return this.destroyed; },
    getContentBounds: () => ({ x: 0, y: 0, width: 1600, height: 1000 }),
    contentView: {
      children,
      addChildView: view => { if (children.includes(view)) children.splice(children.indexOf(view), 1); children.push(view); },
      removeChildView: view => children.splice(children.indexOf(view), 1),
    },
    webContents: { mainFrame: {}, getZoomFactor: () => 1, send: (channel, value) => sent.push({ channel, value }) },
  };
  const controller = createApplicationPages({
    WebContentsView: View,
    session: { fromPartition: name => { partitions.push(name); return { setPermissionRequestHandler: () => {} }; } },
    ipcMain: { handle: (channel, handler) => handlers.set(channel, handler), removeHandler: channel => handlers.delete(channel) },
    getMainWindow: () => owner,
    onViewAdded: () => { raised += 1; },
  });
  const trusted = { sender: owner.webContents, senderFrame: owner.webContents.mainFrame };
  const call = (name, ...args) => handlers.get(`desktop:pages:${name}`)(trusted, ...args);
  return { handlers, call, owner, children, sent, partitions, controller, raised: () => raised, trusted };
}

const ORIGINS = ['http://127.0.0.1', 'https://chat.example.com'];

test('origin patterns accept a host with any port, or one port, over http and https only', () => {
  const patterns = ORIGINS.map(parseOriginPattern);
  assert.ok(allowedUrl('http://127.0.0.1:41234/mock/mail/', patterns));
  assert.ok(allowedUrl('https://chat.example.com/signin', patterns));
  assert.equal(allowedUrl('https://evil.example/', patterns), false);
  assert.equal(allowedUrl('http://chat.example.com/', patterns), false);
  assert.equal(allowedUrl('file:///etc/passwd', patterns), false);
  assert.equal(allowedUrl('http://user:pw@127.0.0.1/', patterns), false);
  const onePort = [parseOriginPattern('http://127.0.0.1:8080')];
  assert.ok(allowedUrl('http://127.0.0.1:8080/x', onePort));
  assert.equal(allowedUrl('http://127.0.0.1:8081/x', onePort), false);
  assert.equal(parseOriginPattern('http://127.0.0.1/path'), null);
  assert.equal(parseOriginPattern('javascript:alert(1)'), null);
});

test('only the main window main frame may call the pages channels', async () => {
  const { handlers, owner } = fixture();
  const attach = handlers.get('desktop:pages:attach');
  assert.throws(() => attach({ sender: {}, senderFrame: {} }, 'k', 'p', ORIGINS), /Untrusted/);
  assert.throws(() => attach({ sender: owner.webContents, senderFrame: { child: true } }, 'k', 'p', ORIGINS), /Untrusted/);
});

test('a frame opens two pages, places and shows them at once, each in the plugin profile', async () => {
  const { call, children, partitions, raised, controller } = fixture();
  assert.equal(await call('attach', 'frame-1', 'example-plugin', ORIGINS), true);
  await call('request', 'frame-1', { action: 'open', params: { pageId: 'mail', url: 'http://127.0.0.1:5000/mock/mail/' } });
  await call('request', 'frame-1', { action: 'open', params: { pageId: 'chat', url: 'http://127.0.0.1:5000/mock/chat/' } });
  await call('request', 'frame-1', { action: 'place', params: { pageId: 'mail', rect: { x: 100, y: 50, width: 400, height: 600 } } });
  await call('request', 'frame-1', { action: 'place', params: { pageId: 'chat', rect: { x: 508, y: 50, width: 400.4, height: 2000 } } });
  await call('request', 'frame-1', { action: 'show', params: { pageId: 'mail' } });
  await call('request', 'frame-1', { action: 'show', params: { pageId: 'chat' } });
  assert.equal(children.length, 2);
  assert.deepEqual(children.map(view => view.webContents.getURL()), ['http://127.0.0.1:5000/mock/mail/', 'http://127.0.0.1:5000/mock/chat/']);
  assert.deepEqual(children[0].bounds, { x: 100, y: 50, width: 400, height: 600 });
  assert.deepEqual(children[1].bounds, { x: 508, y: 50, width: 400, height: 950 }, 'clamped to the window content');
  assert.equal(raised(), 2);
  await call('request', 'frame-1', { action: 'show', params: { pageId: 'chat' } });
  assert.equal(raised(), 2, 'a page on top already is left as it is');
  assert.deepEqual([...new Set(partitions)], [pagePartition('example-plugin')]);
  assert.equal(pagePartition('example-plugin'), 'persist:jiuwenswarm-plugin-example-plugin');
  assert.equal(children[0].options.webPreferences.sandbox, true);
  assert.equal(children[0].options.webPreferences.partition, 'persist:jiuwenswarm-plugin-example-plugin');
  // Showing a page again draws it over the other.
  await call('request', 'frame-1', { action: 'show', params: { pageId: 'mail' } });
  assert.equal(children.at(-1).webContents.getURL(), 'http://127.0.0.1:5000/mock/mail/');
  await call('request', 'frame-1', { action: 'hide', params: { pageId: 'mail' } });
  assert.deepEqual(children.map(view => view.visible), [true, false], 'a hidden page stays in place, not shown');
  assert.deepEqual(controller.shown().map(page => page.pageId), ['chat']);
});

test('an undeclared address, an unknown page or a malformed request is refused', async () => {
  const { call } = fixture();
  await call('attach', 'frame-1', 'example-plugin', ORIGINS);
  await assert.rejects(call('request', 'frame-1', { action: 'open', params: { pageId: 'x', url: 'https://other.example/' } }), /PAGE_ADDRESS_NOT_DECLARED/);
  await assert.rejects(call('request', 'frame-1', { action: 'show', params: { pageId: 'missing' } }), /PAGE_NOT_FOUND/);
  await assert.rejects(call('request', 'frame-1', { action: 'place', params: { pageId: 'x', rect: { x: 0, y: 0, width: -1, height: 1 } } }), /SCHEMA_ERROR/);
  await assert.rejects(call('request', 'frame-1', { action: 'open', params: { pageId: 'x', url: 'http://127.0.0.1/', extra: 1 } }), /SCHEMA_ERROR/);
  await assert.rejects(call('request', 'frame-2', { action: 'show', params: { pageId: 'x' } }), /FRAME_NOT_ATTACHED/);
  assert.throws(() => call('attach', 'frame-3', 'example-plugin', ['ftp://x']), /origin/);
});

test('a page reports its state, steps back, navigates only within declared origins and gives a picture', async () => {
  const { call, children, sent } = fixture();
  await call('attach', 'frame-1', 'example-plugin', ORIGINS);
  await call('request', 'frame-1', { action: 'open', params: { pageId: 'p', url: 'http://127.0.0.1:5000/a' } });
  await call('request', 'frame-1', { action: 'show', params: { pageId: 'p' } });
  const contents = children[0].webContents;
  await contents.loadURL('http://127.0.0.1:5000/b');
  const states = sent.filter(item => item.value.event.type === 'state').map(item => item.value);
  assert.deepEqual(states.at(-1), { frameKey: 'frame-1', event: { type: 'state', pageId: 'p', url: 'http://127.0.0.1:5000/b',
    title: 'Title of http://127.0.0.1:5000/b', loading: false, canGoBack: true, canGoForward: false } });
  await call('request', 'frame-1', { action: 'navigate', params: { pageId: 'p', move: 'back' } });
  assert.equal(contents.getURL(), 'http://127.0.0.1:5000/a');
  await call('request', 'frame-1', { action: 'navigate', params: { pageId: 'p', move: 'reload' } });
  assert.equal(contents.reloaded, true);
  let prevented = false;
  contents.emit('will-navigate', { preventDefault: () => { prevented = true; } }, 'https://other.example/');
  assert.equal(prevented, true);
  prevented = false;
  contents.emit('will-navigate', { preventDefault: () => { prevented = true; } }, 'http://127.0.0.1:5000/c');
  assert.equal(prevented, false);
  assert.deepEqual(contents.openHandler({ url: 'https://other.example/' }), { action: 'deny' });
  assert.deepEqual(await call('request', 'frame-1', { action: 'capture', params: { pageId: 'p' } }),
    { image: 'data:image/png;base64,cGFnZQ==', width: 10, height: 20 });
});

test('the frame going away, or the main window navigating, closes its pages', async () => {
  const { call, children, sent, controller } = fixture();
  await call('attach', 'frame-1', 'example-plugin', ORIGINS);
  await call('request', 'frame-1', { action: 'open', params: { pageId: 'a', url: 'http://127.0.0.1:1/a' } });
  await call('request', 'frame-1', { action: 'show', params: { pageId: 'a' } });
  const view = children[0];
  assert.equal(await call('detach', 'frame-1'), true);
  assert.equal(children.length, 0);
  assert.equal(view.webContents.isDestroyed(), true);
  assert.deepEqual(sent.at(-1).value, { frameKey: 'frame-1', event: { type: 'closed', pageId: 'a', reason: 'frame_gone' } });
  await call('attach', 'frame-2', 'example-plugin', ORIGINS);
  await call('request', 'frame-2', { action: 'open', params: { pageId: 'b', url: 'http://127.0.0.1:1/b' } });
  await call('request', 'frame-2', { action: 'show', params: { pageId: 'b' } });
  controller.closeAll('workspace_navigation');
  assert.equal(children.length, 0);
  await assert.rejects(call('request', 'frame-2', { action: 'show', params: { pageId: 'b' } }), /FRAME_NOT_ATTACHED/);
});

test('dispose removes the channels', () => {
  const { handlers, controller } = fixture();
  assert.equal(handlers.size, 3);
  controller.dispose();
  assert.equal(handlers.size, 0);
});
