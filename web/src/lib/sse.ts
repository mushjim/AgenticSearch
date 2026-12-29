import type { AgentSseEvent } from '../types/search';

export interface SseParser {
  push(chunk: Uint8Array): void;
  finish(): void;
}

function parseFrame(rawFrame: string): AgentSseEvent | null {
  const lines = rawFrame.split(/\r?\n/);
  let eventName = '';
  const dataLines: string[] = [];

  for (const line of lines) {
    if (!line || line.startsWith(':')) {
      continue;
    }
    const colon = line.indexOf(':');
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? '' : line.slice(colon + 1);
    if (value.startsWith(' ')) {
      value = value.slice(1);
    }
    if (field === 'event') {
      eventName = value;
    } else if (field === 'data') {
      dataLines.push(value);
    }
  }

  if (dataLines.length === 0) {
    return null;
  }

  const rawData = dataLines.join('\n').trim();
  if (!rawData) {
    return null;
  }

  const parsed = JSON.parse(rawData) as Record<string, unknown>;
  if (!parsed || typeof parsed !== 'object') {
    return null;
  }
  if (!parsed.event && eventName) {
    parsed.event = eventName;
  }
  if (typeof parsed.event !== 'string') {
    return null;
  }
  return parsed as unknown as AgentSseEvent;
}

export function createSseParser(onEvent: (event: AgentSseEvent) => void): SseParser {
  const decoder = new TextDecoder('utf-8');
  let buffer = '';

  const drain = (flushAll: boolean) => {
    while (true) {
      const match = /\r?\n\r?\n/.exec(buffer);
      if (!match) {
        break;
      }
      const frame = buffer.slice(0, match.index);
      buffer = buffer.slice(match.index + match[0].length);
      if (frame.trim()) {
        const parsed = parseFrame(frame);
        if (parsed) {
          onEvent(parsed);
        }
      }
    }
    if (flushAll && buffer.trim()) {
      const parsed = parseFrame(buffer);
      buffer = '';
      if (parsed) {
        onEvent(parsed);
      }
    }
  };

  return {
    push(chunk: Uint8Array) {
      buffer += decoder.decode(chunk, { stream: true });
      drain(false);
    },
    finish() {
      buffer += decoder.decode();
      drain(true);
    },
  };
}

export async function readSseStream(
  body: ReadableStream<Uint8Array>,
  onEvent: (event: AgentSseEvent) => void,
  signal?: AbortSignal,
): Promise<void> {
  const reader = body.getReader();
  const parser = createSseParser(onEvent);

  try {
    while (true) {
      if (signal?.aborted) {
        return;
      }
      const { value, done } = await reader.read();
      if (done) {
        break;
      }
      if (value && value.byteLength > 0) {
        parser.push(value);
      }
    }
    if (!signal?.aborted) {
      parser.finish();
    }
  } finally {
    try {
      await reader.cancel();
    } catch {
      // ignore cancel errors on already-closed streams
    }
    reader.releaseLock();
  }
}
