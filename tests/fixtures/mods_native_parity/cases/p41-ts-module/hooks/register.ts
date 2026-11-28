export function register(on: any): void {
  on("tool.call", async ($: any, e: any, next: any) => next(e))
}
