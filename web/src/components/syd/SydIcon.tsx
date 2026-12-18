/* Auto-generated from sipyourdrink-ltd/design (Phosphor Icons v2, MIT). */
import { SYD_ICON_BODIES, type SydIconName } from './syd-icons';

export type SydIconProps = {
  name: SydIconName;
  size?: number;
  className?: string;
};

export default function SydIcon({ name, size = 12, className = 'syd-icon' }: SydIconProps) {
  if (!Object.prototype.hasOwnProperty.call(SYD_ICON_BODIES, name)) {
    return null;
  }
  return (
    <svg
      className={className}
      width={size}
      height={size}
      viewBox="0 0 256 256"
      fill="currentColor"
      aria-hidden="true"
      focusable="false"
      dangerouslySetInnerHTML={{ __html: SYD_ICON_BODIES[name] }}
    />
  );
}
