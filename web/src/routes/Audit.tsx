// Audit screen - HMAC-chained log with chain banner, filters, table, verify modal, paginated polling.
// Visual reference: design_handoff_bernstein_phase1/design-source/screens/screen-audit.jsx.
// Spec: design_handoff_bernstein_phase1/README.md §6.04 + §8 (states contract).

import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { useDrawerFocus } from '@/lib/useDrawerFocus';
import { useMutation, useQuery } from '@tanstack/react-query';
import { useSearchParams } from 'react-router';
import {
  ChevronDown,
  Download,
  RefreshCw,
  Search,
  ShieldCheck,
  X,
} from '@/components/icons';
import { apiGet, getAuthToken, READ_ONLY_MESSAGE } from '@/lib/api';
import { readOnlyControlProps, useReadOnly } from '@/lib/readOnly';
import { formatCount, formatRelative, truncateHash } from '@/lib/format';
import {
  EmptyState,
  ErrorState,
  LoadingState,
  Pill,
  StatusDot,
} from '@/lib/states';
import { cn } from '@/lib/utils';

type AuditEvent = {
  id?: string | null;
  ts: string;
  actor: string;
  action: string;
  resource: string;
  hash?: string | null;
  prev_hash?: string | null;
  chain_status?: 'verified' | 'rebuilt' | 'broken';
  event_type?: string;
};

type AuditPage = {
  items: AuditEvent[];
  total: number;
  page: number;
  page_size: number;
};

// Backend response shape (GET /audit/verify):
//   { status, head_id, head_hash, last_verified_ts, walked, sigstore_anchor, rotated_chunk }
// `head_id`/`head_hash`/`last_verified_ts`/`sigstore_anchor`/`rotated_chunk` may be null
// when the chain is empty (`status === 'empty'`).
type ChainVerify = {
  status: 'verified' | 'rebuilt' | 'broken' | 'empty';
  head_id: string | number | null;
  head_hash: string | null;
  last_verified_ts: string | null;
  walked: number | null;
  sigstore_anchor: string | null;
  rotated_chunk: number | null;
};

const PAGE_SIZE_DEFAULT = 25;
const OPERATOR_PREFIX = 'operator';

function isOperator(actor: string): boolean {
  return actor.toLowerCase().startsWith(OPERATOR_PREFIX);
}

/**
 * Convert a `<input type="datetime-local">` value (local wall-clock, no zone)
 * to a UTC ISO string the backend expects. Returns `null` for empty/invalid.
 */
function localDateTimeToUtcIso(local: string | null | undefined): string | null {
  if (!local) return null;
  const d = new Date(local);
  if (Number.isNaN(d.getTime())) return null;
  return d.toISOString();
}

/** Coerce arbitrary value to a hash-display-safe string before truncating. */
function safeHash(s: unknown, head = 8): string {
  if (s == null) return '-';
  return truncateHash(String(s), head);
}

function buildAuditPath(params: URLSearchParams): string {
  const q = new URLSearchParams();
  for (const k of ['search', 'actor', 'event_type', 'from', 'to'] as const) {
    const v = params.get(k);
    if (v) q.set(k, v);
  }
  q.set('page', params.get('page') ?? '1');
  q.set('page_size', params.get('page_size') ?? String(PAGE_SIZE_DEFAULT));
  return `/audit?${q.toString()}`;
}

export default function Audit() {
  const [searchParams, setSearchParams] = useSearchParams();
  const [verifyOpen, setVerifyOpen] = useState(false);
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [exportMenuOpen, setExportMenuOpen] = useState(false);
  const readOnly = useReadOnly();
  const exportRef = useRef<HTMLDivElement>(null);

  const page = Math.max(1, Number(searchParams.get('page') ?? '1') || 1);
  const pageSize = Math.max(
    1,
    Number(searchParams.get('page_size') ?? String(PAGE_SIZE_DEFAULT)) || PAGE_SIZE_DEFAULT,
  );

  // Local filter form state - committed to URL on change/reset.
  const [searchInput, setSearchInput] = useState(searchParams.get('search') ?? '');
  const [actorInput, setActorInput] = useState(searchParams.get('actor') ?? '');
  const [actionInput, setActionInput] = useState(searchParams.get('event_type') ?? '');
  const [fromInput, setFromInput] = useState(searchParams.get('from') ?? '');
  const [toInput, setToInput] = useState(searchParams.get('to') ?? '');

  // Re-sync local form state ONLY when filter params themselves change in the URL
  // (e.g. external nav, deep-link). Pagination changes (page/page_size) must not
  // wipe an input the user is currently typing.
  const urlSearch = searchParams.get('search') ?? '';
  const urlActor = searchParams.get('actor') ?? '';
  const urlAction = searchParams.get('event_type') ?? '';
  const urlFrom = searchParams.get('from') ?? '';
  const urlTo = searchParams.get('to') ?? '';
  const activeFilters = [urlActor, urlAction, urlFrom, urlTo].filter(Boolean).length;
  useEffect(() => {
    setSearchInput(urlSearch);
    setActorInput(urlActor);
    setActionInput(urlAction);
    setFromInput(urlFrom);
    setToInput(urlTo);
  }, [urlSearch, urlActor, urlAction, urlFrom, urlTo]);

  // Close export dropdown on outside click or Escape.
  useEffect(() => {
    if (!exportMenuOpen) return;
    const onClick = (e: MouseEvent) => {
      if (exportRef.current && !exportRef.current.contains(e.target as Node)) {
        setExportMenuOpen(false);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setExportMenuOpen(false);
    };
    window.addEventListener('mousedown', onClick);
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('mousedown', onClick);
      window.removeEventListener('keydown', onKey);
    };
  }, [exportMenuOpen]);

  const path = useMemo(() => buildAuditPath(searchParams), [searchParams]);

  const auditQuery = useQuery<AuditPage>({
    queryKey: ['audit', path],
    queryFn: () => apiGet<AuditPage>(path),
    placeholderData: (prev) => prev,
  });

  const verifyQuery = useQuery<ChainVerify>({
    queryKey: ['audit', 'verify'],
    queryFn: () => apiGet<ChainVerify>('/audit/verify'),
    refetchInterval: 60_000,
  });

  // Backend `/audit/verify` only accepts GET - re-verification is just a refetch
  // (the server walks the chain on every request). POST returned 405.
  const reverifyMutation = useMutation({
    mutationFn: async (_chunk: number | null) => {
      const res = await verifyQuery.refetch();
      void auditQuery.refetch();
      return res.data ?? null;
    },
  });

  // Blob download - POST /audit/export?format=… returns binary; bypass JSON parsing.
  const exportMutation = useMutation({
    mutationFn: async (format: 'csv' | 'jsonl') => {
      const exportParams = new URLSearchParams();
      for (const k of ['search', 'actor', 'event_type', 'from', 'to'] as const) {
        const v = searchParams.get(k);
        if (v) exportParams.set(k, v);
      }
      exportParams.set('format', format);
      const token = getAuthToken();
      const res = await fetch(`/api/v1/audit/export?${exportParams.toString()}`, {
        method: 'POST',
        headers: {
          Accept: format === 'csv' ? 'text/csv' : 'application/x-ndjson',
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
        },
      });
      if (res.status === 405) throw new Error(READ_ONLY_MESSAGE);
      if (!res.ok) throw new Error(`Export failed: ${res.status} ${res.statusText}`);
      const blob = await res.blob();
      const objectUrl = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = objectUrl;
      a.download = `audit-${Date.now()}.${format}`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(objectUrl);
      return format;
    },
  });

  const downloadExport = (format: 'csv' | 'jsonl') => {
    setExportMenuOpen(false);
    exportMutation.mutate(format);
  };

  const setParams = (patch: Record<string, string | null>) => {
    const next = new URLSearchParams(searchParams);
    for (const [k, v] of Object.entries(patch)) {
      if (v == null || v === '') next.delete(k);
      else next.set(k, v);
    }
    setSearchParams(next, { replace: false });
  };

  const applyFilters = (e?: React.FormEvent) => {
    e?.preventDefault();
    setParams({
      search: searchInput || null,
      actor: actorInput || null,
      event_type: actionInput || null,
      // datetime-local emits naive ISO ("2026-05-15T08:30") - backend expects UTC.
      from: localDateTimeToUtcIso(fromInput),
      to: localDateTimeToUtcIso(toInput),
      page: '1',
    });
  };

  const resetFilters = () => {
    setSearchInput('');
    setActorInput('');
    setActionInput('');
    setFromInput('');
    setToInput('');
    setParams({
      search: null,
      actor: null,
      event_type: null,
      from: null,
      to: null,
      page: '1',
    });
  };

  const data = auditQuery.data;
  const items = data?.items ?? [];
  const total = data?.total ?? 0;
  const totalPages = total > 0 ? Math.max(1, Math.ceil(total / pageSize)) : 1;
  const isLoading = auditQuery.isPending;
  const isError = auditQuery.isError && !auditQuery.data;
  const isEmpty = !isLoading && !isError && items.length === 0;

  const goPage = (next: number) => {
    const clamped = Math.max(1, Math.min(totalPages, next));
    setParams({ page: String(clamped) });
  };

  return (
    <div className="h-full overflow-auto">
      <div className="px-[22px] py-[18px] max-md:px-4 max-md:py-4">
        {/* Header */}
        <div className="mb-4 flex items-end justify-between gap-4 max-lg:flex-wrap max-lg:gap-y-3">
          <div className="min-w-0">
            <h1 className="text-h1 text-foreground">Audit log</h1>
            <div className="mt-1.5 font-mono text-[12px] text-muted-foreground">
              HMAC-chained ·{' '}
              <span>
                last sync{' '}
                {verifyQuery.data?.last_verified_ts
                  ? formatRelative(verifyQuery.data.last_verified_ts)
                  : '-'}
              </span>
              {verifyQuery.data && verifyQuery.data.walked != null && (
                <>
                  {' · '}
                  <span className="tabular-nums">{formatCount(verifyQuery.data.walked)}</span>{' '}
                  walked
                </>
              )}
            </div>
          </div>
          <div className="flex shrink-0 items-center gap-2 max-lg:w-full max-lg:flex-wrap max-lg:[&_button]:min-h-10">
            <button
              type="button"
              onClick={() => auditQuery.refetch()}
              className="grid size-8 place-items-center max-lg:size-10 rounded-md border border-border bg-card text-muted-foreground hover:text-foreground"
              aria-label="Refresh"
              title="Refresh"
            >
              <RefreshCw
                className={cn('size-3.5', auditQuery.isFetching && 'animate-spin')}
                strokeWidth={1.5}
              />
            </button>

            <div className="relative" ref={exportRef}>
              <button
                type="button"
                onClick={() => setExportMenuOpen((v) => !v)}
                {...readOnlyControlProps(readOnly)}
                className="flex items-center gap-1.5 rounded-md border border-border bg-card px-2.5 py-1.5 text-[12px] text-foreground hover:bg-secondary disabled:cursor-not-allowed disabled:opacity-50 disabled:hover:bg-card"
                aria-haspopup="menu"
                aria-expanded={exportMenuOpen}
              >
                <Download className="size-3.5" strokeWidth={1.5} />
                Export
                <ChevronDown className="size-3" strokeWidth={1.5} />
              </button>
              {exportMenuOpen && !readOnly && (
                <div
                  role="menu"
                  className="absolute right-0 top-9 z-30 w-44 max-lg:left-0 max-lg:right-auto max-lg:top-full rounded-md border border-border bg-popover py-1 shadow-md"
                >
                  <button
                    type="button"
                    role="menuitem"
                    onClick={() => downloadExport('csv')}
                    className="flex w-full items-center justify-between px-3 py-2 text-left text-[13px] text-popover-foreground hover:bg-secondary"
                  >
                    Export CSV
                    <span className="font-mono text-[10px] text-meta-foreground">.csv</span>
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    onClick={() => downloadExport('jsonl')}
                    className="flex w-full items-center justify-between px-3 py-2 text-left text-[13px] text-popover-foreground hover:bg-secondary"
                  >
                    Export JSONL
                    <span className="font-mono text-[10px] text-meta-foreground">.jsonl</span>
                  </button>
                </div>
              )}
            </div>

            <button
              type="button"
              onClick={(event) => {
                event.currentTarget.focus({ preventScroll: true });
                setVerifyOpen(true);
              }}
              className="flex items-center gap-1.5 rounded-md border border-primary bg-primary px-3 py-1.5 text-[12px] font-medium text-primary-foreground hover:bg-primary/90 max-lg:ml-auto"
            >
              <ShieldCheck className="size-3.5" strokeWidth={1.5} />
              Verify chain
            </button>
          </div>
        </div>

        {/* Chain status banner */}
        <ChainStatusBanner verify={verifyQuery} />

        {/* Filters */}
        <form
          onSubmit={applyFilters}
          className="mb-3 grid grid-cols-[1.4fr_1fr_1fr_1.2fr_auto] items-stretch gap-0 rounded-md border border-border bg-card p-2.5 max-lg:grid-cols-2 max-lg:gap-y-1.5"
        >
          <FilterField
            label="search"
            divider
            className="max-lg:col-span-2 max-lg:border-r-0"
            input={
              <div className="flex items-center gap-1.5">
                <Search className="size-3 text-meta-foreground" strokeWidth={1.5} />
                <input
                  type="text"
                  value={searchInput}
                  onChange={(e) => setSearchInput(e.target.value)}
                  onBlur={applyFilters}
                  aria-label="Search audit events"
                  placeholder="search audit events"
                  className="min-w-0 w-full bg-transparent font-mono text-[12px] text-foreground placeholder:text-meta-foreground focus:outline-none max-lg:min-h-9"
                />
                <button
                  type="button"
                  className="flex min-h-10 shrink-0 items-center gap-1 rounded-md border border-border px-2 text-[12px] text-foreground lg:hidden"
                  aria-expanded={filtersOpen}
                  aria-controls="audit-filters"
                  onClick={() => setFiltersOpen((open) => !open)}
                >
                  Filters{activeFilters ? ` (${activeFilters})` : ''}
                  <ChevronDown className={cn('size-3', filtersOpen && 'rotate-180')} />
                </button>
              </div>
            }
          />
          <div id="audit-filters" className={cn('contents', !filtersOpen && 'max-lg:hidden')}>
            <FilterField
              label="actor"
              divider
              className="max-lg:border-t"
              input={
                <input
                  type="text"
                  value={actorInput}
                  onChange={(e) => setActorInput(e.target.value)}
                  onBlur={applyFilters}
                  aria-label="Actor"
                  placeholder="all actors"
                  className="min-w-0 w-full bg-transparent font-mono text-[12px] text-foreground placeholder:text-meta-foreground focus:outline-none max-lg:min-h-9"
                />
              }
            />
            <FilterField
              label="action"
              divider
              className="max-lg:border-r-0 max-lg:border-t"
              input={
                <input
                  type="text"
                  value={actionInput}
                  onChange={(e) => setActionInput(e.target.value)}
                  onBlur={applyFilters}
                  aria-label="Action"
                  placeholder="all actions"
                  className="min-w-0 w-full bg-transparent font-mono text-[12px] text-foreground placeholder:text-meta-foreground focus:outline-none max-lg:min-h-9"
                />
              }
            />
            <FilterField
              label="time"
              className="max-lg:col-span-2 max-lg:border-t max-lg:border-border-subtle"
              input={
                <div className="flex items-center gap-1.5 max-sm:grid max-sm:grid-cols-[auto_minmax(0,1fr)]">
                  <span aria-hidden="true" className="text-[12px] text-muted-foreground sm:hidden">From</span>
                  <input
                    type="datetime-local"
                    value={fromInput}
                    onChange={(e) => setFromInput(e.target.value)}
                    onBlur={applyFilters}
                    aria-label="from"
                    className="w-full min-w-0 max-w-full bg-transparent font-mono text-[11.5px] text-foreground focus:outline-none max-lg:min-h-9"
                  />
                  <span className="font-mono text-[10px] text-meta-foreground max-sm:hidden">→</span>
                  <span aria-hidden="true" className="text-[12px] text-muted-foreground sm:hidden">To</span>
                  <input
                    type="datetime-local"
                    value={toInput}
                    onChange={(e) => setToInput(e.target.value)}
                    onBlur={applyFilters}
                    aria-label="to"
                    className="w-full min-w-0 max-w-full bg-transparent font-mono text-[11.5px] text-foreground focus:outline-none max-lg:min-h-9"
                  />
                </div>
              }
            />
            <div className="flex items-center justify-end pl-2 max-lg:col-span-2">
              <button
                type="button"
                onClick={resetFilters}
                className="rounded-md px-2.5 py-1 text-[12px] text-muted-foreground hover:bg-secondary hover:text-foreground max-lg:min-h-10"
              >
                Reset filters
              </button>
            </div>
          </div>
        </form>

        {/* One set of rows for both layouts. Keep the headers available to assistive
            technology when the event and its chain status lead each narrow row. */}
        <div className="overflow-hidden rounded-md border border-border bg-card">
          <table role="table" aria-label="Audit events" className="w-full table-fixed border-collapse max-xl:block">
            <colgroup className="max-xl:hidden">
              <col style={{ width: 200 }} />
              <col style={{ width: 180 }} />
              <col style={{ width: 150 }} />
              <col />
              <col style={{ width: 120 }} />
              <col style={{ width: 110 }} />
            </colgroup>
            <thead className="bg-secondary max-xl:sr-only">
              <tr className="text-left">
                <Th>Timestamp</Th>
                <Th>Actor</Th>
                <Th>Action</Th>
                <Th>Resource</Th>
                <Th>Hash</Th>
                <Th>Chain</Th>
              </tr>
            </thead>
            <tbody role="rowgroup" className="divide-y divide-border-subtle max-xl:block">
              {isError && (
                <tr>
                  <td colSpan={6} className="p-4">
                    <ErrorState
                      message={(auditQuery.error as Error | null)?.message ?? 'Failed to load audit log'}
                      retry={() => auditQuery.refetch()}
                    />
                  </td>
                </tr>
              )}
              {isLoading && !isError && (
                <tr>
                  <td colSpan={6} className="p-4">
                    <LoadingState rows={10} />
                  </td>
                </tr>
              )}
              {isEmpty && (
                <tr>
                  <td colSpan={6} className="p-4">
                    <EmptyState
                      title="Audit log empty"
                      description="No events recorded yet for this run."
                    />
                  </td>
                </tr>
              )}
              {!isLoading &&
                !isError &&
                items.map((row, idx) => {
                  const operator = isOperator(row.actor);
                  const chain = row.chain_status ?? 'unknown';
                  // Stable key: prefer id, fall back to hash+ts, finally row index
                  // (guards against null/undefined hash producing "undefinedundefined").
                  const rowKey = row.id ?? (row.hash ? `${row.hash}-${row.ts}` : `row-${idx}-${row.ts}`);
                  return (
                    <tr
                      key={rowKey}
                      role="row"
                      className="h-[42px] hover:bg-secondary/40 max-xl:grid max-xl:h-auto max-xl:grid-cols-[minmax(0,1fr)_auto] max-xl:items-baseline max-xl:gap-x-2 max-xl:gap-y-1 max-xl:p-3"
                    >
                      <Td className="font-mono text-[11.5px] tabular-nums text-foreground max-xl:col-start-1 max-xl:row-start-4 max-xl:mt-1 max-xl:text-meta-foreground">
                        {row.ts}
                      </Td>
                      <Td
                        label="Actor"
                        className={cn(
                          'font-mono text-[11.5px] max-xl:col-span-2 max-xl:row-start-2',
                          operator ? 'text-foreground' : 'text-muted-foreground',
                        )}
                      >
                        {row.actor}
                      </Td>
                      <Td className="font-mono text-[11.5px] text-foreground max-xl:col-start-1 max-xl:row-start-1 max-xl:text-[13px] max-xl:font-medium">
                        {row.action}
                      </Td>
                      <Td label="Resource" className="text-[12px] text-foreground max-xl:col-span-2 max-xl:row-start-3">
                        {row.resource}
                      </Td>
                      <Td label="Hash" className="font-mono text-[11px] text-meta-foreground max-xl:col-start-2 max-xl:row-start-4 max-xl:text-right">
                        {safeHash(row.hash, 8)}
                      </Td>
                      <Td className="max-xl:col-start-2 max-xl:row-start-1 max-xl:text-right">
                        <span className="inline-flex items-center gap-1.5 text-[11px]">
                          <StatusDot kind={chain === 'verified' ? 'done' : chain === 'broken' ? 'failed' : 'stalled'} />
                          <span className={chain === 'verified' ? 'text-success' : chain === 'broken' ? 'text-destructive' : 'text-warning'}>
                            {chain}
                          </span>
                        </span>
                      </Td>
                    </tr>
                  );
                })}
            </tbody>
          </table>

          {/* Pagination footer */}
          {!isLoading && !isError && !isEmpty && (
            <div className="flex items-center justify-between border-t border-border bg-secondary px-3.5 py-2.5 font-mono text-[11px] text-muted-foreground max-xl:flex-wrap max-xl:gap-y-2">
              <span>
                showing{' '}
                <span className="tabular-nums text-foreground">{formatCount(items.length)}</span>{' '}
                of <span className="tabular-nums">{formatCount(total)}</span>
              </span>
              <div className="flex items-center gap-1.5 max-xl:[&>button]:min-h-10 max-sm:w-full max-sm:justify-between max-sm:[&>span]:px-0">
                <button
                  type="button"
                  onClick={() => goPage(page - 1)}
                  disabled={page <= 1}
                  className="rounded-md border border-border-subtle bg-card px-2.5 py-1 text-[11.5px] text-foreground disabled:cursor-not-allowed disabled:opacity-40 hover:bg-secondary"
                >
                  Previous
                </button>
                <span className="px-2 text-[11.5px] tabular-nums text-meta-foreground">
                  Page <span className="text-foreground">{formatCount(page)}</span> of{' '}
                  {formatCount(totalPages)}
                </span>
                <button
                  type="button"
                  onClick={() => goPage(page + 1)}
                  disabled={page >= totalPages}
                  className="rounded-md border border-border bg-card px-2.5 py-1 text-[11.5px] text-foreground disabled:cursor-not-allowed disabled:opacity-40 hover:bg-secondary"
                >
                  Next
                </button>
              </div>
            </div>
          )}
        </div>
      </div>

      {verifyOpen && (
        <VerifyChainModal
          verify={verifyQuery.data ?? null}
          loading={verifyQuery.isPending}
          error={verifyQuery.isError ? (verifyQuery.error as Error).message : null}
          reverifying={reverifyMutation.isPending}
          onReverify={(chunk) => reverifyMutation.mutate(chunk)}
          onClose={() => setVerifyOpen(false)}
        />
      )}
    </div>
  );
}

function Th({ children }: { children: React.ReactNode }) {
  return (
    <th scope="col" className="border-b border-border px-3 py-2 text-left font-mono text-[10px] uppercase tracking-[0.12em] text-meta-foreground">
      {children}
    </th>
  );
}

function Td({
  children,
  className,
  label,
}: {
  children: React.ReactNode;
  className?: string;
  label?: string;
}) {
  return (
    <td role="cell" className={cn('px-3 py-2 align-middle max-xl:min-w-0 max-xl:p-0', className)}>
      <div className="max-xl:[overflow-wrap:anywhere] xl:truncate">
        {label && <span aria-hidden="true" className="mr-1.5 font-sans text-[11px] text-meta-foreground xl:hidden">{label}</span>}
        {children}
      </div>
    </td>
  );
}

function FilterField({
  label,
  input,
  divider = false,
  className,
}: {
  label: string;
  input: React.ReactNode;
  divider?: boolean;
  className?: string;
}) {
  return (
    <div
      className={cn(
        'flex min-w-0 flex-col gap-1 px-2.5 py-1 focus-within:ring-1 focus-within:ring-ring',
        divider && 'border-r border-border-subtle',
        className,
      )}
    >
      <span className="font-mono text-[9.5px] uppercase tracking-[0.12em] text-meta-foreground">
        {label}
      </span>
      {input}
    </div>
  );
}

interface ChainStatusBannerProps {
  verify: ReturnType<typeof useQuery<ChainVerify>>;
}

function ChainStatusBanner({ verify }: ChainStatusBannerProps) {
  const containerCls =
    'mb-3.5 grid grid-cols-2 rounded-md border border-border bg-card p-3.5 max-lg:gap-y-3 lg:grid-cols-4';

  if (verify.isPending) {
    return (
      <div className={containerCls}>
        {[0, 1, 2, 3].map((i) => (
          <div
            key={i}
            className={cn('min-w-0 px-4 max-lg:px-1 max-lg:[overflow-wrap:anywhere]', i > 0 && 'lg:border-l lg:border-border-subtle')}
          >
            <LoadingState rows={1} />
          </div>
        ))}
      </div>
    );
  }

  if (verify.isError || !verify.data) {
    return (
      <div className="mb-3.5">
        <ErrorState
          message={
            (verify.error as Error | null)?.message ?? 'Failed to load chain verification status'
          }
          retry={() => verify.refetch()}
        />
      </div>
    );
  }

  const v = verify.data;
  const chainOk = v.status === 'verified';
  const chainEmpty = v.status === 'empty';
  const sigOk = !!v.sigstore_anchor;
  const headIdNum = v.head_id == null ? null : Number(v.head_id);
  const headIdLabel =
    headIdNum != null && Number.isFinite(headIdNum) ? `#${formatCount(headIdNum)}` : '-';

  const cells: Array<{
    label: string;
    value: React.ReactNode;
    sub: React.ReactNode;
  }> = [
    {
      label: 'chain status',
      value: (
        <Pill kind={chainOk ? 'success' : chainEmpty ? 'default' : 'warning'}>
          {chainOk ? '✓ verified' : v.status}
        </Pill>
      ),
      sub: (
        <span>
          rebuilt {v.last_verified_ts ? formatRelative(v.last_verified_ts) : '-'}
        </span>
      ),
    },
    {
      label: 'head',
      value: (
        <span className="font-mono text-[18px] font-medium tabular-nums text-foreground">
          {headIdLabel}
        </span>
      ),
      sub: <span className="font-mono">{safeHash(v.head_hash, 8)}</span>,
    },
    {
      label: 'sigstore anchor',
      value: (
        <span
          className={cn(
            'font-mono text-[14px]',
            sigOk ? 'text-success' : 'text-muted-foreground',
          )}
        >
          {sigOk ? 'ok' : '-'}
        </span>
      ),
      sub: <span className="truncate font-mono">{safeHash(v.sigstore_anchor, 10)}</span>,
    },
    {
      label: 'rotated chunk',
      value: (
        <span className="font-mono text-[18px] font-medium tabular-nums text-foreground">
          {v.rotated_chunk != null ? `#${formatCount(v.rotated_chunk)}` : '-'}
        </span>
      ),
      sub: (
        <span className="font-mono">
          walked {v.walked != null ? formatCount(v.walked) : '-'}
        </span>
      ),
    },
  ];

  return (
    <div className={containerCls}>
      {cells.map((c, i) => (
        <div
          key={c.label}
          className={cn('min-w-0 px-4 max-lg:px-1 max-lg:[overflow-wrap:anywhere]', i > 0 && 'lg:border-l lg:border-border-subtle')}
        >
          <div className="font-mono text-[10px] uppercase tracking-[0.12em] text-meta-foreground">
            {c.label}
          </div>
          <div className="mt-1.5 flex items-baseline gap-2">{c.value}</div>
          <div className="mt-1 truncate font-mono text-[10.5px] text-meta-foreground max-lg:whitespace-normal">
            {c.sub}
          </div>
        </div>
      ))}
    </div>
  );
}

interface VerifyChainModalProps {
  verify: ChainVerify | null;
  loading: boolean;
  error: string | null;
  reverifying: boolean;
  onReverify: (chunk: number | null) => void;
  onClose: () => void;
}

function VerifyChainModal({
  verify,
  loading,
  error,
  reverifying,
  onReverify,
  onClose,
}: VerifyChainModalProps) {
  const panel = useDrawerFocus(true, onClose);
  const reverifyChunk = verify?.rotated_chunk ?? null;

  return createPortal(
    <section
      ref={panel}
      tabIndex={-1}
      className="fixed inset-0 z-50 grid grid-cols-1 place-items-center bg-foreground/40 p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="verify-chain-title"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="w-full max-w-lg max-h-[calc(100dvh-2rem)] overflow-auto overscroll-contain rounded-md border border-border bg-card shadow-lg [overflow-wrap:anywhere]">
        <div className="flex items-center justify-between border-b border-border-subtle px-4 py-3">
          <div className="flex items-center gap-2">
            <ShieldCheck className="size-4 text-foreground" strokeWidth={1.5} />
            <h2 id="verify-chain-title" className="text-h3 text-foreground">
              Verify chain
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="grid size-7 place-items-center rounded-md text-muted-foreground hover:bg-secondary hover:text-foreground max-lg:size-10"
            aria-label="Close"
          >
            <X className="size-3.5" strokeWidth={1.5} />
          </button>
        </div>

        <div className="space-y-3 px-4 py-3.5">
          {loading && <LoadingState rows={4} />}
          {error && !loading && (
            <ErrorState message={error} retry={() => onReverify(null)} />
          )}
          {!loading && !error && verify && (
            <>
              <KV label="status">
                <Pill
                  kind={
                    verify.status === 'verified'
                      ? 'success'
                      : verify.status === 'empty'
                        ? 'default'
                        : 'warning'
                  }
                >
                  {verify.status === 'verified' ? '✓ verified' : verify.status}
                </Pill>
              </KV>
              <KV label="last verified head">
                <span className="font-mono text-[12px] tabular-nums text-foreground">
                  {verify.head_id != null
                    ? `#${formatCount(Number(verify.head_id))} · ${safeHash(verify.head_hash, 10)}`
                    : '-'}
                </span>
              </KV>
              <KV label="last verified at">
                <span className="font-mono text-[12px] text-foreground">
                  {verify.last_verified_ts
                    ? `${formatRelative(verify.last_verified_ts)} (${verify.last_verified_ts})`
                    : '-'}
                </span>
              </KV>
              <KV label="walked">
                <span className="font-mono text-[12px] tabular-nums text-foreground">
                  {verify.walked != null ? `${formatCount(verify.walked)} entries` : '-'}
                </span>
              </KV>
              <KV label="sigstore anchor">
                <span className="font-mono text-[12px] text-foreground">
                  {verify.sigstore_anchor
                    ? `ok · ${safeHash(verify.sigstore_anchor, 10)}`
                    : '-'}
                </span>
              </KV>
              <KV label="rotated chunk">
                <span className="font-mono text-[12px] text-foreground">
                  {verify.rotated_chunk != null
                    ? `#${formatCount(verify.rotated_chunk)}`
                    : '-'}
                </span>
              </KV>
            </>
          )}
        </div>

        <div className="flex flex-wrap items-center justify-end gap-2 border-t border-border-subtle bg-secondary px-4 py-3 max-lg:[&>button]:min-h-10">
          <button
            type="button"
            onClick={onClose}
            className="rounded-md border border-border bg-card px-3 py-1.5 text-[12px] text-foreground hover:bg-secondary"
          >
            Close
          </button>
          <button
            type="button"
            onClick={() => onReverify(reverifyChunk)}
            disabled={reverifying || (!verify && !error)}
            className="flex items-center gap-1.5 rounded-md border border-primary bg-primary px-3 py-1.5 text-[12px] font-medium text-primary-foreground hover:bg-primary/90 disabled:cursor-not-allowed disabled:opacity-60"
          >
            <ShieldCheck className="size-3.5" strokeWidth={1.5} />
            {reverifying
              ? 'Re-verifying…'
              : reverifyChunk != null
                ? `Re-verify from chunk #${formatCount(reverifyChunk)}`
                : 'Re-verify chain'}
          </button>
        </div>
      </div>
    </section>,
    document.body,
  );
}

function KV({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="grid grid-cols-[140px_1fr] items-center gap-3 max-sm:grid-cols-1 max-sm:gap-0.5">
      <span className="font-mono text-[10px] uppercase tracking-[0.12em] text-meta-foreground">
        {label}
      </span>
      <div className="min-w-0">{children}</div>
    </div>
  );
}
