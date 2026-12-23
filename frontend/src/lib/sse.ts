export const SUPPORTED_SSE_EVENTS = [
  "token",
  "tool_call",
  "tool_result",
  "cart_updated",
  "confirmation_required",
  "order_placed",
  "usage_summary",
  "error",
  "done",
] as const;

export type GenieSSEEventName = (typeof SUPPORTED_SSE_EVENTS)[number];

export interface ParsedSSEEvent {
  event: GenieSSEEventName | string;
  data: Record<string, unknown>;
}

export interface SSEParseError {
  rawEvent: string;
  rawData: string;
  reason: string;
}

export class SSEStreamParser {
  private buffer = "";

  feed(chunk: string): { events: ParsedSSEEvent[]; errors: SSEParseError[] } {
    this.buffer += chunk;
    const events: ParsedSSEEvent[] = [];
    const errors: SSEParseError[] = [];

    // Normalize CRLF and CR line endings to LF while preserving partial trailing \r
    // by only converting \r\n or \r followed by non-\n chars.
    const normalized = this.buffer.replace(/\r\n/g, "\n");
    const blocks = normalized.split("\n\n");
    this.buffer = blocks.pop() ?? "";

    for (const block of blocks) {
      const parsed = this.parseBlock(block);
      if (parsed.event) events.push(parsed.event);
      if (parsed.error) errors.push(parsed.error);
    }

    return { events, errors };
  }

  flush(): { events: ParsedSSEEvent[]; errors: SSEParseError[] } {
    const remaining = this.buffer;
    this.buffer = "";
    if (!remaining.trim()) {
      return { events: [], errors: [] };
    }
    const parsed = this.parseBlock(remaining.replace(/\r\n/g, "\n"));
    return {
      events: parsed.event ? [parsed.event] : [],
      errors: parsed.error ? [parsed.error] : [],
    };
  }

  private parseBlock(rawBlock: string): {
    event: ParsedSSEEvent | null;
    error: SSEParseError | null;
  } {
    const trimmed = rawBlock.trim();
    if (!trimmed) return { event: null, error: null };

    let eventName = "message";
    const dataLines: string[] = [];

    for (const rawLine of rawBlock.split(/\r?\n/)) {
      const line = rawLine.trimEnd();
      if (!line || line.startsWith(":")) {
        continue;
      }
      const colonIdx = line.indexOf(":");
      const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
      let value = colonIdx === -1 ? "" : line.slice(colonIdx + 1);
      if (value.startsWith(" ")) {
        value = value.slice(1);
      }

      if (field === "event") {
        eventName = value.trim() || "message";
      } else if (field === "data") {
        dataLines.push(value);
      }
    }

    if (dataLines.length === 0) {
      return { event: null, error: null };
    }

    const rawData = dataLines.join("\n");
    try {
      const parsed = JSON.parse(rawData);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return {
          event: { event: eventName, data: parsed as Record<string, unknown> },
          error: null,
        };
      }
      return {
        event: { event: eventName, data: { value: parsed } },
        error: null,
      };
    } catch {
      return {
        event: null,
        error: {
          rawEvent: eventName,
          rawData,
          reason: "Malformed JSON payload in SSE event.",
        },
      };
    }
  }
}

export async function consumeSSEStream(
  body: ReadableStream<Uint8Array>,
  handlers: {
    onEvent: (event: ParsedSSEEvent) => void;
    onParseError?: (error: SSEParseError) => void;
  },
  signal?: AbortSignal,
): Promise<void> {
  const reader = body.getReader();
  const decoder = new TextDecoder("utf-8");
  const parser = new SSEStreamParser();

  try {
    while (true) {
      if (signal?.aborted) {
        await reader.cancel().catch(() => {});
        return;
      }
      const { value, done } = await reader.read();
      if (done) break;
      if (!value) continue;

      const textChunk = decoder.decode(value, { stream: true });
      const { events, errors } = parser.feed(textChunk);
      for (const err of errors) {
        handlers.onParseError?.(err);
      }
      for (const ev of events) {
        handlers.onEvent(ev);
      }
    }

    const tail = decoder.decode();
    if (tail) {
      const { events, errors } = parser.feed(tail);
      for (const err of errors) handlers.onParseError?.(err);
      for (const ev of events) handlers.onEvent(ev);
    }

    const flushed = parser.flush();
    for (const err of flushed.errors) handlers.onParseError?.(err);
    for (const ev of flushed.events) handlers.onEvent(ev);
  } finally {
    reader.releaseLock();
  }
}
