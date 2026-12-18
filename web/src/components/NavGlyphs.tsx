// The two glyphs the phone navigation drawer needs, drawn inline.
//
// They are not taken from an icon package on purpose: the shell's icon source is
// in flux (the studio design sync moves icons between packages), and a glyph this
// small is cheaper to own than to keep re-pointing. Stroke and size follow the
// rest of the chrome (1.5 px strokes at `size-3.5`).
import type { SVGProps } from 'react';

function Glyph(props: SVGProps<SVGSVGElement>) {
  return (
    <svg
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.5}
      strokeLinecap="round"
      aria-hidden="true"
      focusable="false"
      {...props}
    />
  );
}

/** Three bars: opens the navigation drawer. */
export function MenuGlyph(props: SVGProps<SVGSVGElement>) {
  return (
    <Glyph {...props}>
      <path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h11" />
    </Glyph>
  );
}

/** A cross: closes it. */
export function CloseGlyph(props: SVGProps<SVGSVGElement>) {
  return (
    <Glyph {...props}>
      <path d="M3.5 3.5l9 9M12.5 3.5l-9 9" />
    </Glyph>
  );
}
