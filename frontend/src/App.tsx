import { useEffect, useState } from "react";

export default function App() {
  const [status, setStatus] = useState("checking…");
  useEffect(() => {
    fetch("/api/health")
      .then((r) => r.json())
      .then((j) => setStatus(`backend ${j.status}, db ${j.db ? "up" : "down"}`))
      .catch(() => setStatus("backend unreachable"));
  }, []);
  return <main className="card">{status}</main>;
}
