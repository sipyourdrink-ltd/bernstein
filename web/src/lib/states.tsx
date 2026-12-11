// State primitives - every screen-level component must use these (no rolling-your-own).
// Per Variant A handoff §8 + system-tokens-and-states ticket.

import type { MouseEventHandler, ReactNode } from 'react';
import { cn } from '@/lib/utils';
import { ApiError } from '@/lib/api';
import { useConnectionLost } from '@/lib/connection';
import { useReadOnly } from '@/lib/readOnly';

/** True when a failed fetch means the item no longer exists (HTTP 404). */
export function isGone(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

export const GONE_MESSAGE_DEMO = 'This item is gone \u2014 the demo board was reset.';
export const GONE_MESSAGE = 'This item is gone \u2014 it no longer exists on the server.';

/** Calm replacement for an error panel while the server is restarting. */
export function ReconnectingState({ className }: { className?: string }) {
  return (
    <div
      role="status"
      aria-live="polite"
      className={cn(
        'flex flex-col items-start gap-1 rounded-md border border-border-subtle bg-surface-raised/50 p-6',
        className,
      )}
    >
      <div className="text-h3 text-foreground">Reconnecting…</div>
      <p className="text-body text-muted-foreground">
        The server is restarting. This view refreshes on its own.
      </p>
    </div>
  );
}

/** Shown when a selected task / agent / approval / mission now returns 404. */
export function GoneState({
  onBack,
  backLabel = 'Back to list',
  className,
}: {
  onBack?: () => void;
  backLabel?: string;
  className?: string;
}) {
  const readOnly = useReadOnly();
  return (
    <div
      role="status"
      className={cn(
        'flex flex-col items-start gap-3 rounded-md border border-border-subtle bg-surface-raised/50 p-6',
        className,
      )}
    >
      <div className="text-h3 text-foreground">{readOnly ? GONE_MESSAGE_DEMO : GONE_MESSAGE}</div>
      {onBack && (
        <button
          type="button"
          onClick={onBack}
          className={cn(
            'rounded-md border border-border bg-card px-3 py-1.5 text-body-md text-foreground hover:bg-secondary',
            'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background',
          )}
        >
          {backLabel}
        </button>
      )}
    </div>
  );
}

type Action = { label: string; onClick: MouseEventHandler<HTMLButtonElement>; variant?: 'primary' | 'secondary' };

interface EmptyStateProps {
  title: string;
  description?: string;
  children?: ReactNode;
  action?: Action;
  icon?: ReactNode;
  className?: string;
}

export function EmptyState({
  title,
  description,
  children,
  action,
  icon,
  className,
}: EmptyStateProps) {
  return (
    <div
      className={cn(
        'flex flex-col items-start justify-center gap-3 rounded-md border border-border-subtle bg-surface-raised/50 p-8',
        className,
      )}
    >
      {icon && <div className="text-muted-foreground">{icon}</div>}
      <div className="text-h3 text-foreground">{title}</div>
      {description && (
        <p className="max-w-md text-body text-muted-foreground">{description}</p>
      )}
      {children}
      {action && (
        <button
          type="button"
          onClick={action.onClick}
          className={cn(
            'mt-1 rounded-md border px-3 py-1.5 text-body-md transition-colors',
            'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background',
            (action.variant ?? 'primary') === 'primary'
              ? 'border-primary bg-primary text-primary-foreground hover:bg-primary/90'
              : 'border-border bg-card text-foreground hover:bg-secondary',
          )}
        >
          {action.label}
        </button>
      )}
    </div>
  );
}

interface LoadingStateProps {
  label?: string;
  rows?: number;
  className?: string;
}

/** Skeleton block - mirrors final layout. Buttons in loading state retain their text. */
export function LoadingState({ rows = 5, label, className }: LoadingStateProps) {
  return (
    <div className={cn('animate-fade-in', className)} aria-busy="true" aria-live="polite">
      {label && (
        <div className="mb-3 text-meta uppercase text-meta-foreground">{label}</div>
      )}
      <div className="space-y-2">
        {Array.from({ length: rows }).map((_, i) => (
          <div
            key={i}
            className="h-9 animate-pulse rounded-sm bg-muted/60"
            style={{ animationDelay: `${i * 60}ms` }}
          />
        ))}
      </div>
    </div>
  );
}

interface ErrorStateProps {
  title?: string;
  message: string;
  retry?: () => void;
  helpHref?: string;
  className?: string;
  /** Raw error: a 404 renders the "item is gone" state instead of a failure. */
  error?: unknown;
  onBack?: () => void;
}

export function ErrorState({
  title = 'Something failed',
  message,
  retry,
  helpHref,
  className,
  error,
  onBack,
}: ErrorStateProps) {
  const connectionLost = useConnectionLost();
  if (connectionLost) return <ReconnectingState className={className} />;
  if (isGone(error)) return <GoneState onBack={onBack} className={className} />;
  return (
    <div
      className={cn(
        'flex flex-col items-start gap-3 rounded-md border border-destructive/40 bg-destructive/5 p-6',
        className,
      )}
      role="alert"
    >
      <div className="text-h3 text-foreground">{title}</div>
      <p className="text-body text-muted-foreground">{message}</p>
      <div className="flex items-center gap-2">
        {retry && (
          <button
            type="button"
            onClick={retry}
            className={cn(
              'rounded-md border border-border bg-card px-3 py-1.5 text-body-md text-foreground hover:bg-secondary',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background',
            )}
          >
            Retry
          </button>
        )}
        {helpHref && (
          <a
            href={helpHref}
            target="_blank"
            rel="noreferrer"
            className={cn(
              'rounded-md px-3 py-1.5 text-body-md text-muted-foreground hover:text-foreground',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background',
            )}
          >
            Open docs
          </a>
        )}
      </div>
    </div>
  );
}

interface SectionLabelProps {
  children: ReactNode;
  trailing?: ReactNode;
  className?: string;
}

export function SectionLabel({ children, trailing, className }: SectionLabelProps) {
  return (
    <div
      className={cn(
        'flex items-center justify-between text-meta uppercase tracking-widest text-meta-foreground',
        className,
      )}
    >
      <span className="font-mono">{children}</span>
      {trailing}
    </div>
  );
}

interface StatusDotProps {
  kind: 'running' | 'queued' | 'stalled' | 'failed' | 'done' | 'merging' | 'idle';
  className?: string;
}

const STATUS_DOT_CLASSES: Record<StatusDotProps['kind'], string> = {
  running: 'bg-success ring-2 ring-success/30',
  queued: 'bg-meta-foreground',
  stalled: 'bg-warning',
  failed: 'bg-destructive',
  done: 'bg-foreground',
  merging: 'bg-accent',
  idle: 'bg-meta-foreground',
};

export function StatusDot({ kind, className }: StatusDotProps) {
  return (
    <span
      className={cn(
        'inline-block size-1.5 shrink-0 rounded-full',
        STATUS_DOT_CLASSES[kind],
        className,
      )}
      aria-label={kind}
    />
  );
}

interface PillProps {
  children: ReactNode;
  kind?: 'default' | 'accent' | 'success' | 'warning' | 'danger' | 'ghost';
  strong?: boolean;
  className?: string;
}

export function Pill({ children, kind = 'default', strong = false, className }: PillProps) {
  const base = 'inline-flex items-center gap-1 rounded-full border px-2 py-px font-mono text-[11px] tabular-nums';
  const palette: Record<NonNullable<PillProps['kind']>, string> = {
    default: 'bg-surface-raised text-muted-foreground border-border-subtle',
    accent: strong
      ? 'bg-accent text-accent-foreground border-accent'
      : 'bg-accent/15 text-accent border-accent/40',
    success: 'bg-success/15 text-success border-success/40',
    warning: 'bg-warning/15 text-warning border-warning/40',
    danger: 'bg-destructive/15 text-destructive border-destructive/40',
    ghost: 'bg-transparent text-muted-foreground border-border-subtle',
  };
  return <span className={cn(base, palette[kind], className)}>{children}</span>;
}
