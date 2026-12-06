// Server-Sent Events over fetch. EventSource cannot send an Authorization header, so the stream is
// read with fetch and parsed here. Resumes after `after` (the last sequence number seen).
import type { RunEvent } from "./types";
import { AUTH_REQUIRED, authHeaders } from "./client";

export interface SseMessage {
  id?: string;
  event: string;
  data: string;
}

/** Incremental parser: feed it decoded text chunks, get back complete messages. */
export class SseParser {
  private buffer = "";

  push(chunk: string): SseMessage[] {
    this.buffer += chunk.replace(/\r\n?/g, "\n");
    const messages: SseMessage[] = [];
    let end: number;
    while ((end = this.buffer.indexOf("\n\n")) >= 0) {
      const block = this.buffer.slice(0, end);
      this.buffer = this.buffer.slice(end + 2);
      const message: SseMessage = { event: "message", data: "" };
      const data: string[] = [];
      for (const line of block.split("\n")) {
        if (!line || line.startsWith(":")) continue; // comment / keep-alive
        const colon = line.indexOf(":");
        const field = colon < 0 ? line : line.slice(0, colon);
        const value = colon < 0 ? "" : line.slice(colon + 1).replace(/^ /, "");
        if (field === "event") message.event = value;
        else if (field === "data") data.push(value);
        else if (field === "id") message.id = value;
      }
      if (data.length || message.id) {
        message.data = data.join("\n");
        messages.push(message);
      }
    }
    return messages;
  }
}

export type StreamEnd = { phase: string } | null;

/**
 * Follows a run's event stream until the server ends it (terminal phase or waiting for input), the
 * signal aborts, or the connection drops. Returns the end message, or null when it did not end cleanly.
 */
export async function followRun(
  runId: string,
  after: number,
  onEvent: (event: RunEvent) => void,
  signal: AbortSignal,
): Promise<StreamEnd> {
  const resp = await fetch(`/api/v1/runs/${runId}/stream?after=${after}`, {
    headers: { ...authHeaders(), Accept: "text/event-stream" },
    signal,
  });
  if (resp.status === 401) window.dispatchEvent(new Event(AUTH_REQUIRED));
  if (!resp.ok || !resp.body) throw new Error(`stream failed (HTTP ${resp.status})`);
  const reader = resp.body.pipeThrough(new TextDecoderStream()).getReader();
  const parser = new SseParser();
  for (;;) {
    const { value, done } = await reader.read();
    if (done) return null;
    for (const message of parser.push(value)) {
      if (message.event === "end") return JSON.parse(message.data) as { phase: string };
      const body = JSON.parse(message.data) as { seq: number; ts: string; data: Record<string, unknown> };
      onEvent({ seq: body.seq, ts: body.ts, type: message.event, data: body.data });
    }
  }
}
