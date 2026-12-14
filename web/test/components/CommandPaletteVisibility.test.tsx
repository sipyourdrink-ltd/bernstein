// @vitest-environment happy-dom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { CommandPalette } from '@/components/CommandPalette';

const nav = ['Tasks', 'Agents', 'Approvals', 'Audit', 'Governance', 'Costs', 'Missions', 'Fleet', 'Settings']
  .map((label) => ({ label, to: `/${label.toLowerCase()}` }));

function mountPalette() {
  const props = { nav, externalNav: [], onClose: vi.fn(), onNavigate: vi.fn() };
  const view = render(<CommandPalette {...props} open />);
  return { ...props, setOpen: (open: boolean) => view.rerender(<CommandPalette {...props} open={open} />) };
}

function mockMobileResults() {
  const list = screen.getByRole('list');
  // happy-dom has no layout. Model a 667 × 320 CSS px viewport, 48dvh cap,
  // 44 px mobile rows, and 4 px of padding at each end of the results list.
  const viewport = new DOMRect(8, 48, 651, 153.6);
  const rowHeight = 44;
  const padding = 4;
  let scrollTop = 0;
  const scrollHeight = () => list.children.length * rowHeight + 2 * padding;
  const clampOffset = (offset: number) => Math.max(0, Math.min(offset, scrollHeight() - viewport.height));
  Object.defineProperties(list, {
    clientHeight: { get: () => Math.round(Math.min(scrollHeight(), viewport.height)), configurable: true },
    scrollHeight: { get: scrollHeight, configurable: true },
    scrollTop: {
      get: () => (scrollTop = clampOffset(scrollTop)),
      set: (offset: number) => { scrollTop = clampOffset(offset); },
      configurable: true,
    },
  });
  const realRect = HTMLElement.prototype.getBoundingClientRect;
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    if (this === list) {
      return new DOMRect(viewport.x, viewport.y, viewport.width, Math.min(scrollHeight(), viewport.height));
    }
    const row = this.closest('li');
    if (row?.parentElement === list) {
      const index = Array.from(list.children).indexOf(row);
      const y = viewport.top + padding + index * rowHeight - list.scrollTop;
      return new DOMRect(viewport.x, y, viewport.width, rowHeight);
    }
    return realRect.call(this);
  });
  const result = (label: string) => within(list).getByRole('button', { name: new RegExp(`^${label}\\b`) });
  const input = screen.getByRole<HTMLInputElement>('textbox', { name: 'Find a view' });
  const press = (key: string, count = 1) => {
    for (let i = 0; i < count; i++) fireEvent.keyDown(input, { key });
  };
  const expectVisible = (label: string) => {
    const row = result(label).getBoundingClientRect();
    const clip = list.getBoundingClientRect();
    expect(row.top).toBeGreaterThanOrEqual(clip.top - 0.01);
    expect(row.bottom).toBeLessThanOrEqual(clip.bottom + 0.01);
  };
  return { list, input, press, expectVisible };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

it('reveals the fifth mobile result before Enter navigates while focus stays on search', () => {
  const { onNavigate } = mountPalette();
  const { list, input, press, expectVisible } = mockMobileResults();
  expect(list.scrollTop).toBe(0);
  expectVisible('Tasks');

  press('ArrowDown', 4);

  expect(document.activeElement).toBe(input);
  expect(onNavigate).not.toHaveBeenCalled();
  expectVisible('Governance');
  press('Enter');
  expect(onNavigate).toHaveBeenCalledExactlyOnceWith('/governance');
});

it('reveals the preceding result after scrolling to the bottom of the list', () => {
  const { onNavigate } = mountPalette();
  const { list, input, press, expectVisible } = mockMobileResults();
  press('ArrowDown', 8);
  list.scrollTop = list.scrollHeight;

  press('ArrowUp', 3);

  expect(document.activeElement).toBe(input);
  expectVisible('Costs');
  press('Enter');
  expect(onNavigate).toHaveBeenCalledExactlyOnceWith('/costs');
});

it('reveals the reset selection when filtering and starts on the first result after reopening', () => {
  const { onNavigate, setOpen } = mountPalette();
  const { list, input, press, expectVisible } = mockMobileResults();
  press('ArrowDown', 8);
  list.scrollTop = list.scrollHeight;

  fireEvent.change(input, { target: { value: 't' } });

  expect(list.children.length).toBeGreaterThan(4);
  expect(document.activeElement).toBe(input);
  expectVisible('Tasks');
  press('Enter');
  expect(onNavigate).toHaveBeenCalledExactlyOnceWith('/tasks');

  setOpen(false);
  setOpen(true);
  const reopenedInput = screen.getByRole<HTMLInputElement>('textbox', { name: 'Find a view' });
  expect(reopenedInput.value).toBe('');
  expect(document.activeElement).toBe(reopenedInput);
  fireEvent.keyDown(reopenedInput, { key: 'Enter' });
  expect(onNavigate.mock.calls).toEqual([['/tasks'], ['/tasks']]);
});
