export function register(on) {
  on("session.start", async ($, e, next) => { const s = `${$.fs}`; return next(e) })
}
