export function register(on) {
  on("session.start", async (api, e, next) => { await api["fs"].read("x"); return next(e) })
}
