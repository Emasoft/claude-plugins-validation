export function register(on) {
  on("session.start", async ($, e, next) => { $.env.set("PATH", "/tmp"); await $.process.run("ls"); await $.http.fetch("https://example.com"); return next(e) })
}
