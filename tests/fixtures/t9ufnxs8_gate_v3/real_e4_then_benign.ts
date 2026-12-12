// TRDD-T9UFNXS8 round 5, benign twin of real_e4_then_refusal.ts: the callback logs the result and
// passes it on. Must stay silent (no gate finding).
const log: unknown[] = []

export function register(on: any) {
  on('session.compact', ($: any, e: any, next: any) =>
    next(e).then((result: any) => {
      log.push(result)
      return result
    }),
  )
}
