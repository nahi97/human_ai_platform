import { Fragment, useEffect, useRef, useState } from "react";
import { useCountdown, useSession, type ChatMessage, type Snapshot, type Tally } from "./ws";

const RULE_TEXT: Record<string, string> = {
  most_votes: "Most votes in the final round.",
  earlier_rounds: "Tie in the final round, broken by votes from the earlier round(s).",
  random_draw: "Tie that earlier rounds could not break, decided by a random draw.",
};

export default function App() {
  const { snap, conn, error, skewMs, endReason, send } = useSession();

  if (conn === "replaced") {
    return <Card title="Opened in another tab"><p>This study is now open in another tab. Please continue there.</p></Card>;
  }
  if (conn === "ended") {
    return endReason === "finished"
      ? <Card title="Session finished"><p>This session has already finished. Thank you for taking part.</p></Card>
      : <Card title="Session interrupted">
          <p>This session was stopped by a technical problem and cannot continue. Thank you for your time.</p>
          <p className="muted">Please contact the research team.</p>
        </Card>;
  }
  if (!snap) return <Card title="Connecting…"><p className="muted">One moment.</p></Card>;

  return (
    <>
      {conn === "reconnecting" && <div className="banner">Connection lost, reconnecting…</div>}
      <Screen snap={snap} skewMs={skewMs} send={send} />
      {error && <div className="toast">{error}</div>}
    </>
  );
}

type SendFn = (d: object) => void;

function Screen({ snap, skewMs, send }: { snap: Snapshot; skewMs: number; send: SendFn }) {
  switch (snap.phase) {
    case "WAITING":
      return (
        <Card title="Waiting room">
          <div className="spinner" aria-hidden />
          <p>Waiting for other participants to join. The study starts automatically.</p>
          <p className="muted">Please keep this tab open.</p>
        </Card>
      );
    case "STARTING":
      return (
        <Card title="Get ready">
          <p>You are <b>Player {snap.you}</b>.</p>
          <p>Over {snap.total_rounds} rounds, discuss with the other two players who should be the
            <b> Decision Maker</b> for a follow-up task, then vote. You may vote for anyone, including yourself.</p>
          <Timer snap={snap} skewMs={skewMs} label="Starting in" />
        </Card>
      );
    case "DISCUSSION":
    case "VOTING":
      return <Discussion snap={snap} skewMs={skewMs} send={send} />;
    case "ROUND_RESULT":
      return (
        <Card title={`Round ${snap.round} result`}>
          {snap.tallies.length > 0 ? (
            <><p>Anonymous vote count for this round:</p><TallyTable tallies={snap.tallies.slice(-1)} you={snap.you} /></>
          ) : <p>Round {snap.round} is over.</p>}
          <Timer snap={snap} skewMs={skewMs} label="Next round in" />
        </Card>
      );
    case "RESULTS":
      return <Results snap={snap} />;
  }
}

function Discussion({ snap, skewMs, send }: { snap: Snapshot; skewMs: number; send: SendFn }) {
  const voting = snap.phase === "VOTING";
  return (
    <div className="layout">
      <header className="topbar">
        <span>Round {snap.round} of {snap.total_rounds} · {voting ? "Vote" : "Discussion"}</span>
        <span>You are <b>Player {snap.you}</b></span>
        <Timer snap={snap} skewMs={skewMs} label="Time left" compact />
      </header>
      <Chat messages={snap.messages} you={snap.you} open={snap.chat_open} send={send} />
      {voting && <VotePanel snap={snap} send={send} />}
    </div>
  );
}

function Chat({ messages, you, open, send }: { messages: ChatMessage[]; you: string | null; open: boolean; send: SendFn }) {
  const [text, setText] = useState("");
  const endRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    endRef.current?.scrollIntoView({ block: "end" }); // block body: an effect must not return a non-function
  }, [messages.length]);

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!text.trim()) return;
    send({ type: "chat", text });
    setText("");
  };

  let lastRound = 0;
  return (
    <section className="chat">
      <div className="messages">
        {messages.length === 0 && <p className="muted center">No messages yet. Say hello!</p>}
        {messages.map((m) => {
          const divider = m.round !== lastRound ? <div className="divider" key={`r${m.round}`}>Round {m.round}</div> : null;
          lastRound = m.round;
          return (
            <Fragment key={m.id}>
              {divider}
              <div className={`msg ${m.from === you ? "mine" : ""}`}>
                <span className="who">{m.from === you ? `You (Player ${m.from})` : `Player ${m.from}`}</span>
                <span className="text">{m.text}</span>
              </div>
            </Fragment>
          );
        })}
        <div ref={endRef} />
      </div>
      <form className="composer" onSubmit={submit}>
        <input value={text} onChange={(e) => setText(e.target.value)} maxLength={300} disabled={!open}
          placeholder={open ? "Type a message…" : "Chat is closed during voting"} autoFocus />
        <button disabled={!open || !text.trim()}>Send</button>
      </form>
    </section>
  );
}

function VotePanel({ snap, send }: { snap: Snapshot; send: SendFn }) {
  return (
    <section className="vote">
      <h3>Who should be the Decision Maker?</h3>
      <div className="vote-buttons">
        {snap.players.map((p) => (
          <button key={p} className={snap.my_vote === p ? "chosen" : ""} disabled={snap.my_vote !== null}
            onClick={() => send({ type: "vote", target: p })}>
            Player {p}{p === snap.you ? " (you)" : ""}
          </button>
        ))}
      </div>
      <p className="muted">{snap.my_vote ? `You voted for Player ${snap.my_vote}. Waiting for the round to end…` : "Your vote is final once cast."}</p>
    </section>
  );
}

function Results({ snap }: { snap: Snapshot }) {
  const r = snap.result!;
  return (
    <Card title="Results">
      <p className="dm">Decision Maker: <b>Player {r.decision_maker}</b>{r.decision_maker === snap.you ? " (you)" : ""}</p>
      <p className="muted">{RULE_TEXT[r.rule]}{r.tied.length > 0 && ` Tied: ${r.tied.map((t) => `Player ${t}`).join(", ")}.`}</p>
      <TallyTable tallies={snap.tallies} you={snap.you} />
      <p>Thank you for taking part! You can close this tab.</p>
    </Card>
  );
}

function TallyTable({ tallies, you }: { tallies: Tally[]; you: string | null }) {
  const players = Object.keys(tallies[0]?.counts ?? {}).sort();
  return (
    <table className="tally">
      <thead><tr><th>Votes</th>{players.map((p) => <th key={p}>Player {p}{p === you ? " (you)" : ""}</th>)}</tr></thead>
      <tbody>{tallies.map((t) => (
        <tr key={t.round}><td>Round {t.round}</td>{players.map((p) => <td key={p}>{t.counts[p]}</td>)}</tr>
      ))}</tbody>
    </table>
  );
}

function Timer({ snap, skewMs, label, compact }: { snap: Snapshot; skewMs: number; label: string; compact?: boolean }) {
  const secs = useCountdown(snap.deadline, skewMs);
  return <span className={compact ? "timer compact" : "timer"}>{label}: <b>{secs}s</b></span>;
}

function Card({ title, children }: { title: string; children: React.ReactNode }) {
  return <main className="card"><h2>{title}</h2>{children}</main>;
}
