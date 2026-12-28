import { useEffect, useLayoutEffect, useRef, type RefObject } from 'react';

function tabStops(panel: HTMLElement) {
  return Array.from(panel.querySelectorAll<HTMLElement>(
    'button, a[href], input, select, textarea, [tabindex]',
  )).filter((el) =>
    el.tabIndex >= 0 && !el.matches(':disabled') && !el.closest('[inert], [aria-hidden="true"]')
    && el.getClientRects().length > 0 && getComputedStyle(el).visibility === 'visible',
  );
}

/** For detail panels portaled to document.body, outside the app root. */
export function useDrawerFocus(
  open: boolean,
  onClose: () => void,
  returnFocusTo?: HTMLElement | null,
  fallbackFocus?: RefObject<HTMLElement | null>,
) {
  const panelRef = useRef<HTMLElement>(null);

  useLayoutEffect(() => {
    const panel = panelRef.current;
    if (!open || !panel) return;
    const trigger = returnFocusTo ?? document.activeElement;
    const root = document.getElementById('root');
    const wasInert = root?.inert;
    if (root) root.inert = true;
    // A hidden resize handle is still in the DOM at phone widths.
    (tabStops(panel)[0] ?? panel).focus();
    return () => {
      if (root) root.inert = Boolean(wasInert);
      if (trigger instanceof HTMLElement && trigger.isConnected) {
        trigger.focus();
      } else {
        fallbackFocus?.current?.focus();
      }
    };
  }, [open, returnFocusTo, fallbackFocus]);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      const panel = panelRef.current;
      if (!panel) return;
      if (event.key === 'Escape') {
        event.preventDefault();
        event.stopPropagation();
        onClose();
        return;
      }
      if (event.key !== 'Tab') return;
      // The loading state can be replaced while the drawer is open.
      const stops = tabStops(panel);
      const first = stops[0] ?? panel;
      const last = stops.at(-1) ?? panel;
      const active = document.activeElement;
      if (!panel.contains(active) || active === panel || active === (event.shiftKey ? first : last)) {
        event.preventDefault();
        (event.shiftKey ? last : first).focus();
      }
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [open, onClose]);

  return panelRef;
}
