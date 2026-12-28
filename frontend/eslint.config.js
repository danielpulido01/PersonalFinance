import { readdirSync } from "node:fs";
import js from "@eslint/js";
import pluginQuery from "@tanstack/eslint-plugin-query";
import globals from "globals";
import reactHooks from "eslint-plugin-react-hooks";
import reactRefresh from "eslint-plugin-react-refresh";
import tseslint from "typescript-eslint";

// Imports go one way: features -> shared -> api. Only the app shell (src/*.tsx, src/components)
// may put features together.
const FEATURES = readdirSync(new URL("src/features", import.meta.url));

/** Forbid relative imports of these files or folders of `src/`, at any depth. */
function forbidImports(files, names, message) {
  const regex = `^(\\.\\./)+(${names.join("|")})(/|$)`;
  return {
    files,
    rules: { "no-restricted-imports": ["error", { patterns: [{ regex, message }] }] },
  };
}

const boundaries = [
  forbidImports(
    ["src/api/**"],
    ["shared", "features", "components", "routes", "App"],
    "src/api is the lowest layer: it imports nothing else of the app.",
  ),
  forbidImports(
    ["src/shared/**"],
    ["features", "components", "routes", "App"],
    "Shared code may only use src/api and src/shared.",
  ),
  ...FEATURES.map((feature) =>
    forbidImports(
      [`src/features/${feature}/**`],
      ["features", "components", ...FEATURES.filter((other) => other !== feature)],
      "Features do not import each other or the app shell: move what they share to src/shared.",
    ),
  ),
];

export default tseslint.config(
  {
    ignores: [
      "dist",
      "coverage",
      "node_modules",
      ".worktrees",
      "src/api/schema.d.ts",
      "src/api/generated",
    ],
  },
  {
    files: ["**/*.{ts,tsx}"],
    extends: [
      js.configs.recommended,
      ...tseslint.configs.strictTypeChecked,
      ...pluginQuery.configs["flat/recommended"],
    ],
    languageOptions: {
      ecmaVersion: 2023,
      globals: globals.browser,
      parserOptions: { projectService: true, tsconfigRootDir: import.meta.dirname },
    },
    plugins: { "react-hooks": reactHooks, "react-refresh": reactRefresh },
    rules: {
      ...reactHooks.configs.recommended.rules,
      "react-refresh/only-export-components": ["warn", { allowConstantExport: true }],
      "@typescript-eslint/restrict-template-expressions": ["error", { allowNumber: true }],
    },
  },
  ...boundaries,
  {
    files: ["**/*.js"],
    extends: [js.configs.recommended],
    languageOptions: { globals: globals.node },
  },
);
