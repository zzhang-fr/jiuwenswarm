import { useEffect, useRef, type ComponentType, type RefObject } from 'react';

import type {
  ApplicationPluginContribution,
  ApplicationPluginSettingsProps,
  ApplicationPluginTaskInputActionProps,
  ApplicationPluginTaskRuntimeProps,
} from './types';
import { createPluginPagesRelay } from './pluginPages';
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
      target: () => element.contentWindow,
      post: (message) => element.contentWindow?.postMessage(message, '*'),
    }, contribution.plugin_id, origins.split('\n'), frameKey);
    const onMessage = (event: MessageEvent) => relay.onMessage(event);
    const changed = () => relay.frameChanged();
    const observer = new ResizeObserver(changed);
    observer.observe(element);
    if (element.parentElement) observer.observe(element.parentElement);
    window.addEventListener('message', onMessage);
    window.addEventListener('resize', changed);
    const offLayout = window.jiuwenDesktop?.onLayoutInvalidated?.(changed);
    return () => {
      window.removeEventListener('message', onMessage);
      window.removeEventListener('resize', changed);
      observer.disconnect();
      offLayout?.();
      relay.dispose();
    };
  }, [frame, contribution.plugin_id, contribution.id, origins]);
}

function ApplicationPluginFrame({ contribution }: { contribution: ApplicationPluginContribution }) {
  const frame = useRef<HTMLIFrameElement>(null);
  usePluginPages(frame, contribution);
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
