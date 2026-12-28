// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import AppShell from '@/components/AppShell';
import { setConnectionLost } from '@/lib/connection';
import Approvals from '@/routes/Approvals';

vi.mock('@/lib/sse', () => ({ useEventStream: () => undefined }));

let client: QueryClient;
beforeEach(() => {
  vi.useFakeTimers();
  setConnectionLost(false);
  client = new QueryClient({ defaultOptions: { queries: { staleTime: 5_000, retry: 2 } } });
});

afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
  setConnectionLost(false);
  vi.useRealTimers();
});

function showQueue() {
  const server = { offline: false, queueDown: false };
  const calls: string[] = [];
  vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    const url = String(input);
    calls.push(url);
    // Stagger real query completions so that successes interleave with queue errors.
    const queue = url.endsWith('/approvals/queue');
    await new Promise((resolve) => setTimeout(resolve, queue ? 10 : 20));
    const status = server.offline || (queue && server.queueDown) ? 503 : 200;
    return Response.json(queue ? { pending: [] } : { runner_active: true }, { status });
  });
  render(
    <MemoryRouter initialEntries={['/approvals']}>
      <QueryClientProvider client={client}>
        <AppShell>
          <Approvals />
        </AppShell>
      </QueryClientProvider>
    </MemoryRouter>,
  );
  return { server, calls, count: (path: string) => calls.filter((url) => url.endsWith(path)).length };
}

async function advance(ms: number) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

it('bounds retries when only approvals are down and recovers on a manual click', async () => {
  const { server, calls, count } = showQueue();
  await advance(100);
  expect(screen.getByRole('heading', { name: 'Approvals queue' })).toBeTruthy();
  calls.length = 0;
  server.queueDown = true;
  void client.invalidateQueries({ queryKey: ['approvals', 'queue'] });
  await advance(100);
  // A routine background health response interleaves with the failing queue.
  void client.refetchQueries({ queryKey: ['health', 'deps'] });
  for (let elapsed = 100; elapsed < 9_000; elapsed += 100) await advance(100);
  expect(calls.length).toBeLessThanOrEqual(9);
  expect(count('/approvals/queue')).toBeLessThanOrEqual(4);
  expect(count('/agents')).toBe(0);
  expect(screen.getByText('Could not load approvals')).toBeTruthy();
  expect(screen.queryByText(/Reconnecting/)).toBeNull();
  server.queueDown = false;
  const before = count('/approvals/queue');
  fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
  // Check the click synchronously. No clock advance can let a poll satisfy it.
  expect(count('/approvals/queue')).toBe(before + 1);
  await advance(100);
  expect(screen.getByRole('heading', { name: 'Approvals queue' })).toBeTruthy();
});

it('refreshes the board once the server comes back', async () => {
  const { server, calls, count } = showQueue();
  await advance(100);
  calls.length = 0;
  server.offline = true;
  void client.invalidateQueries({ queryKey: ['approvals', 'queue'] });
  await advance(100);
  await advance(100);
  expect(screen.getByText(/server may be restarting/)).toBeTruthy();
  expect(count('/agents')).toBe(0);
  expect(count('/health/deps')).toBe(1);
  server.offline = false;
  await advance(5_000);
  await advance(100);
  expect(screen.queryByText(/Reconnecting/)).toBeNull();
  expect(count('/agents')).toBe(1);
  await advance(1_000);
  expect(count('/agents')).toBe(1);
  expect(screen.getByRole('heading', { name: 'Approvals queue' })).toBeTruthy();
});

it('keeps automatic polling bounded during a sustained partial outage', async () => {
  const { server, calls, count } = showQueue();
  await advance(100);
  calls.length = 0;
  server.queueDown = true;
  for (let i = 0; i < 40; i++) await advance(1_000);
  expect(count('/approvals/queue')).toBeGreaterThan(4);
  expect(count('/approvals/queue')).toBeLessThanOrEqual(16);
  expect(count('/agents')).toBeLessThanOrEqual(2);
  expect(calls.length).toBeLessThanOrEqual(40);
  server.queueDown = false;
  await advance(11_000);
  expect(screen.getByRole('heading', { name: 'Approvals queue' })).toBeTruthy();
});
