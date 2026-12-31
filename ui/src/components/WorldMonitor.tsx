/**
 * components/WorldMonitor.tsx — Full Intelligence Dashboard
 *
 * Dense 3-section information panel:
 *   Section 1 (45%) — Interactive dark world map with geo markers
 *   Section 2 (30%) — Live news feed grid + scrolling ticker
 *   Section 3 (25%) — Top-story thumbnails (replaces the YouTube embed, error 153) + market signals
 * CPU / RAM / battery and Jarvis's status are not repeated here: the HUD already shows them.
 */

import React, { useEffect, useRef, useState, useMemo, useCallback, Component } from "react";
import { motion } from "framer-motion";
import { API } from "../hooks/useJarvis";
import { MarketPanel } from "./MarketPanel";
import type { WorldMonitorData, MonitorState, MonitorView, MonitorLocation, MonitorAnswer, MonitorRoute,
  MonitorPlaces } from "../hooks/useJarvis";
// Leaflet CSS is loaded via <link> tag in index.html

import { MapContainer, TileLayer, CircleMarker, Circle, Polyline, Popup, Tooltip, useMap } from "react-leaflet";

// ── Error Boundary ───────────────────────────────

class MapErrorBoundary extends Component<
  { children: React.ReactNode },
  { hasError: boolean; error: string }
> {
  constructor(props: { children: React.ReactNode }) {
    super(props);
    this.state = { hasError: false, error: "" };
  }
  static getDerivedStateFromError(error: Error) {
    return { hasError: true, error: error.message };
  }
  componentDidCatch(error: Error) {
    console.error("[WorldMonitor] Map error:", error);
  }
  render() {
    if (this.state.hasError) {
      return (
        <div className="wm2-map-fallback">
          <span className="wm2-map-fallback__label">Map offline</span>
          <span className="wm2-map-fallback__detail">{this.state.error}</span>
        </div>
      );
    }
    return this.props.children;
  }
}

// ── Types ────────────────────────────────────────

interface WorldMonitorProps {
  data: WorldMonitorData;
  marketKey?: unknown;   // changes after each turn / alert so the market panel refreshes
  monitor?: MonitorState;
  onCloseMonitor?: () => void;
}

interface GeoMarker {
  id: string;
  lat: number;
  lng: number;
  label: string;
  type: "base" | "conflict" | "positive" | "science";
  pulse?: boolean;
}

interface NewsHeadline {
  title: string;
  source: string;
  timestamp?: string;
  image?: string;
  url?: string;
}

// ── Static Base Markers ──────────────────────────

const BASE_MARKERS: GeoMarker[] = [
  { id: "newdelhi", lat: 28.6139, lng: 77.209, label: "NEW DELHI", type: "base", pulse: true },
  { id: "washington", lat: 38.9072, lng: -77.0369, label: "WASHINGTON DC", type: "base" },
  { id: "london", lat: 51.5074, lng: -0.1278, label: "LONDON", type: "base" },
  { id: "beijing", lat: 39.9042, lng: 116.4074, label: "BEIJING", type: "base" },
  { id: "moscow", lat: 55.7558, lng: 37.6173, label: "MOSCOW", type: "base" },
];

// ── Color Map ────────────────────────────────────

const MARKER_COLORS: Record<string, string> = {
  base: "#3da9ff",
  conflict: "#ff5a73",
  positive: "#6ff2c0",
  science: "#7fa8ff",
};


// ── Clock Component ──────────────────────────────

function HeaderClock() {
  const [now, setNow] = useState(new Date());

  useEffect(() => {
    const t = setInterval(() => setNow(new Date()), 1000);
    return () => clearInterval(t);
  }, []);

  const local = now.toLocaleTimeString("en-IN", { hour12: false, hour: "2-digit", minute: "2-digit" });
  return <div className="wm2-header__clock" title={`UTC ${now.toUTCString().slice(17, 22)}`}>{local}</div>;
}

// ── Map Controller ───────────────────────────────

function MapDefaults() {
  const map = useMap();
  useEffect(() => {
    try {
      map.zoomControl?.remove();
      map.attributionControl?.setPrefix("");
    } catch (e) {
      // ignore
    }
  }, [map]);
  return null;
}

// ── Pulsing Circle Marker ────────────────────────

function PulsingMarker({ marker }: { marker: GeoMarker }) {
  const color = MARKER_COLORS[marker.type] || MARKER_COLORS.base;
  const isBase = marker.type === "base";
  const isHome = marker.id === "newdelhi";

  return (
    <>
      {/* Outer pulse ring */}
      <CircleMarker
        center={[marker.lat, marker.lng]}
        radius={isHome ? 10 : isBase ? 5 : 7}
        pathOptions={{
          color: color,
          fillColor: color,
          fillOpacity: 0.08,
          weight: 1,
          opacity: 0.3,
          className: marker.pulse ? "wm2-marker-pulse" : "",
        }}
      />
      {/* Inner dot */}
      <CircleMarker
        center={[marker.lat, marker.lng]}
        radius={isHome ? 4 : isBase ? 2 : 3}
        pathOptions={{
          color: color,
          fillColor: color,
          fillOpacity: isBase ? 0.4 : 0.8,
          weight: 1,
          opacity: isBase && !isHome ? 0.3 : 0.8,
        }}
      >
        <Popup className="wm2-map-popup">
          <span>{marker.label}</span>
        </Popup>
      </CircleMarker>
    </>
  );
}

// ── Location focus: fly to the user's position, show accuracy ──

function FocusController({ focus, bounds }: { focus: MonitorLocation | null; bounds: [number, number][] | null }) {
  const map = useMap();
  useEffect(() => {
    if (bounds && bounds.length) {
      map.setMaxZoom(17);
      map.flyToBounds(bounds, { paddingTopLeft: [Math.min(360, map.getSize().x * 0.5), 40], paddingBottomRight: [40, 40], duration: 1.6, maxZoom: 16 });
    } else if (focus) {
      map.setMaxZoom(16);
      map.flyTo([focus.lat, focus.lon], focus.approximate ? 10 : 15, { duration: 2.2 });
    } else {
      map.flyTo([20, 0], 2, { duration: 1.2 });
    }
  }, [focus, bounds, map]);
  return null;
}

// ── Route Jarvis worked out (skills/directions.py) ──

function RouteLayer({ route }: { route: MonitorRoute }) {
  return (
    <>
      {route.routes.slice(1).map((r, i) => (
        <Polyline key={`alt${i}`} positions={r.coords} pathOptions={{ color: "#7fa8ff", weight: 4, opacity: 0.35 }} />
      ))}
      <Polyline positions={route.routes[0].coords} pathOptions={{ color: "#3da9ff", weight: 6, opacity: 0.95 }} />
      {[route.from, route.to].map((p, i) => (
        <CircleMarker key={i} center={[p.lat, p.lon]} radius={7}
          pathOptions={{ color: "#ffffff", weight: 2, fillColor: i ? "#3da9ff" : "#0b1220", fillOpacity: 1 }}>
          <Tooltip permanent direction="top" offset={[0, -8]} className="wm2-loc-tip">{p.label}</Tooltip>
        </CircleMarker>
      ))}
    </>
  );
}

function RouteCard({ route }: { route: MonitorRoute }) {
  const [best, ...others] = route.routes;
  return (
    <div className="wm2-card">
      <div className="wm2-card__label">{route.mode === "driving" ? "Shortest route" : `Shortest ${route.mode} route`}</div>
      <div className="wm2-card__big">{best.distance}<span>{best.duration}{route.mode === "driving" ? " · no traffic" : ""}</span></div>
      <div className="wm2-card__sub">{route.from.label} → {route.to.label}</div>
      {best.via.length > 0 && <div className="wm2-card__sub">via {best.via.join(", ")}</div>}
      {others.map((r, i) => <div key={i} className="wm2-card__alt">Other · {r.distance}, {r.duration}{r.via.length ? ` · via ${r.via[0]}` : ""}</div>)}
    </div>
  );
}

function PlacesLayer({ places }: { places: MonitorPlaces }) {
  return (
    <>
      <CircleMarker center={[places.center.lat, places.center.lon]} radius={6}
        pathOptions={{ color: "#ffffff", weight: 2, fillColor: "#0b1220", fillOpacity: 1 }}>
        <Tooltip permanent direction="top" offset={[0, -8]} className="wm2-loc-tip">{places.center.label}</Tooltip>
      </CircleMarker>
      {places.places.map((p, i) => (
        <CircleMarker key={`${p.name}${i}`} center={[p.lat, p.lon]} radius={6}
          pathOptions={{ color: "#3da9ff", weight: 2, fillColor: "#3da9ff", fillOpacity: 0.85 }}>
          <Tooltip direction="top" offset={[0, -6]} className="wm2-loc-tip">{i + 1}. {p.name}</Tooltip>
        </CircleMarker>
      ))}
    </>
  );
}

function PlacesCard({ places }: { places: MonitorPlaces }) {
  const km = (m: number) => (m >= 1000 ? `${(m / 1000).toFixed(1)} km` : `${Math.round(m / 10) * 10} m`);
  return (
    <div className="wm2-card">
      <div className="wm2-card__label">{places.query} near {places.center.label}</div>
      {places.places.length === 0 && <div className="wm2-card__sub">Nothing listed on OpenStreetMap.</div>}
      <ol className="wm2-card__list">
        {places.places.slice(0, 6).map((p, i) => (
          <li key={i}><span>{p.name}</span><span>{km(p.distance_m)}</span></li>
        ))}
      </ol>
    </div>
  );
}

// ── Web answer Jarvis researched (skills/research.py) ──

function AnswerPanel({ answer, onClose }: { answer: MonitorAnswer; onClose?: () => void }) {
  return (
    <div className="wm2-answer">
      <div className="wm2-answer__bar">
        <span className="wm2-answer__q">{answer.query}</span>
        {onClose && <button className="wm2-viewer__close" onClick={onClose} title="Back to world map">✕</button>}
      </div>
      {answer.answer && <p className="wm2-answer__text">{answer.answer}</p>}
      <ol className="wm2-answer__sources">
        {answer.sources.map((s, i) => (
          <li key={i}>
            <a href={s.url} target="_blank" rel="noreferrer" title={s.url}>
              <span className="wm2-answer__site">{s.site || "source"}</span>
              <span className="wm2-answer__title">{s.title}</span>
              {s.snippet && <span className="wm2-answer__snippet">{s.snippet}</span>}
            </a>
          </li>
        ))}
      </ol>
    </div>
  );
}

function LocationMarker({ focus }: { focus: MonitorLocation }) {
  return (
    <>
      {focus.accuracy_m > 0 && (
        <Circle center={[focus.lat, focus.lon]} radius={focus.accuracy_m}
          pathOptions={{ color: "#3da9ff", fillColor: "#3da9ff", fillOpacity: 0.10, weight: 1 }} />
      )}
      <CircleMarker center={[focus.lat, focus.lon]} radius={7}
        pathOptions={{ color: "#ffffff", fillColor: "#3da9ff", fillOpacity: 1, weight: 2, className: "wm2-marker-pulse" }}>
        <Tooltip permanent direction="top" offset={[0, -8]} className="wm2-loc-tip">
          {focus.approximate ? "≈ " : ""}{focus.label || "You are here"}
          {focus.accuracy_m > 0 ? ` · ±${Math.round(focus.accuracy_m)} m` : ""}
        </Tooltip>
      </CircleMarker>
    </>
  );
}

// ── Embedded viewer (Google Maps, YouTube, what Jarvis's browser sees) ──

function MonitorViewer({ view, onClose }: { view: MonitorView; onClose?: () => void }) {
  return (
    <div className="wm2-viewer">
      <div className="wm2-viewer__bar">
        <span className="wm2-viewer__title">{view.title || "View"}</span>
        {onClose && <button className="wm2-viewer__close" onClick={onClose} title="Back to world map">✕</button>}
      </div>
      {view.kind === "image"
        ? <img className="wm2-viewer__img" src={view.url} alt={view.title} />
        : <iframe className="wm2-viewer__frame" src={view.url} title={view.title}
            allow="autoplay; encrypted-media; picture-in-picture; fullscreen" referrerPolicy="strict-origin-when-cross-origin" />}
    </div>
  );
}

// ── Map Section ──────────────────────────────────

function MapSection({ markers, flashSection, monitor, onCloseMonitor }: {
  markers: GeoMarker[]; flashSection: string | null; monitor?: MonitorState; onCloseMonitor?: () => void;
}) {
  const focus = monitor?.location ?? null;
  const route = monitor?.route ?? null;
  const places = monitor?.places ?? null;
  const bounds = useMemo<[number, number][] | null>(() => {
    if (route) return route.routes.flatMap((r) => r.coords);
    if (places) return [[places.center.lat, places.center.lon], ...places.places.map((p) => [p.lat, p.lon] as [number, number])];
    return null;
  }, [route, places]);
  const zoomedIn = !!(focus || route || places);
  return (
    <div className={`wm2-map ${flashSection === "map" ? "wm2-flash" : ""}`}>
      <MapErrorBoundary>
        <MapContainer
          center={[20, 0] as [number, number]}
          zoom={2}
          className="wm2-map__container"
          zoomControl={false}
          attributionControl={true}
          scrollWheelZoom={true}
          dragging={true}
          doubleClickZoom={false}
          minZoom={2}
          maxZoom={zoomedIn ? 17 : 6}
          style={{ width: "100%", height: "100%", background: "#000" }}
        >
          <MapDefaults />
          <TileLayer
            url="https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}" /* keyless dark tiles (CARTO now requires an API key) */
            attribution=""
          />
          {zoomedIn && (
            <TileLayer
              url="https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}" /* street and place names */
              attribution=""
            />
          )}
          <FocusController focus={focus} bounds={bounds} />
          {route ? <RouteLayer route={route} /> : places ? <PlacesLayer places={places} />
            : focus ? <LocationMarker focus={focus} /> : markers.map((marker: GeoMarker) => (
              <PulsingMarker key={marker.id} marker={marker} />
            ))}
        </MapContainer>
      </MapErrorBoundary>
      {route && <RouteCard route={route} />}
      {places && <PlacesCard places={places} />}
      {monitor?.answer && <AnswerPanel answer={monitor.answer} onClose={onCloseMonitor} />}
      {monitor?.view && <MonitorViewer view={monitor.view} onClose={onCloseMonitor} />}
      {zoomedIn && !monitor?.view && onCloseMonitor && (
        <button className="wm2-viewer__close wm2-viewer__close--map" onClick={onCloseMonitor} title="Back to world view">World view</button>
      )}
    </div>
  );
}

// ── News Tile ────────────────────────────────────

function NewsTile({ headline, index }: { headline: NewsHeadline; index: number }) {
  return (
    <motion.div
      className="wm2-news__tile"
      initial={{ opacity: 0, x: 30 }}
      animate={{ opacity: 1, x: 0 }}
      transition={{ delay: index * 0.08, duration: 0.35, ease: "easeOut" }}
    >
      <span className="wm2-news__tile-source">
        {headline.source || "Wire"}{headline.timestamp ? <span className="wm2-news__tile-time"> · {headline.timestamp}</span> : null}
      </span>
      <span className="wm2-news__tile-headline">{headline.title}</span>
    </motion.div>
  );
}

// ══════════════════════════════════════════════════
//  MAIN COMPONENT
// ══════════════════════════════════════════════════

export function WorldMonitor({ data, marketKey, monitor, onCloseMonitor }: WorldMonitorProps) {
  const { type, payload } = data;
  const [dynamicMarkers, setDynamicMarkers] = useState<GeoMarker[]>([]);
  const [headlines, setHeadlines] = useState<NewsHeadline[]>([]);
  const [flashSection, setFlashSection] = useState<string | null>(null);

  // Headlines with thumbnails come from /world-data (refreshed every 5 min). If it fails,
  // only this widget falls back to placeholders.
  useEffect(() => {
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    // Every 5 min when it works; every 30 s while the feed is down or empty (e.g. after a network blip).
    const schedule = (ok: boolean) => { if (alive) timer = setTimeout(load, ok ? 5 * 60 * 1000 : 30 * 1000); };
    const load = async () => {
      const ok = await fetchOnce();
      schedule(ok);
    };
    const fetchOnce = async (): Promise<boolean> => {
      try {
        const r = await fetch(`${API}/world-data`);
        if (!r.ok) throw new Error(String(r.status));
        const d = await r.json();
        if (!alive || !Array.isArray(d.news) || d.news.length === 0) return false;
        const list: NewsHeadline[] = d.news.map((a: any) => ({
          title: a.title || "", source: a.source || "WIRE", image: a.urlToImage || "", url: a.url || "",
          timestamp: a.publishedAt ? new Date(a.publishedAt).toLocaleTimeString("en-IN", { hour12: false, hour: "2-digit", minute: "2-digit" }) : "",
        }));
        setHeadlines((prev) => (prev.length && !prev[0].image ? prev : list));
        setDynamicMarkers(generateNewsMarkers(list));
        return true;
      } catch {
        return false;   /* keep the empty state, retry soon */
      }
    };
    load();
    return () => { alive = false; if (timer) clearTimeout(timer); };
  }, []);

  // Process incoming content updates
  useEffect(() => {
    if (type === "news" && payload.headlines) {
      const newHeadlines: NewsHeadline[] = (payload.headlines as any[]).map((h: any) => ({
        title: h.title || "",
        source: h.source || "WIRE",
        timestamp: new Date().toLocaleTimeString("en-IN", { hour12: false }),
      }));
      setHeadlines(newHeadlines);

      // Generate dynamic markers from news content
      const newsMarkers = generateNewsMarkers(newHeadlines);
      setDynamicMarkers(newsMarkers);

      // Flash the news section
      triggerFlash("news");
    }

    if (type === "weather") {
      triggerFlash("map");
    }

    if (type === "system") {
      triggerFlash("stats");
    }
  }, [type, payload]);

  const triggerFlash = useCallback((section: string) => {
    setFlashSection(section);
    setTimeout(() => setFlashSection(null), 600);
  }, []);

  // Combine base + dynamic markers
  const allMarkers = useMemo(
    () => [...BASE_MARKERS, ...dynamicMarkers],
    [dynamicMarkers]
  );

  return (
    <div className="wm2">
      {/* ── Header ── */}
      <div className="wm2-header">
        <div className="wm2-header__title">
          <span className="wm2-header__text">World Monitor</span>
        </div>
        <HeaderClock />
      </div>

      {/* ── Section 1: World Map ── */}
      <MapSection markers={allMarkers} flashSection={flashSection} monitor={monitor} onCloseMonitor={onCloseMonitor} />

      {/* ── Section 2: News Feed ── */}
      <div className={`wm2-news ${flashSection === "news" ? "wm2-flash" : ""}`}>
        <div className="wm2-news__section-header">
          <span className="wm2-news__section-label">Live feed</span>
          {headlines.length > 0 && <span className="wm2-news__count">{headlines.length} stories</span>}
        </div>
        {headlines.length > 0 ? (
          <div className="wm2-news__grid">
            {headlines.slice(0, 4).map((h, i) => <NewsTile key={`${h.title}-${i}`} headline={h} index={i} />)}
          </div>
        ) : (
          <div className="wm2-empty">No headlines yet — ask “what's the news?”</div>
        )}
      </div>

      {/* ── Section 3: Top stories + market signals ── */}
      <div className={`wm2-bottom ${flashSection === "stats" ? "wm2-flash" : ""}`}>
        {/* Left: top-story thumbnails (the YouTube live embed failed with error 153 under file://) */}
        <div className="wm2-live">
          <div className="wm2-live__header">
            <span className="wm2-live__label">Top stories</span>
          </div>
          <div className="wm2-thumbs">
            {headlines.filter((h) => h.image).slice(0, 3).map((h, i) => (
              <a key={`${h.url}-${i}`} className="wm2-thumb" href={h.url} target="_blank" rel="noreferrer" title={h.title}>
                <img src={h.image} alt="" loading="lazy" onError={(e) => ((e.target as HTMLImageElement).style.display = "none")} />
                <span className="wm2-thumb__caption">{h.title}</span>
              </a>
            ))}
            {headlines.filter((h) => h.image).length === 0 && (
              <div className="wm2-thumbs__empty">No pictures yet</div>
            )}
          </div>
        </div>

        {/* Middle: market watchlist signals */}
        <MarketPanel refreshKey={marketKey} />

      </div>
    </div>
  );
}

// ── Generate map markers from news content ───────

const CONFLICT_KEYWORDS = ["war", "attack", "bomb", "conflict", "military", "strike", "tension", "crisis", "threat", "missile"];
const POSITIVE_KEYWORDS = ["peace", "deal", "agreement", "aid", "rescue", "recovery", "growth", "success", "record"];
const SCIENCE_KEYWORDS = ["space", "nasa", "research", "ai", "tech", "quantum", "launch", "discovery", "climate", "science"];

const CITY_COORDS: Record<string, [number, number]> = {
  "ukraine": [48.38, 31.17], "russia": [55.75, 37.62], "china": [35.86, 104.2],
  "israel": [31.05, 34.85], "iran": [32.43, 53.69], "india": [20.59, 78.96],
  "usa": [37.09, -95.71], "uk": [55.38, -3.44], "france": [46.23, 2.21],
  "germany": [51.17, 10.45], "japan": [36.2, 138.25], "korea": [35.91, 127.77],
  "brazil": [-14.24, -51.93], "australia": [-25.27, 133.78], "taiwan": [23.7, 121.0],
  "gaza": [31.35, 34.31], "syria": [34.8, 38.99], "africa": [8.78, 34.51],
  "europe": [54.53, 15.26], "middle east": [29.31, 47.48],
};

function generateNewsMarkers(headlines: NewsHeadline[]): GeoMarker[] {
  const markers: GeoMarker[] = [];
  let counter = 0;

  for (const h of headlines) {
    const lower = h.title.toLowerCase();
    let markerType: GeoMarker["type"] = "science";

    if (CONFLICT_KEYWORDS.some((kw) => lower.includes(kw))) markerType = "conflict";
    else if (POSITIVE_KEYWORDS.some((kw) => lower.includes(kw))) markerType = "positive";
    else if (SCIENCE_KEYWORDS.some((kw) => lower.includes(kw))) markerType = "science";
    else continue; // skip generic headlines

    // Find a location match
    for (const [place, coords] of Object.entries(CITY_COORDS)) {
      if (lower.includes(place)) {
        markers.push({
          id: `news-${counter++}`,
          lat: coords[0] + (Math.random() - 0.5) * 2,
          lng: coords[1] + (Math.random() - 0.5) * 2,
          label: h.title.substring(0, 60),
          type: markerType,
          pulse: markerType === "conflict",
        });
        break;
      }
    }
  }

  return markers;
}
