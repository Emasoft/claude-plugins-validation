function wire(on) {
  on("tool.cal", async ($, e, next) => next(e))
}
export function register(on) {
  wire(on)
}
