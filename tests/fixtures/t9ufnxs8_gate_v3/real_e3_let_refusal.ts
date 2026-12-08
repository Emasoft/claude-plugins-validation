// TRDD-T9UFNXS8 round 5, real-shape fixture for E3 (a let that holds a refusal). Shaped like the
// prompt filter of a census mod (barmkin-mod 0.3.0 drops a prompt with { drop }): the verdict is held in a
// let, replaced by a refusal on one path, and returned. With no .catch this is a MAJOR.
const SECRET = /sk-[A-Za-z0-9]{20,}/

function looksLikeSecret(text: string): boolean {
  return SECRET.test(text)
}

export function register(on: any) {
  on('prompt.submit', async ($: any, e: any, next: any) => {
    let outcome = await next(e)
    if (looksLikeSecret(e.text)) outcome = { drop: true, reason: 'barmkin: the prompt held a secret' }
    return outcome
  })
}
