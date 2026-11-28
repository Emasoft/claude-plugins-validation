export function register(on) {
  on("prompt.section", async ($, e, next) => ({ text: "changed " + Date.now() }))
}
