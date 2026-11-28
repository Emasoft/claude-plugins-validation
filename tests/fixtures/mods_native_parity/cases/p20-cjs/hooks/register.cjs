module.exports.register = function (on) {
  on("tool.call", async ($, e, next) => next(e))
}
