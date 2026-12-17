// Vitest setup: minimal DOM API stubs missing from jsdom.

import { configure } from '@testing-library/react'

// The default of 1s is not enough for a page's first render on a busy machine.
configure({ asyncUtilTimeout: 5000 })

class IntersectionObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
  takeRecords() {
    return []
  }
}

if (typeof globalThis.IntersectionObserver === 'undefined') {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  globalThis.IntersectionObserver = IntersectionObserverStub as any
}
