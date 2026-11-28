import { atom, update } from "claude-code"
const stamps = atom({ plugin: "s2-shape-no-types-tsx", key: "stamps" } as const, {} as any, { shape: "stamps-1" })
export function register(on) {
  on("session.start", async ($, e, next) => { await update($, stamps, (v) => v); return next(e) })
}
