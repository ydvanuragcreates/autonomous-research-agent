import { describe as suite, expect, it } from "vitest";
import { SseParser } from "./sse";

suite("SseParser", () => {
  it("parses events split across chunks, with ids and keep-alives", () => {
    const parser = new SseParser();
    expect(parser.push('id: 1\nevent: run_queued\ndata: {"seq":1}\n')).toEqual([]);
    const out = parser.push('\n: keep-alive\n\nid: 2\r\nevent: task_started\r\ndata: {"seq":2}\r\n\r\n');
    expect(out).toEqual([
      { id: "1", event: "run_queued", data: '{"seq":1}' },
      { id: "2", event: "task_started", data: '{"seq":2}' },
    ]);
  });

  it("joins multi-line data and defaults the event name", () => {
    const parser = new SseParser();
    expect(parser.push("data: a\ndata: b\n\n")).toEqual([{ event: "message", data: "a\nb" }]);
  });

  it("reads the end event", () => {
    const parser = new SseParser();
    const [end] = parser.push('event: end\ndata: {"phase": "completed"}\n\n');
    expect(end?.event).toBe("end");
    expect(JSON.parse(end!.data)).toEqual({ phase: "completed" });
  });
});
