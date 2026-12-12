// Open/close state for the phone navigation drawer.
//
// Below Tailwind's `md` breakpoint the shell's sidebar becomes a drawer that a
// button in the top bar opens. Everything that is not markup lives here so the
// shell stays readable and the behaviour can be tested without a layout engine:
//
//   - the drawer closes on any route change, on Escape, and when the viewport
//     grows to the desktop layout (where the sidebar is a permanent column);
//   - while it is open the page behind it does not scroll;
//   - focus moves into the drawer on open and back to the toggle on close, so a
//     keyboard or screen-reader user is never left on an element that has just
//     been hidden.
import { useCallback, useEffect, useRef, useState, type RefObject } from 'react';

/** `md`: from this width up the sidebar is a permanent column, not a drawer. */
export const DESKTOP_NAV_QUERY = '(min-width: 768px)';

export interface MobileNav {
  open: boolean;
  openNav: () => void;
  closeNav: () => void;
  /** The top-bar button that opens the drawer; focus returns here on close. */
  toggleRef: RefObject<HTMLButtonElement | null>;
  /** The drawer panel itself. */
  panelRef: RefObject<HTMLElement | null>;
  /** The close button inside the drawer; it takes focus when the drawer opens. */
  closeRef: RefObject<HTMLButtonElement | null>;
}

export function useMobileNav(pathname: string): MobileNav {
  const [open, setOpen] = useState(false);
  const toggleRef = useRef<HTMLButtonElement | null>(null);
  const panelRef = useRef<HTMLElement | null>(null);
  const closeRef = useRef<HTMLButtonElement | null>(null);
  const wasOpen = useRef(false);

  const openNav = useCallback(() => setOpen(true), []);
  const closeNav = useCallback(() => setOpen(false), []);

  // A new screen is a new context: leave the drawer behind.
  useEffect(() => {
    setOpen(false);
  }, [pathname]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setOpen(false);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [open]);

  // Rotating a tablet or widening a window flips to the permanent sidebar; an
  // "open" drawer must not linger as hidden state or keep the page locked.
  useEffect(() => {
    if (!open || typeof window.matchMedia !== 'function') return;
    const query = window.matchMedia(DESKTOP_NAV_QUERY);
    const onChange = (e: MediaQueryListEvent) => {
      if (e.matches) setOpen(false);
    };
    query.addEventListener('change', onChange);
    return () => query.removeEventListener('change', onChange);
  }, [open]);

  // The page behind a modal drawer must not scroll under the user's thumb.
  useEffect(() => {
    if (!open) return;
    const previous = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.body.style.overflow = previous;
    };
  }, [open]);

  useEffect(() => {
    if (open) {
      wasOpen.current = true;
      closeRef.current?.focus();
      return;
    }
    if (!wasOpen.current) return;
    wasOpen.current = false;
    // Closing hides the drawer, which drops focus to <body>. Hand it back to
    // the toggle, unless the user has already moved on to something else.
    const active = document.activeElement;
    if (!active || active === document.body || panelRef.current?.contains(active)) {
      toggleRef.current?.focus();
    }
  }, [open]);

  return { open, openNav, closeNav, toggleRef, panelRef, closeRef };
}
