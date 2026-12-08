// TRDD-T9UFNXS8 round 5, benign twin of real_e3_let_refusal.ts: the same let is only counted and
// returned, never replaced by a refusal. Must stay silent (no gate finding).
const SECRET = /sk-[A-Za-z0-9]{20,}/
const seen: number[] = []

function looksLikeSecret(text: string): boolean {
  return SECRET.test(text)
}

export function register(on: any) {
  on('prompt.submit', async ($: any, e: any, next: any) => {
    let outcome = await next(e)
    if (looksLikeSecret(e.text)) seen.push(e.text.length)
    return outcome
  })
}
