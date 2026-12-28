// Motion ladder - used by Framer Motion or any Tailwind-driven transition wrapper.
// Every animated component MUST reference these tokens, not invent its own.
//
// Values follow the studio tokens (--syd-duration-fast 120ms,
// --syd-duration-base 200ms, --syd-ease cubic-bezier(0.2, 0, 0, 1)):
// - 120ms simple feedback (checkbox, toggle, hover ack)
// - 200ms substantial transitions (drawer enter, modal open)
// - <= 500ms ceiling for any one animation
// - prefers-reduced-motion: reduce -> disable non-essential motion

export const ease = {
  out: [0.2, 0, 0, 1] as const,
} as const;

export const duration = {
  feedback: 0.12,
  panel: 0.2,
  hard: 0.5,
} as const;

/**
 * Returns `true` if the user has enabled "reduce motion" in their OS.
 * Use to skip drawer slides, fades that aren't load indicators, etc.
 */
export function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || !window.matchMedia) return false;
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}
