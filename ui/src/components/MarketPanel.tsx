/**
 * components/MarketPanel.tsx — Watchlist signals (bullish / bearish / neutral + confidence).
 *
 * Reads /market (the watchlist file only — it never triggers predictions), every 30 s and
 * whenever `refreshKey` changes (e.g. a market alert or a market command just ran).
 */

import React, { useEffect, useState } from "react";
import { API } from "../hooks/useJarvis";

interface MarketItem {
  symbol: string;
  name: string;
  timeframe: string;
  signal: "bullish" | "bearish" | "neutral" | null;
  confidence: number | null;
  checked: number | null;
}

const SIGNAL_STYLE: Record<string, { color: string; arrow: string }> = {
  bullish: { color: "var(--accent-green)", arrow: "▲" },
  bearish: { color: "var(--accent-red)", arrow: "▼" },
  neutral: { color: "var(--accent-yellow)", arrow: "◆" },
};

function ago(ts: number | null): string {
  if (!ts) return "—";
  const m = Math.round((Date.now() / 1000 - ts) / 60);
  return m < 1 ? "now" : m < 60 ? `${m}m` : `${Math.round(m / 60)}h`;
}

export function MarketPanel({ refreshKey }: { refreshKey?: unknown }) {
  const [items, setItems] = useState<MarketItem[]>([]);
  const [online, setOnline] = useState(true);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      try {
        const r = await fetch(`${API}/market`);
        if (!r.ok) throw new Error(String(r.status));
        const d = await r.json();
        if (alive) { setItems(Array.isArray(d.items) ? d.items : []); setOnline(true); }
      } catch {
        if (alive) setOnline(false);
      }
    };
    load();
    const t = setInterval(load, 30_000);
    return () => { alive = false; clearInterval(t); };
  }, [refreshKey]);

  return (
    <div className="mkt">
      <div className="wm2-live__header">
        <span className="mkt__dot">●</span>
        <span className="mkt__label">MARKET SIGNALS</span>
      </div>
      <div className="mkt__list">
        {items.length === 0 && (
          <div className="mkt__empty">{online ? 'Say "watch Bitcoin on the 4 hour chart"' : "Market data offline"}</div>
        )}
        {items.slice(0, 6).map((i) => {
          const s = SIGNAL_STYLE[i.signal || ""] || { color: "var(--text-dim)", arrow: "·" };
          const pct = i.confidence == null ? 0 : Math.round(i.confidence * 100);
          return (
            <div key={`${i.symbol}-${i.timeframe}`} className="mkt__row" title={`checked ${ago(i.checked)} ago`}>
              <span className="mkt__name">{i.name}</span>
              <span className="mkt__tf">{i.timeframe}</span>
              <span className="mkt__signal" style={{ color: s.color }}>
                {s.arrow} {(i.signal || "pending").toUpperCase()}
              </span>
              <span className="mkt__bar">
                <span className="mkt__bar-fill" style={{ width: `${pct}%`, background: s.color }} />
              </span>
              <span className="mkt__pct" style={{ color: s.color }}>{i.confidence == null ? "--" : `${pct}%`}</span>
            </div>
          );
        })}
      </div>
    </div>
  );
}
