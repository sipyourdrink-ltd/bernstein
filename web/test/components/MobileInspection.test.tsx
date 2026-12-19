// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { afterEach, expect, it, vi } from 'vitest';
import Agents from '@/routes/Agents';
import Approvals from '@/routes/Approvals';
import Audit from '@/routes/Audit';

vi.mock('@/lib/sse', () => ({ useEventStream: () => undefined }));

function inspect(route: ReactNode, readonly = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => {
    throw new Error('Unexpected network request');
  });
  client.setQueryData(['gui-meta'], { readonly });
  const show = () => render(
    <MemoryRouter>
      <QueryClientProvider client={client}>{route}</QueryClientProvider>
    </MemoryRouter>,
  );
  return { client, fetch, show };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

const agents = ['One', 'Two'].map((name) => ({
  session_id: 'session-' + name, name, status: 'running', role: 'worker',
}));

it.each([0, 1])('closes a vanished session with %i peers left and never retargets Kill', async (count) => {
  vi.spyOn(window, 'matchMedia').mockReturnValue({
    matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn(),
  } as unknown as MediaQueryList);
  const { client, fetch, show } = inspect(<Agents />);
  client.setQueryData(['agents'], agents);
  show();
  fireEvent.click(screen.getByRole('button', { name: /Two/ }));
  const panel = screen.getByRole('dialog', { name: 'Two' });
  expect((within(panel).getByRole('button', { name: 'Kill session' }) as HTMLButtonElement).disabled).toBe(false);
  act(() => { client.setQueryData(['agents'], agents.slice(0, count)); });
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(document.activeElement).toBe(screen.getByRole('heading', { name: 'Agents' }));
  act(() => { client.setQueryData(['agents'], agents); });
  await screen.findByRole('button', { name: /Two/ });
  const remaining = screen.getByRole('button', { name: /One/ });
  expect(screen.queryByRole('button', { name: 'Kill session' })).toBeNull();
  expect(remaining.hasAttribute('aria-current')).toBe(false);
  fireEvent.click(remaining);
  expect(screen.getByRole('dialog', { name: 'One' })).toBeTruthy();
  fireEvent.keyDown(window, { key: 'Escape' });
  expect(document.activeElement).toBe(remaining);
  expect(fetch).not.toHaveBeenCalled();
});

it('keeps queue navigation and the whole diff available without enabling demo decisions', async () => {
  const { client, fetch, show } = inspect(<Approvals />, true);
  const pending = agents.map(({ name, session_id }) => ({
    id: name, session_id, tool_name: 'write', agent_role: 'worker',
    created_at: Date.now() / 1000, ttl_seconds: 300, nonce: 'fixture',
    tool_args: { path: 'project/' + name, diff: '+line-' + name },
  }));
  client.setQueryData(['approvals', 'queue'], { pending });
  show();
  const queue = within(screen.getByRole('list', { name: 'Pending approvals' }));
  const first = queue.getByRole('button', { name: /session-One/ });
  const second = queue.getByRole('button', { name: /session-Two/ });
  fireEvent.keyDown(first, { key: 'ArrowDown' });
  expect(document.activeElement).toBe(second);
  expect(second.getAttribute('aria-current')).toBe('true');
  expect(second.getAttribute('aria-keyshortcuts')).toBe('ArrowUp ArrowDown');
  const diff = screen.getByLabelText('Approval diff');
  expect(diff.textContent).toBe('+line-Two');
  expect(diff.tabIndex).toBe(0);
  for (const name of ['Approve once', 'Deny']) {
    expect((screen.getByRole('button', { name }) as HTMLButtonElement).disabled).toBe(true);
  }
  fireEvent.keyDown(second, { key: 'a' });
  fireEvent.keyDown(second, { key: 'd' });
  await act(async () => {});
  expect(fetch).not.toHaveBeenCalled();
});

it('keeps every audit field, reports the actual chain status and returns focus on Escape', () => {
  const { client, fetch, show } = inspect(<Audit />, true);
  const entry = {
    ts: '2026-01-02T03:04:05Z', actor: 'worker-1', action: 'task_queued',
    resource: 'project/queue', hash: '0123456789abcdef', chain_status: 'broken',
  };
  client.setQueryData(['audit', '/audit?page=1&page_size=25'], {
    items: [entry, { ...entry, id: '2', chain_status: undefined }], total: 2,
  });
  client.setQueryData(['audit', 'verify'], { status: 'broken', walked: 2, head_id: 2 });
  show();
  const table = within(screen.getByRole('table', { name: 'Audit events' }));
  const rows = table.getAllByRole('row');
  expect(rows).toHaveLength(3);
  expect(within(rows[1]).getAllByRole('cell')).toHaveLength(6);
  for (const field of [entry.ts, entry.actor, entry.action, entry.resource, '01234567…', 'broken']) {
    expect(rows[1].textContent).toContain(field);
  }
  expect(rows[2].textContent).toContain('unknown');
  const filters = screen.getByRole('button', { name: 'Filters' });
  fireEvent.click(filters);
  expect(filters.getAttribute('aria-expanded')).toBe('true');
  expect(screen.getByRole('textbox', { name: 'Actor' })).toBeTruthy();
  expect((screen.getByRole('button', { name: 'Export' }) as HTMLButtonElement).disabled).toBe(true);
  const verify = screen.getByRole('button', { name: 'Verify chain' });
  fireEvent.click(verify);
  expect(screen.getByRole('dialog', { name: 'Verify chain' }).contains(document.activeElement)).toBe(true);
  fireEvent.keyDown(window, { key: 'Escape' });
  expect(document.activeElement).toBe(verify);
  expect(fetch).not.toHaveBeenCalled();
});
