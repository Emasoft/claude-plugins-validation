// TRDD-T9UFNXS8 V3 fixture: classic.* refusals (PreToolUse deny, Stop block) without .catch. The owner chose
// plain V3 on 2026-12-07, not the "V3 + classic" variant, so classic refusals are out of scope pending an
// owner decision: these hooks stay at their current level (no finding), never MAJOR.
export function register(on) {
  on("classic.PreToolUse", async ($, e, next) => {
    if (e.tool_name === "Bash") return { deny: "no shell here" }
    return next(e)
  })
  on("classic.Stop", async ($, e, next) => ({ block: true, reason: "review first" }))
}
