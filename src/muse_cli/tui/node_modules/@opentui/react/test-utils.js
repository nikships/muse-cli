// @bun
import {
  createRoot2
} from "./chunk-8r5d223w.js";

// src/test-utils.ts
import { createTestRenderer } from "@opentui/core/testing";
import { act } from "react";
function setIsReactActEnvironment(isReactActEnvironment) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = isReactActEnvironment;
}
async function testRender(node, testRendererOptions) {
  let root = null;
  setIsReactActEnvironment(true);
  const testSetup = await createTestRenderer({
    ...testRendererOptions,
    onDestroy() {
      act(() => {
        if (root) {
          root.unmount();
          root = null;
        }
      });
      testRendererOptions.onDestroy?.();
      setIsReactActEnvironment(false);
    }
  });
  root = createRoot2(testSetup.renderer);
  act(() => {
    if (root) {
      root.render(node);
    }
  });
  return testSetup;
}
export {
  testRender
};
