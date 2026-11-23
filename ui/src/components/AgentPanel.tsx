/**
 * AgentPanel.tsx — Live view of Jarvis's thinking loop: the goal, the spoken plan, each tool
 * step as it runs (with its result), thoughts between steps, and a STOP button.
 * Hidden for plain conversation (no plan, no steps).
 */

import React from "react";
import type { AgentRun, AgentStep } from "../hooks/useJarvis";

const MARK: Record<AgentStep["status"], string> = { running: "◌", ok: "✓", failed: "✗", confirm: "?" };

const OUTCOME: Record<string, string> = {
  done: "COMPLETE", cancelled: "STOPPED", limit: "STEP LIMIT", needs_confirmation: "AWAITING YES / NO",
};

function describe(step: AgentStep): string {
  const name = step.tool.replace(/_/g, " ");
  const arg = Object.values(step.args || {}).find((v) => typeof v === "string" || typeof v === "number");
  return arg !== undefined && arg !== "" ? `${name} · ${String(arg)}` : name;
}

export function AgentPanel({ run, onStop, compact = false }: { run: AgentRun; onStop: () => void; compact?: boolean }) {
  if (!run.plan && run.steps.length === 0) return null;
  const state = run.active ? "THINKING" : OUTCOME[run.outcome] || "";
  return (
    <div className={`agent${run.active ? " is-active" : ""}${compact ? " agent--compact" : ""}`}>
      <div className="agent__head">
        <span className="agent__label">AGENT</span>
        <span className={`agent__state agent__state--${run.active ? "active" : run.outcome || "done"}`}>{state}</span>
        {run.active && <button className="agent__stop" onClick={onStop} title="Stop this task">■ STOP</button>}
      </div>
      {!compact && run.goal && <div className="agent__goal">“{run.goal}”</div>}
      {run.plan && <div className="agent__plan">{run.plan}</div>}
      <ol className="agent__steps">
        {run.steps.map((s) => (
          <li key={s.index} className={`agent__step agent__step--${s.status}`}>
            <span className="agent__mark">{MARK[s.status]}</span>
            <span className="agent__what">{describe(s)}</span>
            {!compact && s.message && <span className="agent__msg">{s.message}</span>}
          </li>
        ))}
      </ol>
      {!compact && run.thoughts.length > 0 && (
        <div className="agent__thought">› {run.thoughts[run.thoughts.length - 1]}</div>
      )}
    </div>
  );
}
