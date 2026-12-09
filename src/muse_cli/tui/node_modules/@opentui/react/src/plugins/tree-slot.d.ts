import type { SlotTree, SlotTreeErrorEvent } from "@opentui/core";
import type { ReactNode } from "react";
/** A slot map whose inputs are objects, as in the Solid slot. */
type TreeSlots<TSlots> = {
    [Path in keyof TSlots]: object;
};
/** `input` is required exactly when the path's input type has a required field. */
type InputProp<T> = {} extends T ? {
    input?: T;
} : {
    input: T;
};
export type TreeSlotProps<TSlots extends TreeSlots<TSlots>, Path extends keyof TSlots> = {
    path: Path;
    children?: ReactNode;
} & InputProp<TSlots[Path]>;
export interface TreeSlotOptions<TSlots extends TreeSlots<TSlots> = any> {
    /** Renders in place of a claim that failed. */
    placeholder?: (failure: SlotTreeErrorEvent<ReactNode, TSlots>) => ReactNode;
}
/**
 * A `<Slot path input>` component for `tree`. It renders `before`, then the `replace` claim or `prepend`, the
 * children and `append`, then `after`. Each claim mounts in its own error boundary and keeps its mount while it shows
 * here. A claim on a slot that another claim renders shows degraded here until that slot mounts, in the same commit:
 * it mounts twice, and nothing draws in between.
 */
export declare function createTreeSlot<TSlots extends TreeSlots<TSlots>>(tree: SlotTree<ReactNode, TSlots>, options?: TreeSlotOptions<TSlots>): <Path extends keyof TSlots>(props: TreeSlotProps<TSlots, Path>) => ReactNode;
export {};
