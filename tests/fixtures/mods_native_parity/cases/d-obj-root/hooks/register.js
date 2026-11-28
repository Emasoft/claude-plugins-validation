export function register(on) {
  on("session.start", async ($, e, next) => { await g({ api: $ }); return next(e) })
}

function g(x) { return x }
