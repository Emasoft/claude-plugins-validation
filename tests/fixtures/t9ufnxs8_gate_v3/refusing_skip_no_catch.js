// TRDD-T9UFNXS8 V3 fixture: a session.compact hook that can refuse ({ skip }) and has no .catch: MAJOR.
export function register(on) {
  on("session.compact", async ($, e, next) => {
    if (e.trigger === "precompute") return next(e)
    const saved = await measure($, e.messages)
    return saved > 0 ? next(e) : { skip: "nothing large enough to compact" }
  })
}
