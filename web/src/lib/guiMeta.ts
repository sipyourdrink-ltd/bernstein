import { useQuery } from '@tanstack/react-query';
import { apiGet } from '@/lib/api';

export type GuiMeta = {
  version: string;
  commit: string;
  build_time: string;
  runner_active?: boolean;
  /** Server runs with BERNSTEIN_READONLY=1: every write answers 405. */
  readonly?: boolean;
};

export function useGuiMeta(enabled = true) {
  return useQuery({
    queryKey: ['gui-meta'],
    queryFn: () => apiGet<GuiMeta>('/gui-meta'),
    enabled,
    retry: 3,
    retryDelay: (attempt) => Math.min(1000 * 2 ** attempt, 30_000),
    staleTime: 15_000,
    refetchInterval: 30_000,
  });
}

export const REPO_URL = 'https://github.com/sipyourdrink-ltd/bernstein';

const COMMIT_RE = /^[0-9a-f]{7,40}$/i;

/**
 * Link for the sidebar build chip: the exact commit the server runs when it
 * reports one, otherwise the repository root.
 */
export function buildSourceUrl(meta?: Pick<GuiMeta, 'commit'>): string {
  const commit = meta?.commit?.trim() ?? '';
  return COMMIT_RE.test(commit) ? `${REPO_URL}/tree/${commit}` : REPO_URL;
}

export function formatGuiMetaLabel(query: {
  data?: GuiMeta;
  isFetching: boolean;
  isFetched: boolean;
  isError: boolean;
}): string {
  if (query.data) {
    // A server without git metadata reports "unknown"; only a real hash is shown.
    const sha = query.data.commit?.trim() ?? '';
    const commit = COMMIT_RE.test(sha) ? ` · ${sha.slice(0, 7)}` : '';
    return `v${query.data.version}${commit}`;
  }
  // While the very first fetch is still in flight show "connecting…"; once
  // every retry is exhausted, fall back to "version unknown" so the chip
  // doesn't pretend to still be working.
  if (query.isFetching && !query.isFetched) return 'connecting…';
  if (query.isError) return 'version unknown';
  return 'connecting…';
}
