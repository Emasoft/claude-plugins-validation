import { atom } from "claude-code"
const c = atom({ plugin: "s-ts-module", key: "z" } as const, 0)
export function register(on: any) {
  on("session.start", async ($: any, e: any, next: any) => next(e))
}
