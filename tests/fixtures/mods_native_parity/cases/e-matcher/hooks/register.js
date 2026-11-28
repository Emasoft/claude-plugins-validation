export function register(on) {
  on("tool.cal", { tool: "Bash" }, async ($, e, next) => next(e))
}
