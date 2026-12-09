export type SlotPlacementKind = "before" | "prepend" | "append" | "after" | "replace";
export type SlotClaimRender<TNode, TInput> = (input: TInput) => TNode;
type ExactlyOne<T> = {
    [K in keyof T]: Pick<T, K> & {
        [O in Exclude<keyof T, K>]?: never;
    };
}[keyof T];
/** Exactly one placement key naming `Path`; an app builds its own claim type on it. */
export type SlotPlacementOf<Path> = Readonly<ExactlyOne<Record<SlotPlacementKind, Path>>>;
/** One claim: exactly one placement key names the target path; `render` gets that path's input. */
export type SlotClaim<TNode, TSlots extends object> = {
    [Path in keyof TSlots]: {
        readonly render: SlotClaimRender<TNode, TSlots[Path]>;
    } & SlotPlacementOf<Path>;
}[keyof TSlots];
/** What the resolver reads of a claim. */
export interface SlotClaimPlacement {
    readonly kind: SlotPlacementKind;
    readonly target: string;
}
/** A claim as the tree holds it: its owner and its placement. */
export interface ResolvedSlotClaim<TNode = unknown, TSlots extends object = any> extends SlotClaimPlacement {
    readonly owner: string;
    readonly claim: SlotClaim<TNode, TSlots>;
}
/** What one mounted path renders besides its own children. */
export interface SlotPlaced<T> {
    readonly before: readonly T[];
    readonly prepend: readonly T[];
    readonly append: readonly T[];
    readonly after: readonly T[];
    readonly replace?: T;
}
export interface SlotResolution<T> {
    /** Each targeted path's claims; an untargeted path is absent and renders only its children. */
    readonly placed: ReadonlyMap<string, SlotPlaced<T>>;
    /** A suppressed claim and the claim that won, if any; none when the target and its ancestors are not mounted. */
    readonly suppressed: ReadonlyArray<{
        readonly claim: T;
        readonly by?: T;
    }>;
    /** A claim whose target is not mounted, appended to this mounted ancestor instead. */
    readonly degraded: ReadonlyArray<{
        readonly claim: T;
        readonly to: string;
    }>;
}
/** A claim that failed to render in the mounted `path` (`render`), or whose placeholder failed (`placeholder`). */
export interface SlotTreeErrorEvent<TNode = unknown, TSlots extends object = any> {
    readonly owner: string;
    readonly path: string;
    readonly claim: SlotClaim<TNode, TSlots>;
    readonly phase: "render" | "placeholder";
    readonly error: Error;
}
export interface SlotTreeOptions<TNode = unknown, TSlots extends object = any> {
    onError?: (event: SlotTreeErrorEvent<TNode, TSlots>) => void;
}
export interface SlotOwner<TNode, TSlots extends object> {
    /** Adds one claim after the owner's others, shown at once. The returned function removes it. */
    claim(claim: SlotClaim<TNode, TSlots>): () => void;
    /** Opens a stage, whose claims show only once it commits: an activation that can still fail. */
    stage(): SlotStage<TNode, TSlots>;
    /** Drops the owner's claims and ends its stages; the owner keeps its place: a hot reload or a disable. */
    reset(): void;
    /** Forgets the owner. Its handle and its stages do nothing after this. */
    remove(): void;
}
/** One generation of an owner's claims, such as one activation of a plugin. */
export interface SlotStage<TNode, TSlots extends object> {
    /**
     * Adds one claim: held until `commit()`, shown at once after it, ignored once the stage ended. The returned function
     * removes it.
     */
    claim(claim: SlotClaim<TNode, TSlots>): () => void;
    /**
     * Replaces the owner's claims with this stage's in one change, and ends the owner's other stages. A claim object the
     * owner shows already keeps its place in the tree, so a slot keeps its mount.
     */
    commit(): void;
    /**
     * Ends the stage. Held claims never show; a committed stage's claims are the owner's, and drop as `reset()` drops
     * them. The owner's other stages stay open.
     */
    dispose(): void;
}
/** Whether `path` is strictly inside `ancestor`. */
export declare function slotPathContains(ancestor: string, path: string): boolean;
/**
 * Resolves `claims`, in order, against the mounted `paths`. Per target the last `replace` wins; an accepted
 * `replace` suppresses every claim inside it whatever the order; an additive claim on a path that is not mounted
 * appends to its nearest mounted ancestor; a `replace` on a path that is not mounted is suppressed.
 */
export declare function resolveSlotClaims<T extends SlotClaimPlacement>(input: {
    readonly paths: ReadonlySet<string>;
    readonly claims: ReadonlyArray<T>;
}): SlotResolution<T>;
/**
 * The slot tree: owners and their claims, the mounted paths, and the resolution of both. Claims are in the owners'
 * order, then in the order each owner made them.
 */
export declare class SlotTree<TNode, TSlots extends object> {
    private options;
    /** The owners, in order. */
    private owners;
    /** The latest `order()` list, which also places owners created after it. */
    private ranking;
    private mounted;
    private cached;
    private listeners;
    private batchDepth;
    private pending;
    constructor(options?: SlotTreeOptions<TNode, TSlots>);
    /**
     * The owner `id`, opened if it is new. A new owner listed in `order()` goes before the first owner listed after it,
     * and last otherwise; no other owner moves.
     */
    owner(id: string): SlotOwner<TNode, TSlots>;
    /** Forgets every owner, as `remove()` on each does. The `order()` list stays. */
    clear(): void;
    /**
     * Sets the owners' order. Listed owners take the places the listed owners hold, in list order; the rest stay. The
     * list is kept: a listed owner created or created again later takes its place in it.
     */
    order(ids: readonly string[]): void;
    /** Checks a claim and makes the tree's object for it. */
    private entry;
    /** Shows `entry` now. Its release works until the owner's claims are replaced or dropped. */
    private show;
    private drop;
    /** Drops an owner's claims and ends its stages. Returns whether it showed a claim. */
    private end;
    private stage;
    /** Counts one mounted instance of `path`. Throws unless `path` extends `within`. */
    mount(path: keyof TSlots & string, options?: {
        within?: keyof TSlots & string;
    }): () => void;
    /** The claims of the mounted paths: placed, suppressed and degraded. */
    resolution(): SlotResolution<ResolvedSlotClaim<TNode, TSlots>>;
    /** What the mounted `path` renders besides its children. */
    placed(path: keyof TSlots & string): SlotPlaced<ResolvedSlotClaim<TNode, TSlots>>;
    subscribe(listener: () => void): () => void;
    /** Runs `run` and notifies the listeners once at the end, if anything changed. */
    batch<T>(run: () => T): T;
    /** Reports that `claim` or its placeholder failed in the mounted `path`: calls `onError` and returns the event. */
    reportError(claim: ResolvedSlotClaim<TNode, TSlots>, path: string, error: unknown, phase?: SlotTreeErrorEvent["phase"]): SlotTreeErrorEvent<TNode, TSlots>;
    /** Drops the cached resolution and notifies the listeners. */
    private changed;
    private notify;
}
export {};
