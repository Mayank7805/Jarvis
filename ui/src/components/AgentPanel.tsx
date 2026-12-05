/**
 * AgentPanel.tsx — Live view of Jarvis's thinking loop: the goal, the live plan (sub-goals with the
 * current one highlighted, confidence, assumptions), each tool step as it runs with its risk tier
 * and result, thoughts between steps, and a STOP button (the kill switch: halts and rolls back).
 * Hidden for plain conversation (no plan, no steps).
 */

import React from "react";
import type { AgentRun, AgentStep } from "../hooks/useJarvis";

const MARK: Record<AgentStep["status"], string> = { running: "◌", ok: "✓", failed: "✗", confirm: "?" };

const OUTCOME: Record<string, string> = {
  done: "COMPLETE", cancelled: "STOPPED", limit: "LIMIT REACHED", needs_confirmation: "AWAITING YES / NO",
};

// Risk tiers (core/agent/autonomy.py)
const TIER = ["READ", "ACT", "SENSITIVE", "DESTRUCTIVE"];

function describe(step: AgentStep): string {
  const name = step.tool.replace(/_/g, " ");
  const arg = Object.values(step.args || {}).find((v) => typeof v === "string" || typeof v === "number");
  return arg !== undefined && arg !== "" ? `${name} · ${String(arg)}` : name;
}

export function AgentPanel({ run, onStop, compact = false }: { run: AgentRun; onStop: () => void; compact?: boolean }) {
  if (!run.plan && run.steps.length === 0 && run.subgoals.length === 0) return null;
  const state = run.active ? "THINKING" : OUTCOME[run.outcome] || "";
  const limit = run.outcome === "limit" && run.limit ? ` · ${run.limit.replace("_", " ").toUpperCase()}` : "";
  return (
    <div className={`agent${run.active ? " is-active" : ""}${compact ? " agent--compact" : ""}`}>
      <div className="agent__head">
        <span className="agent__label">AGENT</span>
        {run.dryRun && <span className="agent__badge agent__badge--dry" title="Simulated: only read-only steps really run">DRY RUN</span>}
        <span className={`agent__state agent__state--${run.active ? "active" : run.outcome || "done"}`}>{state}{limit}</span>
        {run.confidence !== null && (
          <span className="agent__conf" title="Jarvis's own confidence that the plan meets the goal">
            <span className="agent__conf-bar"><span style={{ width: `${Math.round(run.confidence * 100)}%` }} /></span>
            {Math.round(run.confidence * 100)}%
          </span>
        )}
        {(run.active || run.outcome === "needs_confirmation") && (
          <button className="agent__stop" onClick={onStop} title="Kill switch: stop everything and undo what can be undone">■ STOP</button>
        )}
      </div>
      {!compact && run.goal && <div className="agent__goal">“{run.goal}”</div>}
      {run.plan && <div className="agent__plan">{run.plan}</div>}
      {run.subgoals.length > 0 && (
        <ol className="agent__subgoals">
          {run.subgoals.map((g, i) => (
            <li key={i} className={i < run.current ? "is-done" : i === run.current && run.active ? "is-current" : ""}>{g}</li>
          ))}
        </ol>
      )}
      {!compact && run.assumptions && <div className="agent__assume">Assuming: {run.assumptions}</div>}
      <ol className="agent__steps">
        {run.steps.map((s) => (
          <li key={s.index} className={`agent__step agent__step--${s.status}${s.simulated ? " is-simulated" : ""}`}>
            <span className="agent__mark">{MARK[s.status]}</span>
            <span className="agent__what">
              {typeof s.tier === "number" && <span className={`agent__tier agent__tier--${s.tier}`}>{TIER[s.tier] ?? s.tier}</span>}
              {describe(s)}
            </span>
            {!compact && (s.simulated ? <span className="agent__msg">simulated</span> : s.message && <span className="agent__msg">{s.message}</span>)}
          </li>
        ))}
      </ol>
      {run.rolledBack.length > 0 && <div className="agent__rollback">↺ Rolled back: {run.rolledBack.join(", ")}</div>}
      {!compact && run.thoughts.length > 0 && (
        <div className="agent__thought">› {run.thoughts[run.thoughts.length - 1]}</div>
      )}
    </div>
  );
}
