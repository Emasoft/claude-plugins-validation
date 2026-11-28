export function register(on: any) {
  on("ui.render", async ($: any, e: any, next: any) => <Text>answers $.session.usage with no breakdown</Text>)
}
