import type { Foo } from "./foo"
declare module "claude-code" {
  interface PluginState { "s-types-import": { k: Foo } }
}
