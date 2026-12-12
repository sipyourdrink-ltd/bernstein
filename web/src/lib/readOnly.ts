// Single source of truth for the public read-only demo (BERNSTEIN_READONLY=1).
// The server reports it through /gui-meta; every write control reads it here so
// a visitor never triggers a request that is certain to answer 405.

import { useGuiMeta } from '@/lib/guiMeta';

export const READ_ONLY_TITLE = 'Read-only demo';

export interface ReadOnlyState {
  /** True once the server has said it is read-only. */
  readOnly: boolean;
  /** Spread onto a write button: disabled + tooltip + aria-disabled. */
  controlProps: { disabled?: true; 'aria-disabled'?: true; title?: string };
}

export function readOnlyControlProps(readOnly: boolean): ReadOnlyState['controlProps'] {
  return readOnly ? { disabled: true, 'aria-disabled': true, title: READ_ONLY_TITLE } : {};
}

export function useReadOnly(): boolean {
  const meta = useGuiMeta();
  return meta.data?.readonly === true;
}
