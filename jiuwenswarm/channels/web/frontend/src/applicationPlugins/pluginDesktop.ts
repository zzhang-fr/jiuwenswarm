/**
 * Desktop actions an application plugin's frame asks for, in the desktop app.
 *
 * The plugin page asks by postMessage, in the shape of the presentation window's protocol. The renderer that drew the
 * frame accepts a message only from that frame and only for an action the plugin's manifest declares. It hands the
 * request to the desktop app, which checks it again, asks the person in a dialog of its own where the action needs
 * it, and acts. The renderer's view of the person's input (transient user activation) authorizes nothing; an
 * action whose rule asks for it is refused without it, to keep a page from asking unprompted. The plugin page receives
 * results by postMessage and nothing else. A plugin page posts `ready` first; the host answers `ready` with the
 * actions it takes from this frame.
 */
export const PLUGIN_DESKTOP_PROTOCOL = 'workswarm.desktop';
export const PLUGIN_DESKTOP_VERSION = 1;

/** What the plugin's manifest grants, as the renderer passes it to the desktop app. */
export interface PluginDesktopGrants {
  externalLinks?: string[];
  sessionFiles?: boolean;
  commands?: boolean;
}

/** What the desktop app reports about a command it runs for the frame. */
export type PluginDesktopEvent =
  | { type: 'command'; commandId: string; event: 'started'; command: string }
  | { type: 'command'; commandId: string; event: 'output'; stream: 'stdout' | 'stderr'; chunk: string }
  | { type: 'command'; commandId: string; event: 'exited'; exitCode: number | null; signal: string | null }
  | { type: 'command'; commandId: string; event: 'cancelled' }
  | { type: 'command'; commandId: string; event: 'error'; message: string };

export interface PluginDesktopRequest {
  protocol: typeof PLUGIN_DESKTOP_PROTOCOL;
  version: 1;
  type: 'request';
  id: number;
  action: string;
  params: Record<string, unknown>;
}

export interface PluginDesktopNativeApi {
  attach: (frameKey: string, pluginId: string, grants: PluginDesktopGrants) => Promise<boolean>;
  request: (frameKey: string, request: { action: string; params: Record<string, unknown> }) => Promise<unknown>;
  detach: (frameKey: string) => Promise<boolean>;
  /** Forgets every plugin's consent to open the files of a session Swarm deleted. */
  forgetSession?: (sessionId: string) => Promise<boolean>;
  onEvent?: (callback: (payload: { frameKey: string; event: PluginDesktopEvent }) => void) => () => void;
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);
const keysOf = (value: Record<string, unknown>) => Object.keys(value).sort().join(',');
const SESSION_ID = /^[A-Za-z0-9_.:-]{1,200}$/;
const MAX_TITLE = 200;

// How many times Swarm reported each session deleted while this page runs (`forgetDeletedSessions`). The desktop app
// ends only the opens it already holds when a session is deleted; an open whose lookup of the session's record a
// deletion overtook is refused here, before it reaches the desktop app.
const sessionDeletions = new Map<string, number>();
const deletionsOf = (sessionId: string) => sessionDeletions.get(sessionId) ?? 0;

interface ActionRule {
  /** Whether the manifest's grants allow the action. */
  granted: (grants: PluginDesktopGrants) => boolean;
  /** Whether the request's params have exactly the expected fields. */
  params: (params: Record<string, unknown>) => boolean;
  /** Whether the person's own input must have started the request. */
  personal: boolean;
  /** The params the desktop app receives, made from the frame's; the frame's own params when absent. */
  prepare?: (params: Record<string, unknown>, frame: PluginDesktopFrame) => Promise<Record<string, unknown>>;
}

const ACTIONS: Record<string, ActionRule> = {
  // Hands an https address to the system browser once the person confirms it in the desktop's own dialog.
  openExternal: {
    granted: grants => Boolean(grants.externalLinks?.length),
    params: p => keysOf(p) === 'url' && typeof p.url === 'string' && p.url.length <= 4096 && /^https:\/\//i.test(p.url),
    personal: false,
  },
  // Opens a file of a session's folder in the person's code editor at a line, or shows it in the file manager; a
  // folder opens in the editor too. The plugin names the session. The folder and the title are the session's own,
  // read from Swarm's session record (`sessionFolderOf`, `sessionTitleOf`), never ones the plugin names. The desktop
  // app opens nothing of a session until the person allows this plugin, once for that session and folder, in a
  // dialog that names the plugin, the session's title and its folder.
  openFile: {
    granted: grants => grants.sessionFiles === true,
    params: p => keysOf(p) === 'line,path,reveal,sessionId'
      && typeof p.sessionId === 'string' && SESSION_ID.test(p.sessionId)
      && typeof p.path === 'string' && p.path.length > 0 && p.path.length <= 4096
      && (p.line === null || (Number.isSafeInteger(p.line) && (p.line as number) > 0)) && typeof p.reveal === 'boolean',
    personal: true,
    async prepare(p, frame) {
      const sessionId = p.sessionId as string;
      const deletions = deletionsOf(sessionId);
      const metadata = frame.sessionMetadata ? await frame.sessionMetadata(sessionId) : null;
      // From here to the desktop app's request only promise callbacks run, so no deletion event comes between.
      if (deletionsOf(sessionId) !== deletions) throw new Error('SESSION_DELETED');
      const folder = sessionFolderOf(metadata);
      if (!folder) throw new Error('NO_SESSION_FOLDER');
      return { sessionId, title: sessionTitleOf(metadata, sessionId), folder, path: p.path, line: p.line, reveal: p.reveal };
    },
  },
  // Asks the person for a folder through the system dialog; commands run only in a folder chosen this way.
  chooseFolder: {
    granted: grants => grants.commands === true,
    params: p => keysOf(p) === '',
    personal: true,
  },
  // Runs a command the person typed, in a folder the person chose; its output and exit come as `command` messages.
  runCommand: {
    granted: grants => grants.commands === true,
    params: p => keysOf(p) === 'command,folder' && typeof p.folder === 'string' && p.folder.length > 0
      && p.folder.length <= 4096 && typeof p.command === 'string' && p.command.trim().length > 0 && p.command.length <= 8192,
    personal: true,
  },
  cancelCommand: {
    granted: grants => grants.commands === true,
    params: p => keysOf(p) === 'commandId' && typeof p.commandId === 'string' && /^[A-Za-z0-9-]{1,64}$/.test(p.commandId),
    personal: false,
  },
};

/**
 * The folder a session's files are in, from its `session.get_metadata` record: the session's own worktree of its
 * project (`worktree_dir`) when it works in one, else the project (`project_dir`); null when it has neither. A
 * session whose worktree Swarm reports invalid (`worktree_invalid`) has its files in neither place, so it throws
 * `WORKTREE_INVALID` instead of falling back to the project.
 */
export function sessionFolderOf(metadata: unknown): string | null {
  if (!isRecord(metadata)) return null;
  if (metadata.worktree_invalid === true) throw new Error('WORKTREE_INVALID');
  for (const key of ['worktree_dir', 'project_dir']) {
    const value = metadata[key];
    if (typeof value === 'string' && value.trim()) return value.trim();
  }
  return null;
}

/**
 * The title the person knows a session by, from its `session.get_metadata` record, on one line and at most 200
 * characters; the session ID when the record has none.
 */
export function sessionTitleOf(metadata: unknown, sessionId: string): string {
  const title = isRecord(metadata) && typeof metadata.title === 'string'
    ? metadata.title.replace(/[\s\p{Cc}]+/gu, ' ').trim() : '';
  return (title || sessionId).slice(0, MAX_TITLE);
}

/**
 * Forgets in the desktop app every plugin's consent to open the files of a session Swarm deleted, and refuses the
 * opens of it still reading its record: Swarm announces each deleted session with a `session.deleted` event. Returns
 * the function that stops listening.
 */
export function forgetDeletedSessions(
  on: (event: string, handler: (event: { payload: Record<string, unknown> }) => void) => () => void,
  api: PluginDesktopNativeApi | undefined,
): () => void {
  const forgetSession = api?.forgetSession;
  if (!forgetSession) return () => {};
  return on('session.deleted', ({ payload }) => {
    const sessionId = isRecord(payload) ? payload.session_id : undefined;
    if (typeof sessionId !== 'string' || !SESSION_ID.test(sessionId)) return;
    sessionDeletions.set(sessionId, deletionsOf(sessionId) + 1);
    void forgetSession(sessionId).catch(() => {});
  });
}

/** The actions the grants allow, in a stable order. */
export function grantedActions(grants: PluginDesktopGrants): string[] {
  return Object.keys(ACTIONS).filter(action => ACTIONS[action].granted(grants)).sort();
}

/** A request from a plugin frame for one of the granted actions, checked field by field; null for anything else. */
export function parsePluginDesktopRequest(value: unknown, actions: string[]): PluginDesktopRequest | null {
  if (!isRecord(value) || keysOf(value) !== 'action,id,params,protocol,type,version'
    || value.protocol !== PLUGIN_DESKTOP_PROTOCOL || value.version !== PLUGIN_DESKTOP_VERSION || value.type !== 'request'
    || !Number.isSafeInteger(value.id) || (value.id as number) < 1 || !isRecord(value.params)
    || typeof value.action !== 'string' || !actions.includes(value.action)) return null;
  return ACTIONS[value.action].params(value.params) ? value as unknown as PluginDesktopRequest : null;
}

export interface PluginDesktopFrame {
  /** The window inside the frame: the only source accepted and the only target posted to. */
  target: () => MessageEventSource | null;
  post: (message: unknown) => void;
  /** Whether the person's input is active now (navigator.userActivation.isActive). */
  activated: () => boolean;
  /** A session's `session.get_metadata` record, from Swarm's own store: its folder and its title. */
  sessionMetadata?: (sessionId: string) => Promise<unknown>;
}

/** Relays one plugin frame's desktop requests for as long as the frame is drawn; `dispose` forgets the frame. */
export function createPluginDesktopRelay(
  api: PluginDesktopNativeApi, frame: PluginDesktopFrame, pluginId: string, grants: PluginDesktopGrants, frameKey: string,
) {
  const actions = grantedActions(grants);
  let disposed = false;
  let attached = api.attach(frameKey, pluginId, grants);
  const message = (body: Record<string, unknown>) => frame.post({ protocol: PLUGIN_DESKTOP_PROTOCOL, version: PLUGIN_DESKTOP_VERSION, ...body });
  const fail = (id: number, code: string) => message({ type: 'result', id, ok: false, error: { code, message: code } });
  const offEvent = api.onEvent?.(({ frameKey: key, event }) => {
    if (key === frameKey && !disposed) message({ ...event });
  });

  return {
    onMessage(event: { source: MessageEventSource | null; data: unknown }) {
      if (disposed || event.source === null || event.source !== frame.target()) return;
      if (!isRecord(event.data) || event.data.protocol !== PLUGIN_DESKTOP_PROTOCOL) return;
      if (event.data.type === 'ready' && event.data.version === PLUGIN_DESKTOP_VERSION
        && keysOf(event.data) === 'protocol,type,version') {
        // A later `ready` comes from a new document in the same frame: the frame is attached again.
        attached = attached.catch(() => false).then(() => api.attach(frameKey, pluginId, grants));
        void attached.then(() => { if (!disposed) message({ type: 'ready', actions }); }, () => {});
        return;
      }
      const request = parsePluginDesktopRequest(event.data, actions);
      if (!request) {
        if (event.data.type === 'request' && Number.isSafeInteger(event.data.id)) fail(event.data.id as number, 'SCHEMA_ERROR');
        return;
      }
      if (ACTIONS[request.action].personal && !frame.activated()) {
        fail(request.id, 'NO_USER_ACTIVATION');
        return;
      }
      const rule = ACTIONS[request.action];
      attached
        .then(() => (rule.prepare ? rule.prepare(request.params, frame) : request.params))
        .then(params => api.request(frameKey, { action: request.action, params }))
        .then(
        value => message({ type: 'result', id: request.id, ok: true, value }),
        error => fail(request.id, String(error instanceof Error ? error.message : error).replace(/^.*Error: /, '').slice(0, 80)),
      );
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      offEvent?.();
      void attached.finally(() => api.detach(frameKey)).catch(() => {});
    },
  };
}
