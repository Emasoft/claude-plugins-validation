export function register(on) {
  on("session.start", async ($, e, next) => { await g([$]); return next(e) })
}

function g(x) { return x }
