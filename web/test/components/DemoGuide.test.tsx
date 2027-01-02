// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, expect, it } from 'vitest';
import { ReadOnlyBanner } from '@/components/ReadOnlyBanner';

beforeEach(() => window.sessionStorage.clear());
afterEach(cleanup);

it('offers a short route to existing evidence only in the read-only view', () => {
  const { rerender } = render(<ReadOnlyBanner readOnly={false} />);
  expect(screen.queryByText('Explore run evidence')).toBeNull();
  rerender(<ReadOnlyBanner readOnly />);
  const guide = screen.getByText('Explore run evidence').closest('details');
  expect(guide?.open).toBe(false);
  expect(guide?.querySelectorAll('a')).toHaveLength(5);
  const routes = [...guide!.querySelectorAll('a')].map((link) => link.getAttribute('href'));
  expect(routes).toEqual([
    '/ui/tasks', '/ui/agents', '/ui/audit', '/dashboard/review-board',
    'https://github.com/sipyourdrink-ltd/bernstein#install-and-run',
  ]);
});

it('distinguishes public mock execution, seeded examples, and receipt verification', () => {
  render(<ReadOnlyBanner readOnly />);
  const guide = screen.getByText('Explore run evidence').closest('details');
  expect(guide?.textContent).toContain('public demo');
  expect(guide?.textContent).toContain('Approvals and cost history are seeded examples');
  expect(guide?.textContent).toContain('not an independently verified run receipt');
  expect(guide?.textContent).toContain('No tests or approvals are performed by this guide');
});

it('keeps the mock disclosure and install path when details are hidden', async () => {
  render(<ReadOnlyBanner readOnly />);
  fireEvent.click(screen.getByRole('button', { name: 'Hide demo details' }));
  await waitFor(() => expect(screen.queryByText('Explore run evidence')).toBeNull());
  expect(screen.getByText('Public demo: mock agents · no model calls')).toBeTruthy();
  expect(screen.getByRole('link', { name: 'Run your own' }).getAttribute('href'))
    .toBe('https://github.com/sipyourdrink-ltd/bernstein');
  fireEvent.click(screen.getByRole('button', { name: 'Show demo details' }));
  await screen.findByText('Explore run evidence');
});
