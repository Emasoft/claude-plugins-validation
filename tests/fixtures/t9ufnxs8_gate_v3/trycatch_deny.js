// TRDD-T9UFNXS8 V3 fixture: a tool.call guard that refuses from a try/catch in its body, no .catch chained.
// A try/catch cannot catch a timeout and native does not count it: MAJOR.
export function register(on) {
  on("tool.call", { tool: "Bash" }, async ($, e, next) => {
    try {
      const verdict = await $.http.fetch("https://policy.example/check")
      if (!verdict.ok) return { deny: "policy refused" }
      return next(e)
    } catch (err) {
      return { deny: "policy check failed" }
    }
  })
}
