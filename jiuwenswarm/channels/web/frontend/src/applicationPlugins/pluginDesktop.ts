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
}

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
}

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);
const keysOf = (value: Record<string, unknown>) => Object.keys(value).sort().join(',');

interface ActionRule {
  /** Whether the manifest's grants allow the action. */
  granted: (grants: PluginDesktopGrants) => boolean;
  /** Whether the request's params have exactly the expected fields. */
  params: (params: Record<string, unknown>) => boolean;
  /** Whether the person's own input must have started the request. */
  personal: boolean;
}

const ACTIONS: Record<string, ActionRule> = {
  // Hands an https address to the system browser once the person confirms it in the desktop's own dialog.
  openExternal: {
    granted: grants => Boolean(grants.externalLinks?.length),
    params: p => keysOf(p) === 'url' && typeof p.url === 'string' && p.url.length <= 4096 && /^https:\/\//i.test(p.url),
    personal: false,
  },
};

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
      attached.then(() => api.request(frameKey, { action: request.action, params: request.params })).then(
        value => message({ type: 'result', id: request.id, ok: true, value }),
        error => fail(request.id, String(error instanceof Error ? error.message : error).replace(/^.*Error: /, '').slice(0, 80)),
      );
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      void attached.finally(() => api.detach(frameKey)).catch(() => {});
    },
  };
}
