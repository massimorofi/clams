import type { ReactNode } from 'react';

/**
 * The sections of the control plane, in nav order.
 *
 * This is the one place the section list lives: `App.tsx` maps these ids to the
 * view components and renders `Sidebar` for the navigation, so adding a section
 * means adding an entry here plus its view in `App.tsx`.
 */
export type SectionId =
  | 'overview'
  | 'workflows'
  | 'questions'
  | 'improvements'
  | 'config';

export interface Section {
  id: SectionId;
  label: string;
  icon?: ReactNode;
}

export const SECTIONS: Section[] = [
  { id: 'overview', label: 'Overview', icon: <span aria-hidden="true">◧</span> },
  { id: 'workflows', label: 'Workflows', icon: <span aria-hidden="true">⇶</span> },
  { id: 'questions', label: 'Questions', icon: <span aria-hidden="true">?</span> },
  { id: 'improvements', label: 'Improvements', icon: <span aria-hidden="true">✦</span> },
  { id: 'config', label: 'Config', icon: <span aria-hidden="true">⚙</span> },
];

/**
 * Section navigation. Rendered in the header (and reusable as a rail): the
 * active section is highlighted, the rest are plain buttons.
 */
export function Sidebar({
  view,
  onSelect,
  className = 'flex items-center gap-1',
}: {
  view: SectionId;
  onSelect: (id: SectionId) => void;
  className?: string;
}) {
  return (
    <nav className={className} aria-label="Sections">
      {SECTIONS.map((s) => (
        <button
          key={s.id}
          onClick={() => onSelect(s.id)}
          aria-current={view === s.id ? 'page' : undefined}
          className={`flex items-center gap-1.5 rounded-md px-3 py-1.5 text-sm font-medium ${
            view === s.id
              ? 'bg-slate-200 text-slate-900 dark:bg-slate-800 dark:text-slate-100'
              : 'text-slate-500 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800/60'
          }`}
        >
          {s.icon ? <span className="text-xs opacity-70">{s.icon}</span> : null}
          {s.label}
        </button>
      ))}
    </nav>
  );
}

export default Sidebar;
