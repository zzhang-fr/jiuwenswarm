const CHANNEL = 'desktop:pages:';
const MAX_PAGES_PER_FRAME = 8;
const MAX_FRAMES = 16;
const PAGE_ID = /^[A-Za-z0-9_.:-]{1,128}$/;
const FRAME_KEY = /^[A-Za-z0-9_.:-]{1,200}$/;
const PLUGIN_ID = /^[A-Za-z0-9_.-]{1,128}$/;
const MOVES = new Set(['back', 'forward', 'reload']);

/** An origin pattern a plugin manifest declares: `scheme://host` (any port) or `scheme://host:port`. */
function parseOriginPattern(value) {
  if (typeof value !== 'string' || value.length > 300) return null;
  const match = /^(https?):\/\/([A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::(\d{1,5}))?$/.exec(value.trim());
  if (!match) return null;
  return { protocol: `${match[1]}:`, hostname: match[2].toLowerCase(), port: match[3] ?? null };
}

/** Whether a page address may be shown: http(s) only, and its origin within one of the declared patterns. */
function allowedUrl(url, patterns) {
  let parsed;
  try { parsed = new URL(url); } catch { return false; }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false;
  if (parsed.username || parsed.password) return false;
  const port = parsed.port || (parsed.protocol === 'https:' ? '443' : '80');
  return patterns.some(pattern => pattern.protocol === parsed.protocol
    && pattern.hostname === parsed.hostname.toLowerCase()
    && (pattern.port === null || pattern.port === port));
}

function finite(value, min, max) {
  return typeof value === 'number' && Number.isFinite(value) && value >= min && value <= max;
}

/** A plugin's browser profile: its own persistent partition, apart from the shared browser panels' profile. */
function pagePartition(pluginId) {
  return `persist:jiuwenswarm-plugin-${pluginId.replace(/[^A-Za-z0-9_-]/g, '_')}`;
}

/**
 * Native pages a plugin frame opens beside itself in the main window. The renderer that drew the frame relays the
 * frame's requests: it accepts them only from that frame, maps rectangles from the frame's coordinates into the
 * window's and clips them to the frame; this module owns the views, their profile, their life and their events.
 */
function createApplicationPages({ WebContentsView, session, ipcMain, getMainWindow, onViewAdded = () => {} }) {
  const frames = new Map();
  const handlers = [];
  const alive = window => window && !window.isDestroyed();
  const main = () => getMainWindow();
  const topFrame = (event, window) => alive(window) && event.sender === window.webContents
    && event.senderFrame === window.webContents.mainFrame;

  function emit(frameKey, event) {
    const owner = main();
    if (alive(owner)) owner.webContents.send(`${CHANNEL}event`, { frameKey, event });
  }

  function state(frame, pageId, entry) {
    if (entry.closed || entry.view.webContents.isDestroyed()) return;
    const contents = entry.view.webContents;
    const history = contents.navigationHistory;
    emit(frame.key, {
      type: 'state', pageId,
      url: contents.getURL(), title: contents.getTitle(), loading: contents.isLoading(),
      canGoBack: history ? history.canGoBack() : contents.canGoBack(),
      canGoForward: history ? history.canGoForward() : contents.canGoForward(),
    });
  }

  function detachView(entry) {
    const owner = main();
    if (alive(owner) && owner.contentView.children.includes(entry.view)) owner.contentView.removeChildView(entry.view);
  }

  function closePage(frame, pageId, reason) {
    const entry = frame.pages.get(pageId);
    if (!entry) return false;
    frame.pages.delete(pageId);
    entry.closed = true;
    detachView(entry);
    if (!entry.view.webContents.isDestroyed()) entry.view.webContents.close();
    emit(frame.key, { type: 'closed', pageId, reason });
    return true;
  }

  function detach(frameKey, reason = 'frame_gone') {
    const frame = frames.get(frameKey);
    if (!frame) return false;
    for (const pageId of [...frame.pages.keys()]) closePage(frame, pageId, reason);
    frames.delete(frameKey);
    return true;
  }

  function closeAll(reason) {
    for (const key of [...frames.keys()]) detach(key, reason);
  }

  function createPage(frame, pageId) {
    const partition = pagePartition(frame.pluginId);
    const profile = session.fromPartition(partition);
    profile.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
    const view = new WebContentsView({
      webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true, webSecurity: true,
        backgroundThrottling: false, partition },
    });
    const entry = { view, visible: false, bounds: { x: 0, y: 0, width: 0, height: 0 }, closed: false };
    const contents = view.webContents;
    const guard = (event, url) => { if (!allowedUrl(url, frame.patterns)) event.preventDefault(); };
    contents.on('will-navigate', guard);
    contents.on('will-redirect', guard);
    contents.setWindowOpenHandler(({ url }) => {
      if (allowedUrl(url, frame.patterns)) void contents.loadURL(url).catch(() => {});
      return { action: 'deny' };
    });
    for (const name of ['did-start-loading', 'did-stop-loading', 'did-navigate', 'did-navigate-in-page', 'page-title-updated']) {
      contents.on(name, () => state(frame, pageId, entry));
    }
    contents.on('render-process-gone', () => { if (!entry.closed) closePage(frame, pageId, 'page_gone'); });
    frame.pages.set(pageId, entry);
    return entry;
  }

  function place(entry, rect) {
    const owner = main();
    if (!alive(owner)) return entry.bounds;
    const content = owner.getContentBounds();
    // The renderer sends CSS pixels of the main window; views are placed in device-independent pixels.
    const zoom = owner.webContents.getZoomFactor();
    const x = Math.max(0, Math.min(Math.round(rect.x * zoom), content.width));
    const y = Math.max(0, Math.min(Math.round(rect.y * zoom), content.height));
    const width = Math.max(0, Math.min(Math.round(rect.width * zoom), content.width - x));
    const height = Math.max(0, Math.min(Math.round(rect.height * zoom), content.height - y));
    entry.bounds = { x, y, width, height };
    entry.view.setBounds(entry.bounds);
    return entry.bounds;
  }

  function show(entry) {
    const owner = main();
    if (!alive(owner)) return false;
    // The page shown last is drawn over the others; several pages show at once. Adding a view the window holds
    // already moves it to the top; a page that is on top already is left as it is.
    const children = owner.contentView.children;
    entry.visible = true;
    entry.view.setVisible(true);
    if (children.at(-1) === entry.view) return true;
    owner.contentView.addChildView(entry.view);
    onViewAdded();
    return true;
  }

  function hide(entry) {
    entry.visible = false;
    entry.view.setVisible(false);
    return true;
  }

  const actions = {
    async open(frame, { pageId, url }) {
      if (!allowedUrl(url, frame.patterns)) throw new Error('PAGE_ADDRESS_NOT_DECLARED');
      let entry = frame.pages.get(pageId);
      if (!entry) {
        if (frame.pages.size >= MAX_PAGES_PER_FRAME) throw new Error('TOO_MANY_PAGES');
        entry = createPage(frame, pageId);
      }
      void entry.view.webContents.loadURL(url).catch(() => {});
      return { pageId };
    },
    place(frame, { pageId, rect }) { return place(page(frame, pageId), rect); },
    show(frame, { pageId }) { return show(page(frame, pageId)); },
    hide(frame, { pageId }) { return hide(page(frame, pageId)); },
    navigate(frame, { pageId, move }) {
      const contents = page(frame, pageId).view.webContents;
      const history = contents.navigationHistory;
      if (move === 'back') { if (history ? history.canGoBack() : contents.canGoBack()) (history ?? contents).goBack(); }
      else if (move === 'forward') { if (history ? history.canGoForward() : contents.canGoForward()) (history ?? contents).goForward(); }
      else contents.reload();
      return true;
    },
    async capture(frame, { pageId }) {
      const image = await page(frame, pageId).view.webContents.capturePage();
      const size = image.getSize();
      return { image: image.isEmpty() ? '' : image.toDataURL(), width: size.width, height: size.height };
    },
    close(frame, { pageId }) { page(frame, pageId); return closePage(frame, pageId, 'closed'); },
  };

  function page(frame, pageId) {
    const entry = frame.pages.get(pageId);
    if (!entry) throw new Error('PAGE_NOT_FOUND');
    return entry;
  }

  function validRequest(request) {
    if (!request || typeof request !== 'object' || !Object.hasOwn(actions, request.action)) return false;
    const params = request.params;
    if (!params || typeof params !== 'object' || typeof params.pageId !== 'string' || !PAGE_ID.test(params.pageId)) return false;
    const keys = Object.keys(params).sort().join(',');
    switch (request.action) {
      case 'open': return keys === 'pageId,url' && typeof params.url === 'string' && params.url.length <= 4096;
      case 'place': return keys === 'pageId,rect' && params.rect && typeof params.rect === 'object'
        && Object.keys(params.rect).sort().join(',') === 'height,width,x,y'
        && finite(params.rect.x, -100000, 100000) && finite(params.rect.y, -100000, 100000)
        && finite(params.rect.width, 0, 100000) && finite(params.rect.height, 0, 100000);
      case 'navigate': return keys === 'move,pageId' && MOVES.has(params.move);
      default: return keys === 'pageId';
    }
  }

  function register(name, handler) {
    const channel = CHANNEL + name;
    ipcMain.handle(channel, (event, ...args) => {
      if (!topFrame(event, main())) throw new Error('Untrusted application pages IPC sender');
      return handler(...args);
    });
    handlers.push(channel);
  }

  register('attach', (frameKey, pluginId, origins) => {
    if (typeof frameKey !== 'string' || !FRAME_KEY.test(frameKey) || typeof pluginId !== 'string'
      || !PLUGIN_ID.test(pluginId) || !Array.isArray(origins) || origins.length > 32) throw new Error('Invalid application pages frame');
    const patterns = origins.map(parseOriginPattern);
    if (patterns.some(pattern => pattern === null)) throw new Error('Invalid application page origin');
    detach(frameKey, 'replaced');
    if (frames.size >= MAX_FRAMES) throw new Error('TOO_MANY_FRAMES');
    frames.set(frameKey, { key: frameKey, pluginId, patterns, pages: new Map() });
    return true;
  });
  register('request', async (frameKey, request) => {
    const frame = frames.get(frameKey);
    if (!frame) throw new Error('FRAME_NOT_ATTACHED');
    if (!validRequest(request)) throw new Error('SCHEMA_ERROR');
    return actions[request.action](frame, request.params);
  });
  register('detach', frameKey => detach(frameKey));

  return {
    closeAll,
    /** The views of every shown page, for tests and diagnostics. */
    shown: () => [...frames.values()].flatMap(frame => [...frame.pages.entries()]
      .filter(([, entry]) => entry.visible).map(([pageId, entry]) => ({ frameKey: frame.key, pageId, bounds: entry.bounds }))),
    dispose() {
      closeAll('shutdown');
      for (const channel of handlers.splice(0)) ipcMain.removeHandler(channel);
    },
  };
}

module.exports = { createApplicationPages, allowedUrl, parseOriginPattern, pagePartition };
