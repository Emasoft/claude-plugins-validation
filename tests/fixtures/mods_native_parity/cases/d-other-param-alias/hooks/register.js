export function register(on) {
  on("session.start", async (api, e, next) => { const f = api.fs; await f.read("x"); return next(e) })
}
