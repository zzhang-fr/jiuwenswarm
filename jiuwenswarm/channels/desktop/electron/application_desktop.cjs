const { parseOriginPattern } = require('./application_pages.cjs');

const CHANNEL = 'desktop:plugin:';
const MAX_FRAMES = 16;
const FRAME_KEY = /^[A-Za-z0-9_.:-]{1,200}$/;
const PLUGIN_ID = /^[A-Za-z0-9_.-]{1,128}$/;
const MAX_URL = 4096;

/** The https origins a plugin may hand to the system browser without asking: `https://host` or `https://host:port`. */
function linkPatterns(origins) {
  if (!Array.isArray(origins) || origins.length > 32) return null;
  const patterns = origins.map(parseOriginPattern);
  if (patterns.some(pattern => pattern === null || pattern.protocol !== 'https:')) return null;
  return patterns;
}

/** An address the system browser may take from a plugin: https, no embedded credentials; null for anything else. */
function externalUrl(value) {
  if (typeof value !== 'string' || value.length > MAX_URL) return null;
  let parsed;
  try { parsed = new URL(value); } catch { return null; }
  if (parsed.protocol !== 'https:' || parsed.username || parsed.password || !parsed.hostname) return null;
  return parsed;
}

function declared(url, patterns) {
  const port = url.port || '443';
  return patterns.some(pattern => pattern.hostname === url.hostname.toLowerCase()
    && (pattern.port === null || pattern.port === port));
}

/**
 * Desktop actions an application plugin's frame asks for: the renderer that drew the frame relays them, only for
 * a request the person's own input started in that frame, and only those the plugin's manifest declares. This module
 * checks each request again and acts on it with the desktop's own services.
 */
function createApplicationDesktop({ ipcMain, shell, dialog, getMainWindow }) {
  const frames = new Map();
  const handlers = [];
  const alive = window => window && !window.isDestroyed();
  const main = () => getMainWindow();
  const topFrame = (event, window) => alive(window) && event.sender === window.webContents
    && event.senderFrame === window.webContents.mainFrame;

  async function confirmLink(frame, url) {
    const owner = main();
    if (!alive(owner)) return false;
    const { response } = await dialog.showMessageBox(owner, {
      type: 'question',
      buttons: ['Open', 'Cancel'],
      defaultId: 1,
      cancelId: 1,
      noLink: true,
      message: 'Open this address in your browser?',
      detail: `${url.href}\n\nAsked by the plugin ${frame.pluginId}.`,
    });
    return response === 0;
  }

  const actions = {
    async openExternal(frame, params) {
      if (frame.links === null) throw new Error('ACTION_NOT_DECLARED');
      const keys = Object.keys(params).sort().join(',');
      const url = keys === 'url' ? externalUrl(params.url) : null;
      if (!url) throw new Error('SCHEMA_ERROR');
      // A declared origin opens at once; any other https address opens once the person agrees.
      if (!declared(url, frame.links) && !(await confirmLink(frame, url))) return { opened: false };
      await shell.openExternal(url.href);
      return { opened: true };
    },
  };

  function register(name, handler) {
    const channel = CHANNEL + name;
    ipcMain.handle(channel, (event, ...args) => {
      if (!topFrame(event, main())) throw new Error('Untrusted application desktop IPC sender');
      return handler(...args);
    });
    handlers.push(channel);
  }

  register('attach', (frameKey, pluginId, grants) => {
    if (typeof frameKey !== 'string' || !FRAME_KEY.test(frameKey) || typeof pluginId !== 'string'
      || !PLUGIN_ID.test(pluginId) || !grants || typeof grants !== 'object') throw new Error('Invalid application desktop frame');
    const links = grants.externalLinks === undefined ? null : linkPatterns(grants.externalLinks);
    if (grants.externalLinks !== undefined && links === null) throw new Error('Invalid application desktop grant');
    frames.delete(frameKey);
    if (frames.size >= MAX_FRAMES) throw new Error('TOO_MANY_FRAMES');
    frames.set(frameKey, { key: frameKey, pluginId, links });
    return true;
  });
  register('request', async (frameKey, request) => {
    const frame = frames.get(frameKey);
    if (!frame) throw new Error('FRAME_NOT_ATTACHED');
    if (!request || typeof request !== 'object' || !Object.hasOwn(actions, request.action)
      || !request.params || typeof request.params !== 'object' || Array.isArray(request.params)) throw new Error('SCHEMA_ERROR');
    return actions[request.action](frame, request.params);
  });
  register('detach', frameKey => frames.delete(frameKey));

  return {
    closeAll() { frames.clear(); },
    dispose() {
      frames.clear();
      for (const channel of handlers.splice(0)) ipcMain.removeHandler(channel);
    },
  };
}

module.exports = { createApplicationDesktop, externalUrl, linkPatterns };
