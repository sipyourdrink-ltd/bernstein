// @vitest-environment happy-dom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import Agents from '@/routes/Agents';

vi.mock('@/lib/sse', () => ({ useEventStream: () => undefined }));

const agents = [
  { session_id: 'first-session', name: 'First agent', status: 'working' },
  { session_id: 'second-session', name: 'Second agent', status: 'working' },
  { session_id: 'task-placeholder', name: 'Synthetic agent', status: 'working', synthetic: true },
];

function renderAgents(getLog: (path: string) => Response | Promise<Response>) {
  const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    const path = String(input);
    if (path.endsWith('/gui-meta')) return Response.json({ readonly: true });
    if (path.endsWith('/agents')) return Response.json(agents);
    if (path.endsWith('/logs')) return getLog(path);
    throw new Error(`Unexpected request ${path}`);
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><Agents /></QueryClientProvider>);
  return fetch;
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it('fetches, displays, and copies the selected session log in read-only mode', async () => {
  const content = 'Agent started\n  <tag>\n';
  const response = Promise.withResolvers<Response>();
  const fetch = renderAgents(() => response.promise);
  const copy = vi.spyOn(navigator.clipboard, 'writeText').mockResolvedValue(undefined);

  await screen.findByRole('button', { name: /Second agent/ });
  fireEvent.click(screen.getByRole('button', { name: /Second agent/ }));
  const trigger = screen.getByRole('button', { name: 'Open log full' });
  await waitFor(() => expect(screen.getByRole('button', { name: 'Kill session' })).toHaveProperty('disabled', true));
  expect(fetch.mock.calls.some(([path]) => String(path).endsWith('/logs'))).toBe(false);

  fireEvent.click(trigger);
  const dialog = within(await screen.findByRole('dialog', { name: 'Full agent log' }));
  expect(dialog.getByText('Second agent · second-session')).toBeTruthy();
  expect(dialog.getByText('Loading agent log…')).toBeTruthy();
  expect(dialog.getByRole('button', { name: 'Copy log' })).toHaveProperty('disabled', true);
  expect(fetch).toHaveBeenCalledWith('/api/v1/agents/second-session/logs', expect.objectContaining({ method: 'GET' }));

  response.resolve(Response.json({ session_id: 'second-session', content }));
  expect((await dialog.findByLabelText('Log content')).textContent).toBe(content);
  fireEvent.click(dialog.getByRole('button', { name: 'Copy log' }));
  await dialog.findByText('Log copied.');
  expect(copy).toHaveBeenCalledWith(content);

  fireEvent.click(dialog.getByRole('button', { name: 'Close' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  expect(screen.getByRole('button', { name: 'Open log full' })).toBe(trigger);
});

it('shows a fetch error and can retry into an empty log', async () => {
  const getLog = vi.fn()
    .mockReturnValueOnce(Response.json({ detail: 'No log for session' }, { status: 404 }))
    .mockReturnValueOnce(Response.json({ content: '' }));
  renderAgents(getLog);
  fireEvent.click(await screen.findByRole('button', { name: 'Open log full' }));

  const dialog = within(await screen.findByRole('dialog'));
  await dialog.findByText('Could not load the agent log.');
  fireEvent.click(dialog.getByRole('button', { name: 'Retry' }));
  await dialog.findByText('This log is empty.');
  expect(dialog.getByRole('button', { name: 'Copy log' })).toHaveProperty('disabled', true);
});

it('keeps the synthetic-session message and disables full logs for that session', async () => {
  const getLog = vi.fn();
  renderAgents(getLog);
  fireEvent.click(await screen.findByRole('button', { name: /Synthetic agent/ }));

  expect(screen.getByText(/log unavailable for synthetic agent/)).toBeTruthy();
  const trigger = screen.getByRole('button', { name: 'Open log full' });
  expect(trigger).toHaveProperty('disabled', true);
  trigger.click();
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(getLog).not.toHaveBeenCalled();
});
