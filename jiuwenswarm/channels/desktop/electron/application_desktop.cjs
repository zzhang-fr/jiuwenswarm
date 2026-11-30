const fs = require('node:fs/promises');
const fsSync = require('node:fs');
const nodePath = require('node:path');
const { pathToFileURL } = require('node:url');
const { parseOriginPattern } = require('./application_pages.cjs');

const CHANNEL = 'desktop:plugin:';
const MAX_FRAMES = 16;
const FRAME_KEY = /^[A-Za-z0-9_.:-]{1,200}$/;
const PLUGIN_ID = /^[A-Za-z0-9_.-]{1,128}$/;
const MAX_URL = 4096;
const MAX_PATH = 4096;
// Code editors whose address opens a file at a line, in order of preference. A file is never handed to openPath,
// which could run it.
const EDITORS = ['cursor', 'vscode', 'zed'];

/**
 * The https origins a plugin declares for the system browser: `https://host` or `https://host:port`. Only for one of
 * them does the confirmation offer "Don't ask again".
 */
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

/** The address that opens a file in an editor at a line: `<editor>://file/<path>[:<line>]`. */
function editorUrl(editor, filePath, line, windows = process.platform === 'win32') {
  return `${editor}://file${pathToFileURL(filePath, { windows }).pathname}${line ? `:${line}` : ''}`;
}

/** A path inside a folder, both resolved through links; null when the target is outside it or missing. */
async function insideFolder(folder, target) {
  if (typeof folder !== 'string' || !nodePath.isAbsolute(folder) || typeof target !== 'string'
    || !target || target.length > MAX_PATH || target.includes('\0')) return null;
  try {
    const root = await fs.realpath(folder);
    const real = await fs.realpath(nodePath.resolve(root, target));
    const relative = nodePath.relative(root, real);
    if (relative === '..' || relative.startsWith(`..${nodePath.sep}`) || nodePath.isAbsolute(relative)) return null;
    return { root, real, stat: await fs.stat(real) };
  } catch {
    return null;
  }
}

/**
 * The origins the person said not to be asked about again, per plugin, kept in a JSON file of the desktop's own
 * data folder: `{version: 1, plugins: {<plugin id>: [<origin>, ...]}}`. A file that cannot be read counts as empty;
 * the confirmation then shows again.
 */
function createLinkTrust(file) {
  let plugins = {};
  try {
    const data = JSON.parse(fsSync.readFileSync(file, 'utf8'));
    if (data && data.version === 1 && data.plugins && typeof data.plugins === 'object') plugins = data.plugins;
  } catch {
    plugins = {};
  }
  const listed = pluginId => (Array.isArray(plugins[pluginId]) ? plugins[pluginId] : []);
  return {
    has: (pluginId, origin) => Object.hasOwn(plugins, pluginId) && listed(pluginId).includes(origin),
    add(pluginId, origin) {
      if (listed(pluginId).includes(origin)) return;
      plugins = { ...plugins, [pluginId]: [...listed(pluginId), origin] };
      try {
        fsSync.mkdirSync(nodePath.dirname(file), { recursive: true });
        fsSync.writeFileSync(file, JSON.stringify({ version: 1, plugins }, null, 2), { mode: 0o600 });
      } catch {
        // Kept for this run only; the confirmation shows again after a restart.
      }
    },
  };
}

/** A trust that remembers nothing: every address is confirmed. */
const NO_TRUST = { has: () => false, add: () => {} };

/**
 * Desktop actions an application plugin's frame asks for: the renderer that drew the frame relays them, only those
 * the plugin's manifest declares. This module checks each request again, asks the person where the action needs
 * it, and acts on it with the desktop's own services.
 */
function createApplicationDesktop({ ipcMain, shell, dialog, app, getMainWindow, linkTrust = NO_TRUST }) {
  const frames = new Map();
  const handlers = [];
  const alive = window => window && !window.isDestroyed();
  const main = () => getMainWindow();
  const topFrame = (event, window) => alive(window) && event.sender === window.webContents
    && event.senderFrame === window.webContents.mainFrame;

  // The person confirms each address in a dialog of the desktop's own that names it and the plugin. For an origin
  // the plugin declares, the dialog offers to stop asking for that origin from that plugin.
  async function confirmLink(frame, url, rememberable) {
    const owner = main();
    if (!alive(owner)) return { open: false, remember: false };
    const { response, checkboxChecked } = await dialog.showMessageBox(owner, {
      type: 'question',
      buttons: ['Open', 'Cancel'],
      defaultId: 1,
      cancelId: 1,
      noLink: true,
      message: 'Open this address in your browser?',
      detail: `${url.href}\n\nAsked by the plugin ${frame.pluginId}.`,
      ...(rememberable ? { checkboxLabel: `Don't ask again for ${url.origin} from this plugin`, checkboxChecked: false } : {}),
    });
    return { open: response === 0, remember: rememberable && response === 0 && checkboxChecked === true };
  }

  const actions = {
    // The renderer names the session's folder, which it reads from Swarm's own session record.
    async openFile(frame, params) {
      if (!frame.sessionFiles) throw new Error('ACTION_NOT_DECLARED');
      const keys = Object.keys(params).sort().join(',');
      if (keys !== 'folder,line,path,reveal' || typeof params.reveal !== 'boolean'
        || !(params.line === null || (Number.isSafeInteger(params.line) && params.line > 0))) throw new Error('SCHEMA_ERROR');
      const found = await insideFolder(params.folder, params.path);
      if (!found) throw new Error('FILE_NOT_IN_SESSION_FOLDER');
      if (params.reveal) {
        shell.showItemInFolder(found.real);
        return { opened: 'folder' };
      }
      if (!found.stat.isFile()) throw new Error('NOT_A_FILE');
      const editor = EDITORS.find(scheme => app.getApplicationNameForProtocol(`${scheme}://`) !== '');
      if (!editor) throw new Error('NO_CODE_EDITOR');
      await shell.openExternal(editorUrl(editor, found.real, params.line));
      return { opened: editor };
    },
    async openExternal(frame, params) {
      if (frame.links === null) throw new Error('ACTION_NOT_DECLARED');
      const keys = Object.keys(params).sort().join(',');
      const url = keys === 'url' ? externalUrl(params.url) : null;
      if (!url) throw new Error('SCHEMA_ERROR');
      // Every address opens only once the person agrees, unless the person chose not to be asked again for this
      // declared origin from this plugin. An undeclared origin is never remembered.
      const rememberable = declared(url, frame.links);
      if (!(rememberable && linkTrust.has(frame.pluginId, url.origin))) {
        const answer = await confirmLink(frame, url, rememberable);
        // The frame may have gone while the person answered: then nothing is recorded and nothing opens.
        if (frames.get(frame.key) !== frame) throw new Error('FRAME_NOT_ATTACHED');
        if (!answer.open) return { opened: false };
        if (answer.remember) linkTrust.add(frame.pluginId, url.origin);
      }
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
    if (grants.sessionFiles !== undefined && typeof grants.sessionFiles !== 'boolean') throw new Error('Invalid application desktop grant');
    frames.set(frameKey, { key: frameKey, pluginId, links, sessionFiles: grants.sessionFiles === true });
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

module.exports = {
  createApplicationDesktop, createLinkTrust, editorUrl, externalUrl, insideFolder, linkPatterns,
};
