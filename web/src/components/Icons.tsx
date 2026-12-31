import type { SVGProps } from 'react';

type IconProps = SVGProps<SVGSVGElement>;

export function BrandMark({ className, ...props }: IconProps) {
  return (
    <svg
      width="26"
      height="26"
      viewBox="0 0 26 26"
      fill="none"
      aria-hidden="true"
      className={className}
      {...props}
    >
      <rect x="1" y="1" width="24" height="24" rx="7" fill="#EFEAE1" />
      <circle cx="13" cy="13" r="6.8" stroke="#26221E" strokeWidth="1.45" />
      <path
        d="M15.7 10.3L14.2 14.2L10.3 15.7L11.8 11.8L15.7 10.3Z"
        stroke="#26221E"
        strokeWidth="1.35"
        strokeLinejoin="round"
        fill="#26221E"
        fillOpacity="0.16"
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

export function CloseIcon({ className, ...props }: IconProps) {
  return (
    <svg width="15" height="15" viewBox="0 0 15 15" fill="none" aria-hidden="true" className={className} {...props}>
      <path
        d="M4 4L11 11M11 4L4 11"
        stroke="currentColor"
        strokeWidth="1.5"
        strokeLinecap="round"
      />
    </svg>
  );
}

export function ArrowRightIcon({ className, ...props }: IconProps) {
  return (
    <svg width="14" height="14" viewBox="0 0 14 14" fill="none" aria-hidden="true" className={className} {...props}>
      <path
        d="M3.2 7H10.8M10.8 7L7.5 3.8M10.8 7L7.5 10.2"
        stroke="currentColor"
        strokeWidth="1.4"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

export function HistoryIcon({ className, ...props }: IconProps) {
  return (
    <svg width="15" height="15" viewBox="0 0 15 15" fill="none" aria-hidden="true" className={className} {...props}>
      <path
        d="M2.6 7.5A4.9 4.9 0 1 0 4 4.1M2.6 2.6V4.8H4.8"
        stroke="currentColor"
        strokeWidth="1.4"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
      <path
        d="M7.5 4.8V7.6L9.4 8.8"
        stroke="currentColor"
        strokeWidth="1.4"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

export function TrashIcon({ className, ...props }: IconProps) {
  return (
    <svg width="14" height="14" viewBox="0 0 14 14" fill="none" aria-hidden="true" className={className} {...props}>
      <path
        d="M2.8 4H11.2M5.2 4V2.9C5.2 2.6 5.5 2.3 5.8 2.3H8.2C8.5 2.3 8.8 2.6 8.8 2.9V4M4.1 4L4.6 11.1C4.6 11.5 4.9 11.8 5.3 11.8H8.7C9.1 11.8 9.4 11.5 9.4 11.1L9.9 4"
        stroke="currentColor"
        strokeWidth="1.3"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}
