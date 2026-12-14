// ⌘K palette - fuzzy across routes + recent tasks. Static for now;
// task screens can extend by hooking into a shared store later.

import { useEffect, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react';
import { createPortal } from 'react-dom';
import { useDrawerFocus } from '@/lib/useDrawerFocus';
import { Search, ListChecks, Activity, ShieldCheck, ScrollText, DollarSign, Settings as SettingsIcon, Command, GitPullRequest } from '@/components/icons';
import { cn } from '@/lib/utils';

type NavItem = { label: string; to: string };
type ExternalNavItem = { label: string; href: string };

type ActionItem = {
  id: string;
  label: string;
  hint?: string;
  to?: string;
  href?: string;
  icon: typeof Search;
};

interface Props {
  open: boolean;
  onClose: () => void;
  onNavigate: (path: string) => void;
  nav: NavItem[];
  externalNav: ExternalNavItem[];
}

const ICON_FOR_LABEL: Record<string, typeof Search> = {
  Tasks: ListChecks,
  Agents: Activity,
  Approvals: ShieldCheck,
  Audit: ScrollText,
  Costs: DollarSign,
  Settings: SettingsIcon,
};

export function CommandPalette({ open, onClose, onNavigate, nav, externalNav }: Props) {
  const panelRef = useDrawerFocus(open, onClose);
  const inputRef = useRef<HTMLInputElement>(null);
  const resultsRef = useRef<HTMLUListElement>(null);
  const [query, setQuery] = useState('');
  const [selection, setSelection] = useState({ index: 0, reveal: true });

  const items: ActionItem[] = useMemo(() => {
    const rows: ActionItem[] = nav.map((n) => ({
      id: `nav-${n.to}`,
      label: n.label,
      hint: 'Go to',
      to: n.to,
      icon: ICON_FOR_LABEL[n.label] ?? Search,
    }));
    rows.push(
      ...externalNav.map((n) => ({
        id: `external-${n.href}`,
        label: n.label,
        hint: 'Open',
        href: n.href,
        icon: GitPullRequest,
      })),
    );
    if (!query.trim()) return rows;
    const q = query.toLowerCase();
    return rows.filter((r) => r.label.toLowerCase().includes(q));
  }, [nav, externalNav, query]);

  useEffect(() => {
    if (!open) return;
    inputRef.current?.focus();
    setQuery('');
    setSelection({ index: 0, reveal: true });
  }, [open]);

  const activeIdx = Math.min(selection.index, Math.max(0, items.length - 1));
  useLayoutEffect(() => {
    const list = resultsRef.current;
    const row = list?.children.item(activeIdx);
    if (!open || !selection.reveal || items.length === 0 || !list || !row) return;

    const viewport = list.getBoundingClientRect();
    const bounds = row.getBoundingClientRect();
    if (bounds.top < viewport.top) {
      list.scrollTop += Math.floor(bounds.top - viewport.top);
    } else if (bounds.bottom > viewport.bottom) {
      list.scrollTop += Math.ceil(bounds.bottom - viewport.bottom);
    }
  }, [open, items, activeIdx, selection]);

  // A focused result or Cancel button must keep its own Enter behaviour.
  const onSearchKey = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.nativeEvent.isComposing || items.length === 0) return;
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      const step = e.key === 'ArrowDown' ? 1 : -1;
      setSelection(({ index }) => ({
        index: Math.min(Math.max(Math.min(index, items.length - 1) + step, 0), items.length - 1),
        reveal: true,
      }));
      return;
    }
    if (e.key === 'Enter') {
      e.preventDefault();
      const item = items[activeIdx];
      if (item?.to) onNavigate(item.to);
      if (item?.href) window.location.assign(item.href);
    }
  };

  if (!open) return null;

  return createPortal(
    <section
      ref={panelRef}
      tabIndex={-1}
      className="fixed inset-0 z-50 grid place-items-start pt-[12vh] max-md:pt-2 max-md:px-2 bg-foreground/30 animate-fade-in"
      onClick={onClose}
      role="dialog"
      aria-modal="true"
      aria-label="Command palette"
    >
      <div
        className="w-full max-w-xl mx-auto bg-popover text-popover-foreground border border-border rounded-md shadow-lg overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-center gap-2 px-3 py-2.5 border-b border-border-subtle">
          <Search className="size-3.5 text-meta-foreground" strokeWidth={1.5} />
          <input
            ref={inputRef}
            aria-label="Find a view"
            onKeyDown={onSearchKey}
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setSelection({ index: 0, reveal: true });
            }}
            placeholder="Type to search…"
            className="min-w-0 flex-1 max-md:text-base bg-transparent border-0 outline-none text-[13px] placeholder:text-meta-foreground"
          />
          <button className="min-h-11 px-2 text-[14px] md:hidden" type="button" onClick={onClose}>
            Cancel
          </button>
          <span className="max-md:hidden font-mono text-[10px] text-meta-foreground border border-border-subtle rounded px-1.5 py-px">
            ESC
          </span>
        </div>
        <ul ref={resultsRef} className="max-h-[320px] max-md:max-h-[min(48dvh,320px)] overflow-y-auto overscroll-contain py-1">
          {items.length === 0 && (
            <li className="px-3 py-3 text-[12.5px] text-meta-foreground">No results</li>
          )}
          {items.map((it, i) => {
            const Icon = it.icon;
            return (
              <li key={it.id}>
                <button
                  type="button"
                  onMouseEnter={() =>
                    setSelection((current) => current.index === i ? current : { index: i, reveal: false })
                  }
                  onClick={() => {
                    if (it.to) onNavigate(it.to);
                    if (it.href) window.location.assign(it.href);
                  }}
                  className={cn(
                    'w-full flex items-center gap-3 px-3 py-2 max-md:min-h-11 text-left text-[13px]',
                    i === activeIdx ? 'bg-secondary text-foreground' : 'text-muted-foreground',
                  )}
                >
                  <Icon className="size-3.5 shrink-0" strokeWidth={1.5} />
                  <span className="flex-1">{it.label}</span>
                  {it.hint && (
                    <span className="font-mono text-[10px] text-meta-foreground">{it.hint}</span>
                  )}
                </button>
              </li>
            );
          })}
        </ul>
        <div className="max-md:hidden flex items-center gap-3 px-3 py-2 border-t border-border-subtle text-[10px] font-mono text-meta-foreground uppercase tracking-[0.08em]">
          <span className="flex items-center gap-1">
            <Command className="size-3" strokeWidth={1.5} /> K · open
          </span>
          <span>↑↓ · move</span>
          <span>↵ · go</span>
          <span>esc · close</span>
        </div>
      </div>
    </section>,
    document.body,
  );
}
