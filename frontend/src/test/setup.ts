/// <reference types="vitest/jsdom" />

import "@testing-library/jest-dom/vitest"

Object.defineProperty(window, "scrollTo", { value: () => {}, writable: true })


// Vitest's global window can inherit Node's Web Storage descriptors.
for (const key of ["localStorage", "sessionStorage"] as const) {
  Object.defineProperty(globalThis, key, {
    configurable: true,
    writable: true,
    value: jsdom.window[key],
  })
}
