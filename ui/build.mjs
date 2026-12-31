// build.mjs — bundle the HUD with esbuild (a script, not CLI flags, so quoting works the same in cmd/PowerShell/bash).
import { build } from "esbuild";

const dev = process.argv.includes("--dev");

await build({
  entryPoints: ["src/index.tsx"],
  bundle: true,
  outfile: "dist/bundle.js",
  platform: "browser",
  target: "chrome120",
  minify: !dev,
  sourcemap: dev ? "inline" : "linked",
  define: { "process.env.NODE_ENV": JSON.stringify(dev ? "development" : "production") },
  logLevel: "info",
});
