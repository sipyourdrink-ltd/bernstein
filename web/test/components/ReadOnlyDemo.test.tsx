// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { ReadOnlyBanner, ReconnectingBanner } from '@/components/ReadOnlyBanner';
import SteeringControls from '@/components/SteeringControls';
import { ApiError, READ_ONLY_MESSAGE, apiPost } from '@/lib/api';
import { setConnectionLost } from '@/lib/connection';
import { READ_ONLY_TITLE, useReadOnly } from '@/lib/readOnly';
import { ErrorState, GoneState } from '@/lib/states';
import Tasks from '@/routes/Tasks';

vi.mock('@/lib/sse', () => ({
  useEventStream: () => undefined,
}));

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });
}

function urlOf(input: RequestInfo | URL): string {
  return typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url;
}

function mockServer(meta: Record<string, unknown>) {
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    if (urlOf(input).includes('/gui-meta')) {
      return json({ version: 'dev', commit: 'abc1234', build_time: '', ...meta });
    }
    return json({ items: [], total: 0, page: 1, page_size: 50, counts: {} });
  });
}

function wrap(children: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return (
    <MemoryRouter>
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    </MemoryRouter>
  );
}

beforeEach(() => {
  window.sessionStorage.clear();
  setConnectionLost(false);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  setConnectionLost(false);
});

function Probe() {
  return <span data-testid="ro">{String(useReadOnly())}</span>;
}

it('useReadOnly follows /gui-meta readonly', async () => {
  mockServer({ readonly: true, runner_active: true });
  render(wrap(<Probe />));
  await waitFor(() => expect(screen.getByTestId('ro').textContent).toBe('true'));
});

it('useReadOnly is false when the server does not report readonly', async () => {
  mockServer({ runner_active: true });
  const spy = globalThis.fetch as unknown as ReturnType<typeof vi.fn>;
  render(wrap(<Probe />));
  await waitFor(() => expect(spy).toHaveBeenCalled());
  expect(screen.getByTestId('ro').textContent).toBe('false');
});

it('banner shows the demo copy, repo link and collapses without disappearing', () => {
  const { rerender } = render(<ReadOnlyBanner readOnly={false} />);
  expect(screen.queryByRole('complementary')).toBeNull();

  rerender(<ReadOnlyBanner readOnly />);
  const banner = screen.getByRole('complementary', { name: 'Live demo · read-only' });
  expect(banner.textContent).toContain('mock adapter');
  expect(banner.textContent).toContain('No model is called');
  const link = screen.getByRole('link', { name: 'Run your own' });
  expect(link.getAttribute('href')).toBe('https://github.com/sipyourdrink-ltd/bernstein');

  screen.getByRole('button', { name: 'Hide demo details' }).click();
  return waitFor(() => {
    expect(screen.queryByText(/mock adapter/)).toBeNull();
    expect(screen.getByRole('complementary', { name: 'Live demo · read-only' })).toBeTruthy();
    expect(screen.getByRole('link', { name: 'Run your own' })).toBeTruthy();
  });
});

it('Tasks: write controls are disabled and no monitor-only copy shows in read-only mode', async () => {
  mockServer({ readonly: true, runner_active: false });
  render(wrap(<Tasks />));

  await screen.findByText('No tasks yet');
  expect(screen.queryByText('No tasks recorded')).toBeNull();
  expect(screen.queryByText('bernstein demo')).toBeNull();
  for (const name of ['Create task', 'New from prompt']) {
    const btn = screen.getByRole('button', { name }) as HTMLButtonElement;
    expect(btn.disabled).toBe(true);
    expect(btn.getAttribute('aria-disabled')).toBe('true');
    expect(btn.title).toBe(READ_ONLY_TITLE);
  }
});

it('SteeringControls: whole form disabled with a note in read-only mode', async () => {
  mockServer({ readonly: true });
  const { container } = render(wrap(<SteeringControls taskId="t1" />));
  await screen.findByText('Steering is disabled in the read-only demo.');
  const fieldset = container.querySelector('fieldset');
  expect(fieldset?.disabled).toBe(true);
  expect((screen.getByRole('button', { name: /^Send/ }) as HTMLButtonElement).disabled).toBe(true);
});

it('maps any 405 to the friendly read-only message', async () => {
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(
    json({ detail: 'Server is in read-only mode' }, 405),
  );
  const err = await apiPost('/tasks', { title: 'x' }).catch((e: unknown) => e);
  expect(err).toBeInstanceOf(ApiError);
  expect((err as ApiError).status).toBe(405);
  expect((err as ApiError).message).toBe(READ_ONLY_MESSAGE);
  expect((err as ApiError).message).not.toContain('405 Method');

  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('nope', { status: 405 }));
  const bare = await apiPost('/tasks').catch((e: unknown) => e);
  expect((bare as ApiError).message).toBe('This demo is read-only.');
});

it('transport failure flips the reconnecting banner and recovery clears it', async () => {
  vi.spyOn(globalThis, 'fetch').mockRejectedValueOnce(new TypeError('Failed to fetch'));
  render(<ReconnectingBanner />);
  expect(screen.queryByRole('status')).toBeNull();

  const { apiGet } = await import('@/lib/api');
  await apiGet('/health/deps').catch(() => undefined);
  await screen.findByText(/Reconnecting/);

  vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(json({ ok: true }));
  await apiGet('/health/deps');
  await waitFor(() => expect(screen.queryByText(/Reconnecting/)).toBeNull());
});

it('ErrorState shows reconnecting while the connection is lost, and "gone" on 404', async () => {
  mockServer({});
  const { rerender } = render(wrap(<ErrorState message="boom" error={new ApiError(404, null, 'nf')} />));
  expect(screen.getByText(/This item is gone/)).toBeTruthy();
  expect(screen.queryByText('boom')).toBeNull();

  rerender(wrap(<ErrorState message="boom" error={new ApiError(500, null, 'x')} />));
  expect(screen.getByText('boom')).toBeTruthy();

  // Let the in-flight /gui-meta request settle so it cannot report success later.
  await new Promise((resolve) => setTimeout(resolve, 25));
  // The server is down: every request (including /gui-meta) fails at transport level.
  vi.spyOn(globalThis, 'fetch').mockRejectedValue(new TypeError('Failed to fetch'));
  setConnectionLost(true);
  rerender(wrap(<ErrorState message="boom" error={new ApiError(502, null, 'x')} />));
  await screen.findByText('Reconnecting…');
  expect(screen.queryByText('boom')).toBeNull();
});

it('GoneState explains the reset in the demo and offers a way back', async () => {
  mockServer({ readonly: true });
  const back = vi.fn();
  render(wrap(<GoneState onBack={back} backLabel="Back to tasks" />));
  await screen.findByText('This item is gone — the demo board was reset.');
  screen.getByRole('button', { name: 'Back to tasks' }).click();
  expect(back).toHaveBeenCalled();
});
