import { atom, update } from "claude-code"
const stamps = atom({ plugin: "s2-plain-no-types-tsx", key: "stamps" } as const, {} as any)
export function register(on) {
  on("session.start", async ($, e, next) => { await update($, stamps, (v) => v); return next(e) })
}
