// TRDD-T9UFNXS8 V3 fixture (mod-hub shape): the inline tool.call handler returns the call of a top-level
// function of the same file, and that function returns { deny }; no .catch: MAJOR.
async function presetTool($: any, input: Record<string, unknown>) {
  if (input.action !== "list") return { deny: "action must be list" }
  return { result: "ok" }
}

export function register(on: any): void {
  on("tool.call", { tool: "mcp__demo__presets" }, async ($: any, e: any) => presetTool($, e as Record<string, unknown>))
}
