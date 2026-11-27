// A small history router: path routes (menu.ts ROUTES) plus query parameters for view
// state (window, anchor, source, filters). The admin's `?subject=` is carried over on every
// in-app navigation, so the subject switcher survives reloads and shared links.

import { useSyncExternalStore, type AnchorHTMLAttributes, type MouseEvent, type ReactNode } from 'react';

const listeners = new Set<() => void>();
function subscribe(listener: () => void) {
  listeners.add(listener);
  window.addEventListener('popstate', listener);
  return () => { listeners.delete(listener); window.removeEventListener('popstate', listener); };
}
function snapshot() {
  return window.location.pathname + window.location.search;
}

export function useLocation(): { pathname: string; search: URLSearchParams; href: string } {
  const href = useSyncExternalStore(subscribe, snapshot);
  const url = new URL(href, window.location.origin);
  return { pathname: url.pathname, search: url.searchParams, href };
}

/** `to` plus the current `?subject=` unless `to` names its own subject. */
export function withSubject(to: string): string {
  const url = new URL(to, window.location.origin);
  const subject = new URLSearchParams(window.location.search).get('subject');
  if (subject && !url.searchParams.has('subject')) url.searchParams.set('subject', subject);
  return url.pathname + url.search;
}

export function navigate(to: string, { replace = false, keepSubject = true } = {}) {
  const target = keepSubject ? withSubject(to) : to;
  if (target === snapshot()) return;
  if (replace) window.history.replaceState(null, '', target);
  else window.history.pushState(null, '', target);
  for (const listener of listeners) listener();
  if (!replace) window.scrollTo({ top: 0 });
}

/** Update query parameters of the current URL (null removes one). */
export function setQuery(updates: Record<string, string | null>, { replace = false } = {}) {
  const url = new URL(window.location.href);
  for (const [key, value] of Object.entries(updates)) {
    if (value === null || value === '') url.searchParams.delete(key);
    else url.searchParams.set(key, value);
  }
  const target = url.pathname + url.search;
  if (target === snapshot()) return;
  if (replace) window.history.replaceState(null, '', target);
  else window.history.pushState(null, '', target);
  for (const listener of listeners) listener();
}

type LinkProps = Omit<AnchorHTMLAttributes<HTMLAnchorElement>, 'href'> & { to: string; children: ReactNode };

/** An anchor that navigates in-app on a plain left click (keeps ?subject=). */
export function Link({ to, children, onClick, ...rest }: LinkProps) {
  const href = withSubject(to);
  const handle = (event: MouseEvent<HTMLAnchorElement>) => {
    onClick?.(event);
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    navigate(href, { keepSubject: false });
  };
  return <a href={href} onClick={handle} {...rest}>{children}</a>;
}
