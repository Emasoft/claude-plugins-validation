// TRDD-T9UFNXS8 V3 fixture: the same refusing session.compact hook with a .catch chained on on(...): clean.
export function register(on) {
  on("session.compact", async ($, e, next) => {
    if (e.trigger === "precompute") return next(e)
    const saved = await measure($, e.messages)
    return saved > 0 ? next(e) : { skip: "nothing large enough to compact" }
  }).catch(($, e, next) => (next.called ? next(e) : { skip: "the measure failed" }))
}
