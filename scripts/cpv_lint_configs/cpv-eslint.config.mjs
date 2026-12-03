// CPV-owned eslint flat config (TRDD-Y633WUHQ). It is passed with `--no-config-lookup -c <this file>` so an
// eslint config shipped by the plugin under validation is never discovered or executed (eslint runs
// JS configs). WHY no imports: an `import` here would resolve a module from the node_modules next to
// this file or the target, i.e. load third-party code; the built-in espree parser and core rules need
// none. WHY the file is not named eslint.config.*: eslint must never auto-discover it from a cwd.
// WHY globals are listed by hand: the `globals` package would be an import, and `no-undef` without
// globals flags every `console` and `process`.
const hostGlobals = Object.fromEntries(
  [
    "console", "process", "Buffer", "setTimeout", "clearTimeout", "setInterval", "clearInterval",
    "setImmediate", "clearImmediate", "queueMicrotask", "structuredClone", "URL", "URLSearchParams",
    "TextEncoder", "TextDecoder", "AbortController", "AbortSignal", "fetch", "Headers", "Request",
    "Response", "FormData", "Blob", "performance", "atob", "btoa", "window", "document", "navigator",
    "localStorage", "sessionStorage", "location", "alert", "__dirname", "__filename", "require",
    "module", "exports",
  ].map((name) => [name, "readonly"]),
);

const rules = {
  // Correctness rules are errors (MAJOR in the lint engine); unused variables are warnings (MINOR).
  "no-undef": "error",
  "no-unused-vars": "warn",
  "no-dupe-keys": "error",
  "no-dupe-args": "error",
  "no-dupe-else-if": "error",
  "no-duplicate-case": "error",
  "no-unreachable": "error",
  "no-const-assign": "error",
  "no-func-assign": "error",
  "no-class-assign": "error",
  "no-import-assign": "error",
  "no-redeclare": "error",
  "no-self-assign": "error",
  "no-unsafe-finally": "error",
  "no-unsafe-negation": "error",
  "no-cond-assign": "error",
  "no-sparse-arrays": "error",
  "no-empty-character-class": "error",
  "no-invalid-regexp": "error",
  "no-compare-neg-zero": "error",
  "getter-return": "error",
  "use-isnan": "error",
  "valid-typeof": "error",
};

const common = { ecmaVersion: "latest", globals: hostGlobals, parserOptions: { ecmaFeatures: { jsx: true } } };

export default [
  { files: ["**/*.js", "**/*.mjs", "**/*.jsx"], languageOptions: { ...common, sourceType: "module" }, rules },
  { files: ["**/*.cjs"], languageOptions: { ...common, sourceType: "commonjs" }, rules },
];
