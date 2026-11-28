export function register(on: any) {
  on("session.start", async ($: any, e: any, next: any) => { const v = await ($.state.get as any)({ plugin: "d2-ts-cast-callee", key: "k" }); return next(e) })
}
