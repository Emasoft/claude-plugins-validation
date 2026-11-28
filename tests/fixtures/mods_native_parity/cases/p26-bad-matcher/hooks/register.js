export function register(on) {
  on("tool.call", { tol: "Bash" }, async ($, e, next) => next(e))
}
