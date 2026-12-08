// TRDD-T9UFNXS8 round 5, real-shape fixture for E8 (a method called on a local value that holds a
// refusal). Shaped like a census interface mod (chat-toc 0.2.0 refuses ui.focus with { deny }): the
// check is started, held in a const, and the hook returns pending.then(...). MAJOR with no .catch.
async function checkFocus(e: any) {
  if (e.target === 'locked') return { deny: true, reason: 'chat-toc: the pane is locked' }
  return null
}

export function register(on: any) {
  on('ui.focus', async ($: any, e: any, next: any) => {
    const pending = checkFocus(e)
    return pending.then((verdict: any) => verdict)
  })
}
