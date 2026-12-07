// TRDD-T9UFNXS8 V3 fixture: session.start is not a native gating event: a { deny } object there is nothing.
export function register(on) {
  on("session.start", async ($, e, next) => {
    if (!e) return { deny: "not a gate" }
    return next(e)
  })
}
