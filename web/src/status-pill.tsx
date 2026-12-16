import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { Component as Loader3 } from "./components/ui/loader-3";
import "./status-pill.css";

type AgentStatus = {
  working: boolean;
  label: string;
  started_at?: number | null;
};

declare global {
  interface Window {
    blueyAgentStatus?: AgentStatus;
  }
}

function BlueyTopStatusPill() {
  const [status, setStatus] = useState<AgentStatus>(
    window.blueyAgentStatus ?? { working: false, label: "Ready" },
  );
  const [now, setNow] = useState(Date.now());

  useEffect(() => {
    const handleStatus = (event: Event) => {
      setStatus((event as CustomEvent<AgentStatus>).detail);
    };
    const timer = window.setInterval(() => setNow(Date.now()), 250);
    window.addEventListener("bluey-agent-status", handleStatus);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("bluey-agent-status", handleStatus);
    };
  }, []);

  const elapsed =
    status.working && status.started_at
      ? `${Math.max(0, (now - status.started_at * 1000) / 1000).toFixed(1)}s`
      : "0.0s";

  return (
    <div
      className="bluey-top-status-pill"
      role="status"
      aria-live="polite"
      aria-label={status.working ? `Bluey working: ${status.label}` : "Bluey ready"}
    >
      {status.working ? <Loader3 /> : <span className="bluey-ready-dot" aria-hidden="true" />}
      <div className="bluey-status-copy">
        <span className="bluey-status-title">
          {status.working ? "BLUEY WORKING" : "BLUEY READY"}
        </span>
        <span className="bluey-status-label">{status.label || "Ready"}</span>
      </div>
      <span className="bluey-status-elapsed">{elapsed}</span>
    </div>
  );
}

const rootElement = document.getElementById("bluey-status-root");
if (rootElement) {
  createRoot(rootElement).render(<BlueyTopStatusPill />);
}
