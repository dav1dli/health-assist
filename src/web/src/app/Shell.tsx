// Layout: sidebar built from the menu table (filtered by role), top bar with breadcrumbs and
// the admin subject switcher (kept in `?subject=`), schema notice, and the routed page.

import { lazy, Suspense, useEffect, useRef, useState, type ComponentType } from 'react';
import {
  Activity, BarChart3, ClipboardList, Database, FileText, FlaskConical, HeartPulse, LayoutDashboard, Menu, Moon,
  ServerCog, ShieldCheck, Smartphone, UserRound, X,
} from 'lucide-react';
import { ErrorBoundary } from '../components/ErrorBoundary.tsx';
import { Empty, Loading, Notice } from '../components/States.tsx';
import { useSession } from './context.ts';
import { MENU_GROUP_LABELS, hasRole, matchRoute, parentPath, visibleMenu, type Icon, type MenuItem, type Page } from './menu.ts';
import { Link, navigate, useLocation } from './router.tsx';

const ICONS: Record<Icon, ComponentType<{ size?: number; 'aria-hidden'?: boolean }>> = {
  overview: LayoutDashboard, labs: FlaskConical, documents: FileText, 'clinical-stats': BarChart3, activity: Activity,
  sleep: Moon, body: HeartPulse, profile: UserRound, intake: ClipboardList, data: Database, operations: ServerCog,
  access: ShieldCheck, 'device-sync': Smartphone,
};

const PAGES: Record<Page, ComponentType<{ params: Record<string, string> }>> = {
  overview: lazy(() => import('../features/overview/Overview.tsx')),
  labs: lazy(() => import('../features/clinical/labs/Labs.tsx')),
  lab: lazy(() => import('../features/clinical/labs/Labs.tsx')),
  documents: lazy(() => import('../features/clinical/documents/Documents.tsx')),
  document: lazy(() => import('../features/clinical/documents/DocumentDetail.tsx')),
  'clinical-stats': lazy(() => import('../features/clinical/stats/ClinicalStats.tsx')),
  'clinical-mapping': lazy(() => import('../features/clinical/stats/Mapping.tsx')),
  activity: lazy(() => import('../features/wellbeing/activity/Activity.tsx')),
  sleep: lazy(() => import('../features/wellbeing/sleep/Sleep.tsx')),
  body: lazy(() => import('../features/wellbeing/body/Body.tsx')),
  profile: lazy(() => import('../features/profile/Profile.tsx')),
  intake: lazy(() => import('../features/clinical/intake/Intake.tsx')),
  'intake-detail': lazy(() => import('../features/clinical/intake/IntakeDetail.tsx')),
  data: lazy(() => import('../features/admin/data/Data.tsx')),
  operations: lazy(() => import('../features/admin/operations/Operations.tsx')),
  job: lazy(() => import('../features/admin/operations/JobDetail.tsx')),
  access: lazy(() => import('../features/admin/access/Access.tsx')),
  'device-sync': lazy(() => import('../features/admin/devicesync/DeviceSync.tsx')),
};

function NavItem({ item, active, onNavigate }: { item: MenuItem; active: boolean; onNavigate: () => void }) {
  const IconComponent = ICONS[item.icon];
  return <Link to={item.path} className={`nav-item${item.section ? ' nested' : ''}${active ? ' active' : ''}`}
    aria-current={active ? 'page' : undefined} onClick={onNavigate} data-menu={item.id}>
    <IconComponent size={17} aria-hidden/><span>{item.label}</span>{item.planned && <b>planned</b>}
  </Link>;
}

function Sidebar({ activeId, open, onClose }: { activeId: string | null; open: boolean; onClose: () => void }) {
  const session = useSession();
  const items = visibleMenu(session.role);
  const panel = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!open) return;
    panel.current?.querySelector<HTMLElement>('a')?.focus();
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open, onClose]);
  const groups = (['app', 'admin'] as const).map(group => ({ group, items: items.filter(item => item.group === group) }))
    .filter(entry => entry.items.length);
  return <>
    <nav ref={panel} id="sidebar" className={`sidebar${open ? ' open' : ''}`} aria-label="Main menu">
      <div className="brand"><span className="brand-mark" aria-hidden>H</span><div><strong>Health Assist</strong><small>Household health record</small></div>
        <button type="button" className="icon-button sidebar-close" aria-label="Close menu" onClick={onClose}><X size={18} aria-hidden/></button></div>
      {groups.map(({ group, items: entries }) => <div className="nav-group" key={group} role="group" aria-labelledby={`nav-${group}`}>
        <div className="nav-label" id={`nav-${group}`}>{MENU_GROUP_LABELS[group]}</div>
        {entries.map((item, index) => <div key={item.id}>
          {item.section && entries[index - 1]?.section !== item.section && <div className="nav-section">{item.section}</div>}
          <NavItem item={item} active={item.id === activeId} onNavigate={onClose}/>
        </div>)}
      </div>)}
      <div className="side-foot">
        <span className={`status-dot ${session.status.database === 'ok' ? '' : 'warn'}`} aria-hidden/>
        <span className="side-identity" title={session.me.identity}>{session.me.identity}</span>
        <span className="role-chip">{session.role}</span>
      </div>
      <div className="side-version">App {session.status.app_version}{session.status.schema_version ? ` · schema ${session.status.schema_version}` : ''}</div>
    </nav>
    {open && <div className="scrim" aria-hidden onClick={onClose}/>}
  </>;
}

function SubjectSwitcher() {
  const session = useSession();
  const location = useLocation();
  if (!session.isAdmin || !session.subjects.length) return null;
  const current = session.subject ?? '';
  const change = (value: string) => {
    const target = new URL(parentPath(location.pathname), window.location.origin);
    for (const [key, item] of location.search) if (key !== 'subject') target.searchParams.set(key, item);
    const chosen = session.subjects.find(item => item.subject_key === value);
    if (chosen && !chosen.is_default) target.searchParams.set('subject', value);
    navigate(target.pathname + target.search, { keepSubject: false });
  };
  return <label className="subject-switcher">
    <span>Subject</span>
    <select value={current} onChange={event => change(event.target.value)} aria-label="Subject">
      {!session.subjects.some(item => item.subject_key === current) && <option value={current}>{current || 'none'}</option>}
      {session.subjects.map(item => <option key={item.subject_key} value={item.subject_key}>
        {item.display_name} ({item.subject_key}){item.is_default ? ' · default' : ''}</option>)}
    </select>
  </label>;
}

function SchemaNotice() {
  const session = useSession();
  const state = session.status.database;
  if (state === 'ok') return null;
  if (session.isAdmin) {
    return <Notice tone="warning"><strong>Database state: <code>{state}</code></strong>
      {' '}(schema version {session.status.schema_version ?? 'none'}). {state === 'schema_empty' ? 'The schema has not been applied: run ' : 'The database schema is older than this app: run '}
      <code>health-assist db migrate</code>.{state === 'schema_empty' ? ' Screens show empty states until then.' : ''}
      {' '}<Link to="/admin/operations">Open Operations</Link></Notice>;
  }
  return <Notice tone="warning">The database is not fully set up yet, so some screens may be empty. An administrator has been notified by the system status.</Notice>;
}

export function Shell() {
  const session = useSession();
  const location = useLocation();
  const [menuOpen, setMenuOpen] = useState(false);
  const match = matchRoute(location.pathname);
  const main = useRef<HTMLElement>(null);
  useEffect(() => { setMenuOpen(false); }, [location.pathname]);
  useEffect(() => {
    const label = match ? match.item.label : 'Not found';
    document.title = `${label} · Health Assist`;
  }, [match]);
  const unknownSubject = session.isAdmin && location.search.get('subject')
    && !session.subjects.some(item => item.subject_key === location.search.get('subject'));
  let content;
  if (!match) {
    content = <Empty title="Page not found">This address does not match any screen. <Link to="/overview">Go to the overview</Link>.</Empty>;
  } else if (!hasRole(session.role, match.item.minRole)) {
    content = <Empty title="Not available for your role">Your role ({session.role}) cannot open {match.item.label}.</Empty>;
  } else if (unknownSubject) {
    content = <Notice tone="warning">The subject <code>{location.search.get('subject')}</code> does not exist. Choose a subject in the switcher above.</Notice>;
  } else {
    const PageComponent = PAGES[match.page];
    content = <Suspense fallback={<Loading/>}><PageComponent key={`${match.page}:${session.subject}`} params={match.params}/></Suspense>;
  }
  const item = match?.item;
  return <div className="app-shell">
    <a className="skip-link" href="#main">Skip to content</a>
    <Sidebar activeId={item?.id ?? null} open={menuOpen} onClose={() => setMenuOpen(false)}/>
    <div className="main-area">
      <header className="topbar">
        <button type="button" className="icon-button menu-toggle" aria-label="Open menu" aria-controls="sidebar"
          aria-expanded={menuOpen} onClick={() => setMenuOpen(true)}><Menu size={20} aria-hidden/></button>
        <div className="crumbs" aria-label="Location">
          {item && <span>{MENU_GROUP_LABELS[item.group] === 'ADMIN' ? 'Admin' : 'App'}</span>}
          {item?.section && <><span className="slash">/</span><span>{item.section}</span></>}
          <span className="slash">/</span><strong>{item?.label ?? 'Not found'}</strong>
        </div>
        <SubjectSwitcher/>
      </header>
      <main id="main" ref={main} className="content" tabIndex={-1}>
        <SchemaNotice/>
        <ErrorBoundary resetKey={location.href}>{content}</ErrorBoundary>
      </main>
    </div>
  </div>;
}
