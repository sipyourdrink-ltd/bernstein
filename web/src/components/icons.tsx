// The dashboard's icon set.
//
// The studio design system draws every icon from one family, Phosphor v2
// (MIT), through the curated manifest vendored in ./syd (see
// /design.lock.json). Components import icons from here by their existing
// names; each name below resolves to the Phosphor glyph with the same meaning,
// rendered through the vendored SydIcon.
//
// The manifest does not carry every glyph the dashboard uses yet. Those few
// still come from lucide-react, re-exported at the bottom, and index.css draws
// them at Phosphor's regular stroke weight so the two sit together. When the
// manifest gains a glyph, move its name from the re-export into the map.
import { forwardRef } from 'react';
import type { LucideIcon, LucideProps } from 'lucide-react';

import SydIcon from './syd/SydIcon';
import type { SydIconName } from './syd/syd-icons';

// Typed as LucideIcon so both kinds mix freely in icon tables (nav items,
// palette actions). Phosphor glyphs are filled outlines, so stroke props are
// accepted and ignored; nothing in the dashboard takes a ref to an icon.
function phosphor(name: SydIconName, displayName: string, transform?: string): LucideIcon {
  const Icon = forwardRef<SVGSVGElement, LucideProps>(function Icon({ className, size = 24 }, _ref) {
    const classes = [transform, className].filter(Boolean).join(' ');
    return <SydIcon name={name} size={Number(size)} className={classes || undefined} />;
  });
  Icon.displayName = displayName;
  return Icon;
}

export const AlertTriangle = phosphor('warning', 'AlertTriangle');
export const ArrowDown = phosphor('arrow-down', 'ArrowDown');
export const Check = phosphor('check', 'Check');
export const CheckCircle2 = phosphor('check-circle', 'CheckCircle2');
export const ChevronDown = phosphor('caret-down', 'ChevronDown');
export const ChevronRight = phosphor('caret-right', 'ChevronRight');
// The manifest has no caret-up; a turned caret-down is the same glyph.
export const ChevronUp = phosphor('caret-down', 'ChevronUp', 'rotate-180');
export const Copy = phosphor('copy', 'Copy');
export const Download = phosphor('download-simple', 'Download');
export const ExternalLink = phosphor('arrow-up-right', 'ExternalLink');
export const Loader2 = phosphor('circle-notch', 'Loader2');
export const Moon = phosphor('moon', 'Moon');
export const Pause = phosphor('pause-fill', 'Pause');
export const Play = phosphor('play-fill', 'Play');
export const RefreshCcw = phosphor('arrow-counter-clockwise', 'RefreshCcw');
// The manifest has only the counter-clockwise arrow; mirrored, it turns the other way.
export const RefreshCw = phosphor('arrow-counter-clockwise', 'RefreshCw', '-scale-x-100');
export const Search = phosphor('magnifying-glass', 'Search');
export const Settings = phosphor('sliders-horizontal', 'Settings');
export const Sparkles = phosphor('sparkle', 'Sparkles');
export const Sun = phosphor('sun', 'Sun');
export const User = phosphor('user', 'User');
export const X = phosphor('x', 'X');

// Not in the studio manifest yet (sipyourdrink-ltd/design v1/icons/phosphor.json).
export {
  ALargeSmall,
  Activity,
  CircleDashed,
  CircleSlash,
  Clock,
  Columns2,
  Command,
  Compass,
  DollarSign,
  Eraser,
  Eye,
  EyeOff,
  FileBox,
  FileCheck2,
  FileCode2,
  FileEdit,
  FilePlus2,
  FileStack,
  FileX2,
  Files,
  Flag,
  GitBranch,
  GitCompare,
  GitPullRequest,
  HelpCircle,
  Keyboard,
  ListChecks,
  MessageSquare,
  MoreHorizontal,
  Network,
  Plug,
  Plus,
  Regex,
  Rows3,
  Scale,
  ScrollText,
  ShieldAlert,
  ShieldCheck,
  Target,
  Trash2,
  Wand2,
  WrapText,
  XCircle,
} from 'lucide-react';
