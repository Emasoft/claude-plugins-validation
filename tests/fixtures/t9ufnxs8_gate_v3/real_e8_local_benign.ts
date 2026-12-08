// TRDD-T9UFNXS8 round 5, benign twin of real_e8_local_refusal.ts: the held value never refuses and the
// method hands the host's own result back. Must stay silent (no gate finding).
async function settle(e: any) {
  return e.target ?? null
}

export function register(on: any) {
  on('ui.focus', async ($: any, e: any, next: any) => {
    const pending = settle(e)
    return pending.then(() => next(e))
  })
}
