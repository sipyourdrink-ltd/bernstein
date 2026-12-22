// @vitest-environment happy-dom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { parseLine } from '@/components/logs/parseLine';
import { TaskLogsPanel } from '@/components/logs/TaskLogsPanel';
import { useTaskLogStream } from '@/components/logs/useTaskLogStream';

vi.mock('@/components/logs/useTaskLogStream');

const ROW_HEIGHT = 20;
const VIEWPORT_HEIGHT = 100;
const VIEWPORT_WIDTH = 120;
const CHAR_WIDTH = 10;
const NEEDLE = 'NEEDLE';
const HIT_INDEX = 37;

let rowCount = 0;
let style: HTMLStyleElement;

function setStream(lines: string[]) {
  rowCount = lines.length;
  vi.mocked(useTaskLogStream).mockReturnValue({
    lines: lines.map((line, index) => parseLine(line, index, 0)),
    totalLines: rowCount,
    totalBytes: lines.join('\n').length,
    phase: 'live',
    pendingCount: 0,
    completeStatus: null,
    flushPending: vi.fn(),
    clear: vi.fn(),
  });
}

function makeLines(count: number, start = 0) {
  return Array.from({ length: count }, (_, index) => `event ${start + index}`);
}

function mountTail() {
  const lines = makeLines(40);
  lines[HIT_INDEX] = NEEDLE;
  setStream(lines);
  const panel = render(<TaskLogsPanel taskId="fixture" />);
  const log = screen.getByRole('log');
  fireEvent.scroll(log);
  expect(log.scrollTop).toBe(lines.length * ROW_HEIGHT - VIEWPORT_HEIGHT);
  expect(screen.getByRole('button', { name: 'follow' }).getAttribute('aria-pressed')).toBe('true');
  expectRowInView(log);
  return { panel, log, lines };
}

function searchFor(query: string) {
  const input = screen.getByRole('textbox', { name: 'Search logs' });
  act(() => input.focus());
  fireEvent.change(input, { target: { value: query } });
  expect(screen.getByText('1/1')).toBeTruthy();
  return input;
}

function expectRowInView(log: HTMLElement) {
  const top = HIT_INDEX * ROW_HEIGHT - log.scrollTop;
  expect(top).toBeGreaterThanOrEqual(0);
  expect(top + ROW_HEIGHT).toBeLessThanOrEqual(log.clientHeight);
  expect(screen.getByText(NEEDLE).closest('[role="listitem"]')).toBeTruthy();
}

beforeEach(() => {
  // Happy DOM exposes scrolling and DOMRects without a layout engine. Give the
  // fixture a viewport, clamped scrollTop, and monospace text fragment bounds.
  style = document.createElement('style');
  style.textContent = `
    [role="log"] { overflow-x: auto; }
    [role="log"] > [aria-hidden="true"] { height: ${ROW_HEIGHT}px; }
  `;
  document.head.append(style);

  vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockImplementation(function (this: HTMLElement) {
    return this.matches('[role="log"]') ? VIEWPORT_WIDTH : 0;
  });
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockImplementation(function (this: HTMLElement) {
    if (this === document.documentElement) return 1000;
    return this.matches('[role="log"]') ? VIEWPORT_WIDTH : 0;
  });
  vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockImplementation(function (this: HTMLElement) {
    return this.matches('[role="log"]') ? VIEWPORT_HEIGHT : 0;
  });
  vi.spyOn(Element.prototype, 'scrollHeight', 'get').mockImplementation(function (this: Element) {
    return this.matches('[role="log"]') ? rowCount * ROW_HEIGHT : 0;
  });
  const setScrollTop = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollTop')!.set!;
  vi.spyOn(Element.prototype, 'scrollTop', 'set').mockImplementation(function (this: Element, value) {
    if (this.matches('[role="log"]')) {
      value = Math.max(0, Math.min(value, this.scrollHeight - this.clientHeight));
    }
    setScrollTop.call(this, value);
  });

  const getBounds = Element.prototype.getBoundingClientRect;
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    if (this.matches('[role="log"]')) return new DOMRect(0, 0, VIEWPORT_WIDTH, VIEWPORT_HEIGHT);
    const log = this.closest('[role="log"]');
    if (log && this.matches('mark')) {
      const row = this.closest('[role="listitem"]')!;
      // Measure the physical text prefix up to this ANSI fragment.
      const range = document.createRange();
      range.setStart(row, 0);
      range.setEndBefore(this);
      const left = range.toString().length * CHAR_WIDTH - log.scrollLeft;
      return new DOMRect(left, 0, (this.textContent?.length ?? 0) * CHAR_WIDTH, ROW_HEIGHT);
    }
    return getBounds.call(this);
  });
});

afterEach(() => {
  cleanup();
  style.remove();
  vi.restoreAllMocks();
});

it('keeps a sole already-visible search hit in view after a screen of unrelated appends', () => {
  const { panel, log, lines } = mountTail();
  searchFor(NEEDLE);
  expectRowInView(log);

  const appended = makeLines(VIEWPORT_HEIGHT / ROW_HEIGHT + 1, lines.length);
  setStream([...lines, ...appended]);
  panel.rerender(<TaskLogsPanel taskId="fixture" />);
  fireEvent.scroll(log);

  expect(screen.getByText('1/1')).toBeTruthy();
  expectRowInView(log);

  fireEvent.click(screen.getByRole('button', { name: /Jump to bottom/ }));
  expect(log.scrollTop).toBe((lines.length + appended.length) * ROW_HEIGHT - VIEWPORT_HEIGHT);
  expect(screen.getByRole('button', { name: 'follow' }).getAttribute('aria-pressed')).toBe('true');
});

it.each([
  { label: 'Enter', shiftKey: false },
  { label: 'Shift+Enter', shiftKey: true },
])('re-reveals an unmounted sole hit on $label', ({ shiftKey }) => {
  const { log } = mountTail();
  const input = searchFor(NEEDLE);
  log.scrollTop = 0;
  fireEvent.scroll(log);
  expect(screen.queryByText(NEEDLE)).toBeNull();

  fireEvent.keyDown(input, { key: 'Enter', shiftKey });
  fireEvent.scroll(log);

  expect(screen.getByText('1/1')).toBeTruthy();
  expectRowInView(log);
  expect(document.activeElement).toBe(input);
});

it.each([
  { label: 'reveals all fragments when they fit', suffix: 'EDLE', fits: true },
  { label: 'aligns the start when the fragments are too wide', suffix: 'EDLE'.repeat(4), fits: false },
])('$label for a search hit spanning ANSI styles', ({ suffix, fits }) => {
  const first = 'NE';
  const prefix = 'prefix '.repeat(4);
  setStream([`${prefix}${first}\x1b[31m${suffix}\x1b[0m${' trailing'.repeat(4)}`]);
  render(<TaskLogsPanel taskId="fixture" />);
  // Keep the physical text positions independent of the clock label.
  fireEvent.click(screen.getByRole('button', { name: 'Toggle timestamps' }));
  const log = screen.getByRole('log');
  searchFor(first + suffix);

  const fragments = [...log.querySelectorAll('mark')];
  expect(fragments.map((fragment) => fragment.textContent)).toEqual([first, suffix]);
  const left = fragments[0].getBoundingClientRect().left;
  const right = fragments[1].getBoundingClientRect().right;
  const viewport = log.getBoundingClientRect();
  expect(left).toBeGreaterThanOrEqual(viewport.left);
  if (fits) {
    expect(right).toBeLessThanOrEqual(viewport.right);
  } else {
    expect(left).toBeLessThanOrEqual(viewport.left + 1);
    expect(right).toBeGreaterThan(viewport.right);
  }
});
