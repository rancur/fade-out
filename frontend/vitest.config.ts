import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'
import path from 'path'

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  test: {
    environment: 'jsdom',
    globals: true, // enables @testing-library/react auto-cleanup between tests
    setupFiles: ['./src/test/setup.ts'],
    testTimeout: 15000,
  },
})
