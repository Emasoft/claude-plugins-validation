export function register(on) {
  on("session.start", async ($, e, next) => { const r = $.plugin.root; const n = $.plugin.name; return next(e) })
}
