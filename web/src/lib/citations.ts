export type AnswerSegment =
  | { type: 'text'; value: string; strong?: boolean }
  | { type: 'valid_ref'; ref: number; raw: string }
  | { type: 'invalid_ref'; raw: string };

export interface ParsedAnswer {
  segments: AnswerSegment[];
  bufferedTail: string;
  validRefs: number[];
  invalidRefs: string[];
}

const INCOMPLETE_TAIL_RE = /\[[^\[\]\n]{0,16}$/;
const BRACKET_RE = /\[([^\[\]\n]+)\]/g;

export function parseAnswerCitations(
  text: string,
  allowedRefs: ReadonlySet<number>,
  isStreaming: boolean,
): ParsedAnswer {
  let visible = text;
  let bufferedTail = '';

  if (isStreaming) {
    const tailMatch = INCOMPLETE_TAIL_RE.exec(text);
    if (tailMatch) {
      visible = text.slice(0, tailMatch.index);
      bufferedTail = tailMatch[0];
    }
    // A single trailing star may be the first half of an opening or closing marker.
    if (/(?<!\*)\*$/.test(visible)) {
      visible = visible.slice(0, -1);
      bufferedTail = '*' + bufferedTail;
    }
  }

  const segments: AnswerSegment[] = [];
  const validSet = new Set<number>();
  const invalidRefs: string[] = [];

  // Track emphasis across citation buttons. Only text can become a strong node.
  let strong = false;
  function appendText(value: string, offset: number) {
    let start = 0;
    for (const match of value.matchAll(/\*\*/g)) {
      if (!strong && !isStreaming && !visible.includes('**', offset + match.index + 2)) break;
      if (match.index > start) {
        segments.push({ type: 'text', value: value.slice(start, match.index), strong });
      }
      strong = !strong;
      start = match.index + 2;
    }
    if (start < value.length) {
      segments.push(strong ? { type: 'text', value: value.slice(start), strong: true }
        : { type: 'text', value: value.slice(start) });
    }
  }

  let cursor = 0;
  BRACKET_RE.lastIndex = 0;

  while (true) {
    const match = BRACKET_RE.exec(visible);
    if (!match) {
      break;
    }
    if (match.index > cursor) {
      appendText(visible.slice(cursor, match.index), cursor);
    }
    const raw = match[0];
    const inner = match[1].trim();
    const numeric = /^\d+$/.test(inner) ? Number(inner) : NaN;

    if (Number.isInteger(numeric) && allowedRefs.has(numeric)) {
      segments.push({ type: 'valid_ref', ref: numeric, raw });
      validSet.add(numeric);
    } else {
      segments.push({ type: 'invalid_ref', raw });
      invalidRefs.push(inner);
    }
    cursor = match.index + raw.length;
  }

  if (cursor < visible.length) {
    appendText(visible.slice(cursor), cursor);
  }

  return {
    segments,
    bufferedTail,
    validRefs: Array.from(validSet).sort((a, b) => a - b),
    invalidRefs,
  };
}
