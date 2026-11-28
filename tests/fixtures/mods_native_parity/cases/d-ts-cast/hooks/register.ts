export function register(on: any) {
  on("session.start", async ($: any, e: any, next: any) => { await ($ as any).fs.read("x"); return next(e) })
}
