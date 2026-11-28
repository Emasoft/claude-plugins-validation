function wire(on) {
  on("tool.call", async ($, e, next) => next(e))
}
export function register(on) {
  wire(on)
}
