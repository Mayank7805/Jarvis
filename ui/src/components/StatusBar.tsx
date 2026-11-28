/**
 * components/StatusBar.tsx — Top HUD bar: logo, core link, mode badges, clock.
 * (Alert banners live in HudParts.AlertStack.)
 */

import React, { useEffect, useState } from "react";
import { AnimatePresence, motion } from "framer-motion";

interface StatusBarProps {
  isConnected: boolean;
  skillMatched: string;
  codingMode: boolean;
  voiceEnabled: boolean;
  jarvisMb?: number;
  online?: boolean;
}

export function StatusBar({ isConnected, skillMatched, codingMode, voiceEnabled, jarvisMb, online }: StatusBarProps) {
  const [time, setTime] = useState(formatTime());

  useEffect(() => {
    const interval = setInterval(() => setTime(formatTime()), 1000);
    return () => clearInterval(interval);
  }, []);

  return (
    <div className="status-bar">
      <div className="status-bar__logo">J.A.R.V.I.S</div>
      <div className="status-bar__center">
        <div className={`connection-dot ${isConnected ? "connected" : "disconnected"}`} />
        <span className="connection-label">{isConnected ? "CORE ONLINE" : "CORE OFFLINE"}</span>
        {isConnected && !voiceEnabled && <span className="skill-badge skill-badge--warn">MIC OFF · TEXT ONLY</span>}
        {isConnected && online === false && (
          <span className="skill-badge skill-badge--warn" title="No internet: cloud brain, voice and live data are unavailable; offline fallbacks in use">NET DOWN · OFFLINE MODE</span>
        )}
        {codingMode && <span className="skill-badge skill-badge--mode">CODING MODE</span>}
        {jarvisMb ? <span className="status-bar__mem" title="Jarvis backend memory">{jarvisMb} MB</span> : null}
        <AnimatePresence>
          {skillMatched && (
            <motion.span className="skill-badge" initial={{ opacity: 0, x: -10 }} animate={{ opacity: 1, x: 0 }}
              exit={{ opacity: 0, x: 10 }} transition={{ duration: 0.3 }}>
              {skillMatched}
            </motion.span>
          )}
        </AnimatePresence>
      </div>
      <div className="status-bar__time">{time}</div>
    </div>
  );
}

function formatTime(): string {
  return new Date().toLocaleTimeString("en-US", { hour12: false, hour: "2-digit", minute: "2-digit", second: "2-digit" });
}
