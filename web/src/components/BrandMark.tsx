// The Bernstein mark from the studio design system: three lines converging
// into one, in on-accent ink on the Bernstein accent panel. This is the small
// master (stroke 6 on the 48-unit grid, no panel pattern) used at 32px and
// below, drawn with exactly the geometry of the favicon vendored at
// web/public/favicon.svg (sipyourdrink-ltd/design
// v1/banners/bernstein/favicon.svg). Inline so the shell needs no asset fetch
// and the mark scales with the sidebar.
const MARK_LINES = ['M6 11 H14 L30 24 H42', 'M6 24 H14 L30 24 H42', 'M6 37 H14 L30 24 H42'];

export function BrandMark({ size = 26, className }: { size?: number; className?: string }) {
  return (
    <svg
      width={size}
      height={size}
      viewBox="0 0 32 32"
      aria-hidden="true"
      focusable="false"
      className={className}
    >
      <rect width="32" height="32" fill="var(--syd-bernstein-fill)" />
      <g
        transform="translate(3.2 3.2) scale(0.533)"
        fill="none"
        stroke="var(--syd-on-accent)"
        strokeWidth="6"
        strokeLinecap="butt"
        strokeLinejoin="miter"
        strokeMiterlimit="10"
      >
        {MARK_LINES.map((d) => (
          <path key={d} d={d} />
        ))}
      </g>
    </svg>
  );
}
