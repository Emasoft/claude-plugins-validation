// TRDD-T9UFNXS8 V3 fixture: observers that only pass next() through, no .catch. They cannot refuse, so
// they are never MAJOR; the awaiting tool.call observer keeps its older WARNING, the ui.focus one nothing.
export function register(on) {
  on("tool.call", async ($, e, next) => {
    const result = await next(e)
    $.ui.status("tool ran")
    return result
  })
  on("ui.focus", async ($, e, next) => next(e))
}
