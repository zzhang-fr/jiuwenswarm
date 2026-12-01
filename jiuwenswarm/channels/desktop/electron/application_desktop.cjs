const childProcess = require('node:child_process');
const fs = require('node:fs/promises');
const fsSync = require('node:fs');
const { StringDecoder } = require('node:string_decoder');
const nodePath = require('node:path');
const { pathToFileURL } = require('node:url');
const { parseOriginPattern } = require('./application_pages.cjs');

const CHANNEL = 'desktop:plugin:';
const CHAT_FILE_CHANNEL = 'desktop:chat:open-file';
const MAX_FRAMES = 16;
const FRAME_KEY = /^[A-Za-z0-9_.:-]{1,200}$/;
const PLUGIN_ID = /^[A-Za-z0-9_.-]{1,128}$/;
const SESSION_ID = /^[A-Za-z0-9_.:-]{1,200}$/;
const MAX_TITLE = 200;
const MAX_URL = 4096;
const MAX_PATH = 4096;
// Code editors whose address opens a file at a line, or a folder, in order of preference. A file is never handed to
// openPath, which could run it.
const EDITORS = ['cursor', 'vscode', 'zed'];
const MAX_COMMAND = 8192;
const MAX_COMMANDS_PER_FRAME = 4;
const OUTPUT_LIMIT_BYTES = 2 * 1024 * 1024;
const KILL_GRACE_MS = 2000;
const COMMAND_ID = /^[A-Za-z0-9-]{1,64}$/;
// Variables of the desktop app's own process that a command the person runs does not inherit.
const PRIVATE_ENV = /^(ELECTRON_|JIUWENSWARM_|NODE_OPTIONS$)|(KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)/i;

/** The platform shell's start of a command line: a login shell on macOS and Linux, cmd.exe on Windows. */
function shellCommand(command, platform = process.platform, env = process.env) {
  if (platform === 'win32') {
    // cmd.exe reads its own command line; with /s it strips the outer quotes and runs the rest as typed.
    return { file: env.ComSpec || 'cmd.exe', args: ['/d', '/s', '/c', `"${command}"`], windowsVerbatimArguments: true };
  }
  return { file: env.SHELL || '/bin/sh', args: ['-lc', command], windowsVerbatimArguments: false };
}

/** The environment a command starts with: the app's, without its own and secret-looking variables. */
function commandEnvironment(env = process.env) {
  return Object.fromEntries(Object.entries(env).filter(([name]) => !PRIVATE_ENV.test(name)));
}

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
 * Opens a path `insideFolder` found in the first code editor the system knows, a file at a line and a folder without
 * one; answers `{opened: <editor>}`. Nothing is awaited before the editor is called.
 */
async function openInEditor(shell, app, found, line) {
  const folder = found.stat.isDirectory();
  if (!folder && !found.stat.isFile()) throw new Error('NOT_A_FILE');
  if (folder && line !== null) throw new Error('NOT_A_FILE');
  const editor = EDITORS.find(scheme => app.getApplicationNameForProtocol(`${scheme}://`) !== '');
  if (!editor) throw new Error('NO_CODE_EDITOR');
  await shell.openExternal(editorUrl(editor, found.real, line));
  return { opened: editor };
}

/**
 * Opens a file of a session's folder, or a folder of it, in the person's code editor, for a link the person clicked in
 * Swarm's own chat. The renderer names the folder, which it reads from Swarm's session record, and the path and the
 * line of the link. A path that leads outside the folder, links resolved, is refused.
 */
async function openChatFile({ shell, app }, params) {
  if (!isObject(params) || Object.keys(params).sort().join(',') !== 'folder,line,path'
    || !(params.line === null || (Number.isSafeInteger(params.line) && params.line > 0))) throw new Error('SCHEMA_ERROR');
  const found = await insideFolder(params.folder, params.path);
  if (!found) throw new Error('FILE_NOT_IN_SESSION_FOLDER');
  return openInEditor(shell, app, found, params.line);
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

const isObject = value => Boolean(value) && typeof value === 'object' && !Array.isArray(value);

/**
 * The sessions whose files the person let a plugin open, per plugin, kept in a JSON file of the desktop's own data
 * folder: `{version: 1, plugins: {<plugin id>: {<session id>: <folder>}}}`. A consent holds for the session's folder
 * it names; a request for the same session in another folder asks again. A file that cannot be read counts as empty;
 * the confirmation then shows again.
 */
function createSessionConsent(file) {
  let plugins = {};
  try {
    const data = JSON.parse(fsSync.readFileSync(file, 'utf8'));
    if (data && data.version === 1 && isObject(data.plugins)) plugins = data.plugins;
  } catch {
    plugins = {};
  }
  const sessionsOf = pluginId => (Object.hasOwn(plugins, pluginId) && isObject(plugins[pluginId]) ? plugins[pluginId] : {});
  function save() {
    try {
      fsSync.mkdirSync(nodePath.dirname(file), { recursive: true });
      fsSync.writeFileSync(file, JSON.stringify({ version: 1, plugins }, null, 2), { mode: 0o600 });
    } catch {
      // Kept for this run only; the confirmation shows again after a restart.
    }
  }
  return {
    has: (pluginId, sessionId, folder) => Object.hasOwn(sessionsOf(pluginId), sessionId)
      && sessionsOf(pluginId)[sessionId] === folder,
    add(pluginId, sessionId, folder) {
      plugins = { ...plugins, [pluginId]: { ...sessionsOf(pluginId), [sessionId]: folder } };
      save();
    },
    /** Forgets a deleted session for every plugin. */
    forgetSession(sessionId) {
      if (!Object.keys(plugins).some(pluginId => Object.hasOwn(sessionsOf(pluginId), sessionId))) return;
      plugins = Object.fromEntries(Object.keys(plugins).map(pluginId => [pluginId,
        Object.fromEntries(Object.entries(sessionsOf(pluginId)).filter(([id]) => id !== sessionId))]));
      save();
    },
  };
}

/** A consent store that remembers nothing: every session is confirmed. */
const NO_CONSENT = { has: () => false, add: () => {}, forgetSession: () => {} };

/**
 * Desktop actions an application plugin's frame asks for: the renderer that drew the frame relays them, only those
 * the plugin's manifest declares. This module checks each request again, asks the person where the action needs
 * it, and acts on it with the desktop's own services.
 */
function createApplicationDesktop({
  ipcMain, shell, dialog, app, getMainWindow, linkTrust = NO_TRUST, sessionConsent = NO_CONSENT,
  spawn = childProcess.spawn,
}) {
  const frames = new Map();
  // The folders the person chose for each plugin through the system dialog, for as long as the app runs.
  const chosenFolders = new Map();
  // The openFile requests still waiting on the person or on the file system, per session. A session Swarm deletes
  // meanwhile ends each of them: nothing is recorded and nothing opens.
  const pendingOpens = new Map();
  let commandSequence = 0;
  const handlers = [];
  const alive = window => window && !window.isDestroyed();
  const main = () => getMainWindow();
  const topFrame = (event, window) => alive(window) && event.sender === window.webContents
    && event.senderFrame === window.webContents.mainFrame;

  function emit(frameKey, event) {
    const owner = main();
    if (alive(owner)) owner.webContents.send(`${CHANNEL}event`, { frameKey, event });
  }

  function stopCommand(running) {
    if (running.stopping) return;
    running.stopping = true;
    const { child } = running;
    try {
      if (process.platform === 'win32') spawn('taskkill', ['/pid', String(child.pid), '/t', '/f'], { stdio: 'ignore' });
      else process.kill(-child.pid, 'SIGTERM');
    } catch {
      child.kill('SIGTERM');
    }
    const timer = setTimeout(() => {
      try { if (process.platform !== 'win32') process.kill(-child.pid, 'SIGKILL'); } catch { child.kill('SIGKILL'); }
    }, KILL_GRACE_MS);
    timer.unref?.();
  }

  function forget(frameKey) {
    const frame = frames.get(frameKey);
    if (!frame) return false;
    for (const running of frame.commands?.values() ?? []) stopCommand(running);
    frames.delete(frameKey);
    return true;
  }

  function startCommand(frame, folder, command) {
    commandSequence += 1;
    const commandId = `c${commandSequence}-${Date.now().toString(36)}`;
    const launch = shellCommand(command);
    const child = spawn(launch.file, launch.args, {
      cwd: folder,
      env: commandEnvironment(),
      stdio: ['ignore', 'pipe', 'pipe'],
      detached: process.platform !== 'win32',
      windowsHide: true,
      windowsVerbatimArguments: launch.windowsVerbatimArguments,
    });
    const running = { child, bytes: 0, stopping: false, cancelled: false };
    frame.commands.set(commandId, running);
    const decoders = { stdout: new StringDecoder('utf8'), stderr: new StringDecoder('utf8') };
    const output = (stream, text) => { if (text) emit(frame.key, { type: 'command', commandId, event: 'output', stream, chunk: text }); };
    for (const stream of ['stdout', 'stderr']) {
      child[stream]?.on('data', chunk => {
        if (running.stopping) return;
        const room = OUTPUT_LIMIT_BYTES - running.bytes;
        running.bytes += chunk.length;
        output(stream, decoders[stream].write(chunk.subarray(0, Math.max(room, 0))));
        if (chunk.length > room) {
          output('stderr', `\n[output limit reached at ${OUTPUT_LIMIT_BYTES} bytes]\n`);
          stopCommand(running);
        }
      });
    }
    child.once('error', error => {
      frame.commands.delete(commandId);
      emit(frame.key, { type: 'command', commandId, event: 'error', message: String(error.message).slice(0, 300) });
    });
    child.once('close', (exitCode, signal) => {
      frame.commands.delete(commandId);
      if (!running.stopping) for (const stream of ['stdout', 'stderr']) output(stream, decoders[stream].end());
      emit(frame.key, { type: 'command', commandId, event: 'exited', exitCode, signal });
    });
    emit(frame.key, { type: 'command', commandId, event: 'started', command });
    return commandId;
  }

  // The person confirms each address in a dialog of the desktop's own that names it and the plugin. For an origin
  // the plugin declares, the dialog offers to stop asking for that origin from that plugin.
  // The person confirms each command in a dialog of the desktop's own that shows the exact command line, the folder
  // and the plugin, with Cancel as the default; nothing is remembered, so every run is asked.
  async function confirmCommand(frame, folder, command) {
    const owner = main();
    if (!alive(owner)) return false;
    const { response } = await dialog.showMessageBox(owner, {
      type: 'warning',
      buttons: ['Run', 'Cancel'],
      defaultId: 1,
      cancelId: 1,
      noLink: true,
      message: 'Run this command?',
      detail: `${command}\n\nIn the folder ${folder}\n\nAsked by the plugin ${frame.pluginId}.`,
    });
    return response === 0;
  }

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

  // The person lets a plugin open a session's files once, in a dialog of the desktop's own that names the plugin, the
  // session's title and its folder, with Cancel as the default. Allow is kept for that plugin, session and folder.
  async function confirmSessionFiles(frame, title, folder) {
    const owner = main();
    if (!alive(owner)) return false;
    const { response } = await dialog.showMessageBox(owner, {
      type: 'question',
      buttons: ['Allow', 'Cancel'],
      defaultId: 1,
      cancelId: 1,
      noLink: true,
      message: `Let the plugin ${frame.pluginId} open the files of this session?`,
      detail: `${title}\n\nIn the folder ${folder}\n\nThe plugin can then open the session's files and folders in your code `
        + 'editor and show them in the file manager. You will not be asked again for this session.',
    });
    return response === 0;
  }

  // Opens a session's file once the person allows it. Each await can outlast the frame or the session, so both are
  // checked again after the person answers, before a consent is kept, and after the last await, before the editor
  // or the file manager is called.
  async function openSessionFile(frame, params, pending) {
    const stillWanted = () => {
      if (frames.get(frame.key) !== frame) throw new Error('FRAME_NOT_ATTACHED');
      if (pending.deleted) throw new Error('SESSION_DELETED');
    };
    const root = typeof params.folder === 'string' && nodePath.isAbsolute(params.folder)
      ? await fs.realpath(params.folder).catch(() => null) : null;
    if (!root) throw new Error('FILE_NOT_IN_SESSION_FOLDER');
    if (!sessionConsent.has(frame.pluginId, params.sessionId, root)) {
      const allowed = await confirmSessionFiles(frame, params.title, root);
      stillWanted();
      if (!allowed) return { opened: false };
      sessionConsent.add(frame.pluginId, params.sessionId, root);
    }
    const found = await insideFolder(root, params.path);
    if (!found) throw new Error('FILE_NOT_IN_SESSION_FOLDER');
    // No await follows until the editor or the file manager is called.
    stillWanted();
    if (params.reveal) {
      shell.showItemInFolder(found.real);
      return { opened: 'folder' };
    }
    return openInEditor(shell, app, found, params.line);
  }

  const actions = {
    // The person picks a folder in the system dialog; it becomes one the plugin's commands may run in.
    async chooseFolder(frame, params) {
      if (!frame.commands) throw new Error('ACTION_NOT_DECLARED');
      if (Object.keys(params).length !== 0) throw new Error('SCHEMA_ERROR');
      const owner = main();
      if (!alive(owner)) return { folder: null };
      const result = await dialog.showOpenDialog(owner, {
        title: `Choose a folder for ${frame.pluginId}`,
        properties: ['openDirectory', 'createDirectory'],
      });
      const picked = result.canceled ? undefined : result.filePaths[0];
      if (!picked) return { folder: null };
      const folder = await fs.realpath(picked);
      if (!chosenFolders.has(frame.pluginId)) chosenFolders.set(frame.pluginId, new Set());
      chosenFolders.get(frame.pluginId).add(folder);
      return { folder };
    },
    // Runs a command the person typed, in a folder the person chose for this plugin, once the person confirms it, and
    // streams its output. The frame must still be attached when the command starts: the checks before it wait.
    async runCommand(frame, params) {
      if (!frame.commands) throw new Error('ACTION_NOT_DECLARED');
      const { folder, command } = params;
      if (Object.keys(params).sort().join(',') !== 'command,folder' || typeof folder !== 'string'
        || typeof command !== 'string' || !command.trim() || command.length > MAX_COMMAND || command.includes('\0')
        || (process.platform === 'win32' && /[\r\n]/.test(command))) throw new Error('SCHEMA_ERROR');
      let real;
      try { real = await fs.realpath(folder); } catch { throw new Error('FOLDER_NOT_CHOSEN'); }
      if (!chosenFolders.get(frame.pluginId)?.has(real)) throw new Error('FOLDER_NOT_CHOSEN');
      if (frame.commands.size >= MAX_COMMANDS_PER_FRAME) throw new Error('TOO_MANY_COMMANDS');
      const line = command.trim();
      if (frames.get(frame.key) !== frame) throw new Error('FRAME_NOT_ATTACHED');
      if (!(await confirmCommand(frame, real, line))) return { commandId: null };
      if (frames.get(frame.key) !== frame) throw new Error('FRAME_NOT_ATTACHED');
      if (frame.commands.size >= MAX_COMMANDS_PER_FRAME) throw new Error('TOO_MANY_COMMANDS');
      return { commandId: startCommand(frame, real, line) };
    },
    async cancelCommand(frame, params) {
      if (!frame.commands) throw new Error('ACTION_NOT_DECLARED');
      if (Object.keys(params).join(',') !== 'commandId' || typeof params.commandId !== 'string'
        || !COMMAND_ID.test(params.commandId)) throw new Error('SCHEMA_ERROR');
      const running = frame.commands.get(params.commandId);
      if (!running || running.stopping) return { cancelled: false };
      emit(frame.key, { type: 'command', commandId: params.commandId, event: 'cancelled' });
      stopCommand(running);
      return { cancelled: true };
    },
    // The renderer names the session's folder and title, which it reads from Swarm's own session record. Nothing of
    // the session opens until the person allows this plugin to open its files; one consent covers opening a file at a
    // line, opening a folder and showing either in the file manager.
    async openFile(frame, params) {
      if (!frame.sessionFiles) throw new Error('ACTION_NOT_DECLARED');
      const keys = Object.keys(params).sort().join(',');
      if (keys !== 'folder,line,path,reveal,sessionId,title' || typeof params.reveal !== 'boolean'
        || !(params.line === null || (Number.isSafeInteger(params.line) && params.line > 0))
        || typeof params.sessionId !== 'string' || !SESSION_ID.test(params.sessionId)
        || typeof params.title !== 'string' || !params.title || params.title.length > MAX_TITLE
        || /\p{Cc}/u.test(params.title)) throw new Error('SCHEMA_ERROR');
      const pending = { deleted: false };
      if (!pendingOpens.has(params.sessionId)) pendingOpens.set(params.sessionId, new Set());
      pendingOpens.get(params.sessionId).add(pending);
      try {
        return await openSessionFile(frame, params, pending);
      } finally {
        const waiting = pendingOpens.get(params.sessionId);
        waiting.delete(pending);
        if (waiting.size === 0) pendingOpens.delete(params.sessionId);
      }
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

  function register(name, handler, channel = CHANNEL + name) {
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
    for (const name of ['sessionFiles', 'commands']) {
      if (grants[name] !== undefined && typeof grants[name] !== 'boolean') throw new Error('Invalid application desktop grant');
    }
    forget(frameKey);
    if (frames.size >= MAX_FRAMES) throw new Error('TOO_MANY_FRAMES');
    frames.set(frameKey, {
      key: frameKey, pluginId, links, sessionFiles: grants.sessionFiles === true,
      commands: grants.commands === true ? new Map() : null,
    });
    return true;
  });
  register('request', async (frameKey, request) => {
    const frame = frames.get(frameKey);
    if (!frame) throw new Error('FRAME_NOT_ATTACHED');
    if (!request || typeof request !== 'object' || !Object.hasOwn(actions, request.action)
      || !request.params || typeof request.params !== 'object' || Array.isArray(request.params)) throw new Error('SCHEMA_ERROR');
    return actions[request.action](frame, request.params);
  });
  register('detach', frameKey => forget(frameKey));
  // The renderer reports a session Swarm deleted; no plugin keeps a consent for it, and its waiting opens end.
  register('forget-session', sessionId => {
    if (typeof sessionId !== 'string' || !SESSION_ID.test(sessionId)) throw new Error('Invalid session');
    for (const pending of pendingOpens.get(sessionId) ?? []) pending.deleted = true;
    sessionConsent.forgetSession(sessionId);
    return true;
  });
  // A link to a session's file the person clicked in Swarm's own chat: no plugin asks, so no consent is asked or kept.
  register('chat-file', params => openChatFile({ shell, app }, params), CHAT_FILE_CHANNEL);

  return {
    /** A frame's commands stop when the frame leaves, when the main window navigates and when its renderer exits. */
    closeAll() { for (const key of [...frames.keys()]) forget(key); },
    dispose() {
      for (const key of [...frames.keys()]) forget(key);
      for (const channel of handlers.splice(0)) ipcMain.removeHandler(channel);
    },
  };
}

module.exports = {
  createApplicationDesktop, commandEnvironment, createLinkTrust, createSessionConsent, editorUrl, externalUrl,
  insideFolder, linkPatterns, shellCommand,
};
