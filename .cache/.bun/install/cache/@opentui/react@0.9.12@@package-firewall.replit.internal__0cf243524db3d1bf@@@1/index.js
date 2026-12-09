// @bun
import {
  baseComponents2,
  componentCatalogue2,
  extend2,
  getComponentCatalogue2,
  AppContext2,
  useAppContext2,
  Fragment,
  jsx,
  jsxs,
  flushSync2,
  createPortal2,
  createRoot2
} from "./chunk-8r5d223w.js";
// src/hooks/use-animation-tick.ts
import { useEffect } from "react";

// src/hooks/use-event.ts
import { useCallback, useLayoutEffect, useRef } from "react";
function useEffectEvent(handler) {
  const handlerRef = useRef(handler);
  useLayoutEffect(() => {
    handlerRef.current = handler;
  });
  return useCallback((...args) => {
    const fn = handlerRef.current;
    return fn(...args);
  }, []);
}

// src/hooks/use-renderer.ts
var useRenderer = () => {
  const { renderer } = useAppContext2();
  if (!renderer) {
    throw new Error("Renderer not found.");
  }
  return renderer;
};

// src/hooks/use-animation-tick.ts
var useAnimationTick = (fps, callback, options) => {
  const renderer = useRenderer();
  const tick = useEffectEvent(callback);
  const tolerance = options?.tolerance;
  useEffect(() => {
    if (fps === undefined)
      return;
    return renderer.onAnimationTick(fps, (...args) => flushSync2(() => tick(...args)), { tolerance });
  }, [renderer, fps, tolerance]);
};
// src/hooks/use-blur.ts
import { useEffect as useEffect2 } from "react";
var useBlur = (handler) => {
  const renderer = useRenderer();
  const stableHandler = useEffectEvent(handler);
  useEffect2(() => {
    renderer.on("blur", stableHandler);
    return () => {
      renderer.off("blur", stableHandler);
    };
  }, [renderer]);
};
// src/hooks/use-focus.ts
import { useEffect as useEffect3 } from "react";
var useFocus = (handler) => {
  const renderer = useRenderer();
  const stableHandler = useEffectEvent(handler);
  useEffect3(() => {
    renderer.on("focus", stableHandler);
    return () => {
      renderer.off("focus", stableHandler);
    };
  }, [renderer]);
};
// src/hooks/use-keyboard.ts
import { useEffect as useEffect4 } from "react";
var useKeyboard = (handler, options = { release: false }) => {
  const { keyHandler } = useAppContext2();
  const stableHandler = useEffectEvent(handler);
  useEffect4(() => {
    keyHandler?.on("keypress", stableHandler);
    if (options?.release) {
      keyHandler?.on("keyrelease", stableHandler);
    }
    return () => {
      keyHandler?.off("keypress", stableHandler);
      if (options?.release) {
        keyHandler?.off("keyrelease", stableHandler);
      }
    };
  }, [keyHandler, options.release]);
};
// src/hooks/use-paste.ts
import { useEffect as useEffect5 } from "react";
var usePaste = (handler) => {
  const { keyHandler } = useAppContext2();
  const stableHandler = useEffectEvent(handler);
  useEffect5(() => {
    keyHandler?.on("paste", stableHandler);
    return () => {
      keyHandler?.off("paste", stableHandler);
    };
  }, [keyHandler]);
};
// src/hooks/use-resize.ts
import { useEffect as useEffect6 } from "react";
var useOnResize = (callback) => {
  const renderer = useRenderer();
  const stableCallback = useEffectEvent(callback);
  useEffect6(() => {
    renderer.on("resize", stableCallback);
    return () => {
      renderer.off("resize", stableCallback);
    };
  }, [renderer]);
  return renderer;
};
// src/hooks/use-selection.ts
import { useEffect as useEffect7 } from "react";
var useSelectionHandler = (handler) => {
  const renderer = useRenderer();
  const stableHandler = useEffectEvent(handler);
  useEffect7(() => {
    renderer.on("selection", stableHandler);
    return () => {
      renderer.off("selection", stableHandler);
    };
  }, [renderer]);
};
// src/hooks/use-terminal-dimensions.ts
import { useState } from "react";
var useTerminalDimensions = () => {
  const renderer = useRenderer();
  const [dimensions, setDimensions] = useState({
    width: renderer.width,
    height: renderer.height
  });
  const cb = (width, height) => {
    setDimensions({ width, height });
  };
  useOnResize(cb);
  return dimensions;
};
// src/hooks/use-timeline.ts
import { getTimelineEngine, Timeline } from "@opentui/core";
import { useEffect as useEffect8, useState as useState2 } from "react";
var useTimeline = (options = {}) => {
  const renderer = useRenderer();
  const [timeline] = useState2(() => new Timeline(options));
  const [autoplay] = useState2(options.autoplay !== false);
  useEffect8(() => {
    const engine = getTimelineEngine(renderer);
    if (autoplay) {
      timeline.play();
    }
    engine.register(timeline);
    return () => {
      try {
        timeline.pause();
      } finally {
        engine.unregister(timeline);
      }
    };
  }, [autoplay, timeline, renderer]);
  return timeline;
};
// src/plugins/slot.tsx
import {
  createSlotRegistry
} from "@opentui/core";
import React, { Fragment as Fragment2, useEffect as useEffect9, useMemo, useRef as useRef2, useState as useState3 } from "react";
function createReactSlotRegistry(renderer, context, options = {}) {
  return createSlotRegistry(renderer, "react:slot-registry", context, options);
}
function renderPluginFailurePlaceholder(registry, pluginFailurePlaceholder, failure, pluginId, slot) {
  if (!pluginFailurePlaceholder) {
    return null;
  }
  try {
    return pluginFailurePlaceholder(failure);
  } catch (error) {
    registry.reportPluginError({
      pluginId,
      slot,
      phase: "error_placeholder",
      source: "react",
      error
    });
    return null;
  }
}

class PluginErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { failure: null };
  }
  componentDidCatch(error) {
    const failure = this.props.registry.reportPluginError({
      pluginId: this.props.pluginId,
      slot: this.props.slotName,
      phase: "render",
      source: "react",
      error
    });
    this.setState({ failure });
  }
  componentDidUpdate(previousProps) {
    if (previousProps.resetToken !== this.props.resetToken && this.state.failure) {
      this.setState({ failure: null });
    }
  }
  render() {
    if (this.state.failure) {
      const placeholder = renderPluginFailurePlaceholder(this.props.registry, this.props.pluginFailurePlaceholder, this.state.failure, this.props.pluginId, this.props.slotName);
      if (placeholder === null || placeholder === undefined || placeholder === false) {
        return this.props.fallbackOnFailure ?? null;
      }
      return placeholder;
    }
    return this.props.children;
  }
}
function getSlotProps(props) {
  const {
    children: _children,
    mode: _mode,
    name: _name,
    registry: _registry,
    pluginFailurePlaceholder: _pluginFailurePlaceholder,
    ...slotProps
  } = props;
  return slotProps;
}
function createSlot(registry, options = {}) {
  return function BoundSlot(props) {
    return /* @__PURE__ */ jsx(Slot, {
      ...props,
      registry,
      pluginFailurePlaceholder: options.pluginFailurePlaceholder
    });
  };
}
function Slot(props) {
  const [version, setVersion] = useState3(0);
  const registry = props.registry;
  const slotName = String(props.name);
  const renderFailuresByPluginRef = useRef2(new Map);
  const pendingRenderReportsRef = useRef2(new Map);
  useEffect9(() => {
    return registry.subscribe(() => {
      setVersion((current) => current + 1);
    });
  }, [registry]);
  useEffect9(() => {
    if (pendingRenderReportsRef.current.size === 0) {
      return;
    }
    const pendingReports = [...pendingRenderReportsRef.current.values()];
    pendingRenderReportsRef.current.clear();
    for (const report of pendingReports) {
      const failure = registry.reportPluginError({
        pluginId: report.pluginId,
        slot: report.slot,
        phase: "render",
        source: "react",
        error: report.error
      });
      renderFailuresByPluginRef.current.set(`${report.slot}:${report.pluginId}:render`, failure);
    }
  });
  const entries = useMemo(() => registry.resolveEntries(props.name), [registry, props.name, version]);
  const slotProps = getSlotProps(props);
  const renderEntry = (entry, fallbackOnFailure) => {
    const key = `${slotName}:${entry.id}`;
    const failureKey = `${slotName}:${entry.id}:render`;
    try {
      const rendered = entry.renderer(registry.context, slotProps);
      renderFailuresByPluginRef.current.delete(failureKey);
      pendingRenderReportsRef.current.delete(failureKey);
      return /* @__PURE__ */ jsx(PluginErrorBoundary, {
        registry,
        pluginFailurePlaceholder: props.pluginFailurePlaceholder,
        pluginId: entry.id,
        slotName,
        resetToken: version,
        fallbackOnFailure,
        children: rendered
      }, key);
    } catch (error) {
      const normalizedError = error instanceof Error ? error : typeof error === "string" ? new Error(error) : new Error(String(error));
      const lastFailure = renderFailuresByPluginRef.current.get(failureKey);
      const isSameFailure = lastFailure && lastFailure.error.message === normalizedError.message;
      if (!isSameFailure) {
        const queued = pendingRenderReportsRef.current.get(failureKey);
        if (!queued || queued.error.message !== normalizedError.message) {
          pendingRenderReportsRef.current.set(failureKey, {
            pluginId: entry.id,
            slot: slotName,
            error: normalizedError
          });
        }
      }
      const failure = isSameFailure && lastFailure ? lastFailure : {
        pluginId: entry.id,
        slot: slotName,
        phase: "render",
        source: "react",
        error: normalizedError,
        timestamp: Date.now()
      };
      renderFailuresByPluginRef.current.set(failureKey, failure);
      const placeholder = renderPluginFailurePlaceholder(registry, props.pluginFailurePlaceholder, failure, entry.id, slotName);
      if (placeholder === null || placeholder === undefined || placeholder === false) {
        return fallbackOnFailure ?? null;
      }
      return /* @__PURE__ */ jsx(Fragment2, {
        children: placeholder
      }, key);
    }
  };
  if (entries.length === 0) {
    return /* @__PURE__ */ jsx(Fragment, {
      children: props.children
    });
  }
  if (props.mode === "single_winner") {
    const winner = entries[0];
    if (!winner) {
      return /* @__PURE__ */ jsx(Fragment, {
        children: props.children
      });
    }
    const rendered = renderEntry(winner, props.children);
    if (rendered === null || rendered === undefined || rendered === false) {
      return /* @__PURE__ */ jsx(Fragment, {
        children: props.children
      });
    }
    return /* @__PURE__ */ jsx(Fragment, {
      children: rendered
    });
  }
  if (props.mode === "replace") {
    if (entries.length === 1) {
      const rendered = renderEntry(entries[0], props.children);
      if (rendered === null || rendered === undefined || rendered === false) {
        return /* @__PURE__ */ jsx(Fragment, {
          children: props.children
        });
      }
      return /* @__PURE__ */ jsx(Fragment, {
        children: rendered
      });
    }
    const renderedEntries = entries.map((entry) => renderEntry(entry));
    const hasPluginOutput = renderedEntries.some((node) => node !== null && node !== undefined && node !== false);
    if (!hasPluginOutput) {
      return /* @__PURE__ */ jsx(Fragment, {
        children: props.children
      });
    }
    return /* @__PURE__ */ jsx(Fragment, {
      children: renderedEntries
    });
  }
  return /* @__PURE__ */ jsxs(Fragment, {
    children: [
      props.children,
      entries.map((entry) => renderEntry(entry))
    ]
  });
}
// src/plugins/tree-slot.tsx
import React2, { createContext, Fragment as Fragment3, useContext, useLayoutEffect as useLayoutEffect2, useState as useState4 } from "react";
function ClaimView(props) {
  return props.entry.claim.render(props.input);
}

class ClaimBoundary extends React2.Component {
  constructor(props) {
    super(props);
    this.state = { failed: null };
  }
  componentDidCatch(error) {
    const { tree, entry, path, options } = this.props;
    const failure = tree.reportError(entry, path, error);
    let node = null;
    try {
      node = options.placeholder?.(failure);
    } catch (error) {
      tree.reportError(entry, path, error, "placeholder");
    }
    this.setState({ failed: { node } });
  }
  render() {
    const { failed } = this.state;
    return failed ? failed.node : /* @__PURE__ */ jsx(ClaimView, {
      entry: this.props.entry,
      input: this.props.input
    });
  }
}
var claimKeys = new WeakMap;
var nextClaimKey = 0;
function claimKey(entry) {
  let key = claimKeys.get(entry);
  if (key === undefined)
    claimKeys.set(entry, key = nextClaimKey++);
  return key;
}
var UNMOUNTED = { before: [], prepend: [], append: [], after: [] };
var SlotParent = createContext(undefined);
function createTreeSlot(tree, options = {}) {
  return function TreeSlot(props) {
    const path = String(props.path);
    const parent = useContext(SlotParent);
    const within = parent?.tree === tree ? parent.path : undefined;
    const [, setVersion] = useState4(0);
    const [mounted, setMounted] = useState4(null);
    useLayoutEffect2(() => tree.subscribe(() => setVersion((current) => current + 1)), []);
    useLayoutEffect2(() => {
      const release = tree.mount(path, { within });
      setMounted(path);
      return release;
    }, [path, within]);
    const placed = mounted === path ? tree.placed(path) : UNMOUNTED;
    const input = props.input ?? {};
    const view = (entry) => /* @__PURE__ */ jsx(ClaimBoundary, {
      tree,
      entry,
      path,
      input,
      options
    }, claimKey(entry));
    const body = placed.replace ? view(placed.replace) : [...placed.prepend.map(view), /* @__PURE__ */ jsx(Fragment3, {
      children: props.children
    }, "children"), ...placed.append.map(view)];
    return /* @__PURE__ */ jsxs(Fragment, {
      children: [
        placed.before.map(view),
        /* @__PURE__ */ jsx(SlotParent.Provider, {
          value: { tree, path },
          children: body
        }),
        placed.after.map(view)
      ]
    });
  };
}
// src/time-to-first-draw.tsx
import { TimeToFirstDrawRenderable } from "@opentui/core";
import { createElement } from "react";
extend2({ "time-to-first-draw": TimeToFirstDrawRenderable });
var TimeToFirstDraw = (props) => {
  return createElement("time-to-first-draw", props);
};

// src/index.ts
import { createElement as createElement2 } from "react";
export {
  AppContext2 as AppContext,
  Slot,
  TimeToFirstDraw,
  baseComponents2 as baseComponents,
  componentCatalogue2 as componentCatalogue,
  createElement2 as createElement,
  createPortal2 as createPortal,
  createReactSlotRegistry,
  createRoot2 as createRoot,
  createSlot,
  createTreeSlot,
  extend2 as extend,
  flushSync2 as flushSync,
  getComponentCatalogue2 as getComponentCatalogue,
  useAnimationTick,
  useAppContext2 as useAppContext,
  useBlur,
  useFocus,
  useKeyboard,
  useOnResize,
  usePaste,
  useRenderer,
  useSelectionHandler,
  useTerminalDimensions,
  useTimeline
};
