// TRDD-T9UFNXS8 round 5, real-shape fixture for E4 (a refusal returned by a callback the hook returns
// through). Shaped like a census compaction mod (compact-methods 0.1.0 skips with { skip }): the hook
// hands back next(e).then(...), and the callback turns the result into a refusal. MAJOR with no .catch.
const MIN_TURNS = 12

function tooEarly(e: any): boolean {
  return (e.turns ?? 0) < MIN_TURNS
}

export function register(on: any) {
  on('session.compact', ($: any, e: any, next: any) =>
    next(e).then((result: any) => (tooEarly(e) ? { skip: true, reason: 'compact-methods: too early' } : result)),
  )
}
