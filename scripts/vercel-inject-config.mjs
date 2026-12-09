#!/usr/bin/env node
/**
 * Vercel build step for the static dashboard and Store Console.
 *
 * Vercel runs this before publishing `frontend/`. It bakes the public API
 * origin into both config files so the deployed bundle can reach the hosted
 * staging API.
 *
 * Never place secrets here: config.js is served publicly.
 */
import { writeFileSync } from "node:fs";

const base = String(process.env.VEJIT_API_BASE || "")
  .trim()
  .replace(/\/+$/, "");

const body = [
  "// Generated at build time by scripts/vercel-inject-config.mjs.",
  "// VEJIT_API_BASE is public; never put secrets in this file.",
  `window.VEJIT_API_BASE = ${JSON.stringify(base)};`,
  "",
].join("\n");

for (const file of ["frontend/config.js", "frontend/console/config.js"]) {
  writeFileSync(file, body, "utf8");
}

console.log(`Injected VEJIT_API_BASE=${base || "(same-origin)"}`);
