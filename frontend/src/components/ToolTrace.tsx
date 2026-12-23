"use client";

import { useState } from "react";

import { sanitizeForDisplay } from "@/lib/toolFormatters";
import { ToolTraceEntry } from "@/lib/types";

interface ToolTraceProps {
  entries: ToolTraceEntry[];
  isStreaming?: boolean;
}

export function ToolTrace({ entries, isStreaming = false }: ToolTraceProps) {
  const [expanded, setExpanded] = useState(false);
  const [openDetailIds, setOpenDetailIds] = useState<Record<string, boolean>>({});

  if (entries.length === 0) return null;

  const errorCount = entries.filter((item) => item.status === "error").length;
  const runningCount = entries.filter((item) => item.status === "running").length;

  function toggleDetail(id: string) {
    setOpenDetailIds((prev) => ({ ...prev, [id]: !prev[id] }));
  }

  return (
    <section
      aria-label="Tool execution activity"
      className="my-2 rounded-xl border border-slate-800 bg-slate-900/60"
    >
      <button
        type="button"
        aria-expanded={expanded}
        onClick={() => setExpanded((prev) => !prev)}
        className="flex w-full items-center justify-between gap-3 px-3.5 py-2.5 text-left text-xs font-medium text-slate-300 transition hover:text-white focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-[-2px] focus-visible:outline-amber-400"
      >
        <span className="flex items-center gap-2">
          <span
            aria-hidden="true"
            className={`inline-block h-2 w-2 rounded-full ${
              runningCount > 0 || isStreaming
                ? "animate-pulse bg-amber-400"
                : errorCount > 0
                  ? "bg-amber-500"
                  : "bg-emerald-400"
            }`}
          />
          <span>
            {runningCount > 0
              ? entries[entries.length - 1]?.summary || "Working..."
              : `Activity · ${entries.length} ${entries.length === 1 ? "step" : "steps"}${
                  errorCount > 0 ? ` (${errorCount} blocked/stopped)` : ""
                }`}
          </span>
        </span>
        <span className="text-[11px] text-slate-400">{expanded ? "Hide" : "Show"}</span>
      </button>

      {expanded && (
        <ol className="divide-y divide-slate-800/80 border-t border-slate-800/80">
          {entries.map((entry) => {
            const detailOpen = Boolean(openDetailIds[entry.id]);
            const hasDetails = Boolean(entry.arguments || entry.payload);
            const statusLabel =
              entry.status === "running"
                ? "Running"
                : entry.status === "error"
                  ? entry.errorCode || "Blocked"
                  : "Done";

            return (
              <li key={entry.id} className="px-3.5 py-2.5 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex min-w-0 items-center gap-2">
                    <span
                      className={`inline-flex shrink-0 items-center rounded-full border px-2 py-0.5 text-[10px] font-semibold ${
                        entry.status === "running"
                          ? "border-amber-500/40 bg-amber-950/50 text-amber-200"
                          : entry.status === "error"
                            ? "border-red-500/40 bg-red-950/50 text-red-200"
                            : "border-emerald-500/40 bg-emerald-950/50 text-emerald-200"
                      }`}
                    >
                      {statusLabel}
                    </span>
                    <span className="font-mono text-[11px] text-slate-400">{entry.toolName}</span>
                    <span className="text-slate-200">{entry.summary}</span>
                  </div>
                  <div className="flex items-center gap-3 text-[11px] text-slate-400">
                    {typeof entry.latencyMs === "number" && (
                      <span>{entry.latencyMs} ms</span>
                    )}
                    {hasDetails && (
                      <button
                        type="button"
                        aria-expanded={detailOpen}
                        onClick={() => toggleDetail(entry.id)}
                        className="font-medium text-amber-300 hover:text-amber-200 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-400"
                      >
                        {detailOpen ? "Hide details" : "Details"}
                      </button>
                    )}
                  </div>
                </div>

                {detailOpen && hasDetails && (
                  <div className="mt-2 space-y-2 rounded-lg border border-slate-800 bg-slate-950 p-2.5">
                    {entry.arguments && (
                      <div>
                        <p className="text-[10px] font-semibold uppercase tracking-wide text-slate-400">
                          Input
                        </p>
                        <pre className="mt-1 max-h-40 overflow-auto text-[11px] text-slate-300">
                          {JSON.stringify(sanitizeForDisplay(entry.arguments), null, 2)}
                        </pre>
                      </div>
                    )}
                    {entry.payload && (
                      <div>
                        <p className="text-[10px] font-semibold uppercase tracking-wide text-slate-400">
                          Output
                        </p>
                        <pre className="mt-1 max-h-52 overflow-auto text-[11px] text-slate-300">
                          {JSON.stringify(sanitizeForDisplay(entry.payload), null, 2)}
                        </pre>
                      </div>
                    )}
                  </div>
                )}
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}
