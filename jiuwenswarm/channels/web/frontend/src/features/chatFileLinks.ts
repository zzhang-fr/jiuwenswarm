import { sessionFolderOf } from '../applicationPlugins/pluginDesktop';
import { isWindowsDrivePath } from '../utils/windowsPath';

/**
 * Links in Swarm's own chat to a file of the session's folder, opened in the person's code editor by the desktop app.
 *
 * A Markdown link whose target is a path names a file: relative to the session's folder (`src/calc.py`,
 * `./README.md`) or absolute inside it, a Windows path with its drive (`C:\src\calc.py`) too, with an optional line
 * as `path:12` (`path:12:4` keeps the line) or as `path#L12` (`#L12C4` and `#L12-L20` keep the first line). The
 * folder is the session's own, read from Swarm's session record; the desktop app opens only a path inside it, links
 * resolved. The person's click is the request, so nothing more is asked. A link with a scheme, a query or a fragment
 * of another form is not a file of the session and opens in a new window as a link of the chat does without this
 * handler.
 */
export interface ChatFileLink {
  path: string;
  line: number | null;
}

const MAX_PATH = 4096;
const LINE_FRAGMENT = /#L([1-9]\d{0,8})(?:C\d+)?(?:-L?\d+(?:C\d+)?)?$/;
const LINE_SUFFIX = /:([1-9]\d{0,8})(?::\d+)?$/;

/** The file a chat link names, or null when the link is not a path. */
export function parseChatFileLink(href: string): ChatFileLink | null {
  let value: string;
  try {
    value = decodeURIComponent(href);
  } catch {
    return null;
  }
  const match = LINE_FRAGMENT.exec(value) ?? LINE_SUFFIX.exec(value);
  const line = match ? Number(match[1]) : null;
  if (match) value = value.slice(0, match.index);
  // A drive's colon is part of the path; any other colon marks a scheme.
  const rest = isWindowsDrivePath(value) ? value.slice(2) : value;
  if (!value || value.length > MAX_PATH || /[:?#\0]/.test(rest) || value.startsWith('//')) return null;
  return { path: value, line };
}

export interface ChatFileLinkDeps {
  /** The desktop app's `jiuwenDesktop.openChatFile`. */
  openChatFile: (folder: string, path: string, line: number | null) => Promise<unknown>;
  /** The session the chat shows. */
  activeSessionId: () => string | null | undefined;
  /** A session's `session.get_metadata` record. */
  sessionMetadata: (sessionId: string) => Promise<unknown>;
  /** Opens any other link in a new window. */
  openOther: (href: string) => void;
  /** Tells the person why the file did not open, by the desktop app's or the record's error code. */
  failed: (code: string) => void;
}

/** The error code of a failed open: the desktop app's code after Electron's "Error invoking remote method" text. */
export function chatFileErrorCode(error: unknown): string {
  const text = String(error instanceof Error ? error.message : error);
  return /([A-Z][A-Z_]{2,})\s*$/.exec(text)?.[1] ?? 'OPEN_FAILED';
}

/** The chat's link handler: a file of the session opens in the code editor; any other link opens in a new window. */
export function chatFileLinkHandler(deps: ChatFileLinkDeps): (href: string) => boolean {
  return (href) => {
    const link = parseChatFileLink(href);
    const sessionId = deps.activeSessionId();
    if (!link || !sessionId) {
      // A Windows path is never a web address, so with no session it opens nothing.
      if (link && isWindowsDrivePath(link.path)) deps.failed('NO_SESSION_FOLDER');
      else deps.openOther(href);
      return true;
    }
    void (async () => {
      const folder = sessionFolderOf(await deps.sessionMetadata(sessionId));
      if (!folder) throw new Error('NO_SESSION_FOLDER');
      await deps.openChatFile(folder, link.path, link.line);
    })().catch((error) => deps.failed(chatFileErrorCode(error)));
    return true;
  };
}
