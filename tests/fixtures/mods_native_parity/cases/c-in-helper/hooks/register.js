function pane(Client) { return Client({ module: "./missing.js", key: "c" }) }
export function register(on) {
  on("ui.render", { component: "Pane" }, async ($, e, next) => {
    const { Client } = $.ui.resolve(e)
    return pane(Client)
  })
}
