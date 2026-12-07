/**
 * components/PlasmaOrb.tsx — The core: a ring of flowing blue plasma, rendered by a WebGL fragment
 * shader at the display's frame rate.
 *
 * Several thin filaments, each displaced by 3D simplex noise around the ring, are summed additively
 * with a soft glow and faint smoke inside the ring. Everything reacts to Jarvis's state:
 *   idle       slow drift, dim            listening  brighter, follows your mic level
 *   thinking   faster swirl               speaking   pulses with a speech-like rhythm
 *   offline    grey and nearly still
 * Uniforms are eased every frame, so state changes morph instead of jumping. No React re-renders
 * happen per frame: the mic level is read from a shared object (hooks/useJarvis `audioLevel`).
 * If WebGL is unavailable a plain CSS ring is shown instead.
 */

import React, { useEffect, useRef, useState } from "react";
import { audioLevel, JarvisStatus } from "../hooks/useJarvis";

const VERT = `attribute vec2 p; void main(){ gl_Position = vec4(p, 0.0, 1.0); }`;

const FRAG = `
precision highp float;
uniform vec2 u_res;
uniform float u_time;      // seconds, already scaled by speed
uniform float u_amp;       // 0..1 voice level
uniform float u_energy;    // 0..1 overall brightness for the state
uniform vec3 u_c1;         // deep colour
uniform vec3 u_c2;         // bright colour

// 3D simplex noise — Ashima Arts / Stefan Gustavson (MIT)
vec3 mod289(vec3 x){ return x - floor(x * (1.0/289.0)) * 289.0; }
vec4 mod289(vec4 x){ return x - floor(x * (1.0/289.0)) * 289.0; }
vec4 permute(vec4 x){ return mod289(((x*34.0)+1.0)*x); }
vec4 taylorInvSqrt(vec4 r){ return 1.79284291400159 - 0.85373472095314 * r; }
float snoise(vec3 v){
  const vec2 C = vec2(1.0/6.0, 1.0/3.0);
  const vec4 D = vec4(0.0, 0.5, 1.0, 2.0);
  vec3 i  = floor(v + dot(v, C.yyy));
  vec3 x0 = v - i + dot(i, C.xxx);
  vec3 g = step(x0.yzx, x0.xyz);
  vec3 l = 1.0 - g;
  vec3 i1 = min(g.xyz, l.zxy);
  vec3 i2 = max(g.xyz, l.zxy);
  vec3 x1 = x0 - i1 + C.xxx;
  vec3 x2 = x0 - i2 + C.yyy;
  vec3 x3 = x0 - D.yyy;
  i = mod289(i);
  vec4 p = permute(permute(permute(i.z + vec4(0.0, i1.z, i2.z, 1.0))
                 + i.y + vec4(0.0, i1.y, i2.y, 1.0)) + i.x + vec4(0.0, i1.x, i2.x, 1.0));
  float n_ = 0.142857142857;
  vec3 ns = n_ * D.wyz - D.xzx;
  vec4 j = p - 49.0 * floor(p * ns.z * ns.z);
  vec4 x_ = floor(j * ns.z);
  vec4 y_ = floor(j - 7.0 * x_);
  vec4 x = x_ * ns.x + ns.yyyy;
  vec4 y = y_ * ns.x + ns.yyyy;
  vec4 h = 1.0 - abs(x) - abs(y);
  vec4 b0 = vec4(x.xy, y.xy);
  vec4 b1 = vec4(x.zw, y.zw);
  vec4 s0 = floor(b0)*2.0 + 1.0;
  vec4 s1 = floor(b1)*2.0 + 1.0;
  vec4 sh = -step(h, vec4(0.0));
  vec4 a0 = b0.xzyw + s0.xzyw*sh.xxyy;
  vec4 a1 = b1.xzyw + s1.xzyw*sh.zzww;
  vec3 p0 = vec3(a0.xy, h.x);
  vec3 p1 = vec3(a0.zw, h.y);
  vec3 p2 = vec3(a1.xy, h.z);
  vec3 p3 = vec3(a1.zw, h.w);
  vec4 norm = taylorInvSqrt(vec4(dot(p0,p0), dot(p1,p1), dot(p2,p2), dot(p3,p3)));
  p0 *= norm.x; p1 *= norm.y; p2 *= norm.z; p3 *= norm.w;
  vec4 m = max(0.6 - vec4(dot(x0,x0), dot(x1,x1), dot(x2,x2), dot(x3,x3)), 0.0);
  m = m * m;
  return 42.0 * dot(m*m, vec4(dot(p0,x0), dot(p1,x1), dot(p2,x2), dot(p3,x3)));
}

float fbm(vec3 p){
  float s = 0.0, a = 0.55;
  for (int i = 0; i < 3; i++) { s += a * snoise(p); p = p * 2.03 + 11.7; a *= 0.5; }
  return s;
}

void main(){
  vec2 uv = (gl_FragCoord.xy - 0.5 * u_res) / (0.5 * min(u_res.x, u_res.y));
  float d = length(uv);
  vec2 dir = uv / max(d, 1e-4);
  float t = u_time;
  float R = 0.66 + 0.035 * u_amp;

  // filaments: thin noisy rings that fade in and out along the ring, so they read as wisps
  float fil = 0.0;
  for (int i = 0; i < 8; i++) {
    float fi = float(i);
    float n = fbm(vec3(dir * 1.15 + fi * 2.31, t * 0.22 + fi * 1.73));
    float r = R + n * (0.10 + 0.12 * u_amp) + 0.012 * sin(t * 0.7 + fi);
    float w = 0.004 + 0.010 * fract(fi * 0.618);
    float f = w / (abs(d - r) + w * 0.8);
    float along = smoothstep(-0.15, 0.75, snoise(vec3(dir * 1.6, t * 0.35 + fi * 4.1)));
    fil += f * f * along;
  }
  fil *= 0.34;

  // streaks curling in from the rim towards the middle
  float curl = 0.0;
  for (int i = 0; i < 3; i++) {
    float fi = float(i);
    float n = fbm(vec3(dir * 1.4 + fi * 5.7, t * 0.18 + fi * 3.3));
    float r = R - 0.14 + n * 0.30;
    float w = 0.004 + 0.004 * fi;
    float f = w / (abs(d - r) + w * 0.9);
    float along = smoothstep(0.15, 0.85, snoise(vec3(dir * 1.2 + 9.0, t * 0.25 + fi * 6.1)));
    curl += f * f * along;
  }
  curl *= 0.22;

  // broad smoky sheets around the rim
  float band = 0.0;
  for (int i = 0; i < 3; i++) {
    float fi = float(i);
    float n = fbm(vec3(dir * 0.9 - fi * 1.9, t * 0.15 + fi * 7.3));
    float r = R - 0.03 + n * 0.16;
    float w = 0.04 + 0.025 * fi;
    float f = w / (abs(d - r) + w);
    float along = smoothstep(-0.1, 0.9, snoise(vec3(dir * 1.3 + 5.0, t * 0.2 + fi * 2.7)));
    band += f * f * along;
  }
  band *= 0.12;
  fil += curl;

  // faint haze inside, stretched along the ring (polar) so it flows instead of forming blobs
  float inside = smoothstep(R + 0.02, R - 0.5, d);
  float haze = fbm(vec3(dir * 2.2, d * 2.0 - t * 0.08));
  float wisp = pow(max(0.0, haze), 2.0) * inside * smoothstep(0.25, 0.6, d) * (0.12 + 0.25 * u_energy);

  // soft halo hugging the ring
  float halo = exp(-abs(d - R) * 9.0) * 0.32 + exp(-abs(d - R) * 3.0) * 0.08;

  float e = 0.55 + 0.75 * u_energy + 0.55 * u_amp;
  vec3 col = u_c1 * (halo + wisp * 1.3 + band * 1.1) * e;
  col += mix(u_c1, u_c2, clamp(fil * 0.55 + band * 0.3, 0.0, 1.0)) * (fil + band * 0.6) * e;
  col += vec3(0.70, 0.95, 1.0) * pow(clamp(fil * 0.40, 0.0, 1.0), 2.5) * e;   // white-hot cores

  col = 1.0 - exp(-col * 1.35);                    // tone map
  col *= smoothstep(1.0, 0.82, d);                 // fade at the canvas edge
  float a = clamp(max(col.r, max(col.g, col.b)) * 1.2, 0.0, 1.0);
  gl_FragColor = vec4(col, a);
}`;

type Look = { energy: number; speed: number; c1: [number, number, number]; c2: [number, number, number] };

const BLUE1: [number, number, number] = [0.0, 0.30, 0.95];
const BLUE2: [number, number, number] = [0.30, 0.86, 1.0];

const LOOKS: Record<JarvisStatus, Look> = {
  idle:          { energy: 0.25, speed: 0.55, c1: BLUE1, c2: BLUE2 },
  wake_detected: { energy: 1.00, speed: 1.30, c1: BLUE1, c2: [0.55, 0.95, 1.0] },
  listening:     { energy: 0.70, speed: 0.95, c1: BLUE1, c2: [0.40, 0.92, 1.0] },
  transcribing:  { energy: 0.55, speed: 1.60, c1: [0.02, 0.26, 0.95], c2: [0.40, 0.82, 1.0] },
  thinking:      { energy: 0.55, speed: 2.30, c1: [0.06, 0.22, 0.95], c2: [0.45, 0.78, 1.0] },
  speaking:      { energy: 0.75, speed: 1.05, c1: BLUE1, c2: [0.35, 0.90, 1.0] },
  offline:       { energy: 0.08, speed: 0.20, c1: [0.18, 0.20, 0.26], c2: [0.40, 0.42, 0.50] },
};

function compile(gl: WebGLRenderingContext, type: number, src: string) {
  const s = gl.createShader(type)!;
  gl.shaderSource(s, src);
  gl.compileShader(s);
  if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s) || "shader error");
  return s;
}

export function PlasmaOrb({ status, size = 420, onClick, onDoubleClick, title }: {
  status: JarvisStatus; size?: number; onClick?: () => void; onDoubleClick?: () => void; title?: string;
}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const statusRef = useRef(status);
  const [failed, setFailed] = useState(false);
  statusRef.current = status;

  useEffect(() => {
    const el = canvas.current;
    if (!el) return;
    const gl = el.getContext("webgl", { premultipliedAlpha: true, alpha: true, antialias: false });
    if (!gl) { setFailed(true); return; }
    let prog: WebGLProgram;
    try {
      prog = gl.createProgram()!;
      gl.attachShader(prog, compile(gl, gl.VERTEX_SHADER, VERT));
      gl.attachShader(prog, compile(gl, gl.FRAGMENT_SHADER, FRAG));
      gl.linkProgram(prog);
      if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(prog) || "link error");
    } catch (e) {
      console.error("[PlasmaOrb]", e);
      setFailed(true);
      return;
    }
    gl.useProgram(prog);
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
    const loc = gl.getAttribLocation(prog, "p");
    gl.enableVertexAttribArray(loc);
    gl.vertexAttribPointer(loc, 2, gl.FLOAT, false, 0, 0);
    const u = (n: string) => gl.getUniformLocation(prog, n);
    const uRes = u("u_res"), uTime = u("u_time"), uAmp = u("u_amp"), uEnergy = u("u_energy"), uC1 = u("u_c1"), uC2 = u("u_c2");

    const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    const resize = () => {
      const r = el.getBoundingClientRect();
      el.width = Math.max(1, Math.round(r.width * dpr));
      el.height = Math.max(1, Math.round(r.height * dpr));
      gl.viewport(0, 0, el.width, el.height);
    };
    resize();
    const ro = new ResizeObserver(resize);
    ro.observe(el);

    // eased state
    const cur = { energy: 0.2, speed: 0.5, amp: 0, c1: [...BLUE1], c2: [...BLUE2] };
    let clock = 0, last = performance.now(), raf = 0;
    const ease = (a: number, b: number, k: number) => a + (b - a) * k;

    const frame = (now: number) => {
      const dt = Math.min(0.05, (now - last) / 1000);
      last = now;
      const st = statusRef.current;
      const look = LOOKS[st] || LOOKS.idle;
      let targetAmp = 0;
      if (st === "listening" && now - audioLevel.at < 400) targetAmp = audioLevel.mic;
      else if (st === "speaking") {
        // The TTS player doesn't expose samples: a syllable-like envelope (4-7 Hz) stands in for it
        const s = now / 1000;
        targetAmp = 0.25 + 0.55 * Math.abs(Math.sin(s * 6.7) * Math.sin(s * 2.9 + 1.3)) + 0.1 * Math.sin(s * 17.0);
      } else if (st === "wake_detected") targetAmp = 0.8;
      const k = 1 - Math.exp(-dt * 6);
      cur.energy = ease(cur.energy, look.energy, k);
      cur.speed = ease(cur.speed, look.speed, k);
      cur.amp = ease(cur.amp, targetAmp, 1 - Math.exp(-dt * (targetAmp > cur.amp ? 18 : 7)));
      for (let i = 0; i < 3; i++) {
        cur.c1[i] = ease(cur.c1[i], look.c1[i], k);
        cur.c2[i] = ease(cur.c2[i], look.c2[i], k);
      }
      clock += dt * cur.speed;
      gl.uniform2f(uRes, el.width, el.height);
      gl.uniform1f(uTime, clock + 40);
      gl.uniform1f(uAmp, Math.max(0, Math.min(1, cur.amp)));
      gl.uniform1f(uEnergy, cur.energy);
      gl.uniform3f(uC1, cur.c1[0], cur.c1[1], cur.c1[2]);
      gl.uniform3f(uC2, cur.c2[0], cur.c2[1], cur.c2[2]);
      gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
      raf = requestAnimationFrame(frame);
    };
    raf = requestAnimationFrame(frame);
    // Pause when the window is hidden (tray): no GPU work nobody sees
    const onVis = () => {
      cancelAnimationFrame(raf);
      if (!document.hidden) { last = performance.now(); raf = requestAnimationFrame(frame); }
    };
    document.addEventListener("visibilitychange", onVis);
    return () => {
      cancelAnimationFrame(raf);
      ro.disconnect();
      document.removeEventListener("visibilitychange", onVis);
      gl.getExtension("WEBGL_lose_context")?.loseContext();
    };
  }, []);

  return (
    <div className={`core core--${status}`} style={{ width: size, height: size, margin: `${-size * 0.1}px 0 ${-size * 0.12}px` }}
      onClick={onClick}
      onDoubleClick={onDoubleClick} title={title}>
      {failed ? <div className="core__fallback" /> : <canvas ref={canvas} className="core__canvas" />}
    </div>
  );
}
