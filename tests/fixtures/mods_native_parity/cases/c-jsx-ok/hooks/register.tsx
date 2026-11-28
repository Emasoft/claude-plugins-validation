export function register(on: any) {
  on("ui.render", { component: "Pane" }, async ($: any, e: any, next: any) => {
    const { Client } = $.ui.resolve(e)
    return <Client module="./client.js" key="c" />
  })
}
