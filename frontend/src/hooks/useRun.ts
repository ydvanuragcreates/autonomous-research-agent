import { useCallback, useEffect, useRef, useState } from "react";
import { api } from "../api/client";
import { followRun } from "../api/sse";
import { TERMINAL, type RunDetail, type RunEvent } from "../api/types";
import { REFRESH_ON } from "../lib/events";

const RECONNECT_MS = 2000;
const AWAIT_POLL_MS = 4000;

export interface RunState {
  run: RunDetail | null;
  events: RunEvent[];
  error: string | null;
  live: boolean;
  refresh: () => Promise<void>;
  /** Call after acting on the run (approve, answer, cancel) so the stream picks it up again. */
  wake: () => void;
}

/**
 * Loads a run and follows its event stream. The server ends the stream when the run finishes or waits
 * for input; while it waits, the run is polled (a decision may come from another client), and the
 * stream is reopened from the last sequence number as soon as it moves again.
 */
export function useRun(runId: string | null): RunState {
  const [run, setRun] = useState<RunDetail | null>(null);
  const [events, setEvents] = useState<RunEvent[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [live, setLive] = useState(false);
  const [generation, setGeneration] = useState(0);
  const lastSeq = useRef(0);
  const refreshTimer = useRef<number | undefined>(undefined);

  const refresh = useCallback(async () => {
    if (!runId) return;
    try {
      setRun(await api.run(runId));
      setError(null);
    } catch (exc) {
      setError(exc instanceof Error ? exc.message : String(exc));
    }
  }, [runId]);

  const scheduleRefresh = useCallback(() => {
    window.clearTimeout(refreshTimer.current);
    refreshTimer.current = window.setTimeout(() => void refresh(), 250);
  }, [refresh]);

  const wake = useCallback(() => setGeneration((g) => g + 1), []);

  // Reset when the run changes.
  useEffect(() => {
    setRun(null);
    setEvents([]);
    setError(null);
    lastSeq.current = 0;
    void refresh();
  }, [runId, refresh]);

  // Follow the stream.
  useEffect(() => {
    if (!runId) return;
    const controller = new AbortController();
    let stopped = false;
    const onEvent = (event: RunEvent) => {
      if (event.seq <= lastSeq.current) return;
      lastSeq.current = event.seq;
      setEvents((prev) => [...prev, event]);
      if (REFRESH_ON.has(event.type)) scheduleRefresh();
    };
    (async () => {
      while (!stopped) {
        setLive(true);
        let end = null;
        try {
          end = await followRun(runId, lastSeq.current, onEvent, controller.signal);
        } catch (exc) {
          if (controller.signal.aborted) return;
          setError(exc instanceof Error ? exc.message : String(exc));
        }
        setLive(false);
        await refresh();
        if (stopped) return;
        if (end && TERMINAL.has(end.phase as never)) return;
        if (end && end.phase === "awaiting_input") {
          // Wait until the run moves (decided here or elsewhere), then reconnect.
          for (;;) {
            await sleep(AWAIT_POLL_MS, controller.signal);
            if (stopped) return;
            const current = await api.run(runId).catch(() => null);
            if (current && current.phase !== "awaiting_input") {
              setRun(current);
              break;
            }
          }
        } else {
          await sleep(RECONNECT_MS, controller.signal);
        }
      }
    })();
    return () => {
      stopped = true;
      controller.abort();
      window.clearTimeout(refreshTimer.current);
    };
  }, [runId, generation, refresh, scheduleRefresh]);

  return { run, events, error, live, refresh, wake };
}

function sleep(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const timer = window.setTimeout(resolve, ms);
    signal.addEventListener("abort", () => {
      window.clearTimeout(timer);
      resolve();
    });
  });
}
