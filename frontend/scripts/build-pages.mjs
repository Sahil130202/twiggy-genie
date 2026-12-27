import fs from "node:fs";
import path from "node:path";
import { execSync } from "node:child_process";

const frontendDir = path.resolve(import.meta.dirname, "..");
const workDir = path.join(frontendDir, ".pages-build");
const outDir = path.join(frontendDir, "out-pages");
const showcaseDir = path.join(frontendDir, "pages-showcase");

function copyDir(src, dst) {
  fs.mkdirSync(dst, { recursive: true });
  for (const entry of fs.readdirSync(src, { withFileTypes: true })) {
    const s = path.join(src, entry.name);
    const d = path.join(dst, entry.name);
    if (entry.isDirectory()) {
      copyDir(s, d);
    } else if (entry.isFile()) {
      fs.copyFileSync(s, d);
    }
  }
}

try {
  fs.rmSync(workDir, { recursive: true, force: true });
  fs.rmSync(outDir, { recursive: true, force: true });
  fs.mkdirSync(workDir, { recursive: true });

  // Reuse existing installed node_modules via symlink so CI/local builds stay fast.
  const srcNodeModules = path.join(frontendDir, "node_modules");
  if (!fs.existsSync(srcNodeModules)) {
    throw new Error("node_modules missing. Run `npm ci` inside frontend/ first.");
  }
  fs.symlinkSync(srcNodeModules, path.join(workDir, "node_modules"), "dir");

  for (const file of [
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "tailwind.config.ts",
    "postcss.config.mjs",
  ]) {
    const p = path.join(frontendDir, file);
    if (fs.existsSync(p)) {
      fs.copyFileSync(p, path.join(workDir, file));
    }
  }

  // Copy shared stylesheet & types from src, excluding server-side API route handlers.
  copyDir(path.join(frontendDir, "src", "app"), path.join(workDir, "src", "app"));
  fs.rmSync(path.join(workDir, "src", "app", "api"), { recursive: true, force: true });
  fs.rmSync(path.join(workDir, "src", "app", "error.tsx"), { force: true });
  fs.rmSync(path.join(workDir, "src", "app", "global-error.tsx"), { force: true });

  // Overlay honest static-only showcase routes (no fake auth, no fake LLM, zero secrets).
  copyDir(path.join(showcaseDir, "app"), path.join(workDir, "src", "app"));

  // Use isolated static-export Next.js config with /twiggy-genie base path.
  fs.copyFileSync(
    path.join(frontendDir, "next.config.pages.mjs"),
    path.join(workDir, "next.config.mjs"),
  );

  execSync("npx next build", {
    cwd: workDir,
    stdio: "inherit",
    env: {
      ...process.env,
      NODE_ENV: "production",
    },
  });

  copyDir(path.join(workDir, "out"), outDir);
  // Ensure GitHub Pages serves _next/ static assets without Jekyll interference.
  fs.writeFileSync(path.join(outDir, ".nojekyll"), "", "utf-8");

  console.log(`\nStatic GitHub Pages build succeeded -> ${outDir}`);
} finally {
  fs.rmSync(workDir, { recursive: true, force: true });
}
