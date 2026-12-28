// Virtualised log list.
//
// Rows share one measured block size at the current text scale. Long physical
// lines scroll horizontally, so the virtual window stays tied to scroll offset.
//
// Auto-follow: when `following` is true the list pins the scroll position to
// the bottom on every new line. The parent flips `following` off when the
// operator scrolls upward or selects a search result. They can resume by
// jumping to the bottom explicitly, or by scrolling there outside search.

import {
  forwardRef,
  useCallback,
  useImperativeHandle,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type UIEvent,
} from 'react';

import { cn } from '@/lib/utils';

import { LogLine } from './LogLine';
import type { LogLine as LogLineRecord, SearchMatch } from './types';
import { LOG_LINE_METRICS, LOG_VIRTUAL_OVERSCAN } from './types';

export interface LogListHandle {
  scrollToBottom: (smooth?: boolean) => void;
  scrollToTop: (smooth?: boolean) => void;
  revealActiveMatch: () => void;
  scrollToLine: (id: number, smooth?: boolean) => void;
}

interface Props {
  lines: LogLineRecord[];
  matches: ReadonlyArray<SearchMatch>;
  activeMatchIndex: number;
  following: boolean;
  onFollowingChange: (b: boolean) => void;
  onUnreadCountChange: (n: number) => void;
  onActivateLine?: (id: number) => void;
  showTimestamp: boolean;
  showLevel: boolean;
  className?: string;
}

interface ScrollState {
  scrollTop: number;
  viewportHeight: number;
  viewportWidth: number;
}

const STICK_TO_BOTTOM_PX = 24;

function horizontalClip(element: HTMLElement) {
  let left = 0;
  let right = document.documentElement.clientWidth;
  // At narrow widths the task drawer can clip either edge of the log pane.
  // Compute the effective clip without moving any ancestor.
  for (let node: HTMLElement | null = element; node; node = node.parentElement) {
    if (!node.offsetWidth || getComputedStyle(node).overflowX === 'visible') continue;
    const bounds = node.getBoundingClientRect();
    const scale = bounds.width / node.offsetWidth;
    const start = bounds.left + node.clientLeft * scale;
    left = Math.max(left, start);
    right = Math.min(right, start + node.clientWidth * scale);
  }
  return { left, right };
}

export const LogList = forwardRef<LogListHandle, Props>(function LogList(props, ref) {
  const containerRef = useRef<HTMLDivElement>(null);
  const rowMeasureRef = useRef<HTMLDivElement>(null);
  const [rowHeight, setRowHeight] = useState(0);
  const [revealRequest, setRevealRequest] = useState(0);
  const [scrollState, setScrollState] = useState<ScrollState>({
    scrollTop: 0,
    viewportHeight: 0,
    viewportWidth: 0,
  });
  const lastLineCountRef = useRef(0);
  const lastSeenCountRef = useRef(0);
  const followingRef = useRef(props.following);
  followingRef.current = props.following;

  // Measure the same CSS box that positions the log rows, independently of
  // the contents of the current virtual window.
  useLayoutEffect(() => {
    const el = containerRef.current;
    const rowMeasure = rowMeasureRef.current;
    if (!el || !rowMeasure) return;
    const measure = () => {
      setRowHeight(parseFloat(getComputedStyle(rowMeasure).height));
      setScrollState({
        scrollTop: el.scrollTop,
        viewportHeight: el.clientHeight,
        viewportWidth: el.clientWidth,
      });
    };
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    observer.observe(rowMeasure);
    measure();
    return () => observer.disconnect();
  }, []);

  // Match lookup by line id - keeps render-time math O(visible) instead of
  // O(visible × matches).
  const matchesByLineId = useMemo(() => {
    const m = new Map<number, SearchMatch[]>();
    let i = 0;
    for (const match of props.matches) {
      const arr = m.get(match.lineId);
      if (arr) arr.push(match);
      else m.set(match.lineId, [match]);
      i += 1;
    }
    return { byId: m, total: i };
  }, [props.matches]);

  // Per-line global offset - `activeMatchIndex` is an index into the flat
  // `matches` array, so we need to know how many matches preceded a given
  // line to map it back to "which mark is the active one".
  const lineFirstMatchOffset = useMemo(() => {
    const offsets = new Map<number, number>();
    let cursor = 0;
    for (const line of props.lines) {
      offsets.set(line.id, cursor);
      cursor += matchesByLineId.byId.get(line.id)?.length ?? 0;
    }
    return offsets;
  }, [props.lines, matchesByLineId]);

  const { scrollTop, viewportHeight, viewportWidth } = scrollState;
  const totalHeight = props.lines.length * rowHeight;
  const startIdx = rowHeight
    ? Math.max(0, Math.floor(scrollTop / rowHeight) - LOG_VIRTUAL_OVERSCAN)
    : 0;
  const endIdx = rowHeight
    ? Math.min(
        props.lines.length,
        Math.ceil((scrollTop + viewportHeight) / rowHeight) + LOG_VIRTUAL_OVERSCAN,
      )
    : 0;
  const offsetY = startIdx * rowHeight;

  const visibleLines = useMemo(
    () => props.lines.slice(startIdx, endIdx),
    [props.lines, startIdx, endIdx],
  );

  const activeMatch = props.matches[props.activeMatchIndex];
  const activeLineId = activeMatch?.lineId;

  const handleScroll = useCallback(
    (e: UIEvent<HTMLDivElement>) => {
      const el = e.currentTarget;
      const st = el.scrollTop;
      const vh = el.clientHeight;
      const sh = el.scrollHeight;
      setScrollState({ scrollTop: st, viewportHeight: vh, viewportWidth: el.clientWidth });
      const atBottom = sh - st - vh <= STICK_TO_BOTTOM_PX;
      if (atBottom && !followingRef.current) {
        if (activeLineId === undefined) props.onFollowingChange(true);
        lastSeenCountRef.current = props.lines.length;
        props.onUnreadCountChange(0);
      } else if (!atBottom && followingRef.current) {
        props.onFollowingChange(false);
        lastSeenCountRef.current = props.lines.length;
      }
    },
    [activeLineId, props.lines.length, props.onFollowingChange, props.onUnreadCountChange],
  );

  // Auto-scroll to bottom on new lines when following; bump unread count
  // when not following.
  useLayoutEffect(() => {
    const el = containerRef.current;
    if (!el) return;
    const lineCount = props.lines.length;
    if (!rowHeight || lineCount === lastLineCountRef.current) return;
    if (followingRef.current) {
      el.scrollTop = el.scrollHeight;
      lastSeenCountRef.current = lineCount;
      props.onUnreadCountChange(0);
    } else {
      const unread = Math.max(0, lineCount - lastSeenCountRef.current);
      props.onUnreadCountChange(unread);
    }
    lastLineCountRef.current = lineCount;
  }, [props.lines.length, props.onUnreadCountChange, rowHeight]);

  const activeLineIndex = useMemo(
    () => props.lines.findIndex((line) => line.id === activeLineId),
    [props.lines, activeLineId],
  );
  const activeLineMounted = activeLineIndex >= startIdx && activeLineIndex < endIdx;

  // Selecting an already-visible match still takes precedence over tail follow.
  useLayoutEffect(() => {
    if (activeLineId === undefined || !followingRef.current) return;
    followingRef.current = false;
    props.onFollowingChange(false);
  }, [activeLineId, activeMatch?.start, activeMatch?.end, revealRequest, props.onFollowingChange]);

  // Locate the selected row even if it is outside the rendered window.
  useLayoutEffect(() => {
    const el = containerRef.current;
    if (!el || !rowHeight || activeLineIndex < 0) return;
    const top = activeLineIndex * rowHeight;
    if (top < el.scrollTop || top + rowHeight > el.scrollTop + viewportHeight) {
      el.scrollTop = Math.max(0, top - (viewportHeight - rowHeight) / 2);
    }
  }, [
    activeLineId,
    activeLineIndex,
    activeMatch?.start,
    activeMatch?.end,
    rowHeight,
    viewportHeight,
    revealRequest,
  ]);

  // Once a virtual row mounts, reveal the actual mark along the horizontal
  // axis without scrolling the task drawer or the page.
  useLayoutEffect(() => {
    const el = containerRef.current;
    if (!el || !activeLineMounted || !el.offsetWidth) return;
    const fragments = el.querySelectorAll('[data-active-log-match]');
    if (!fragments.length) return;

    let hitLeft = Infinity;
    let hitRight = -Infinity;
    for (const fragment of fragments) {
      const bounds = fragment.getBoundingClientRect();
      hitLeft = Math.min(hitLeft, bounds.left);
      hitRight = Math.max(hitRight, bounds.right);
    }

    const scale = el.getBoundingClientRect().width / el.offsetWidth;
    const { left, right } = horizontalClip(el);
    if (!scale || right <= left) return;
    if (hitLeft < left || (hitRight > right && hitRight - hitLeft > right - left)) {
      el.scrollLeft += Math.floor((hitLeft - left) / scale) - 1;
    } else if (hitRight > right) {
      el.scrollLeft += Math.ceil((hitRight - right) / scale) + 1;
    }
  }, [
    activeLineMounted,
    activeLineId,
    activeMatch?.start,
    activeMatch?.end,
    viewportWidth,
    rowHeight,
    revealRequest,
  ]);

  useImperativeHandle(
    ref,
    () => ({
      revealActiveMatch: () => setRevealRequest((request) => request + 1),
      scrollToBottom: (smooth = false) => {
        const el = containerRef.current;
        if (!el) return;
        // Intermediate smooth-scroll events can leave follow paused during search.
        const behavior = smooth && activeLineId === undefined ? 'smooth' : 'auto';
        el.scrollTo({ top: el.scrollHeight, behavior });
        props.onFollowingChange(true);
      },
      scrollToTop: (smooth = false) => {
        const el = containerRef.current;
        if (!el) return;
        el.scrollTo({ top: 0, behavior: smooth ? 'smooth' : 'auto' });
        props.onFollowingChange(false);
      },
      scrollToLine: (id: number, smooth = false) => {
        const el = containerRef.current;
        if (!el) return;
        const idx = props.lines.findIndex((l) => l.id === id);
        if (idx < 0) return;
        el.scrollTo({
          top: Math.max(0, idx * rowHeight - (el.clientHeight - rowHeight) / 2),
          behavior: smooth ? 'smooth' : 'auto',
        });
        props.onFollowingChange(false);
      },
    }),
    [activeLineId, props.lines, props.onFollowingChange, rowHeight],
  );

  return (
    <div
      ref={containerRef}
      onScroll={handleScroll}
      className={cn(
        'relative h-full overflow-auto bg-background/40 [scrollbar-color:hsl(var(--border-strong))_transparent] [scrollbar-width:thin]',
        props.className,
      )}
      role="log"
      aria-live="polite"
      tabIndex={0}
    >
      <div
        ref={rowMeasureRef}
        aria-hidden="true"
        className={cn(LOG_LINE_METRICS, 'invisible absolute')}
      />
      <div style={{ height: totalHeight }} className="relative w-max min-w-full">
        <div
          style={{ transform: `translateY(${offsetY}px)` }}
          className="w-max min-w-full"
        >
          {visibleLines.map((line) => {
            const lineMatches = matchesByLineId.byId.get(line.id) ?? [];
            const offset = lineFirstMatchOffset.get(line.id) ?? 0;
            return (
              <LogLine
                key={line.id}
                line={line}
                matches={lineMatches}
                activeMatchIndex={props.activeMatchIndex}
                globalMatchOffset={offset}
                onActivate={props.onActivateLine}
                showTimestamp={props.showTimestamp}
                showLevel={props.showLevel}
              />
            );
          })}
        </div>
      </div>
    </div>
  );
});
