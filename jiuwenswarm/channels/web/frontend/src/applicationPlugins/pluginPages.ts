/**
 * Native pages beside an application plugin's frame, in the desktop app.
 *
 * The plugin page asks by postMessage, in the shape of the presentation window's protocol; the renderer that drew the
 * frame accepts a message only from that frame, maps a rectangle from the frame's coordinates into the window's,
 * clips it to the frame, and hands the request to the desktop app, which owns the pages. The plugin page receives
 * results and the pages' state by postMessage and nothing else. A plugin page posts `ready` first; the host answers
 * `ready` once it can take the frame's requests.
 */
export const PLUGIN_PAGES_PROTOCOL = 'workswarm.pages';
export const PLUGIN_PAGES_VERSION = 1;

export type PluginPageAction = 'open' | 'place' | 'show' | 'hide' | 'navigate' | 'capture' | 'close';
export interface PluginPageRect { x: number; y: number; width: number; height: number }
export interface PluginPageRequest {
  protocol: typeof PLUGIN_PAGES_PROTOCOL;
  version: 1;
  type: 'request';
  id: number;
  action: PluginPageAction;
  params: Record<string, unknown>;
}
export type PluginPageEvent =
  | { type: 'state'; pageId: string; url: string; title: string; loading: boolean; canGoBack: boolean; canGoForward: boolean }
  | { type: 'closed'; pageId: string; reason: string };

export interface PluginPagesNativeApi {
  attach: (frameKey: string, pluginId: string, origins: string[]) => Promise<boolean>;
  request: (frameKey: string, request: { action: PluginPageAction; params: Record<string, unknown> }) => Promise<unknown>;
  detach: (frameKey: string) => Promise<boolean>;
  onEvent: (callback: (payload: { frameKey: string; event: PluginPageEvent }) => void) => () => void;
}

const PAGE_ID = /^[A-Za-z0-9_.:-]{1,128}$/;
const MOVES = new Set(['back', 'forward', 'reload']);
const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);
const finite = (value: unknown, min: number, max: number): value is number =>
  typeof value === 'number' && Number.isFinite(value) && value >= min && value <= max;

/** A request from a plugin frame, checked field by field; null for anything else. */
export function parsePluginPageRequest(value: unknown): PluginPageRequest | null {
  if (!isRecord(value) || Object.keys(value).sort().join(',') !== 'action,id,params,protocol,type,version'
    || value.protocol !== PLUGIN_PAGES_PROTOCOL || value.version !== PLUGIN_PAGES_VERSION || value.type !== 'request'
    || !Number.isSafeInteger(value.id) || (value.id as number) < 1 || !isRecord(value.params)) return null;
  const p = value.params;
  if (typeof p.pageId !== 'string' || !PAGE_ID.test(p.pageId)) return null;
  const keys = Object.keys(p).sort().join(',');
  switch (value.action) {
    case 'open':
      if (keys !== 'pageId,url' || typeof p.url !== 'string' || p.url.length > 4096 || !/^https?:\/\//i.test(p.url)) return null;
      break;
    case 'place':
      if (keys !== 'height,pageId,width,x,y' || !finite(p.x, -100000, 100000) || !finite(p.y, -100000, 100000)
        || !finite(p.width, 0, 100000) || !finite(p.height, 0, 100000)) return null;
      break;
    case 'navigate':
      if (keys !== 'move,pageId' || typeof p.move !== 'string' || !MOVES.has(p.move)) return null;
      break;
    case 'show': case 'hide': case 'capture': case 'close':
      if (keys !== 'pageId') return null;
      break;
    default: return null;
  }
  return value as unknown as PluginPageRequest;
}

/** A rectangle in the frame's coordinates, in the window's, clipped to the frame's content box. */
export function frameRectToWindow(rect: PluginPageRect, frame: PluginPageRect): PluginPageRect {
  const left = Math.max(frame.x, frame.x + rect.x);
  const top = Math.max(frame.y, frame.y + rect.y);
  const right = Math.min(frame.x + frame.width, frame.x + rect.x + rect.width);
  const bottom = Math.min(frame.y + frame.height, frame.y + rect.y + rect.height);
  if (right <= left || bottom <= top) return { x: left, y: top, width: 0, height: 0 };
  return { x: left, y: top, width: right - left, height: bottom - top };
}

/** The overlap of two rectangles; null when they do not overlap. */
export function intersectRects(a: PluginPageRect, b: PluginPageRect): PluginPageRect | null {
  const left = Math.max(a.x, b.x);
  const top = Math.max(a.y, b.y);
  const right = Math.min(a.x + a.width, b.x + b.width);
  const bottom = Math.min(a.y + a.height, b.y + b.height);
  return right > left && bottom > top ? { x: left, y: top, width: right - left, height: bottom - top } : null;
}

export interface PluginPagesFrame {
  /** The frame's content box in the window's coordinates (CSS pixels). */
  box: () => PluginPageRect;
  /**
   * The part of the frame the person sees, in the window's coordinates: the frame box clipped by the viewport and
   * by every ancestor that clips its content; null when the frame is out of view. The whole box when absent.
   */
  visible?: () => PluginPageRect | null;
  /** The window inside the frame: the only source accepted and the only target posted to. */
  target: () => MessageEventSource | null;
  post: (message: unknown) => void;
}

/**
 * Relays one plugin frame's requests to the desktop app for as long as the frame is drawn. `frameChanged` places
 * every page again after the frame moved, scrolled, changed size or left or came back into view; a page is drawn
 * only over the part of the frame the person sees, and with no size while the frame is out of view. `dispose`
 * closes the frame's pages.
 */
export function createPluginPagesRelay(
  api: PluginPagesNativeApi, frame: PluginPagesFrame, pluginId: string, origins: string[], frameKey: string,
) {
  const placed = new Map<string, PluginPageRect>();
  // The window rectangle last sent for each page, so that a scroll that moves nothing sends nothing.
  const sent = new Map<string, string>();
  let disposed = false;
  let attached = api.attach(frameKey, pluginId, origins);
  let documents = 0;
  const reply = (id: number, ok: boolean, value?: unknown, code?: string) => frame.post({
    protocol: PLUGIN_PAGES_PROTOCOL, version: PLUGIN_PAGES_VERSION, type: 'result', id, ok,
    ...(ok ? { value } : { error: { code: code ?? 'FAILED', message: code ?? 'FAILED' } }),
  });
  const offEvent = api.onEvent(({ frameKey: key, event }) => {
    if (key !== frameKey || disposed) return;
    if (event.type === 'closed') { placed.delete(event.pageId); sent.delete(event.pageId); }
    frame.post({ protocol: PLUGIN_PAGES_PROTOCOL, version: PLUGIN_PAGES_VERSION, ...event });
  });
  const send = (action: PluginPageAction, params: Record<string, unknown>) =>
    attached.then(() => api.request(frameKey, { action, params }));
  /** A page's rectangle in the window: inside the frame and inside what the person sees of it; empty out of view. */
  const windowRect = (rect: PluginPageRect): PluginPageRect => {
    const box = frame.box();
    const inFrame = frameRectToWindow(rect, box);
    const seen = frame.visible ? frame.visible() : box;
    const shown = seen ? intersectRects(inFrame, seen) : null;
    return shown ?? { x: inFrame.x, y: inFrame.y, width: 0, height: 0 };
  };
  const place = (pageId: string, rect: PluginPageRect) => {
    const target = windowRect(rect);
    sent.set(pageId, JSON.stringify(target));
    return send('place', { pageId, rect: target });
  };

  async function handle(request: PluginPageRequest) {
    const { pageId } = request.params as { pageId: string };
    if (request.action === 'place') {
      const { x, y, width, height } = request.params as unknown as PluginPageRect;
      placed.set(pageId, { x, y, width, height });
      return place(pageId, { x, y, width, height });
    }
    const value = await send(request.action, request.params);
    if (request.action === 'close') { placed.delete(pageId); sent.delete(pageId); }
    return value;
  }

  return {
    onMessage(event: { source: MessageEventSource | null; data: unknown }) {
      if (disposed || event.source === null || event.source !== frame.target()) return;
      if (!isRecord(event.data) || event.data.protocol !== PLUGIN_PAGES_PROTOCOL) return;
      if (event.data.type === 'ready' && event.data.version === PLUGIN_PAGES_VERSION
        && Object.keys(event.data).sort().join(',') === 'protocol,type,version') {
        // The plugin page learns that the host offers native pages. A later `ready` comes from a new document in
        // the same frame: the pages of the document before it are closed.
        documents += 1;
        if (documents > 1) {
          placed.clear();
          sent.clear();
          attached = attached.catch(() => false).then(() => api.attach(frameKey, pluginId, origins));
        }
        void attached.then(() => {
          if (!disposed) frame.post({ protocol: PLUGIN_PAGES_PROTOCOL, version: PLUGIN_PAGES_VERSION, type: 'ready' });
        }, () => {});
        return;
      }
      const request = parsePluginPageRequest(event.data);
      if (!request) {
        if (event.data.type === 'request' && Number.isSafeInteger(event.data.id)) reply(event.data.id as number, false, undefined, 'SCHEMA_ERROR');
        return;
      }
      handle(request).then(
        value => reply(request.id, true, value),
        error => reply(request.id, false, undefined, String(error instanceof Error ? error.message : error).replace(/^.*Error: /, '').slice(0, 80)),
      );
    },
    frameChanged() {
      if (disposed) return;
      for (const [pageId, rect] of placed) {
        if (sent.get(pageId) === JSON.stringify(windowRect(rect))) continue;
        void place(pageId, rect).catch(() => {});
      }
    },
    dispose() {
      if (disposed) return;
      disposed = true;
      offEvent();
      void attached.finally(() => api.detach(frameKey)).catch(() => {});
    },
  };
}
