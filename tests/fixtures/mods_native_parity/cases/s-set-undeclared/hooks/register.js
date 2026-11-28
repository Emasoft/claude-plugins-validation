export function register(on) {
  on("session.start", async ($, e, next) => { $.state.set({ plugin: "s-set-undeclared", key: "z" }, 1); return next(e) })
}
