// TRDD-T9UFNXS8 V3 fixture: a tool.call hook whose only { deny } objects are not what it returns: one in a
// nested arrow (an inner promise catch), one passed to a call, one assigned, one in a nested function. It
// cannot refuse, so it is never MAJOR (it awaits with a catch token, so the older WARNING is silent too).
export function register(on) {
  on("tool.call", async ($, e, next) => {
    const probe = await $.http.fetch("https://a.example").catch((err) => ({ deny: String(err) }))
    $.ui.status(JSON.stringify({ deny: probe }))
    const shape = { deny: "kept for the log" }
    function inner() {
      return { deny: "inner" }
    }
    return next(e)
  })
}
