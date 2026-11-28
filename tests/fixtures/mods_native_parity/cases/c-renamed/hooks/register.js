export function register(on) {
  on("ui.render", { component: "Pane" }, async ($, e, next) => {
    const { Client: Cl } = $.ui.resolve(e)
    return Cl({ module: "./missing.js", key: "c" })
  })
}
