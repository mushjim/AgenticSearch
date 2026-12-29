import type { SVGProps } from 'react';

type IconProps = SVGProps<SVGSVGElement>;

export function BrandMark({ className, ...props }: IconProps) {
  return (
    <svg
      width="32"
      height="32"
      viewBox="0 0 32 32"
      fill="none"
      aria-hidden="true"
      className={className}
      {...props}
    >
      <rect x="1.5" y="1.5" width="29" height="29" rx="8" fill="#EDF6F2" stroke="#CBD9D4" />
      <path
        d="M16 7.5L11.5 11.5H20.5L16 7.5Z"
        stroke="#086551"
        strokeWidth="1.5"
        strokeLinejoin="round"
      />
      <path
        d="M9.5 15.2H22.5M11.2 11.5L9.5 15.2M20.8 11.5L22.5 15.2"
        stroke="#086551"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <path
        d="M8.5 19H23.5M12 15.2V19M16 15.2V19M20 15.2V19"
        stroke="#086551"
        strokeWidth="1.5"
        strokeLinecap="round"
      />
      <path
        d="M10.5 19V23.5M16 19V23.5M21.5 19V23.5M7.5 23.5H24.5"
        stroke="#086551"
        strokeWidth="1.5"
        strokeLinecap="round"
      />
    </svg>
  );
}

export function TempleSketch({ className, ...props }: IconProps) {
  return (
    <svg
      width="72"
      height="54"
      viewBox="0 0 72 54"
      fill="none"
      aria-hidden="true"
      className={className}
      {...props}
    >
      <path d="M36 6V10" stroke="#086551" strokeWidth="1.5" strokeLinecap="round" />
      <path
        d="M36 10L25 18H47L36 10Z"
        stroke="#086551"
        strokeWidth="1.5"
        strokeLinejoin="round"
      />
      <path
        d="M21 25.5H51M25.5 18L21 25.5M46.5 18L51 25.5"
        stroke="#086551"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <path
        d="M17 33H55M22 25.5L17 33M50 25.5L55 33"
        stroke="#086551"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <path
        d="M23 33V43M31.5 33V43M40.5 33V43M49 33V43"
        stroke="#086551"
        strokeWidth="1.5"
        strokeLinecap="round"
      />
      <path
        d="M13 43H59M10 47.5H62"
        stroke="#566B65"
        strokeWidth="1.4"
        strokeLinecap="round"
      />
    </svg>
  );
}

export function SendIcon({ className, ...props }: IconProps) {
  return (
    <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true" className={className} {...props}>
      <path
        d="M8 13V3.2M8 3.2L4.2 7M8 3.2L11.8 7"
        stroke="currentColor"
        strokeWidth="1.7"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

export function StopIcon({ className, ...props }: IconProps) {
  return (
    <svg width="14" height="14" viewBox="0 0 14 14" fill="none" aria-hidden="true" className={className} {...props}>
      <rect x="3" y="3" width="8" height="8" rx="1.6" fill="currentColor" />
    </svg>
  );
}

export function ChevronIcon({ className, ...props }: IconProps) {
  return (
    <svg width="15" height="15" viewBox="0 0 15 15" fill="none" aria-hidden="true" className={className} {...props}>
      <path
        d="M4.2 5.8L7.5 9.1L10.8 5.8"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

export function SearchIcon({ className, ...props }: IconProps) {
  return (
    <svg width="15" height="15" viewBox="0 0 15 15" fill="none" aria-hidden="true" className={className} {...props}>
      <circle cx="6.7" cy="6.7" r="4.4" stroke="currentColor" strokeWidth="1.45" />
      <path d="M10.1 10.1L13 13" stroke="currentColor" strokeWidth="1.45" strokeLinecap="round" />
    </svg>
  );
}

export function CheckCircleIcon({ className, ...props }: IconProps) {
  return (
    <svg width="15" height="15" viewBox="0 0 15 15" fill="none" aria-hidden="true" className={className} {...props}>
      <circle cx="7.5" cy="7.5" r="5.8" stroke="currentColor" strokeWidth="1.4" />
      <path d="M5 7.6L6.8 9.3L10.2 5.9" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

export function AlertIcon({ className, ...props }: IconProps) {
  return (
    <svg width="15" height="15" viewBox="0 0 15 15" fill="none" aria-hidden="true" className={className} {...props}>
      <circle cx="7.5" cy="7.5" r="5.8" stroke="currentColor" strokeWidth="1.4" />
      <path d="M7.5 4.6V8.1M7.5 10.4H7.51" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
    </svg>
  );
}

export function RefreshIcon({ className, ...props }: IconProps) {
  return (
    <svg width="14" height="14" viewBox="0 0 14 14" fill="none" aria-hidden="true" className={className} {...props}>
      <path
        d="M11.6 7A4.6 4.6 0 1 1 10.2 3.7M11.6 2.5V4.8H9.3"
        stroke="currentColor"
        strokeWidth="1.4"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

export function PlusIcon({ className, ...props }: IconProps) {
  return (
    <svg width="14" height="14" viewBox="0 0 14 14" fill="none" aria-hidden="true" className={className} {...props}>
      <path d="M7 2.8V11.2M2.8 7H11.2" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
    </svg>
  );
}

export function BookIcon({ className, ...props }: IconProps) {
  return (
    <svg width="15" height="15" viewBox="0 0 15 15" fill="none" aria-hidden="true" className={className} {...props}>
      <path
        d="M3 2.8H11.2C11.7 2.8 12.1 3.2 12.1 3.7V11.8C12.1 12.2 11.7 12.5 11.2 12.5H3.9C3.4 12.5 3 12.1 3 11.6V2.8Z"
        stroke="currentColor"
        strokeWidth="1.35"
        strokeLinejoin="round"
      />
      <path d="M5.4 5.5H9.8M5.4 8.2H9.2" stroke="currentColor" strokeWidth="1.35" strokeLinecap="round" />
    </svg>
  );
}

export function ArrowDownIcon({ className, ...props }: IconProps) {
  return (
    <svg width="14" height="14" viewBox="0 0 14 14" fill="none" aria-hidden="true" className={className} {...props}>
      <path
        d="M7 2.8V10.8M7 10.8L3.8 7.6M7 10.8L10.2 7.6"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}
