import { useCallback, useEffect, useRef, useState } from "react";

export type Phase = "WAITING" | "STARTING" | "DISCUSSION" | "VOTING" | "ROUND_RESULT" | "RESULTS";

export interface ChatMessage { id: string; round: number; from: string; text: string; ts: number }
export interface Tally { round: number; counts: Record<string, number> }
export interface Result { decision_maker: string; rule: "most_votes" | "earlier_rounds" | "random_draw"; tied: string[] }

export interface Snapshot {
  type: "snapshot";
  server_now: number;
  phase: Phase;
  round: number;
  total_rounds: number;
  deadline: number | null;
  you: string | null;
  players: string[];
  messages: ChatMessage[];
  chat_open: boolean;
  my_vote: string | null;
  tallies: Tally[];
  result: Result | null;
}

export type ConnState = "connecting" | "open" | "reconnecting" | "replaced" | "ended";
export type EndReason = "interrupted" | "finished";

const TOKEN_KEY = "participant_token"; // sessionStorage: one seat per tab
const WORKER_KEY = "participant_worker"; // backend worker that holds this tab's seat
const CLOSE_REPLACED = 4001;
const CLOSE_SESSION_ENDED = 4002; // session from before a server restart: cannot be rejoined
const CLOSE_REDIRECT = 4003; // seat is on another backend worker: reconnect there at once
const MAX_REDIRECTS = 3; // in a row, without a snapshot in between; then fall back to the normal backoff

// sessionStorage can throw (private mode, blocked storage): the seat then lasts for this page only.
function readKey(key: string): string | null {
  try { return sessionStorage.getItem(key); } catch { return null; }
}
function writeKey(key: string, value: string) {
  try { sessionStorage.setItem(key, value); } catch { /* see above */ }
}
function removeKey(key: string) {
  try { sessionStorage.removeItem(key); } catch { /* see above */ }
}

export function useSession() {
  const [snap, setSnap] = useState<Snapshot | null>(null);
  const [conn, setConn] = useState<ConnState>("connecting");
  const [error, setError] = useState<string | null>(null);
  const [skewMs, setSkewMs] = useState(0); // server clock - client clock
  const [endReason, setEndReason] = useState<EndReason | null>(null);
  const wsRef = useRef<WebSocket | null>(null);

  useEffect(() => {
    let stopped = false;
    let attempt = 0;
    let redirects = 0;
    let retryTimer: number | undefined;

    const connect = () => {
      const proto = location.protocol === "https:" ? "wss" : "ws";
      const worker = readKey(WORKER_KEY);
      const ws = new WebSocket(`${proto}://${location.host}/ws${worker ? `/${worker}` : ""}`);
      wsRef.current = ws;
      let opened = false;
      ws.onopen = () => {
        opened = true;
        attempt = 0;
        setConn("open");
        ws.send(JSON.stringify({ type: "hello", token: readKey(TOKEN_KEY) }));
      };
      ws.onmessage = (ev) => {
        const msg = JSON.parse(ev.data);
        if (msg.type === "welcome") writeKey(TOKEN_KEY, msg.token);
        else if (msg.type === "redirect") writeKey(WORKER_KEY, msg.worker);
        else if (msg.type === "snapshot") {
          redirects = 0;
          setSkewMs(msg.server_now * 1000 - Date.now());
          setSnap(msg);
          setError(null);
        } else if (msg.type === "error") setError(msg.message);
        else if (msg.type === "session_ended") setEndReason(msg.reason);
      };
      ws.onclose = (ev) => {
        if (stopped) return;
        if (ev.code === CLOSE_REPLACED) { setConn("replaced"); return; } // never reconnect
        // Keep the token: a refresh shows this message again instead of joining a new session.
        if (ev.code === CLOSE_SESSION_ENDED) { setConn("ended"); return; }
        if (ev.code === CLOSE_REDIRECT && redirects < MAX_REDIRECTS) { redirects += 1; connect(); return; }
        // Could not even reach the stored worker: it may be gone for good. Forget it and ask any worker
        // via /ws, which redirects back if it is alive (one extra hop) or says "session interrupted"
        // once it has been declared dead.
        if (!opened && worker) removeKey(WORKER_KEY);
        setConn("reconnecting");
        attempt += 1;
        retryTimer = window.setTimeout(connect, Math.min(500 * 2 ** attempt, 5000));
      };
    };
    connect();
    return () => {
      stopped = true;
      window.clearTimeout(retryTimer);
      wsRef.current?.close();
    };
  }, []);

  const send = useCallback((data: object) => {
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(data));
  }, []);

  return { snap, conn, error, skewMs, endReason, send };
}

/** Seconds left until `deadline` (server epoch seconds), corrected for clock skew. */
export function useCountdown(deadline: number | null, skewMs: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (deadline == null) return;
    const id = window.setInterval(() => setNow(Date.now()), 250);
    return () => window.clearInterval(id);
  }, [deadline]);
  if (deadline == null) return 0;
  return Math.max(0, Math.ceil((deadline * 1000 - (now + skewMs)) / 1000));
}
