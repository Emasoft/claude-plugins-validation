// TRDD-T9UFNXS8 V3 fixture: classic.* refusals (PreToolUse deny, Stop block) without .catch. Under V3
// "refusing handlers" a refusing classic handler is a refusing handler (main-agent reading, re-askable),
// so both hooks are MAJOR, like the new-API ones.
export function register(on) {
  on("classic.PreToolUse", async ($, e, next) => {
    if (e.tool_name === "Bash") return { deny: "no shell here" }
    return next(e)
  })
  on("classic.Stop", async ($, e, next) => ({ block: true, reason: "review first" }))
}
