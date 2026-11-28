interface MyState { k: number }
declare module "claude-code" {
  interface PluginState {
    "s-type-ref-miss": MyState
  }
}
