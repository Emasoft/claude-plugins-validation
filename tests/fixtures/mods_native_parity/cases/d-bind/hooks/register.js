export function register(on) {
  on("session.start", async ($, e, next) => { const r = $.fs.read.bind($.fs); return next(e) })
}
