import { defineConfig } from 'vitest/config'

// Native component test runner for the SPA in frontend/. Tests are colocated
// with the components they exercise (frontend/src/**/*.test.tsx) and run in a
// jsdom environment so React can render and be interacted with.
export default defineConfig({
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./vitest.setup.ts'],
    include: ['frontend/src/**/*.test.{ts,tsx}'],
  },
})
