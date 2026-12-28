import { defineConfig, globalIgnores } from "eslint/config";
import nextVitals from "eslint-config-next/core-web-vitals";
import nextTs from "eslint-config-next/typescript";

export default defineConfig([
  ...nextVitals,
  ...nextTs,
  {
    rules: {
      // The server's render_markdown() is the only source of HTML, and <Markdown> the only place it goes in.
      "no-restricted-syntax": ["error", {
        selector: "JSXAttribute[name.name='dangerouslySetInnerHTML']",
        message: "Only <Markdown> may set HTML, and only from render_markdown() (src/components/Markdown.tsx).",
      }],
      // A route outside the app goes through <ExtLink>/<AppLink>, which check the URL's scheme.
      "@typescript-eslint/no-unused-vars": ["error", { argsIgnorePattern: "^_" }],
    },
  },
  {
    // The one exemption, kept here rather than in an inline comment: <Markdown> is the sole place HTML goes in.
    files: ["src/components/Markdown.tsx"],
    rules: {
      "no-restricted-syntax": "off",
    },
  },
  globalIgnores([".next/**", "out/**", "next-env.d.ts", "src/lib/api-types.ts", "test-results/**", "playwright-report/**"]),
]);
