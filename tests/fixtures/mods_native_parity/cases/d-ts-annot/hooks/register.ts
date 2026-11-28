export function register(on: any) {
  on("session.start", async ($: any, e: any, next: any) => { await $.fs.read("x"); return next(e) })
}
