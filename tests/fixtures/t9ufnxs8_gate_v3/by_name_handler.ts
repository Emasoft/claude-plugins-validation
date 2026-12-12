// TRDD-T9UFNXS8 V3 fixture (barmkin-mod shape): the prompt.submit handler is a top-level function of the
// same file, passed by name, that returns { drop }; no .catch: MAJOR.
async function submitHook($: any, e: any, next: any): Promise<unknown> {
  if (typeof e.text !== "string") return next(e)
  if (e.text.length > 16384) {
    return { drop: "longer than the scan limit, so it was withheld" }
  }
  return next(e)
}

export function register(on: any): void {
  on("prompt.submit", submitHook)
}
