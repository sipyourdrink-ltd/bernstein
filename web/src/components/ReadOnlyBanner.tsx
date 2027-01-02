import { useState } from 'react';
import { ChevronDown, Eye, Loader2 } from '@/components/icons';
import { REPO_URL } from '@/lib/guiMeta';
import { useConnectionLost } from '@/lib/connection';
import { cn } from '@/lib/utils';
import { DemoGuide } from './DemoGuide';

export const READ_ONLY_BANNER_TITLE = 'Live demo · read-only';
export const READ_ONLY_BANNER_TEXT =
  "The public demo uses Bernstein's mock adapter. No model is called there. You can inspect records but cannot edit them.";
const COLLAPSE_KEY = 'bernstein.readonlyBanner.collapsed';

function readCollapsed(): boolean {
  try {
    return window.sessionStorage.getItem(COLLAPSE_KEY) === '1';
  } catch {
    return false;
  }
}

/**
 * Persistent shell banner for the public read-only demo. It collapses to a
 * single line for the current session but is never removed.
 */
export function ReadOnlyBanner({ readOnly }: { readOnly: boolean }) {
  const [collapsed, setCollapsed] = useState<boolean>(readCollapsed);
  if (!readOnly) return null;

  const toggle = () => {
    setCollapsed((cur) => {
      try {
        window.sessionStorage.setItem(COLLAPSE_KEY, cur ? '0' : '1');
      } catch {
        /* private mode - collapse state is session-local anyway */
      }
      return !cur;
    });
  };

  return (
    <aside
      aria-label={READ_ONLY_BANNER_TITLE}
      className="shrink-0 border-b border-border bg-secondary/70 px-3 py-2 sm:px-5 max-md:py-0 max-md:[&_a]:scroll-mt-[64px] max-md:[&_summary]:scroll-mt-[64px] max-md:[&_button]:scroll-mt-[64px]"
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[12px] max-md:gap-x-1 max-md:gap-y-0 text-foreground">
        <span className="inline-flex items-center gap-1.5 font-medium">
          <Eye className="size-3.5 text-muted-foreground" strokeWidth={1.5} aria-hidden />
          {READ_ONLY_BANNER_TITLE}
        </span>
        <span className="min-w-0 text-muted-foreground max-md:order-last max-md:w-full max-md:pb-2">
          {collapsed ? 'Public demo: mock agents · no model calls' : READ_ONLY_BANNER_TEXT}
        </span>
        <span className="ml-auto inline-flex items-center gap-3 max-md:-mr-2 max-md:gap-0">
          <a
            href={REPO_URL}
            target="_blank"
            rel="noopener noreferrer"
            className="max-md:inline-flex max-md:min-h-11 max-md:items-center text-foreground underline underline-offset-2 hover:text-primary"
          >
            Run your own
          </a>
          <button
            type="button"
            onClick={toggle}
            aria-expanded={!collapsed}
            aria-label={collapsed ? 'Show demo details' : 'Hide demo details'}
            className="max-md:grid max-md:size-11 max-md:place-items-center rounded-sm p-0.5 text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <ChevronDown
              className={cn('size-3.5 transition-transform', !collapsed && 'rotate-180')}
              strokeWidth={1.5}
              aria-hidden
            />
          </button>
        </span>
      </div>
      {!collapsed && <DemoGuide />}
    </aside>
  );
}

/** Non-blocking strip shown while API requests fail at the transport level. */
export function ReconnectingBanner() {
  const lost = useConnectionLost();
  if (!lost) return null;
  return (
    <div
      role="status"
      aria-live="polite"
      className="flex shrink-0 items-center gap-2 border-b border-border bg-warning/10 px-3 py-1.5 text-[12px] text-foreground sm:px-5"
    >
      <Loader2 className="size-3.5 animate-spin text-muted-foreground" strokeWidth={1.5} aria-hidden />
      Reconnecting… the server may be restarting. This page recovers on its own.
    </div>
  );
}
