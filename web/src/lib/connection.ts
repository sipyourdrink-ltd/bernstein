// Tiny connection-state store. api() reports every transport outcome here so
// the shell can show a calm "Reconnecting…" state (and screens can soften their
// error panels) while the server restarts, instead of red errors and blanks.

import { useSyncExternalStore } from 'react';

let lost = false;
const listeners = new Set<() => void>();

export function setConnectionLost(next: boolean): void {
  if (lost === next) return;
  lost = next;
  for (const l of listeners) l();
}

export function isConnectionLost(): boolean {
  return lost;
}

function subscribe(cb: () => void): () => void {
  listeners.add(cb);
  return () => {
    listeners.delete(cb);
  };
}

export function useConnectionLost(): boolean {
  return useSyncExternalStore(subscribe, isConnectionLost, () => false);
}

/** Gateway statuses a proxy returns while the upstream server restarts. */
export function isUpstreamDown(status: number): boolean {
  return status === 502 || status === 503 || status === 504;
}
