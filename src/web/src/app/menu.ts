// The one menu table and the route table (pure data; tested in tests/menu.test.mjs).
// The sidebar is built from MENU filtered by the caller's role (/api/me). Hiding items is
// cosmetic: the backend checks the role on every API route.

export type Role = 'reader' | 'user' | 'admin';
export const ROLE_RANK: Record<Role, number> = { reader: 1, user: 2, admin: 3 };

export function hasRole(role: Role | null | undefined, minimum: Role): boolean {
  return !!role && ROLE_RANK[role] >= ROLE_RANK[minimum];
}

export type Icon = 'overview' | 'labs' | 'documents' | 'clinical-stats' | 'activity' | 'sleep' | 'body' | 'profile'
  | 'intake' | 'data' | 'operations' | 'access' | 'device-sync';

export type MenuItem = {
  id: string;
  label: string;
  path: string;
  group: 'app' | 'admin';
  section: 'Clinical' | 'Wellbeing' | null;
  minRole: Role;
  icon: Icon;
  planned?: boolean;
};

export const MENU: MenuItem[] = [
  { id: 'overview', label: 'Overview', path: '/overview', group: 'app', section: null, minRole: 'reader', icon: 'overview' },
  { id: 'labs', label: 'Lab results', path: '/clinical/labs', group: 'app', section: 'Clinical', minRole: 'reader', icon: 'labs' },
  { id: 'documents', label: 'Documents', path: '/clinical/documents', group: 'app', section: 'Clinical', minRole: 'reader', icon: 'documents' },
  { id: 'intake', label: 'Intake', path: '/clinical/intake', group: 'app', section: 'Clinical', minRole: 'reader', icon: 'intake' },
  { id: 'clinical-stats', label: 'Clinical stats', path: '/clinical/stats', group: 'app', section: 'Clinical', minRole: 'reader', icon: 'clinical-stats' },
  { id: 'activity', label: 'Activity', path: '/wellbeing/activity', group: 'app', section: 'Wellbeing', minRole: 'reader', icon: 'activity' },
  { id: 'sleep', label: 'Sleep', path: '/wellbeing/sleep', group: 'app', section: 'Wellbeing', minRole: 'reader', icon: 'sleep' },
  { id: 'body', label: 'Body', path: '/wellbeing/body', group: 'app', section: 'Wellbeing', minRole: 'reader', icon: 'body' },
  { id: 'profile', label: 'Profile', path: '/profile', group: 'app', section: null, minRole: 'reader', icon: 'profile' },
  { id: 'data', label: 'Data', path: '/admin/data', group: 'admin', section: null, minRole: 'admin', icon: 'data' },
  { id: 'operations', label: 'Operations', path: '/admin/operations', group: 'admin', section: null, minRole: 'admin', icon: 'operations' },
  { id: 'access', label: 'Access', path: '/admin/access', group: 'admin', section: null, minRole: 'admin', icon: 'access' },
  { id: 'device-sync', label: 'Device sync', path: '/admin/device-sync', group: 'admin', section: null, minRole: 'admin', icon: 'device-sync' },
];

export const MENU_GROUP_LABELS = { app: 'APP USAGE', admin: 'ADMIN' } as const;

export function visibleMenu(role: Role | null | undefined): MenuItem[] {
  return MENU.filter(item => hasRole(role, item.minRole));
}

export type Page = 'overview' | 'labs' | 'lab' | 'documents' | 'document' | 'clinical-stats' | 'activity' | 'sleep'
  | 'body' | 'profile' | 'intake' | 'intake-detail' | 'data' | 'operations' | 'job' | 'access' | 'clinical-mapping'
  | 'device-sync';

type RouteDef = { pattern: string; page: Page; menu: string };

/** Path routes (web-app.md §2). `:name` matches one URL segment. */
export const ROUTES: RouteDef[] = [
  { pattern: '/', page: 'overview', menu: 'overview' },
  { pattern: '/overview', page: 'overview', menu: 'overview' },
  { pattern: '/clinical/labs', page: 'labs', menu: 'labs' },
  { pattern: '/clinical/labs/:metric', page: 'lab', menu: 'labs' },
  { pattern: '/clinical/documents', page: 'documents', menu: 'documents' },
  { pattern: '/clinical/documents/:id', page: 'document', menu: 'documents' },
  { pattern: '/clinical/stats', page: 'clinical-stats', menu: 'clinical-stats' },
  { pattern: '/clinical/stats/mapping', page: 'clinical-mapping', menu: 'clinical-stats' },
  { pattern: '/wellbeing/activity', page: 'activity', menu: 'activity' },
  { pattern: '/wellbeing/sleep', page: 'sleep', menu: 'sleep' },
  { pattern: '/wellbeing/body', page: 'body', menu: 'body' },
  { pattern: '/wellbeing/body/:tab', page: 'body', menu: 'body' },
  { pattern: '/profile', page: 'profile', menu: 'profile' },
  { pattern: '/clinical/intake', page: 'intake', menu: 'intake' },
  { pattern: '/clinical/intake/:id', page: 'intake-detail', menu: 'intake' },
  // Former Admin › Intake addresses (bookmarks).
  { pattern: '/admin/intake', page: 'intake', menu: 'intake' },
  { pattern: '/admin/intake/:id', page: 'intake-detail', menu: 'intake' },
  { pattern: '/admin/data', page: 'data', menu: 'data' },
  { pattern: '/admin/operations', page: 'operations', menu: 'operations' },
  { pattern: '/admin/operations/jobs/:id', page: 'job', menu: 'operations' },
  { pattern: '/admin/access', page: 'access', menu: 'access' },
  { pattern: '/admin/device-sync', page: 'device-sync', menu: 'device-sync' },
];

export type RouteMatch = { page: Page; params: Record<string, string>; item: MenuItem };

export function matchRoute(pathname: string): RouteMatch | null {
  const path = pathname.length > 1 ? pathname.replace(/\/+$/, '') : pathname;
  const segments = path.split('/');
  for (const route of ROUTES) {
    const parts = route.pattern.split('/');
    if (parts.length !== segments.length) continue;
    const params: Record<string, string> = {};
    let ok = true;
    for (let index = 0; index < parts.length; index += 1) {
      const part = parts[index];
      if (part.startsWith(':')) {
        if (!segments[index]) { ok = false; break; }
        try {
          params[part.slice(1)] = decodeURIComponent(segments[index]);
        } catch {
          ok = false;
          break;
        }
      } else if (part !== segments[index]) {
        ok = false;
        break;
      }
    }
    if (ok) return { page: route.page, params, item: MENU.find(item => item.id === route.menu)! };
  }
  return null;
}

/** The list route above a detail route (used when the admin switches subject). */
export function parentPath(pathname: string): string {
  const match = matchRoute(pathname);
  if (!match || !Object.keys(match.params).length || match.page === 'body') return pathname;
  return match.item.path;
}
