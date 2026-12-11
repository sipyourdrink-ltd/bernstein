// @vitest-environment happy-dom
//
// The phone navigation drawer: the top-bar toggle, the backdrop, and everything
// that must close it again. happy-dom has no layout engine, so these tests pin
// the behaviour (state, ARIA, focus) and the class contract that keeps the
// desktop sidebar as it was. Whether a page then actually fits a phone is a
// layout question; scripts/smoke_webui.py measures that in a real browser
// (check_phone_layout).
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter, useLocation, useNavigate } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import AppShell, { SIDEBAR_ID } from '@/components/AppShell';
import { ThemeProvider } from '@/components/ThemeProvider';
import { DESKTOP_NAV_QUERY } from '@/lib/useMobileNav';

vi.mock('@/lib/sse', () => ({
  useEventStream: () => undefined,
}));

function json(body: unknown) {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'content-type': 'application/json' },
  });
}

type MediaListener = (event: { matches: boolean }) => void;
const mediaListeners = new Map<string, Set<MediaListener>>();
const realMatchMedia = window.matchMedia;

/** A controllable matchMedia: `growToDesktop()` fires the md-breakpoint change. */
function installMatchMedia() {
  mediaListeners.clear();
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    writable: true,
    value: (query: string) => ({
      media: query,
      matches: false,
      onchange: null,
      addEventListener: (_type: string, cb: MediaListener) => {
        const set = mediaListeners.get(query) ?? new Set<MediaListener>();
        set.add(cb);
        mediaListeners.set(query, set);
      },
      removeEventListener: (_type: string, cb: MediaListener) => {
        mediaListeners.get(query)?.delete(cb);
      },
      addListener: () => undefined,
      removeListener: () => undefined,
      dispatchEvent: () => false,
    }),
  });
}

function growToDesktop() {
  act(() => {
    for (const cb of mediaListeners.get(DESKTOP_NAV_QUERY) ?? []) cb({ matches: true });
  });
}

// Lets a test change the route the way the browser's back button or the ⌘K palette would,
// i.e. without a tap on a drawer link.
const router: { go: (to: string) => void | Promise<void> } = { go: () => undefined };

function PathProbe() {
  const navigate = useNavigate();
  router.go = (to) => navigate(to);
  return <span data-testid="path">{useLocation().pathname}</span>;
}

function mount(initialPath = '/tasks') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <ThemeProvider defaultTheme="light" storageKey="nav-test-theme">
      <MemoryRouter initialEntries={[initialPath]}>
        <QueryClientProvider client={client}>
          <AppShell>
            <PathProbe />
          </AppShell>
        </QueryClientProvider>
      </MemoryRouter>
    </ThemeProvider>,
  );
}

const toggle = () => screen.getByRole('button', { name: 'Open navigation menu' });
const drawer = () => document.getElementById(SIDEBAR_ID) as HTMLElement;
const backdrop = () => screen.queryByTestId('nav-backdrop');
const main = () => document.querySelector('main') as HTMLElement;

beforeEach(() => {
  installMatchMedia();
  vi.spyOn(globalThis, 'fetch').mockImplementation(async () => json({}));
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  Object.defineProperty(window, 'matchMedia', { configurable: true, writable: true, value: realMatchMedia });
  document.body.style.overflow = '';
});

it('starts closed, with the toggle wired to the sidebar by id', () => {
  mount();
  expect(drawer()).toBeTruthy();
  expect(drawer().tagName).toBe('ASIDE');
  expect(drawer().contains(screen.getByRole('navigation'))).toBe(true);
  expect(toggle().getAttribute('aria-controls')).toBe(SIDEBAR_ID);
  expect(toggle().getAttribute('aria-expanded')).toBe('false');
  expect(drawer().dataset.navOpen).toBe('false');
  expect(backdrop()).toBeNull();
  expect(main().hasAttribute('inert')).toBe(false);
});

it('the toggle opens the drawer: backdrop, inert page, locked scroll, focus inside', () => {
  mount();
  fireEvent.click(toggle());

  expect(toggle().getAttribute('aria-expanded')).toBe('true');
  expect(drawer().dataset.navOpen).toBe('true');
  expect(backdrop()).not.toBeNull();
  // The page behind a modal drawer is out of reach for focus, taps and screen readers.
  expect(main().hasAttribute('inert')).toBe(true);
  expect(document.body.style.overflow).toBe('hidden');
  expect(document.activeElement).toBe(within(drawer()).getByRole('button', { name: 'Close navigation menu' }));
});

it('Escape closes the drawer, unlocks the page and returns focus to the toggle', () => {
  mount();
  fireEvent.click(toggle());
  fireEvent.keyDown(window, { key: 'Escape' });

  expect(toggle().getAttribute('aria-expanded')).toBe('false');
  expect(drawer().dataset.navOpen).toBe('false');
  expect(backdrop()).toBeNull();
  expect(main().hasAttribute('inert')).toBe(false);
  expect(document.body.style.overflow).toBe('');
  expect(document.activeElement).toBe(toggle());
});

it('other keys leave it open', () => {
  mount();
  fireEvent.click(toggle());
  fireEvent.keyDown(window, { key: 'a' });
  expect(drawer().dataset.navOpen).toBe('true');
});

it('a tap on the backdrop closes it', () => {
  mount();
  fireEvent.click(toggle());
  fireEvent.click(backdrop() as HTMLElement);
  expect(drawer().dataset.navOpen).toBe('false');
  expect(backdrop()).toBeNull();
});

it('the close button inside the drawer closes it', () => {
  mount();
  fireEvent.click(toggle());
  fireEvent.click(within(drawer()).getByRole('button', { name: 'Close navigation menu' }));
  expect(drawer().dataset.navOpen).toBe('false');
  expect(document.activeElement).toBe(toggle());
});

it('following a link to another screen closes it', () => {
  mount('/tasks');
  fireEvent.click(toggle());
  fireEvent.click(within(drawer()).getByRole('link', { name: 'Costs' }));

  expect(screen.getByTestId('path').textContent).toBe('/costs');
  expect(drawer().dataset.navOpen).toBe('false');
  expect(backdrop()).toBeNull();
});

it('tapping the link of the screen you are already on still closes it', () => {
  mount('/tasks');
  fireEvent.click(toggle());
  fireEvent.click(within(drawer()).getByRole('link', { name: 'Tasks' }));

  expect(screen.getByTestId('path').textContent).toBe('/tasks');
  expect(drawer().dataset.navOpen).toBe('false');
});

it('a route change that did not come from a drawer link (back button, palette jump) closes it', async () => {
  mount('/tasks');
  fireEvent.click(toggle());
  expect(drawer().dataset.navOpen).toBe('true');

  await act(async () => {
    await router.go('/audit');
  });

  expect(screen.getByTestId('path').textContent).toBe('/audit');
  expect(drawer().dataset.navOpen).toBe('false');
  expect(main().hasAttribute('inert')).toBe(false);
  expect(document.body.style.overflow).toBe('');
});

it('growing the viewport to the desktop layout closes an open drawer', () => {
  mount();
  fireEvent.click(toggle());
  expect(drawer().dataset.navOpen).toBe('true');

  growToDesktop();

  expect(drawer().dataset.navOpen).toBe('false');
  expect(document.body.style.overflow).toBe('');
  expect(main().hasAttribute('inert')).toBe(false);
});

it('stops listening for the breakpoint once the drawer is closed', () => {
  mount();
  fireEvent.click(toggle());
  expect(mediaListeners.get(DESKTOP_NAV_QUERY)?.size).toBe(1);
  fireEvent.keyDown(window, { key: 'Escape' });
  expect(mediaListeners.get(DESKTOP_NAV_QUERY)?.size ?? 0).toBe(0);
});

it('opening the drawer dismisses the user menu', () => {
  mount();
  fireEvent.click(screen.getByRole('button', { name: 'User menu' }));
  expect(screen.getByRole('menu')).toBeTruthy();
  fireEvent.click(toggle());
  expect(screen.queryByRole('menu')).toBeNull();
});

it('keeps the desktop sidebar exactly as it was: phone behaviour is gated on max-md', () => {
  mount();
  const sidebarClasses = drawer().className.split(/\s+/);
  // The permanent desktop column.
  for (const cls of ['sticky', 'top-0', 'h-screen', 'self-start', 'w-[220px]', 'shrink-0']) {
    expect(sidebarClasses).toContain(cls);
  }
  // Every drawer-only utility is scoped to below md, so none of it applies from md up.
  const drawerOnly = sidebarClasses.filter((cls) =>
    /(^|:)(fixed|inset-y-0|translate-x-0|-translate-x-full|invisible|visible|h-dvh|z-40|transition-\[)/.test(cls),
  );
  expect(drawerOnly.length).toBeGreaterThan(0);
  for (const cls of drawerOnly) expect(cls.startsWith('max-md:')).toBe(true);

  // The controls that only make sense on a phone never show from md up.
  expect(toggle().className).toContain('md:hidden');
  fireEvent.click(toggle());
  expect(backdrop()?.className).toContain('md:hidden');
  expect(within(drawer()).getByRole('button', { name: 'Close navigation menu' }).className).toContain('md:hidden');
});

it('the jump-to button keeps its text for screen readers when it shrinks to an icon', () => {
  mount();
  const jump = screen.getByRole('button', { name: /Jump to/ });
  expect(jump.className).toContain('min-w-[220px]');
  expect(within(jump).getByText('Jump to…').className).toContain('max-md:sr-only');
});
