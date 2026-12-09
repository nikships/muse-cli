// @bun
// src/components/index.ts
import {
  ASCIIFontRenderable,
  BoxRenderable,
  CodeRenderable,
  DiffRenderable,
  ImageRenderable,
  InputRenderable,
  LineNumberRenderable,
  MarkdownRenderable,
  ScrollBoxRenderable,
  SelectRenderable,
  TabSelectRenderable,
  TextareaRenderable,
  TextRenderable,
  VideoRenderable
} from "@opentui/core";

// src/components/text.ts
import { TextAttributes, TextNodeRenderable } from "@opentui/core";
var textNodeKeys = ["span", "b", "strong", "i", "em", "u", "br", "a"];

class SpanRenderable extends TextNodeRenderable {
  ctx;
  constructor(ctx, options) {
    super(options);
    this.ctx = ctx;
  }
}

class TextModifierRenderable extends SpanRenderable {
  constructor(options, modifier) {
    super(null, options);
    if (modifier === "b" || modifier === "strong") {
      this.attributes = (this.attributes || 0) | TextAttributes.BOLD;
    } else if (modifier === "i" || modifier === "em") {
      this.attributes = (this.attributes || 0) | TextAttributes.ITALIC;
    } else if (modifier === "u") {
      this.attributes = (this.attributes || 0) | TextAttributes.UNDERLINE;
    }
  }
}

class BoldSpanRenderable extends TextModifierRenderable {
  constructor(_ctx, options) {
    super(options, "b");
  }
}

class ItalicSpanRenderable extends TextModifierRenderable {
  constructor(_ctx, options) {
    super(options, "i");
  }
}

class UnderlineSpanRenderable extends TextModifierRenderable {
  constructor(_ctx, options) {
    super(options, "u");
  }
}

class LineBreakRenderable extends SpanRenderable {
  constructor(_ctx, options) {
    super(null, options);
    this.add();
  }
  add() {
    return super.add(`
`);
  }
}

class LinkRenderable extends SpanRenderable {
  constructor(_ctx, options) {
    const linkOptions = {
      ...options,
      link: { url: options.href }
    };
    super(null, linkOptions);
  }
}

// src/components/index.ts
var baseComponents2 = {
  box: BoxRenderable,
  text: TextRenderable,
  code: CodeRenderable,
  diff: DiffRenderable,
  markdown: MarkdownRenderable,
  input: InputRenderable,
  select: SelectRenderable,
  textarea: TextareaRenderable,
  scrollbox: ScrollBoxRenderable,
  "ascii-font": ASCIIFontRenderable,
  "tab-select": TabSelectRenderable,
  "line-number": LineNumberRenderable,
  image: ImageRenderable,
  video: VideoRenderable,
  span: SpanRenderable,
  br: LineBreakRenderable,
  b: BoldSpanRenderable,
  strong: BoldSpanRenderable,
  i: ItalicSpanRenderable,
  em: ItalicSpanRenderable,
  u: UnderlineSpanRenderable,
  a: LinkRenderable
};
var componentCatalogue2 = { ...baseComponents2 };
function extend2(objects) {
  Object.assign(componentCatalogue2, objects);
}
function getComponentCatalogue2() {
  return componentCatalogue2;
}

// src/components/app.tsx
import { createContext, useContext } from "react";
var AppContext2 = createContext({
  keyHandler: null,
  renderer: null
});
var useAppContext2 = () => {
  return useContext(AppContext2);
};

// src/reconciler/renderer.ts
import { CliRenderEvents, engine } from "@opentui/core";
import React2 from "react";

// src/components/error-boundary.tsx
import React from "react";

// jsx-runtime.js
import { Fragment, jsx, jsxs } from "react/jsx-runtime";

// src/components/error-boundary.tsx
class ErrorBoundary extends React.Component {
  state = { error: null };
  static getDerivedStateFromProps(props, state) {
    return props.resetKey === state.resetKey ? null : { error: null, resetKey: props.resetKey };
  }
  static getDerivedStateFromError(error) {
    return { error };
  }
  render() {
    if (this.state.error) {
      return /* @__PURE__ */ jsx("box", {
        style: { flexDirection: "column", padding: 2 },
        children: /* @__PURE__ */ jsx("text", {
          fg: "red",
          children: this.state.error.stack || this.state.error.message
        })
      });
    }
    return this.props.children;
  }
}

// src/reconciler/reconciler.ts
import ReactReconciler from "react-reconciler";
import { ConcurrentRoot } from "react-reconciler/constants.js";

// src/reconciler/host-config.ts
import { ImageRenderable as ImageRenderable2, TextNodeRenderable as TextNodeRenderable2 } from "@opentui/core";
// package.json
var package_default = {
  name: "@opentui/react",
  version: "0.9.12",
  description: "React renderer for building terminal user interfaces using OpenTUI core",
  license: "MIT",
  repository: {
    type: "git",
    url: "https://github.com/anomalyco/opentui",
    directory: "packages/react"
  },
  module: "src/index.ts",
  type: "module",
  private: true,
  main: "src/index.ts",
  exports: {
    ".": {
      import: "./src/index.ts",
      types: "./src/index.ts"
    },
    "./test-utils": {
      import: "./src/test-utils.ts",
      types: "./src/test-utils.d.ts"
    },
    "./runtime-plugin-support": {
      import: "./scripts/runtime-plugin-support.ts",
      types: "./scripts/runtime-plugin-support.ts"
    },
    "./runtime-plugin-support/configure": {
      import: "./scripts/runtime-plugin-support-configure.ts",
      types: "./scripts/runtime-plugin-support-configure.ts"
    },
    "./jsx-runtime": {
      import: "./jsx-runtime.js",
      types: "./jsx-runtime.d.ts"
    },
    "./jsx-dev-runtime": {
      import: "./jsx-dev-runtime.js",
      types: "./jsx-dev-runtime.d.ts"
    }
  },
  scripts: {
    build: "bun run scripts/build.ts",
    "build:examples": "bun examples/build.ts",
    "build:dev": "bun run scripts/build.ts --dev",
    publish: "bun ../../scripts/npm-publish.ts publish @opentui/react",
    test: "bun test"
  },
  devDependencies: {
    "@opentui/keymap": "workspace:*",
    "@types/bun": "1.4.1",
    "@types/node": "^24.0.0",
    "@types/react": "^19.2.0",
    "@types/react-reconciler": "^0.33.0",
    "@types/ws": "^8.18.1",
    react: ">=19.2.0",
    "react-devtools-core": "^7.0.1",
    typescript: "^5",
    ws: "^8.18.0"
  },
  peerDependencies: {
    react: ">=19.2.0",
    "react-devtools-core": "^7.0.1",
    ws: "^8.18.0"
  },
  peerDependenciesMeta: {
    "react-devtools-core": {
      optional: true
    },
    ws: {
      optional: true
    }
  },
  dependencies: {
    "@opentui/core": "workspace:*",
    "react-reconciler": "^0.33.0"
  }
};

// src/reconciler/host-config.ts
import { createContext as createContext2 } from "react";
import { DefaultEventPriority, NoEventPriority } from "react-reconciler/constants.js";

// src/utils/id.ts
var idCounter = new Map;
function getNextId(type) {
  if (!idCounter.has(type)) {
    idCounter.set(type, 0);
  }
  const value = idCounter.get(type) + 1;
  idCounter.set(type, value);
  return `${type}-${value}`;
}

// src/utils/index.ts
import { setRenderableProp } from "@opentui/core";
function setInitialProperties(instance, type, props) {
  for (const propKey in props) {
    if (!props.hasOwnProperty(propKey) || propKey === "children") {
      continue;
    }
    const propValue = props[propKey];
    if (propValue == null) {
      continue;
    }
    setRenderableProp(instance, propKey, propValue, undefined);
  }
}
function updateProperties(instance, type, oldProps, newProps) {
  for (const propKey in oldProps) {
    const oldProp = oldProps[propKey];
    if (oldProps.hasOwnProperty(propKey) && oldProp !== undefined && !newProps.hasOwnProperty(propKey)) {
      if (propKey !== "children")
        setRenderableProp(instance, propKey, undefined, oldProp);
    }
  }
  for (const propKey in newProps) {
    const newProp = newProps[propKey];
    const oldProp = oldProps[propKey];
    if (newProps.hasOwnProperty(propKey) && newProp !== oldProp) {
      if (propKey !== "children")
        setRenderableProp(instance, propKey, newProp, oldProp);
    }
  }
}

// src/reconciler/host-config.ts
var currentUpdatePriority = NoEventPriority;
function initialInstanceProps(type, props) {
  if (type !== "image" || props.source === undefined)
    return props;
  return { ...props, source: undefined };
}
var hostConfig = {
  supportsMutation: true,
  supportsPersistence: false,
  supportsHydration: false,
  supportsMicrotasks: true,
  scheduleMicrotask: queueMicrotask,
  createInstance(type, props, rootContainerInstance, hostContext) {
    if (textNodeKeys.includes(type) && !hostContext.isInsideText) {
      throw new Error(`Component of type "${type}" must be created inside of a text node`);
    }
    const id = getNextId(type);
    const components = getComponentCatalogue2();
    if (!components[type]) {
      throw new Error(`Unknown component type: ${type}`);
    }
    return new components[type](rootContainerInstance.ctx, {
      id,
      ...initialInstanceProps(type, props),
      ..."crop" in props && { crop: undefined }
    });
  },
  appendChild(parent, child) {
    parent.add(child);
  },
  removeChild(parent, child) {
    if (!child.parent)
      return;
    parent.remove(child);
  },
  insertBefore(parent, child, beforeChild) {
    parent.insertBefore(child, beforeChild);
  },
  insertInContainerBefore(parent, child, beforeChild) {
    const target = parent;
    target.insertBefore(child, beforeChild);
  },
  removeChildFromContainer(parent, child) {
    if (!child.parent)
      return;
    parent.remove(child);
  },
  prepareForCommit(containerInfo) {
    return null;
  },
  resetAfterCommit(containerInfo) {
    containerInfo.requestRender();
  },
  getRootHostContext(rootContainerInstance) {
    return { isInsideText: false };
  },
  getChildHostContext(parentHostContext, type, rootContainerInstance) {
    const isInsideText = ["text", ...textNodeKeys].includes(type);
    return { ...parentHostContext, isInsideText };
  },
  shouldSetTextContent(type, props) {
    return false;
  },
  createTextInstance(text, rootContainerInstance, hostContext) {
    if (!hostContext.isInsideText) {
      throw new Error("Text must be created inside of a text node");
    }
    return TextNodeRenderable2.fromString(text);
  },
  scheduleTimeout: setTimeout,
  cancelTimeout: clearTimeout,
  noTimeout: -1,
  shouldAttemptEagerTransition() {
    return true;
  },
  finalizeInitialChildren(instance, type, props, rootContainerInstance, hostContext) {
    setInitialProperties(instance, type, initialInstanceProps(type, props));
    return type === "image" && props.source !== undefined;
  },
  commitMount(instance, type, props, internalInstanceHandle) {
    if (instance instanceof ImageRenderable2)
      instance.source = props.source;
  },
  commitUpdate(instance, type, oldProps, newProps, internalInstanceHandle) {
    updateProperties(instance, type, oldProps, newProps);
  },
  commitTextUpdate(textInstance, oldText, newText) {
    textInstance.children = [newText];
  },
  appendChildToContainer(container, child) {
    const target = container;
    target.add(child);
  },
  appendInitialChild(parent, child) {
    parent.add(child);
  },
  hideInstance(instance) {
    instance.visible = false;
  },
  unhideInstance(instance, props) {
    instance.visible = true;
  },
  hideTextInstance(textInstance) {
    textInstance.visible = false;
  },
  unhideTextInstance(textInstance, text) {
    textInstance.visible = true;
  },
  clearContainer(container) {
    const children = container.getChildren();
    children.forEach((child) => container.remove(child));
  },
  setCurrentUpdatePriority(newPriority) {
    currentUpdatePriority = newPriority;
  },
  getCurrentUpdatePriority: () => currentUpdatePriority,
  resolveUpdatePriority() {
    if (currentUpdatePriority !== NoEventPriority) {
      return currentUpdatePriority;
    }
    return DefaultEventPriority;
  },
  maySuspendCommit() {
    return false;
  },
  maySuspendCommitOnUpdate() {
    return false;
  },
  maySuspendCommitInSyncRender() {
    return false;
  },
  NotPendingTransition: null,
  HostTransitionContext: createContext2(null),
  resetFormInstance() {},
  requestPostPaintCallback() {},
  trackSchedulerEvent() {},
  resolveEventType() {
    return null;
  },
  resolveEventTimeStamp() {
    return -1.1;
  },
  preloadInstance() {
    return true;
  },
  startSuspendingCommit() {},
  suspendInstance() {},
  waitForCommitToBeReady() {
    return null;
  },
  detachDeletedInstance(instance) {
    if (!instance.parent) {
      instance.destroyRecursively();
    }
  },
  getPublicInstance(instance) {
    return instance;
  },
  preparePortalMount(containerInfo) {},
  isPrimaryRenderer: true,
  getInstanceFromNode() {
    return null;
  },
  beforeActiveInstanceBlur() {},
  afterActiveInstanceBlur() {},
  prepareScopeUpdate() {},
  getInstanceFromScope() {
    return null;
  },
  rendererPackageName: "@opentui/react",
  rendererVersion: package_default.version
};

// src/reconciler/reconciler.ts
var reconciler = ReactReconciler(hostConfig);
if (process.env["DEV"] === "true") {
  try {
    await import("./chunk-z62dbhvj.js");
  } catch (error) {
    if (error.code === "ERR_MODULE_NOT_FOUND") {
      console.warn(`
The environment variable DEV is set to true, so opentui tried to import \`react-devtools-core\`,
but this failed as it was not installed. Debugging with React DevTools requires it.

To install use this command:

$ bun add react-devtools-core@7 -d
        `.trim() + `
`);
    } else {
      throw error;
    }
  }
}
reconciler.injectIntoDevTools();
function createContainer(root) {
  return reconciler.createContainer(root, ConcurrentRoot, null, false, null, "", console.error, console.error, console.error, () => {});
}

// src/reconciler/renderer.ts
var _r = reconciler;
var flushSync2 = _r.flushSyncFromReconciler ?? _r.flushSync;
var { createPortal: createPortal2 } = reconciler;
function createRoot2(renderer) {
  let container = null;
  let renderVersion = 0;
  const appContext = { keyHandler: renderer.keyInput, renderer };
  const cleanup = () => {
    const current = container;
    if (!current)
      return;
    container = null;
    renderer.off(CliRenderEvents.DESTROY, cleanup);
    reconciler.updateContainerSync(null, current, null, () => {});
    reconciler.flushSyncWork();
  };
  return {
    render: (node) => {
      if (renderer.isDestroyed)
        return;
      engine.attach(renderer);
      if (!container) {
        container = createContainer(renderer.root);
        renderer.once(CliRenderEvents.DESTROY, cleanup);
      }
      const element = React2.createElement(AppContext2.Provider, { value: appContext }, React2.createElement(ErrorBoundary, { resetKey: ++renderVersion, children: node }));
      reconciler.updateContainer(element, container, null, () => {});
    },
    unmount: cleanup
  };
}

export { baseComponents2, componentCatalogue2, extend2, getComponentCatalogue2, AppContext2, useAppContext2, Fragment, jsx, jsxs, flushSync2, createPortal2, createRoot2 };
