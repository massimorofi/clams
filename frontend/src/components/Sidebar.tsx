import { useEffect, useState } from 'react';
import { Icon, type IconName } from './ui';

/** The ten sections of the Section 3 information architecture. */
export type ViewId =
  | 'overview'
  | 'projects'
  | 'workflows'
  | 'questions'
  | 'improvements'
  | 'activity'
  | 'claudio-ui'
  | 'cli-runner'
  | 'config'
  | 'agents';

export interface NavItem {
  id: ViewId;
  label: string;
  icon: IconName;
  hint: string;
}

export const NAV_ITEMS: NavItem[] = [
  { id: 'overview', label: 'Overview', icon: 'overview', hint: 'Live counts and success rate' },
  { id: 'projects', label: 'Projects', icon: 'projects', hint: 'Repositories Clams orchestrates' },
  { id: 'workflows', label: 'Workflows', icon: 'workflows', hint: 'Goals, plans and their tasks' },
  { id: 'questions', label: 'Questions', icon: 'questions', hint: 'Inbox of blocked tasks' },
  { id: 'improvements', label: 'Improvements', icon: 'improvements', hint: 'Self-improvement proposal queue' },
  { id: 'activity', label: 'Activity & alerts', icon: 'activity', hint: 'Alerts and delivery outbox' },
  { id: 'claudio-ui', label: 'Claudio UI', icon: 'claudioUi', hint: 'Open the agent console' },
  { id: 'cli-runner', label: 'CLI runner', icon: 'cli', hint: 'Allowlisted operator commands' },
  { id: 'config', label: 'Configuration', icon: 'config', hint: 'Runtime settings and prompts' },
  { id: 'agents', label: 'Agents & health', icon: 'agents', hint: 'Executors, heartbeats, probes' },
];

export interface SidebarProps {
  view: ViewId;
  onNavigate: (id: ViewId) => void;
  /** Desktop rail: icons only when true. */
  collapsed: boolean;
  onToggleCollapsed: () => void;
  /** Narrow screens: the same nav rendered as a slide-in drawer. */
  drawerOpen: boolean;
  onCloseDrawer: () => void;
  /** Optional counts shown as pills next to a label. */
  badges?: Partial<Record<ViewId, number>>;
}

function NavButton({
  item,
  active,
  collapsed,
  badge,
  onNavigate,
}: {
  item: NavItem;
  active: boolean;
  collapsed: boolean;
  badge?: number;
  onNavigate: (id: ViewId) => void;
}) {
  const showBadge = !!badge && badge > 0;
  return (
    <li className="relative">
      <button
        type="button"
        onClick={() => onNavigate(item.id)}
        aria-label={item.label}
        aria-current={active ? 'page' : undefined}
        title={item.label}
        className={`group/nav flex w-full items-center gap-3 rounded-md px-2.5 py-2 text-sm font-medium transition-colors focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-primary-ring ${
          active
            ? 'bg-primary-soft text-primary-strong dark:bg-emerald-950 dark:text-emerald-300'
            : 'text-slate-600 hover:bg-slate-100 hover:text-slate-900 dark:text-slate-300 dark:hover:bg-slate-800/70 dark:hover:text-slate-100'
        } ${collapsed ? 'justify-center' : ''}`}
      >
        <span className="relative shrink-0">
          <Icon name={item.icon} className="h-5 w-5" />
          {showBadge && collapsed ? (
            <span className="absolute -right-1.5 -top-1.5 h-2 w-2 rounded-full bg-primary ring-2 ring-white dark:ring-slate-900" />
          ) : null}
        </span>

        {/* Visible label; hidden in the collapsed rail but always the tooltip. */}
        <span className={`min-w-0 flex-1 truncate text-left ${collapsed ? 'sr-only' : ''}`}>
          {item.label}
        </span>

        {showBadge && !collapsed ? (
          <span className="ml-auto shrink-0 rounded-full bg-slate-200 px-1.5 py-0.5 text-xs font-semibold text-slate-600 dark:bg-slate-700 dark:text-slate-200">
            {badge}
          </span>
        ) : null}

        {/* Tooltip: the label stays readable when the rail is collapsed. */}
        {collapsed ? (
          <span
            role="tooltip"
            className="pointer-events-none absolute left-full z-50 ml-2 hidden whitespace-nowrap rounded-md border border-slate-200 bg-white px-2 py-1 text-xs font-medium text-slate-700 shadow-lg group-hover/nav:block group-focus-within/nav:block dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100"
          >
            {item.label}
          </span>
        ) : null}
      </button>
    </li>
  );
}

function NavList({
  view,
  onNavigate,
  collapsed = false,
  badges,
}: {
  view: ViewId;
  onNavigate: (id: ViewId) => void;
  collapsed?: boolean;
  badges?: Partial<Record<ViewId, number>>;
}) {
  return (
    <nav aria-label="Primary" className="flex-1 overflow-y-auto px-2 py-2">
      <ul className="space-y-1">
        {NAV_ITEMS.map((item) => (
          <NavButton
            key={item.id}
            item={item}
            active={view === item.id}
            collapsed={collapsed}
            badge={badges?.[item.id]}
            onNavigate={onNavigate}
          />
        ))}
      </ul>
    </nav>
  );
}

function Brand({ collapsed }: { collapsed: boolean }) {
  return (
    <div className={`flex items-center gap-2 px-3 py-3 font-bold tracking-tight ${collapsed ? 'justify-center' : ''}`}>
      <span className="grid h-7 w-7 shrink-0 place-items-center rounded-lg bg-primary text-sm text-white">
        ◈
      </span>
      <span className={collapsed ? 'sr-only' : ''}>
        Clams <span className="text-xs font-normal text-slate-400">v2</span>
      </span>
    </div>
  );
}

export function Sidebar({
  view,
  onNavigate,
  collapsed,
  onToggleCollapsed,
  drawerOpen,
  onCloseDrawer,
  badges,
}: SidebarProps) {
  // Slide-in transition needs a frame between mount and the "open" transform.
  const [shown, setShown] = useState(false);

  useEffect(() => {
    if (!drawerOpen) {
      setShown(false);
      return;
    }
    const raf = requestAnimationFrame(() => setShown(true));
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onCloseDrawer();
    };
    window.addEventListener('keydown', onKey);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener('keydown', onKey);
    };
  }, [drawerOpen, onCloseDrawer]);

  return (
    <>
      {/* Desktop: persistent icon rail, collapsible to icons only. */}
      <aside
        className="sticky top-0 hidden h-screen shrink-0 flex-col border-r border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900 lg:flex"
        style={{ width: collapsed ? 'var(--rail-width-collapsed)' : 'var(--rail-width)' }}
      >
        <Brand collapsed={collapsed} />
        <NavList view={view} onNavigate={onNavigate} collapsed={collapsed} badges={badges} />
        <div className="border-t border-slate-200 p-2 dark:border-slate-800">
          <button
            type="button"
            onClick={onToggleCollapsed}
            aria-label={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
            title={collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
            aria-expanded={!collapsed}
            className={`flex w-full items-center gap-2 rounded-md px-2.5 py-2 text-sm text-slate-500 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800 ${
              collapsed ? 'justify-center' : ''
            }`}
          >
            <Icon name={collapsed ? 'chevronRight' : 'chevronLeft'} className="h-5 w-5" />
            <span className={collapsed ? 'sr-only' : ''}>
              {collapsed ? 'Expand sidebar' : 'Collapse sidebar'}
            </span>
          </button>
        </div>
      </aside>

      {/* Narrow screens: the same ten sections in a slide-in drawer. */}
      {drawerOpen ? (
        <div className="lg:hidden">
          <div
            className="fixed inset-0 z-40 bg-slate-900/50"
            onClick={onCloseDrawer}
            aria-hidden="true"
          />
          <aside
            className={`fixed inset-y-0 left-0 z-50 flex w-72 max-w-[85vw] flex-col border-r border-slate-200 bg-white shadow-2xl transition-transform duration-200 ease-out dark:border-slate-800 dark:bg-slate-900 ${
              shown ? 'translate-x-0' : '-translate-x-full'
            }`}
            role="dialog"
            aria-modal="true"
            aria-label="Navigation"
          >
            <div className="flex items-center justify-between gap-2 border-b border-slate-200 dark:border-slate-800">
              <Brand collapsed={false} />
              <button
                type="button"
                onClick={onCloseDrawer}
                aria-label="Close navigation"
                title="Close navigation"
                className="mr-2 grid place-items-center rounded-md border border-slate-300 p-2 text-slate-500 hover:bg-slate-100 dark:border-slate-700 dark:text-slate-300 dark:hover:bg-slate-800"
              >
                <Icon name="close" className="h-4 w-4" />
              </button>
            </div>
            <NavList view={view} onNavigate={onNavigate} badges={badges} />
          </aside>
        </div>
      ) : null}
    </>
  );
}
