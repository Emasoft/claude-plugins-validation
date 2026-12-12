// TRDD-T9UFNXS8 V3 fixture: command.run cannot refuse (CommandRunResult has no refusal field), so even a
// returned { deny } object without .catch is never counted.
export function register(on) {
  on("command.run", { command: "hello" }, async ($, e, next) => ({ text: "hello" }))
  on("command.run", { command: "nope" }, async ($, e, next) => ({ deny: "not a refusal field here" }))
}
