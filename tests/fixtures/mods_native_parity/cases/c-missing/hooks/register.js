export function register(on) {
  on("ui.render", { component: "Pane" }, async ($, e, next) => {
    const { Client } = $.ui.resolve(e)
    return Client({ module: "./missing-client.js", key: "c" })
  })
}
