import js from '@eslint/js'
import globals from 'globals'
import reactHooks from 'eslint-plugin-react-hooks'
import reactRefresh from 'eslint-plugin-react-refresh'
import { defineConfig, globalIgnores } from 'eslint/config'

export default defineConfig([
  globalIgnores(['dist']),
  {
    files: ['**/*.{js,jsx}'],
    extends: [
      js.configs.recommended,
      reactHooks.configs.flat.recommended,
      reactRefresh.configs.vite,
    ],
    languageOptions: {
      ecmaVersion: 2020,
      globals: globals.browser,
      parserOptions: {
        ecmaVersion: 'latest',
        ecmaFeatures: { jsx: true },
        sourceType: 'module',
      },
    },
    rules: {
      // Capitalised names are components used only in JSX (e.g. `icon: Icon`),
      // which the core rule can't see; that applies to arguments too.
      'no-unused-vars': ['error', { varsIgnorePattern: '^[A-Z_]', argsIgnorePattern: '^[A-Z_]' }],
      // Flags the usual "load data when the page opens" effect
      // (useEffect(() => { load() }, [load]) where load awaits a fetch and then
      // sets state). That doesn't cascade renders, so keep it visible as a
      // warning rather than an error.
      'react-hooks/set-state-in-effect': 'warn',
      // Only affects hot reload during `npm run dev` (a full reload instead of
      // a fast refresh); no effect on the built site.
      'react-refresh/only-export-components': 'warn',
    },
  },
])
