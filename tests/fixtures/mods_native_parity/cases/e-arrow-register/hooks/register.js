export const register = (on) => {
  on("tool.cal", async ($, e, next) => next(e))
}
