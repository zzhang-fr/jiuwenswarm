import { useEffect, useRef, type ComponentType, type RefObject } from 'react';

import type {
  ApplicationPluginContribution,
  ApplicationPluginSettingsProps,
  ApplicationPluginTaskInputActionProps,
  ApplicationPluginTaskRuntimeProps,
} from './types';
import { createPluginPagesRelay, intersectRects, type PluginPageRect } from './pluginPages';
import { createPluginDesktopRelay, type PluginDesktopGrants } from './pluginDesktop';
import { webRequest } from '../services/webClient';
import './applicationPlugins.css';

type BundledPluginModule = {
  applicationPluginBeforeChatSend?: (sessionId: string) => Promise<void>;
  applicationPluginId?: string;
  applicationPluginSettings?: ComponentType<ApplicationPluginSettingsProps>;
  applicationPluginTaskInputAction?: ComponentType<ApplicationPluginTaskInputActionProps>;
  applicationPluginTaskRuntime?: ComponentType<ApplicationPluginTaskRuntimeProps>;
  default?: ComponentType;
};

const bundledModules = import.meta.glob<BundledPluginModule>('../../../../../extensions/*/frontend/index.tsx', { eager: true });

export async function flushApplicationConversationHistory(sessionId: string): Promise<void> {
  await Promise.all(Object.values(bundledModules).map((module) =>
    module.applicationPluginBeforeChatSend?.(sessionId),
  ));
}

const bundledComponents = new Map<string, ComponentType>();
const bundledSettingsComponents = new Map<string, ComponentType<ApplicationPluginSettingsProps>>();
const bundledTaskInputActions: ComponentType<ApplicationPluginTaskInputActionProps>[] = [];
const bundledTaskRuntimes: ComponentType<ApplicationPluginTaskRuntimeProps>[] = [];
for (const module of Object.values(bundledModules)) {
  if (module.applicationPluginId && module.default) {
    bundledComponents.set(module.applicationPluginId, module.default);
  }
  if (module.applicationPluginId && module.applicationPluginSettings) {
    bundledSettingsComponents.set(module.applicationPluginId, module.applicationPluginSettings);
  }
  if (module.applicationPluginTaskInputAction) {
    bundledTaskInputActions.push(module.applicationPluginTaskInputAction);
  }
  if (module.applicationPluginTaskRuntime) {
    bundledTaskRuntimes.push(module.applicationPluginTaskRuntime);
  }
}

export function applicationPluginSettingsComponent(
  pluginId: string,
): ComponentType<ApplicationPluginSettingsProps> | undefined {
  return bundledSettingsComponents.get(pluginId);
}

export function ApplicationPluginTaskInputActions(props: ApplicationPluginTaskInputActionProps) {
  return bundledTaskInputActions.reduceRight(
    (fallback, Action) => <Action {...props} fallback={fallback} />,
    props.fallback,
  );
}

export function ApplicationPluginTaskRuntimes(props: ApplicationPluginTaskRuntimeProps) {
  return bundledTaskRuntimes.map((Runtime, index) => (
    <Runtime key={`application-plugin-task-runtime-${index}`} {...props} />
  ));
}

function iframePermissions(permissions: string[] = []): string {
  const supported = new Set(permissions);
  return [supported.has('camera') ? 'camera' : '', supported.has('microphone') ? 'microphone' : '', supported.has('display_capture') ? 'display-capture' : '']
    .filter(Boolean)
    .join('; ');
}

/** The part of an element the person sees: clipped by the viewport and by each ancestor that clips; null when none. */
function visibleRect(element: HTMLElement): PluginPageRect | null {
  const box = element.getBoundingClientRect();
  let seen: PluginPageRect | null = { x: box.left + element.clientLeft, y: box.top + element.clientTop,
    width: element.clientWidth, height: element.clientHeight };
  seen = intersectRects(seen, { x: 0, y: 0, width: window.innerWidth, height: window.innerHeight });
  for (let parent = element.parentElement; seen && parent; parent = parent.parentElement) {
    const style = window.getComputedStyle(parent);
    if (style.display === 'none' || style.visibility === 'hidden') return null;
    if (style.overflowX === 'visible' && style.overflowY === 'visible') continue;
    const clip = parent.getBoundingClientRect();
    seen = intersectRects(seen, { x: clip.left + parent.clientLeft, y: clip.top + parent.clientTop,
      width: parent.clientWidth, height: parent.clientHeight });
  }
  return seen;
}

/** In the desktop app, relays the frame's native page requests while the frame is drawn (pluginPages.ts). */
function usePluginPages(frame: RefObject<HTMLIFrameElement | null>, contribution: ApplicationPluginContribution) {
  const origins = (contribution.desktop_pages ?? []).join('\n');
  useEffect(() => {
    const api = window.jiuwenDesktop?.pages;
    const element = frame.current;
    if (!api || !element || !origins) return undefined;
    const frameKey = `${contribution.plugin_id}:${contribution.id}:${Math.random().toString(36).slice(2, 10)}`;
    const relay = createPluginPagesRelay(api, {
      box: () => {
        const rect = element.getBoundingClientRect();
        return { x: rect.left + element.clientLeft, y: rect.top + element.clientTop,
          width: element.clientWidth, height: element.clientHeight };
      },
      visible: () => visibleRect(element),
      target: () => element.contentWindow,
      post: (message) => element.contentWindow?.postMessage(message, '*'),
    }, contribution.plugin_id, origins.split('\n'), frameKey);
    const onMessage = (event: MessageEvent) => relay.onMessage(event);
    const changed = () => relay.frameChanged();
    const observer = new ResizeObserver(changed);
    observer.observe(element);
    if (element.parentElement) observer.observe(element.parentElement);
    // A scroll of any ancestor moves the frame without resizing it; scroll events do not bubble, so listen in the
    // capture phase. The observer reports the frame leaving or coming back into view.
    const visibility = new IntersectionObserver(changed, { threshold: [0, 1] });
    visibility.observe(element);
    window.addEventListener('message', onMessage);
    window.addEventListener('resize', changed);
    window.addEventListener('scroll', changed, { capture: true, passive: true });
    const offLayout = window.jiuwenDesktop?.onLayoutInvalidated?.(changed);
    return () => {
      window.removeEventListener('message', onMessage);
      window.removeEventListener('resize', changed);
      window.removeEventListener('scroll', changed, { capture: true });
      visibility.disconnect();
      observer.disconnect();
      offLayout?.();
      relay.dispose();
    };
  }, [frame, contribution.plugin_id, contribution.id, origins]);
}

/** In the desktop app, relays the frame's desktop action requests while the frame is drawn (pluginDesktop.ts). */
function usePluginDesktop(frame: RefObject<HTMLIFrameElement | null>, contribution: ApplicationPluginContribution) {
  const grantsKey = JSON.stringify({
    externalLinks: contribution.external_links ?? [],
    sessionFiles: contribution.session_files === true,
    commands: contribution.commands === true,
  });
  useEffect(() => {
    const api = window.jiuwenDesktop?.pluginDesktop;
    const element = frame.current;
    const parsed = JSON.parse(grantsKey) as Required<PluginDesktopGrants>;
    const grants: PluginDesktopGrants = {};
    if (parsed.externalLinks.length) grants.externalLinks = parsed.externalLinks;
    if (parsed.sessionFiles) grants.sessionFiles = true;
    if (parsed.commands) grants.commands = true;
    if (!api || !element || !Object.keys(grants).length) return undefined;
    const frameKey = `${contribution.plugin_id}:${contribution.id}:${Math.random().toString(36).slice(2, 10)}`;
    const relay = createPluginDesktopRelay(api, {
      target: () => element.contentWindow,
      post: (message) => element.contentWindow?.postMessage(message, '*'),
      activated: () => navigator.userActivation?.isActive === true,
      // The outlet draws a plugin page as a section of its own, shown for no session, so it binds no session and
      // the relay refuses `openFile` (SESSION_NOT_BOUND). A host view that shows a frame for a session passes it
      // as `session`.
      sessionFolder: async (sessionId) => {
        const meta = await webRequest<{ project_dir?: unknown }>('session.get_metadata', { session_id: sessionId });
        return typeof meta?.project_dir === 'string' && meta.project_dir.trim() ? meta.project_dir.trim() : null;
      },
    }, contribution.plugin_id, grants, frameKey);
    const onMessage = (event: MessageEvent) => relay.onMessage(event);
    window.addEventListener('message', onMessage);
    return () => {
      window.removeEventListener('message', onMessage);
      relay.dispose();
    };
  }, [frame, contribution.plugin_id, contribution.id, grantsKey]);
}

function ApplicationPluginFrame({ contribution }: { contribution: ApplicationPluginContribution }) {
  const frame = useRef<HTMLIFrameElement>(null);
  usePluginPages(frame, contribution);
  usePluginDesktop(frame, contribution);
  return (
    <iframe
      ref={frame}
      className="application-plugin-frame"
      src={contribution.entry_url}
      title={contribution.title}
      allow={iframePermissions(contribution.permissions)}
    />
  );
}

export function ApplicationPluginOutlet({ contribution }: { contribution: ApplicationPluginContribution }) {
  if (contribution.render_mode === 'none') return null;
  if (contribution.render_mode === 'iframe') {
    if (!contribution.entry_url) return null;
    return <ApplicationPluginFrame contribution={contribution} />;
  }

  const Component = bundledComponents.get(contribution.plugin_id);
  return Component ? <Component /> : null;
}
