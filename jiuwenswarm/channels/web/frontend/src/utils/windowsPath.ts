/**
 * A Windows absolute path that starts with a drive: `C:\src\a.py` or `C:/src/a.py`. Markdown writes a backslash of a
 * link target as `%5C`, so that form counts too. Its `C:` is a drive, not a URI scheme.
 */
const WINDOWS_DRIVE_PATH = /^[A-Za-z]:(?:[\\/]|%5C)/i;

export function isWindowsDrivePath(value: string): boolean {
  return WINDOWS_DRIVE_PATH.test(value);
}
