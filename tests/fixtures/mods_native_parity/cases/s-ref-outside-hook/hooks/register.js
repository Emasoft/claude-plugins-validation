const unused = { plugin: "s-ref-outside-hook", key: "z" }
export function register(on) {
  on("session.start", async ($, e, next) => next(e))
}
