# NeoTree Rendering Engine — Design

**Status:** Design agreed · M1-M6 done · M7 (direct control, stream channel, paintbrush) done 2026-09-25 · **Owner:** Dan · **Last updated:** 2026-09-24

**Related:** [`ARCHITECTURE.md`](./ARCHITECTURE.md) §6 defers volumetric
rendering to this document. [`LED_OUTPUT.md`](./LED_OUTPUT.md) covers the
DMA output stage this engine feeds.

> This is the design for the firmware's rendering engine: a layered compositor
> plus an entity (particle/object) simulation, with preprogrammed "modes" built
> on top. Decisions already agreed are marked **[DECIDED]**; proposals awaiting
> review are unmarked; open questions are **[OPEN]** and collected in §13.

---

## 1. Goals

1. A **true rendering engine** on the Pico: effects are built from reusable
   parts (layers, entities, forces, rules) instead of each animation being
   hand-written code.
2. **Layers**: flat-color (static) layers and other layer types, stacked and
   blended.
3. **Entities** that move, respond to external parameters (gravity, wind, a
   phone's tilt), and interact with each other — collide or pass through.
4. **Modes** (the discrete preprogrammed effects the family picks from the
   app) are built *on top of* the engine, can be **stacked** (e.g. snow over a
   rainbow), and can **loop, chain, or revert** when they end.
5. Designed so **direct entity control from a phone** and the **phone-sensor
   paintbrush** slot in later without reworking the core.
6. A **host simulator** runs the same engine on the PC, in real time or much
   faster than real time.

Non-goals for the first revision: direct phone control of entities (designed
for, not built), user-authored modes from the app, fluid/fire simulation.

## 2. Constraints

- **Hardware:** RP2350, 2× Cortex-M33 @ 150 MHz with single-precision FPU,
  520 KB SRAM. Core1 runs WiFi/USB; **core0 owns the engine** (it is ~99% idle
  at 60 fps since the DMA output rework).
- **Frame budget:** 60 fps target = 16.7 ms ≈ 2.5 M cycles per frame for
  simulation + render + frame prep. Overclocking to 200 MHz is available
  headroom, not the plan.
- **LEDs:** 1000 LEDs on 4 strings. They fill the tree's **volume**, not just
  its surface: mapped LEDs sit 40–580 mm from the trunk at every height, with
  no clean cone taper.
- **Map:** only 233 of 1000 LEDs are mapped (z −120 … 2000 mm) until
  calibration and remapping. The rest hold a sentinel position. The engine must
  degrade gracefully and be developable without the full map (§11).
- **No heap allocation while running.** All pools are sized at boot.
- **No brightness/power limits** (221 W measured at full white is within the
  supply).

## 3. Answers to ARCHITECTURE.md §6 open questions

| Question | Answer |
|---|---|
| Normalized vs metric coordinates | **Metric (mm, float)** world space. Each LED also gets precomputed normalized helpers (height 0–1, angle around trunk, radius fraction) for effects that want them. |
| Evaluate at LED points vs voxel grid | **Evaluate directly at LED points** for v1. A voxel-grid "volume layer" is a later layer type for fire/fluid (§5.1), not a foundation. |
| Fixed-point vs float | **Float** (single precision, hardware FPU). No doubles in the frame path — the M33's FPU is single-precision only, so doubles are much slower. |

## 4. Concepts and hierarchy

```
Engine
 ├─ Clock ................ simulation time (never wall-clock; §10)
 ├─ Global forces ........ gravity, wind, swirl — shared by all modes
 ├─ Scene ................ what's playing now: a stack of mode slots
 │   ├─ Slot 0  ─ Mode instance ─ params, layers, entities, emitters,
 │   ├─ Slot 1  ─ Mode instance     rules, local forces, lifecycle
 │   └─ …          (each slot composites as a group: blend, opacity, mask)
 ├─ Master ............... output stage: lights on/off, brightness,
 │                          transitions, gamma (no scene content)
 └─ Show runner .......... (later) sequences scenes: loop, chain, shuffle
```

| Term | Meaning |
|---|---|
| **Layer** | Something that produces a color (plus alpha) per LED, composited with a blend mode. |
| **Entity** | A simulated object with a shape, color, and motion, drawn into an entity layer. |
| **Template** | A named entity recipe (shape, size, color, physics, lifetime) used when spawning. |
| **Emitter** | Spawns entities from a template at a rate, inside a region, with randomized velocity. |
| **Force field** | An external influence on entity motion (gravity, wind, swirl, attractor). |
| **Rule** | Trigger → optional conditions → list of actions (§7). How entities *interact*. |
| **Mode** | A reusable effect: declares its parameters and builds layers/entities/rules/forces. |
| **Mode instance** | A mode running in a slot, with its own parameter values and state. |
| **Scene** | A stack of mode instances plus their settings. Presets are saved scenes. |
| **Base scene** | The scene the tree reverts to and boots into. Always exists; can be any scene. |
| **Scene edit** | Any change to the live scene (set a layer property, set a parameter, put a mode in a slot, spawn an entity). The app, rules, lifecycle policies, and shows all change the scene this way (§9.5). |
| **Show** | (later) A sequence/graph of scenes with durations and transitions. |

## 5. Layers

Every layer has: enabled, opacity, blend mode (**normal**, **add**, **max**,
**multiply**, **replace**), and an optional **mask** — a shape (same shape
library as entities, §6.2) that limits where the layer shows, with soft edges.

### 5.1 Layer types

| Type | Output | Uses |
|---|---|---|
| **Solid** | One color everywhere (within its mask) | Base color; today's Region paint = a masked solid layer |
| **Pixel** | A stored color + alpha per LED | Today's single-LED/group commands; later, streamed frames from a phone or the Pi |
| **Field** | A function of LED position and time | Gradients, rainbow around the trunk, noise, palettes by height |
| **Entity** | The entities assigned to this layer | Everything that moves |
| **Volume** *(later)* | A coarse voxel grid sampled at each LED | Fire, smoke, fluid-like simulations |

**Persistence (trails):** an entity or pixel layer can keep its previous frame
multiplied by a decay factor instead of clearing — comet tails and motion blur
at the cost of one buffer (12 KB).

**Palettes** are a shared resource: gradient color maps that fields and
entities sample (by height, age, speed, random). Most "Christmas looks" are
palette choices.

### 5.2 Compositing order

Each slot composites its own layers bottom → top into a group result, then the
scene composites slots bottom → top (each slot has its own blend, opacity,
mask), then master. Working color is **float RGB in LED drive levels**
(0..1 = PWM duty), so a commanded byte comes out as the same byte. Gamma,
brightness, and (later) temporal dithering happen only in the master stage;
gamma defaults to off (1.0) to match today's output exactly - turning it on
(and treating colors as perceptual) is a later choice.

*M2 simplification:* slots are "pass-through" - a slot's layers blend
straight onto what's below, with the slot's opacity applied per layer.
Isolated slot groups (needed for per-slot crossfades) come with transitions
in M5.

**Mapping of today's state:** today's controls become an ordinary built-in
mode, **Canvas** (§8.3) — two pixel layers: background (opaque; starts as the
per-LED boot pattern, so it can't be a solid layer) and paint above it
(transparent until painted). Region paint *stamps* into the paint layer,
exactly as the old firmware did (stamps accumulate unless "clear outside" is
set); a masked solid layer is the live alternative for later. There is no
separate "manual" layer group. This resolves the deferred base-vs-secondary
color rework.

## 6. Entities

### 6.1 Storage

A single fixed pool (~256 entities, ~128 B each ≈ 32 KB). Plain structs, not
an ECS. Each entity has a **handle** (index + generation) that stays valid for
its life, so commands and rules can safely refer to it. Each mode instance has
an **entity quota** so one stacked mode can't starve the others.

Core fields:

- Identity: handle, owner (mode instance), template id, layer id.
- Shape: shape type + size parameters + orientation (for slabs/wedges/capsules).
- Appearance: color (or palette + sample source), brightness, edge falloff,
  optional color-over-life.
- Motion: position, velocity, mass, drag, restitution, per-force response
  weights, optional **surface constraint**, **kinematic** flag (moved by
  commands, not physics — reserved for phone control, §12).
- Interaction: collision group bits, lifetime/age, user counters.

### 6.2 Shapes

| Shape | Example |
|---|---|
| **Sphere** | Ball, spark, snowflake |
| **Slab** (plane with thickness) | Today's sweeps — a horizontal slab moving in z |
| **Shell** (sphere surface) | Ripple, firework burst front |
| **Capsule** (line segment) | Streak, comet body |
| **Wedge** (angle slice about the trunk) | Rotating lighthouse beam |

Each shape is a signed-distance function; brightness at an LED comes from the
distance through the entity's **falloff profile** (hard, linear, smooth,
gaussian). Soft edges are the default: LEDs are centimeters apart, so hard
edges make LEDs pop on/off as things move; soft edges read as continuous
motion.

### 6.3 World model **[DECIDED]**

**3D world space in mm, with an optional per-entity surface constraint.** An
entity lights whichever LEDs fall inside it, so a ball dropping through the
tree lights a moving cross-section. The surface constraint projects an entity
onto a surface each step (e.g. the tree's outer envelope, so it "slides down
the outside"). The envelope is a height → radius profile fitted from the map.

### 6.4 Motion and forces

- Fixed simulation timestep (60 or 120 Hz) with substeps for fast entities;
  semi-implicit Euler integration.
- **Global forces** (shared, live-tunable from the app): gravity (direction and
  strength), wind (with gusts), swirl about the trunk, drag.
- **Local forces** (owned by a mode): point attractors/repellers, which can be
  attached to entities.
- Each entity weights each force (snow barely feels gravity, sparks feel it
  fully, a "balloon" feels it negatively).
- Future paintbrush tie-in: phone tilt can drive gravity's direction.

### 6.5 Collisions **[DECIDED, per review]**

- 16 collision groups; each entity is in one or more.
- A mode fills in a **response table** for pairs of groups:
  **ignore**, **overlap** (pass through, raise begin/end events),
  **bounce**, **stick**, **destroy A / B / both**.
- **Boundaries** (floor, top, trunk, outer envelope) have a per-entity
  response: bounce, stop, destroy, wrap (angle), or pass.
- Every collision, overlap, and boundary hit **raises an event**; the event
  can drive any action through rules (§7).
- Detection is brute-force pairs filtered by group mask (256 entities is
  cheap); bounding spheres first, exact shape tests second.

### 6.6 Rendering entities

For each entity layer, each entity is evaluated only against LEDs near it:
LED indices are pre-sorted by z, and an entity's z-extent selects a slice by
binary search. Estimated cost ~30 cycles per LED-entity evaluation; a few
hundred small entities fit in the frame budget. Full-tree shapes (slabs,
wedges) touch all LEDs but are few. A spatial grid is the upgrade if profiling
says so.

Unmapped LEDs (sentinel positions) are skipped by position-based layers and
entities; solid, pixel, and string-index effects still reach them.

## 7. Events, rules, and actions **[DECIDED: any event can drive any action]**

Interaction logic is data: a list of **rules**, each
`trigger → conditions → actions`. Modes declare their rules; C++ modes can
also handle events in code. Keeping it data-driven is what makes "link any
event to any action" uniform, and keeps a future app-authoring path open.

### 7.1 Triggers (events)

| Trigger | Carries |
|---|---|
| collision / overlap begin / overlap end (group A, group B) | both entities, contact point, relative speed |
| boundary hit (group, which boundary) | entity, point, speed |
| entity spawned / expired (group) | entity |
| timer (after T, every T) | — |
| count crosses threshold (group reaches N / drops to 0) | count |
| parameter changed | param id, value |
| external input (app button, later sensors) | input id, value |
| signal (named, raised by another rule — including other stacked modes) | payload |
| lifecycle (mode entered, cycle completed, ending, ended) | outcome |

### 7.2 Conditions

Optional filters: probability, cooldown per rule, max fire count, group
count below/above N, parameter comparisons, entity property tests (speed,
color, age).

### 7.3 Actions

| Action | Example |
|---|---|
| **spawn** (template, count, at event point/entity/region, velocity from event + spread) | Two balls collide → spawn a third ball; floor hit → 20 sparks |
| **destroy** (event entity A/B/both, group) | Absorb |
| **set property** (color, velocity, size, group, layer, template) | Mix colors on overlap; change group after first bounce |
| **impulse** | Kick entities away from a burst |
| **emitter** start / stop / set rate | Start snow after the finale |
| **force** set (global or local) | Gravity flips |
| **layer** set (color, opacity, mask) | Flash the background |
| **param** set / counter add | Score, escalation |
| **signal** (named, visible to other modes) | Fireworks mode tells the rainbow mode to pulse |
| **mode lifecycle**: end this mode (with an outcome), start/replace a mode in a slot, next scene, revert to base | Collision causes a mode transition |

Action values can be constants, random ranges, or taken from the event
(`a.color`, `mix(a.color, b.color)`, `a.velocity`, contact point).

### 7.4 Runaway protection

Rule chains can explode (ball spawns ball spawns ball…). Safeguards:

- Events raised by actions are **queued for the next tick**, never processed
  recursively in the same tick — no infinite loops within a frame.
- Per-mode entity quota; spawns beyond it fail and are counted.
- Per-tick action budget; per-rule cooldowns.
- Counters for failed spawns and budget hits appear on the app's Debug page,
  and the simulator flags them (§11).

## 8. Modes and stacking **[DECIDED: modes can be stacked]**

### 8.1 What a mode is

A mode declares:

- **Metadata:** id, name, category.
- **Parameters:** typed (color, number with range, choice, bool, palette),
  with defaults. The app builds controls from this description.
- **Setup:** layers, templates, emitters, local forces, response table, rules.
- **Code hooks (optional):** per-tick logic and event handling in C++ for
  things rules can't express.
- **Cycle definition (optional):** what counts as one cycle (e.g. one launch
  pass), used by lifecycle end conditions.

Most modes are expected to be mostly data (layers + emitters + rules) with
little code. v1 modes are compiled in; the data shape keeps a future path open
to modes saved from the app without reflashing.

### 8.2 Slots

The scene is a stack of up to ~4 **slots**. Each holds one mode instance and
composites as a group with its own blend, opacity, and mask — snow in slot 1
with blend *add* over a rainbow field in slot 0.

- **Isolation by default:** a mode's entities, groups, rules, and local forces
  are private to its instance. Global forces apply to all.
- **Cross-mode interaction [DECIDED]:** starts with **signals** (§7.3) only.
  Shared collision groups (snow settling on another mode's balls) are a
  possible later extension.
- The same mode can run in two slots with different parameters.

### 8.3 Manual control is not a special case **[DECIDED]**

Manual control uses only the engine's normal parts; there is no carve-out.
"Painting" is either editing a static layer (solid, masked solid, pixel) or
creating entities — through ordinary scene edits (§9.5), like everything else.

- **Canvas** is a built-in mode whose layers are a background pixel layer
  and a paint pixel layer (as built in M2 - see §5.2). It can sit in any
  slot, or several slots, like any other mode — e.g. a Canvas over a snow
  mode, or snow over a Canvas.
- Lights on/off and brightness stay in the master stage: they control
  *output*, not scene content.
- Existing protocol messages (FILL, BASE, SINGLE_LED, GROUP, VOL_*) are
  translated into ordinary layer edits on a **target layer address** (slot +
  layer). The default target is the base scene's Canvas. If the live scene has
  no layer at that address, the command is rejected (error ACK + event log),
  not special-cased.
- Later, painting with entities (the phone paintbrush, drawing on a picture of
  the tree) is spawning/moving entities in a slot's entity layer (§12).

## 9. Lifecycle: loop, chain, revert **[DECIDED: all three required]**

### 9.1 Mode instance lifecycle

```
 entering ──► running ──(end condition)──► ending ──(drained)──► ended ──► outcome policy
 (intro/        │                           (outro: stop emitters,
  fade in)      └─ cycle completed events    let entities finish)
```

**End conditions** (any combination; none = runs forever):

- duration (sim time),
- N cycles completed,
- a rule's **end mode** action (optionally with an **outcome** name,
  e.g. `"collided"`),
- drained (all its entities gone after emitters stop — "the fireworks are over").

**Outcome policy** — what the slot does when its instance ends. It can depend
on the outcome name, which makes a small state graph:

| Policy | Result |
|---|---|
| **loop** | Restart the same mode (N times or forever) |
| **chain** | Start another mode (with parameters) in this slot, with a transition |
| **revert** | Return the slot to the base scene's mode for that slot (or empty) |
| **remove** | Empty the slot; the stack below shows through |
| **hold** | Freeze the last frame of the slot until something else changes it |

Example: `fireworks` → on `"finale_done"` chain to `snowfall` → after 5 min
revert. Example: `pong` → on `"collided"` chain to `burst` → loop back to
`pong`.

### 9.2 Scene lifecycle

A scene has the same end conditions (duration, a designated slot ending, a
rule action) and the same policies at the whole-stack level: **loop**,
**next scene**, **revert to base**, **hold**. A **show** is a list of presets,
each played for a duration, in order or shuffled, looping or not (built in
M6 - see §15).
Presets are referenced by name, so deleting one makes the show skip it.

### 9.3 Base scene **[DECIDED]**

- Always exists; the tree boots into it and every *revert* returns to it.
- **Can be any scene** — a stack of any modes with any parameters and
  lifecycle policies.
- v1 default: the equivalent of today — one slot holding Canvas with the
  current boot colors.
- Becomes persistable when the persistence work lands ("save the live scene as
  the base scene").

### 9.3.1 One scene description format

Because the base scene, presets, `SCENE_SET`, shows, and flash storage all
hold arbitrary scenes, they share **one serializable scene description**:
slots → mode id + parameter values + blend/opacity/mask + lifecycle policy,
plus global forces. Modes stay in firmware; the description only references
them by id and supplies parameters. It carries a version number so stored
scenes survive firmware updates that add parameters (unknown → ignored,
missing → default).

### 9.4 Transitions

Used when a slot or scene changes: **cut**, **crossfade** (snapshot the last
output of the slot/scene — 12 KB — and blend over a duration), **fade through
black**, later **wipe** (a moving shape used as a mask — the engine rendering
its own transition).

### 9.5 Everything changes the scene the same way **[DECIDED]**

The app has no special override path. App commands, rule actions, lifecycle
policies, and the show runner all produce the same **scene edits** against the
one live scene, applied in order at the start of a tick.

- An app edit changes the live scene immediately, like any other edit.
- A running show isn't paused by an edit. Its next step replaces the scene as
  its policy says. Stopping or pausing a show is itself an ordinary lifecycle
  command, which the app can offer as a button.
- Painting while a scene runs works by editing a layer that exists in it (a
  Canvas slot) or by adding one, e.g. putting Canvas into an empty slot.

## 10. Time

All engine time is **simulation time** advanced by `engine.step(dt)`. Timers,
durations, lifecycles, and randomness all run on it. Nothing in the engine
reads the wall clock. On the Pico the frame loop drives it at real time; the
simulator drives it at any speed (§11). Random numbers come from seeded
per-engine PRNGs.

Wall-clock behavior (e.g. "turn on at dusk") belongs to a later scheduler
*outside* the engine that issues ordinary commands.

## 11. Host simulator **[DECIDED]**

The engine is **portable C++20** (matching the firmware) with no Pico SDK dependencies, behind a small
platform interface (logging, LED geometry input, output sink). It builds into
the firmware and into host tools on Windows.

### 11.1 Tools

- **`neotree_sim` (headless CLI):** run a scene/show for any sim duration as
  fast as the PC can, e.g. `--scene fireworks --duration 8h --seed 42`.
  Options for event/lifecycle trace output, recording frames, and running
  checks. Simulation and rendering are separable, so lifecycle-only runs can
  skip rendering (or render every Nth frame) and go much faster still.
- **Viewer:** interactive 3D view of the tree's LEDs with play/pause/step,
  **speed from 0.1× to 1000×**, jump to a time, and debug overlays (entity
  shapes, velocities, forces, collision contacts, slot boundaries). Proposed
  on raylib (a single C library, easy 3D, builds with CMake).
- **Unit tests** for the engine core, run on the host.

### 11.2 Faster than real time

The simulator never sleeps: it steps the engine back-to-back. A PC should run
typical scenes many thousands of frames per second, so hours of a looping show
take seconds to minutes. Uses:

- Verify long loops/chains/shows actually cycle as intended and never get
  stuck.
- Catch slow leaks: entity count creep, quota exhaustion, runaway rules.
- **Checks** reported at the end of a run: pool/quota exhaustion, failed
  spawns, budget hits, stuck lifecycles, dark-tree periods, peak power
  estimate (informational only).

### 11.3 Geometry for development

The simulator (and firmware, until remapping) uses the **real 233 mapped
positions plus synthetic positions** for the rest, generated to match the
tree's height and radius distribution. Once calibration and remapping land,
both switch to the full map.

### 11.4 Determinism and Pico fidelity

- Same seed + same command log → same result within a platform.
- Bit-identical results across PC and Pico are **not** guaranteed (float
  rounding differs), so chaotic scenes may drift in detail, not in behavior.
- Frame *cost* must be measured on the Pico. The simulator reports work
  counters (LED-shape evaluations, pair tests, actions per tick) which we
  calibrate against Pico timing to flag scenes likely to exceed the budget.
- Later: record a command log on the Pico (from the Debug page) and replay it
  in the simulator.

## 12. Control protocol (sketch)

**v1:**

- `MODE_LIST` / `MODE_DESCRIBE` → JSON (like STATUS): modes, parameters,
  types, ranges, defaults.
- `SCENE_SET` (stack of slot → mode + params + blend/opacity),
  `SLOT_SET_MODE`, `SLOT_CLEAR`, `PARAM_SET` (slot, param, value).
- `LAYER_SET` (slot, layer, property, value) — the generic layer edit that
  painting uses.
- `LIFECYCLE` commands: next, revert to base, restart, show stop/pause/resume,
  save live scene as base.
- `FORCE_SET` (global forces), `INPUT` (app buttons as rule triggers).
- Existing messages keep working, translated into `LAYER_SET`-style edits on
  the target layer address (§8.3).
- Scene state becomes the single source of truth, pushed to all connected
  phones on change (ties into the multi-phone sync item).

**Built in M7** (see §15 for details):

- **Direct entity control:** `ENTITY_SPAWN` / `BRUSH` / `ENTITY_KILL` by the
  phone's own ids, owned by the connection - its entities go when it
  disconnects. The brush is kinematic: moved by the phone, it still collides
  (it bats balls).
- **Stream channel:** UDP, for brush samples at 30-60 a second; newest wins,
  tied to the TCP connection by a token from HELLO. Pixel frames could use it
  later.

## 12.1 Custom effects (M8 plan, agreed 2026-09-25)

A new effect built entirely from the app, without reflashing (§8.1's
"future path"). Decided with Dan: the editor exposes the engine's **building
blocks** in plain words; edits show **live on the tree**; a new effect
starts **blank or as a copy of any built-in mode**; **rules** ("when X,
do Y") are part of M8.

- **An effect is data** (`engine/include/neotree/effect.hpp`): up to 6
  layers (solid, gradient, rainbow, things), 8 things (entity templates),
  8 sources (emitters), up to 16 "meets" (a pair of groups and what happens:
  pass, bounce, stick, destroy...), 12 rules of up to 4 actions, what it
  starts with (so many of a thing, at a speed), forces, and a limit on how
  many things. It's exactly what a mode's setup builds, so running an effect
  is a generic setup that builds it (`apply_effect`), and **copying a
  built-in** is running its setup and capturing the slot it built
  (`capture_effect`). What's code rather than data doesn't copy (e.g. snow's
  wind gusts, in its tick hook).
- **One schema** describes every editable field: section, id, plain label,
  type (number with range and step, color, choice, toggle), and when it's
  shown (e.g. thickness only for bubbles). It drives the app's editor (sent
  with FX_SCHEMA), the JSON the app reads, the edits it sends, and the stored
  form. Field numbers are append-only, like protocol numbers.
- **Effects are modes.** A saved effect runs in a slot like a built-in, is
  listed with the library (LIBRARY's `"fx"`, with its mode index - DESCRIBE
  stays the static built-ins, since the firmware builds it on core1), is
  saved in scenes and shows by id (`fx:<name>`), and stores in flash in its
  own 4-sector region (up to 6).
  Stored field by field, with a type tag, only where different from the
  default - so fields added later default, and unknown ones are skipped.
- **Live editing:** one draft effect at a time runs in a slot (mode
  `fx.draft`). FX_SET changes one field and the tree applies it at once to
  the running slot - to the layer, the template *and every thing already
  made from it*, the source, the rule. Adding or removing an item rebuilds
  the slot. FX_SAVE stores the draft under a name.
- **Protocol:** FX_SCHEMA (41), FX_EDIT (42: new blank / copy a mode / open
  a saved effect, into a slot), FX_SET (43), FX_ITEM (44: add / remove /
  duplicate), FX_GET (45: a section of the draft, answered after core0
  builds it - a deferred reply), FX_SAVE (46); LIBRARY_DELETE gains effects.
- **App:** an Effects card on the Modes tab (play, edit, delete, "new:
  blank or a copy of..."); a full-page editor with sections - Backgrounds,
  Things, Sources, When things meet, Rules, Start with, Settings - each item
  a card whose controls come from the schema.
- **Order:** engine (data, schema, apply, capture, draft, storage, tests) →
  firmware (protocol, deferred replies, flash) → app editor → rules in the
  editor → the proof: an effect built from nothing in the app.

## 13. Open questions

None outstanding. Settled on review (2026-09-24):

1. **Cross-mode interaction:** signals first (§8.2).
2. **Manual control:** no carve-out — painting is layer edits or entities,
   through ordinary scene edits (§8.3, §9.5).
3. **Base scene:** starts as today's equivalent (Canvas), but can be any scene
   (§9.3).
4. **App scope:** the end goal is full scene configuration in the app, built
   as the engine is ready. **Engine first**: get it running and shake out
   fundamental issues before building app features on top (§14).

## 14. Build order

The ordering is **engine first**: M1–M4 build and prove the engine on the
simulator and the tree before app features are built on it. The app gains
scene configuration incrementally from M5 onward, toward full scene
configuration (stack editing, layer/entity/rule settings, presets, shows).

| # | Milestone | Proof |
|---|---|---|
| M1 ✅ | Engine skeleton (portable library), host build, headless CLI, viewer skeleton, LED geometry module (real + synthetic positions) | Viewer shows the tree's point cloud; CLI runs an empty scene at thousands of fps |
| M2 ✅ | Compositor: solid, pixel, field layers; masks; blends; master stage. Canvas mode; base scene = Canvas; existing messages translated to layer edits | Tree looks and behaves exactly as today; frame timing on the Debug page |
| M3 ✅ | Entities: shapes, falloff, integration, global forces, boundaries, surface constraint, z-culling | Gravity and launch sweeps recreated as entity demos, on the tree and in the sim |
| M4 ✅ | Collision groups, response table, events, rules/actions, templates, emitters, runaway protection | Snow and fireworks demos; ball-collision spawn chain stays bounded |
| M5 ✅ | Modes, slots (stacking), lifecycle (end conditions, loop/chain/revert/remove/hold), transitions, scene description format, base scene as any scene; describe/select/param/layer protocol; app: mode picker and parameters | Stacked snow-over-rainbow; a chained scene verified over hours of sim time |
| M6 ✅ | Shows, persistence of base scene and presets, state push to all phones; app: stack editing and presets | A holiday show loops unattended |
| M7 ✅ | Direct entity control from the phone, stream channel, paintbrush | Flick a ball from the phone into the tree |
| M8+ | App: full scene configuration (layers, entities, rules, forces, lifecycle), built as needed | A new effect built entirely from the app |

## 15. Progress log

### M1 — done 2026-09-24

- `engine/`: `Engine` (advance/run_ticks/render), `SimClock` (exact fixed
  ticks, no drift), `Rng` (xoshiro128**, pinned sequence), `Pool` (handles
  with generations), `LedGeometry` (cartesian/cylindrical/normalized, z-sorted
  index, `in_z_range`). 23 unit tests.
- `sim/`: `neotree_sim` (headless), `neotree_view` (raylib), position file from
  `mapping/generate_sim_positions.py`. Built with WinLibs GCC via
  `tools/build_sim.ps1`; see `sim/README.md`.
- Firmware: the engine links in (`firmware/src/neo_tree_engine.cpp`), builds
  its geometry from the stored map at boot and on map reloads, and runs every
  frame with its output discarded. Timing is in the status JSON under
  `engine`.

Measured:

| | |
|---|---|
| Firmware RAM (bss) | 140 KB → 183 KB of 520 KB (+43 KB: geometry 31 KB, frame 12 KB) |
| Firmware code | +5.7 KB |
| Geometry build on the Pico (1000 LEDs, 233 positioned) | ~66–69 ms, at boot only |
| Empty tick / empty render on the Pico | ~3 µs / ~52 µs |
| Host: 8 h of sim time, rendering every frame | 0.13 s wall (~220,000× real time) |
| Host: 8 h of sim time, no rendering | 3 ms wall |

**Found in M1, investigated at the start of M2:** core0 stalls. The
engine's timing caught outliers of 17 and 42 ms, and the LED frame prep peaked
at 1–2 ms in most 5 s windows.

### Core0 stall investigation (2026-09-24)

Built a permanent core0 main-loop monitor (`firmware/src/neo_tree_loop_monitor.cpp`,
status JSON `loop`): every gap ≥ 0.5 ms between loop passes is recorded with
what the pass was doing, plus call counts and handler times for every
interrupt enabled on core0 (`irqs`: timer alarm 3, USB 14, stdio spare 51).

Findings:

- **Two kinds of stall.** (1) Frequent ~1.0 ms stalls, ~5–7 per second, in
  passes doing nothing unusual. (2) Rare long stalls of 8–46 ms, mostly
  during WiFi connection shortly after boot.
- **The 1 ms stalls track core1's CYW43 (WiFi chip) traffic.** They line up
  with the once-a-second WiFi status refresh (3–4 chip queries), the onboard
  LED toggle every 500 ms (the LED is on the WiFi chip), and core1's 5 s
  heartbeat (reads RSSI). Moving the refresh to 3 s moved its stalls with it.
- **Each stall lasts as long as one of the driver's 1 ms waits.** The CYW43
  driver waits for chip responses with `CYW43_DO_IOCTL_WAIT` /
  `CYW43_SDPCM_SEND_COMMON_WAIT` = wait up to 1000 µs, which spins in
  `sem_acquire_block_until` → `best_effort_wfe_or_timeout` on core1
  (traced by wrapping those functions: ~4–5k calls/s from that one caller in
  stall mode), each scheduling alarms on core0's default alarm pool (timer IRQ
  rate ~4–14k/s in stall mode vs ~17–100/s otherwise).
- **Core0 isn't running interrupt code during a stall**: every core0 handler
  measured under 50 µs, ~1% of core0 time in total. Stalls land in code that
  takes locks and in code that doesn't (the output-ready poll), so it isn't
  plain lock contention either. The command queue (spin lock 17) and the
  driver's semaphore (lock 20) don't share a lock.
- **It depends on the build, not the boot.** The same binary behaves the same
  way across reboots; small unrelated code changes flip it (~2/3 of builds
  stall). A 20 kHz highest-priority interrupt on core0 prevented it in 5 of 5
  builds, and removing it brought it back.
- **Not WiFi quality.** It reproduced on a healthy link (15 ms ping).

Unproven best guess: the two cores fall into lockstep on shared flash-cache or
bus access while core1 spins in that wait, and a periodic interrupt on core0
breaks the lockstep.

Decision: **no fix for now.** The 1 ms stalls cost ~0.5% of core0 and can't
cause a missed frame (16.7 ms budget, DMA output unaffected). The long stalls
would drop 2–3 frames but are rare and mostly at boot. A permanent 20 kHz
interrupt would cost more than the stalls. Revisit if long stalls show up
while animations run. Options then, cheapest first: run core0's per-frame
path from RAM (`__not_in_flash_func`), move the WiFi status refresh and the
LED blink out of the steady state, or give the CYW43 driver a core1-owned
alarm pool for its waits.

### M2 — done 2026-09-24

- `engine/`: colors and five blend modes (`color.hpp`), masks - box and
  cylinder slice with angle wrap, feather, invert (`mask.hpp`), the scene -
  4 slots x 6 layers, solid / pixel / field (height gradient, spinning
  rainbow) layers, 6 pixel buffers (`scene.hpp`), and the master stage
  (lights, brightness, gamma) in `Engine::render`. 42 unit tests, including
  every byte surviving the pipeline unchanged and opaque paint over any
  background giving exactly the paint's byte.
- Firmware: the engine drives the LEDs. The base scene is the Canvas; FILL,
  BASE, SINGLE_LED, GROUP and both VOLUME commands are translated into Canvas
  layer edits (`neo_tree_engine.cpp`), lights on/off is the master stage, and
  `led_output_prepare_frame` takes packed words. `RGB_LED_3D` is now only the
  source of the boot pattern.
- **Verified identical on the tree:** before switching over, both paths ran
  and every frame was compared byte for byte through a 38-step command
  sequence (all translated commands and their edge cases, 20 random single
  LEDs, lights off/on): **0 mismatched frames of 1,562**.
- Host: demo scenes `canvas`, `layers`, `wedge` (`sim/common/demo_scenes.cpp`)
  in `neotree_sim --scene` and `neotree_view --scene` (S cycles, `--at` starts
  mid-scene).
- App: an Engine card on the Debug page - frame time, slow frames, work per
  frame, rejected edits, core0 stalls, crash reports.

Measured on the Pico (before the loop specialization below): the Canvas's
two layers render in ~1.5 ms (~1.9 ms with the verification running). On the
PC: canvas 2 µs, layers demo 32 µs per frame.

**The crash, and the safety net it led to.** An optimization - specializing
the per-layer loop by type and blend mode (kept; pure C++, tested on the
host) and placing it in RAM via `NEOTREE_HOT` (reverted) - crashed core0 at
boot on the tree. USB is serviced by core0, so the Pi couldn't reflash it,
and core1's network server was stuck too: the Pico needed a hand on its
BOOTSEL button. The cause isn't known (the RAM placement is the only
hardware-specific change; stack use was fine at 328 bytes). So that this
can't strand the tree again, `firmware/src/neo_tree_safety.cpp` adds:

- a hardware watchdog (8 s) fed by core0 only while both cores make progress;
- a fault handler that saves the faulting pc/lr/core in the watchdog scratch
  registers, reported by the next boot (event log + status `safety`);
- a crash-loop escape: 3 unplanned resets without 60 s of stable running and
  the Pico reboots into BOOTSEL, where the Pi's `pi_flash.py` can reflash it;
- a `BOOTSEL` protocol command (type 21) to send it there over WiFi.

Tested on the tree: the WiFi BOOTSEL command followed by a Pi reflash,
twice, with no physical access (the first run showed core1 faulting as the
boot ROM took flash away; core1 is now stopped first, and a recorded fault is
only reported after a real crash reset or crash-loop escape). Not yet
exercised with a real crash: the fault reporter and the crash-loop escape.

The core0 stall counters now count only unexplained gaps; gaps in passes
that did deliberate work (rendering a frame, commands, the heartbeat) are
still listed in `loop.recent` with their flags but aren't counted.

RAM placement stays off until it can be retried under this net.

### M3 — done 2026-09-24

- `engine/`: entities (`entity.hpp`) - sphere, slab, shell, capsule and
  wedge shapes with hard/linear/smooth/glow falloff; motion with global
  gravity, wind and swirl (per-entity response), drag, kinematic entities;
  floor/ceiling/outer-envelope bounds with pass/stop/bounce/destroy/respawn/
  wrap; the envelope surface constraint; lifetime with fade in/out. A pool
  of 256 with generation-checked handles; `Engine::spawn` records the
  respawn point. An `entity` layer type draws its entities into a scratch
  buffer (premultiplied, combined by add or max) and then blends like any
  layer. Culling: each entity only tests the LEDs in its height range
  (z-sorted index); unbounded shapes (wedges, tilted slabs) test all.
- The tree envelope (`LedGeometry::envelope_radius`): per height band, the
  radius 85% of its LEDs are inside, from a small histogram. (The outermost
  LED was the first try, and a few stray LEDs put that surface outside
  almost everything.)
- Demos (`demos.hpp`), shared by the tree and the host: layers, wedge
  (lighthouse), **the Pi's three sweeps as slab entities** - linear (wrap),
  gravity (respawn at the top) and launch (v0 = sqrt(2gh), apex at the top,
  verified by a unit test) with the Pi's green backdrop, band size and
  2000 mm/s^2 - plus bounce, snow (150 entities with wind gusts) and orbit
  (comets swirling on the envelope). On the tree they run via the `DEMO`
  protocol command (type 22) in slot 1 over the Canvas, and from the app's
  Debug page; on the host via `--scene`. Stand-in for modes until M5.
- Compositing skips every layer under the topmost opaque full-cover solid
  layer (e.g. a demo's backdrop hides the Canvas: ~2000 fewer evaluations).
- 54 engine unit tests (12 new for entities and demos).

Frame time on the Pico (engine advance + render + packing, 233 positioned
LEDs), after three rounds of tuning:

| Demo | Entities | Evaluations / frame | Frame time |
|---|---|---|---|
| sweeps | 1 | ~1,050 | 1.35 ms |
| bounce / orbit / wedge | 1-6 | ~1,150-1,300 | 1.4-1.5 ms |
| layers | 0 | ~1,500 | 3.2 ms |
| snow | 150 | ~4,200 | 3.85 ms (was 6.7 ms) |

The tuning: specializing the entity loop by shape and falloff with the
entity's fields hoisted into locals (the compiler otherwise reloads them
after every scratch-buffer store - it can't rule out aliasing), skipping
hidden layers, and `-fno-math-errno`. Retrying RAM placement of the hot
loops under the safety net ran fine this time but gained only ~5%, so it's
left off.

**Watch for the full map:** evaluations scale with positioned LEDs. At
1,000 positioned LEDs snow would be ~14k evaluations - roughly 12-14 ms of
the 16.7 ms budget. The fixed ~1.3 ms per frame is several full passes over
all 1,000 LEDs (clear, backdrop, entity composite, master, pack) that could
be fused; that's the next place to look before M4's spark-heavy effects.

### M4 — done 2026-09-24

Built as designed in §6.5 and §7 (`engine/include/neotree/behavior.hpp`),
with these specifics:

- **Groups:** each entity is in at most one of 16 collision groups (the
  design allowed several; one is enough so far and keeps the response lookup
  a single table entry). Collision radius comes from the shape (sphere: size,
  capsule: size + length) unless set.
- **Responses** per slot and pair of groups: ignore, overlap, bounce
  (impulse with mass and restitution, plus separation), stick (shared
  momentum), destroy a / b / both. Detection is a z-sorted sweep with sphere
  tests. Touching pairs are tracked across ticks (up to 128), so collision
  and overlap-begin events fire once per contact, and overlap-end when it
  ends.
- **Events** carry copies of both entities' position, velocity and color
  (they may be gone by the time a rule runs). Event types: collision,
  overlap begin/end, boundary (with which boundary), expired, spawned,
  timer, signal (crosses slots), input (`Engine::input`, for the app),
  count below/above.
- **Rules** (16 per slot): trigger, group filters (pair order doesn't
  matter - roles swap to match), conditions (probability, cooldown, max
  fires, a group-count limit), and up to 4 actions: spawn from a template
  (placed at the event / a / b / fixed / anywhere; velocity from the event
  plus spread; color kept / fixed / from a or b / mixed / random per burst
  / random each), destroy, set color, set velocity, impulse, emitter
  on/off/rate, set gravity / wind, layer color / opacity, and signal.
- **Templates** (8 per slot) and **emitters** (8 per slot: rate, region -
  point, box, band, tree top, tree volume, riding an entity - velocity
  spread, size and lifetime jitter, color).
- **Runaway protection:** events from actions are handled next tick (a
  self-spawning chain grows exactly one generation per tick - tested); a
  per-slot entity quota (default 200); 96 actions per tick; cooldowns and
  fire limits. Hitting any limit is counted (status JSON `engine`, the app's
  Engine card).
- **Events nothing listens to are never queued:** each slot keeps a mask of
  the event types its rules handle. Without it, resting snow raised ~6,000
  boundary events a second for no one.

New demos: fireworks (a launcher emitter; a rule bursts each expiring rocket
into sparks in its color plus white glitter), chain (every collision spawns
another ball - a chain reaction held by a 40-entity quota), mixer (red and
blue balls bounce off their own color, pass through and swap colors with
the other), and snow rebuilt on an emitter (flakes settle and fade). 70
engine unit tests.

**Proof - bounded chain reaction:** `neotree_sim --scene chain --duration 8h`
ran 8 hours of simulated time in 15 s: peak 40 entities (the quota), 189,711
rule fires, 143,782 spawns refused by the quota, no dropped events or
actions. The same run is reproducible to the rule fire.

On the tree (233 positioned LEDs): snow 3.4 ms per frame, fireworks up to
2.7 ms, chain and mixer ~1.4 ms, with no limits hit.

Also in M4:
- **Faster output:** `Engine::render_bytes` does the master stage and
  rounding in one pass straight to 8-bit (the firmware packs bytes), and an
  opaque backdrop is written directly as the starting fill. Sweeps went
  from 1.35 to ~1.1 ms.
- **Stacks:** measuring showed both cores were already past the SDK's 2 KB
  default (core0 2,144 bytes, core1 2,300 at peak) and spilling into memory
  that happened to be unused - possibly behind the unexplained crash in M2.
  Both now have 4 KB (`PICO_STACK_SIZE`), and the status JSON reports each
  core's high-water mark (`safety.stack_used`), painted at boot.

### M5 — done 2026-09-24

- **Modes** (`engine/include/neotree/modes.hpp`): each fills one slot from
  typed parameters (number with range and step, color, choice, toggle) with a
  setup function, and optionally a per-tick hook and a live parameter hook
  (otherwise a parameter change rebuilds the mode in place, keeping its age
  and cycle count). 13 built in: canvas (the Home page's colors), solid,
  gradient, rainbow, layers, lighthouse, sweep, bounce, snow, orbit,
  fireworks, chain, mixer. The M3/M4 demos became modes; `demos.cpp` is
  gone.
- **Director** (`engine/include/neotree/director.hpp`) runs §8-§9 as
  designed: a scene is 8 slot specs (0-3 start in the slots, 4-7 are chain
  targets) with an optional scene duration and policy. Per mode: end on
  duration, cycles or a rule's `end_mode` outcome, optionally drain (emitters
  stop; it waits for entities with a lifetime to finish, with a timeout),
  then loop (with repeats), chain, revert, remove or hold. Cut or fade
  transitions, by slot opacity. `revert_scene` goes back to the base scene
  and leaves an unchanged slot alone, so the Canvas keeps its paint.
- **Presets:** Colors (the base scene), Snow on rainbow, Holiday show
  (fireworks 30 s ⇄ snow 45 s over a gradient), Sweep tour (the three sweeps
  by cycle count), Fireworks finale (12 bursts, then back to base).
- **Protocol** (`neo_tree_protocol.hpp`): DESCRIBE (23, replies `0x83` +
  compact JSON of every mode, parameter and preset - 3.2 KB, inside the 4 KB
  reply frame), SLOT_SET (24), PARAM_SET (25), SLOT_END (26: end / revert /
  remove / restart; slot 0xFF reverts the scene), SLOT_LIFE (27), INPUT (28)
  and PRESET (29). The status JSON gains `scene`: every slot's mode, state,
  age, cycles, parameter values and lifecycle. The old DEMO command runs a
  mode in slot 1. Home page color commands still edit the Canvas; while
  another mode holds slot 0 they are refused and counted (`rejected_edits`),
  not special-cased (§8.3).
- **App:** a Modes tab built entirely from DESCRIBE - scene chips, "Back to
  base", and per slot a mode picker, controls for each parameter (sliders,
  choice chips, switches, color pickers; drags send only the newest value),
  and End / Clear. It polls the scene once a second while showing.
  `mapping/neotree_net.py` has the same commands for scripts.
- 82 engine unit tests (12 new for the director and presets).

**Proof - chained scenes over hours:** `neotree_sim --scene holiday_show
--duration 8h` (rendering all 1.7 million frames) ran in 54 s: fireworks and
snow alternated 313 times each, with no dropped events, failed spawns or
drain timeouts. A 2 h Sweep tour chained 1,058 sweeps;
Fireworks finale reverted to the Canvas after its 12th burst.

On the tree: stacked Snow on rainbow (72 entities) renders in 3.2-4.5 ms per
frame; a fireworks slot with an 8 s lifecycle chained to mixer on time;
reverting brought back the Canvas with its colors.

**Stack depth.** Starting a mode runs deep (director → mode setup → rules),
and core0 reached 3,056 of its 4,096 bytes. Two causes: `Director::tick` had
a 1,144-byte frame from local copies of scene and slot specs (GCC reserves
them on every call), and mode commands were applied inside the command
handler's own large frame. Now the tick passes the specs by reference (72
bytes) and mode commands are queued and applied at the start of the next
frame. Core1 once peaked at 3,792: the status JSON is built in lwIP's
interrupt on top of whatever core1 was doing, and its builder had a 1 KB
frame; its buffers are now static. Peaks after the fixes: core0 1,984,
core1 2,216. `-fstack-usage` on the compile commands in
`build_pico2w/compile_commands.json` finds the big frames.

### M6 — done 2026-09-24

- **Library** (`engine/include/neotree/library.hpp`): the built-in presets
  and shows, plus the family's own - up to 8 presets and 4 shows - a custom
  base scene, and a startup show. The director owns it; "Back to base" and
  every revert use its base scene.
- **The stored form** (§9.3.1, format version 1): scenes name modes and
  parameters by id, not index, so they survive firmware updates - an
  unknown mode leaves its slot empty, an unknown parameter is ignored, a
  missing one takes its default (all tested by renaming ids in stored
  bytes). Every field is range-checked on load; anything malformed leaves
  the built-ins. A completely full library is 8.8 KB.
- **Flash** (`firmware/src/neo_tree_scene_store.cpp`): 4 sectors below the
  WiFi credentials, with a magic number, length and CRC, checked against
  the end of the program image. Changes are written once they've settled
  for a second, erasing only the sectors in use: ~36 ms with both cores
  paused. The status JSON reports it under `library`.
- **Capturing the live scene** (`Director::capture_scene`): what's in each
  slot now, with live parameter changes and lifecycles; the scene's chain
  targets are kept, and a chain target set over the protocol is given a
  free chain-target spec so the saved scene chains the same way.
- **Shows** (`Director::play_show`): each entry's preset for its duration
  (0 = the preset's own, else 5 min), then the next; at the end, round
  again - reshuffled if it shuffles, never the same entry twice in a row -
  or back to the base scene. A show plays a copy, so editing or deleting it
  meanwhile doesn't disturb the run. Editing the scene doesn't stop a show
  (§9.5); its next entry replaces the scene. Stop leaves the scene as it is;
  "Back to base" stops it too. The startup show plays at power-up instead
  of the base scene. Built-in: "Holiday evening" (~22 min a round).
- **The Canvas keeps its colors** while other scenes play: when a Canvas
  leaves the scene its pixels are kept (8 KB), and the next Canvas starts
  from them rather than the boot pattern. Without this a show lost the Home
  page's colors on its first step.
- **Pushes to phones:** a client that sends SUBSCRIBE (36) gets the scene
  (`0x84`) and the library (`0x85`) whenever they change, and once at once.
  The director and library keep revision counters that move on changes, not
  as time passes, so pushes happen on changes only. Core1 sends them from
  its loop at most every 200 ms per change, retrying later if lwIP is busy.
  Clients that don't subscribe - the Python tools - never see them.
- **Protocol:** LIBRARY (30), SCENE_SAVE (31), LIBRARY_DELETE (32),
  SHOW_SET (33), SHOW_PLAY (34), SHOW_BOOT (35), SUBSCRIBE (36).
- **App:** the Modes tab no longer polls - it follows the pushes, counting
  ages and a show's time left on between them. New: a Shows card (what's
  playing and what's next, stop, play, play at power-up, a show editor, copy
  a built-in), saving what's playing as a scene or as the base scene,
  deleting saved scenes, and "When it ends…" per slot (after a time or a
  number of cycles: keep going, start again, change to another mode, back
  to base, clear). A save is confirmed only once the pushed library shows
  it (the tree can still refuse one when it applies it).
- **Fixed on the way:** a REBOOT command counted as a crash (the watchdog
  does the reboot), so three within a minute would have tripped the
  crash-loop escape into BOOTSEL. Planned reboots are now marked first. And
  the status JSON's `slow_frames` counted frames over 2 ms - a threshold
  from M1, when the engine drew nothing - so it counted nearly every frame;
  it now counts frames over one frame at the target rate (16.7 ms).
- 95 engine unit tests (13 new), 25 app unit tests.

**Proofs.** `neotree_sim --scene holiday_evening --duration 7d` - a week of
the show in 116 s: 458 rounds (604,800 s / 1,320 s a round), 2,292 entries,
no dropped events, failed spawns or drain timeouts. On the tree: a saved
scene (with a live parameter change) and a startup show survived reboots;
the show resumed by itself at power-up and kept stepping.

**Proof - the holiday show loops unattended, on the tree:** "Holiday
evening" played for 70 minutes, sampled every minute: three full rounds and
into the fourth, every entry in order and on time, no dropped events or
actions, no failed spawns, no crashes; stack peaks 1,936 / 2,376 bytes of
4,096. Frame times by entry: Colors, Sweep tour and Fireworks finale ~3 ms;
Holiday show 4-10 ms; Snow on rainbow 9.6-11 ms once its snow reaches its
steady ~145 flakes (the M5 figure of 3.2-4.5 ms was taken 6 s in, at 72).

**Watch:** that's ~60% of the 16.7 ms budget with 233 positioned LEDs -
investigated and fixed next ("Snow performance"): now 3.0 ms.

### Snow performance — 2026-09-25

Snow on rainbow took 9.6-11 ms a frame at its steady ~145 flakes - several
times what its arithmetic should cost at 150 MHz. Measured on the tree
with two new tools: a BENCH command (type 37: the same work timed with core1
running and paused, plus a few math functions) and the engine's own profile
(`EngineConfig::profile_clock`, the Cortex-M33 cycle counter: cycles per
tick and per frame by part - director, events, emitters, entity step,
collisions; composite, entity drawing, master).

**The main cause wasn't snow: core1 halved core0's speed.** Everything on
core0 - rendering, ticks, even a bare `sqrtf` loop - ran 2x slower while
core1 ran. Core1's main loop spun flat out polling WiFi, the network server
and USB serial, pulling code through the 16 KB flash cache both cores share
and evicting core0's. WiFi and lwIP run from interrupts, not that loop, so it
now waits 500 us per pass in a tight timer loop that stays in the cache:
core0 got back to within ~10% of its speed with core1 paused, for at most
0.5 ms more command latency. This sped up every scene.

Then, with the profile:

| | cycles | fix |
|---|---|---|
| final pass (brightness, to bytes) | 84 per LED, every scene | `std::clamp` / `std::max` compile to compare-and-branch on the M33 (an FPU flag transfer and often a taken branch each); `std::fmin` / `fmax` are single VMINNM / VMAXNM. Branch-free `clamp01` / `min_f` / `max_f` in all per-LED loops: 44 per LED |
| rainbow field | ~320 per LED | three `fmodf` calls (~85 cycles each) per LED in `hsv`; one exact conditional subtraction instead |
| field and entity layers | all 1,000 LEDs | only positioned LEDs can be lit: loop over those (233 today) |
| entity step | +expf +fmodf per entity per tick | a short series for the drag factor; the spin angle wrapped by an exact subtraction, and not at all when it doesn't spin |
| entity draw | every LED in a height band | squared-distance reject before the square root; round shapes use new band-and-angle culling (`LedGeometry::near`) |

Every change keeps the output **byte-identical**: `neotree_sim --hash`
checksums every rendered frame, and 14 scenes (all entity demos, presets,
fields, pixel layers) matched the old engine over 1-2 minutes each. The angle
wrap and the hsv subtraction were written to give fmod's exact bits
(Sterbenz). A test checks `near` yields every LED within reach exactly once
over 3,000 random queries.

Live frame times on the tree:

| Scene | before | after |
|---|---|---|
| Snow on rainbow (~148 flakes) | 9.6-11 ms | 3.0 ms |
| Holiday show | 4-10 ms | 1.7 ms |
| Colors | ~2 ms | 1.05 ms |
| Sweep tour | ~3 ms | 0.84 ms |

What's left in snow (per frame): drawing ~1.2 ms - ~1,000 cycles per flake,
almost all fixed per-flake work (fades, culling set-up with atan2f, the
binary searches), since each flake only tests ~5 LEDs now; stepping ~0.7 ms
(~350 cycles per flake per tick); the rest compositing. With all 1,000 LEDs
positioned (the simulator), culling cuts the LEDs snow tests from 11,604 to
3,884 a frame; snow should then take ~4.5 ms (27% of the budget), against
the 12-14 ms projected before.

**Found on the way:** code placement in flash matters. Running the drawing
loops from RAM (`NEOTREE_HOT_IN_RAM`) didn't speed them up, but it moved the
rest of the code in flash and made the entity step 65% slower - conflict
misses in the 2-way flash cache, depending on which functions share cache
sets. Same effect as the build-dependent core0 stalls (above). Left off;
if frame times jump after an unrelated change, suspect layout first.

### M7 — done 2026-09-25

Decided with Dan: aim the brush **both** by touch on the app's 3D view and
by pointing the phone at the tree; strokes leave **fading trails** (fade
adjustable; "keep" paints the Colors canvas instead); a ball is **flicked by
a swipe** on the 3D view.

- **Direct control** (`engine/include/neotree/direct.hpp`): a mode offers it
  with `ModeDef::direct` (template 0 a ball, 1 a brush) and takes strokes
  through `ModeDef::stroke`. Entities carry their owner (1-4: network
  connections, 5: USB serial) and the owner's id. A phone has at most 12
  balls (the oldest goes); the same id replaces. A brush is kinematic, moved
  by samples, with its velocity measured sample to sample (from the last
  sample, not where it has glided since - measuring from an overshoot turned
  it around and batted balls backwards); between samples it glides for up to
  50 ms, then stops; without samples for its lease (1 s) it fades out. While
  hovering it glows dimly (the phone's aim cursor); pen down, fully.
- **The "play" mode** (mode 13): a trail pixel layer and an entity layer
  over whatever is below. Balls bounce off each other, the tree, and brushes.
  Strokes are dabs every 0.35 of the brush radius along each segment;
  a dab's distance is measured **on the tree's surface** - each LED pushed
  out along its radius to the envelope - so a stroke lights every LED under
  it however deep inside the tree, as a viewer sees it (measuring in 3D lit
  only the LEDs near the surface: a patchy spiral). Trails fade linearly
  over `fade` seconds; `fade` 0 paints the Colors canvas's paint layer.
  Params: fade, ball gravity (x quarter real gravity), ball bounce.
- **Protocol:** ENTITY_SPAWN (38), ENTITY_KILL (39), BRUSH (40); the UDP
  stream on port 7778 (`['N'][1][token][seq][BRUSH]`, stale sequence numbers
  and unknown tokens dropped and counted). HELLO now carries the stream
  token. When a connection ends the server forgets its pending stream samples
  and queues an ENTITY_KILL for all its entities, in order after its own
  commands. Status JSON: `engine.direct_entities`, `net.stream_rx / old /
  bad`.
- **App:** a Play tab. Paint: drag on the 3D view (touch ray-marched to the
  tree's envelope, `render/TreeSurface.kt`). Flick: a swipe throws a ball
  from where it started, at the swipe's speed in the view plane plus a push
  into the tree. Aim: the rotation sensor's pointing direction (the phone's
  top edge), calibrated by pointing at the tree's centre and tapping, mapped
  onto the tree's front from a standing distance and side; hold a button to
  paint. Brush color and size, trail fade / keep, clear trails, clear my
  balls. Opening the tab puts the play mode in the top free slot.
- `neotree_sim --scene play_demo` / `neotree_view`: a scripted spiral and
  six balls, as a phone would.
- 101 engine tests (5 new), 31 app tests (6 new).

**On the tree:** a UDP stroke at 60 Hz arrived whole (118 of 118), stale and
wrong-token datagrams were dropped, the brush left a second after its
samples stopped, and closing the connection removed everything it owned;
1.6 ms frames with balls and a brush. **The proof - flicking a ball from the
phone - needs a person with the phone** (the Pi's camera doesn't see the
tree); the app is installed.

**Fixed after trying it (2026-09-25):** a fading entity - the brush after
it lifts, the dim hover cursor, balls at the end of their life, and likewise
snowflakes and sparks - darkened instead of turning see-through: fades and
brightness scaled its color but not its coverage, so over a colored scene it
dimmed toward black and then the scene snapped back when it went. Fades and
brightness below 1 now scale coverage (brightness above 1 still brightens);
the trails, a pixel layer fading by alpha, were already smooth.

**Ball options (2026-09-25, after trying it):** the play mode gained
look (solid / glow / bubble - a shell, which now collides at its outer
radius), what happens when balls meet (bounce / pass through / burst into
sparks in both colors / mix to the color between them - burst and mix are
prebuilt rules switched on and off, so changing it keeps the balls and
trails), comet tails (each ball paints its path; dabs are now centred on the
surface too, so a tail shows for a ball deep inside the tree), air drag and
ball life - all applied live to balls in flight. The phone sets its own ball
size, throw strength and balls per flick. Modes may have 8 parameters (was
6). On the tree: a burst left 16 sparks; 12 balls with tails, 2.5 ms frames.

The modes description now leaves out fields at their defaults (min 0, max 1,
step 0, a toggle's false): 3,762 bytes with 8 play parameters. DESCRIBE
replies get a 6 KB frame (`net_reply_json_max`).

**Fixed:** on the Play tab, one finger could get stuck turning the view
instead of flicking. When the scene was replaced (a scene picked, "Back to
base", a show's next step) Play went with it, the tab didn't put it back,
and the gestures quietly fell back to one-finger turning. The tab now puts
Play back whenever it's missing, and one finger never turns the view in
Paint or Flick.

### M8 — done 2026-09-25 (the proof awaits Dan: an effect built in the app)

Decided with Dan: the editor shows the engine's **building blocks** in plain
words; edits show **live on the tree**; a new effect starts **blank or as a
copy of a built-in**; **rules** are in. The plan is §12.1.

- **Effects** (`engine/include/neotree/effect.hpp`, `src/effect.cpp`): an
  `Effect` is layers, things (entity templates), sources (emitters), meets,
  rules with their actions, starts, a quota and optional forces. One schema
  (8 sections, 118 fields, each with a plain label, a type, a range and when
  it's shown) drives everything: get / set by field number, the app's
  controls, the JSON, the stored form. `apply_effect` builds one in a slot;
  `capture_effect` turns what a mode's setup built into one (pixel layers
  dropped; live entities become "start with" counts, per template - entities
  now remember theirs, `Entity::tmpl`). What's code rather than data doesn't
  copy (snow's gusts, orbit's steering). Copies of field modes (solid,
  gradient, rainbow, lighthouse) draw byte-identically to the mode.
- **Live edits** (`effect_apply_field`): a thing's change reaches the
  template *and everything made from it*; sources and rules are replaced in
  place keeping their timers and counts; meets are rebuilt; forces and quota
  set. What can't change in place - what it starts with, a layer turning to
  or from things, a thing changing layer - sets the draft up again, as does
  adding or removing an item.
- **Effects are modes**: `fx.draft` (mode 48, the one being edited) and the
  library's saved effects at fixed positions (`fx:<name>`, modes 49-54), so
  an effect's index stays put while others come and go. They have no
  parameters (the editor is their control). Scenes store them by id; at
  boot the effects load before the scenes that name them.
- **Stored form**: per item, only the fields that are shown and differ from
  a new item's, each with its number and a type tag - so fields added later
  default and unknown ones are skipped, and aliases (a wedge's width is its
  size) stay single. Copies of the built-ins store in 67-369 bytes; up to 2 KB
  each. The library holds them encoded (6 x 2 KB) and decodes one into a
  single scratch `Effect` (6.4 KB) when its mode starts. Flash: a second
  4-sector region below the library's (`NTFX`); each region is written only
  when its part changed (`Library::scenes_revision`).
- **Director**: `edit_effect` (new / copy / open, run in a slot and nowhere
  else), `edit_field`, `edit_item`, `save_draft`; the scene JSON has
  `"fx":{"n","rev","slot"}`. Mode ids in the scene JSON are now escaped
  (they hold names).
- **Protocol**: FX_SCHEMA 41 (answered on core1: static), FX_EDIT 42, FX_SET
  43, FX_ITEM 44, FX_GET 45 and FX_SAVE 46; LIBRARY_DELETE 3 = an effect.
  FX_GET is a deferred reply: core0 notes which sections each client wants
  and builds one a frame into a mailbox, which core1 sends (`[0x87][JSON]`,
  after the ACK). Replies: FX_SCHEMA `[0x86]`, FX `[0x87]`.
- **App**: an Effects card on the Modes tab (new - blank or a copy of any
  mode; play / edit / delete saved ones; continue the last one), and a
  full-page editor: Backgrounds, Things, Sources, When things meet, Rules
  (each with its "Then" actions), Start with, Settings. Every control comes
  from the tree's schema (only the fields that apply show); numbers can be
  typed; slider drags send only the newest value, and once edits pause the
  touched sections are read back. Effects and the draft join the mode
  catalog, so slots show them and saved effects can be picked for any slot.
  Effects play and are edited in slot 2, over the Colors canvas.
- 113 engine tests (9 new), 36 app tests (5 new); the built-in scenes render
  byte-identically to before.

**On the tree:** built from nothing over the protocol (no source; a timer
rule popping 6 random-colored balls a second, falling and bouncing): runs at
1.2 ms frames; 20 live size edits in 82 ms; saved, it plays as `fx:Popcorn`,
survives a reboot (effects region loaded, 146 bytes) and deletes. Copies of
snow, fireworks, chain and orbit run at 1.0-1.8 ms frames. Stack peaks
2,176 / 1,896 bytes. RAM: bss 450 KB of 520 KB (+36 KB). **The proof - a
new effect built entirely in the app - needs Dan with the phone**; the app is
installed.

### The schedule — done 2026-09-25

Decided with Dan: the basic timer is lights on/off like a plug-in
Christmas light timer, by day of the week; separately, events at set
moments (a sequence at a minute to midnight on New Year's Eve). Switching the
lights by hand lasts until the timer's **next change**; an event runs for a
set time and then goes **back to what was playing before**; no countdown
mode for now.

- **Engine** (`engine/include/neotree/schedule.hpp`): up to 8 on/off timers
  (on and off times, days of the week; an off at or before the on is the next
  day) and 12 events (once on a date, every year, or on days of the week; a
  time to the second; a scene, show or mode by name; a length, 0 = it stays).
  Stored with the library (its stored form is now version 2; version 1 still
  loads).
- **Director::run_schedule** runs from the wall clock (the firmware's clock,
  every frame):
  - The timer sets the lights when what it says changes, when the schedule
    is edited, and when the clock is first known. So after a power cut the
    lights come up as the schedule says.
  - Events fire as their local moment passes (a DST gap fires at the jump).
    A clock that jumps more than 5 s skips what it jumped over.
  - An event notes the scene or show and the lights, turns the lights on,
    and after its length stops and restores them. The lights then go to
    what the timer says now.
  - The lights are the Director's (`set_lights`; TREE_OUTPUT goes through
    it). The scene JSON has `lights`, `timer` (1 / 0 / -1 none / -2 no clock
    yet) and the running `event` with its time left.
- **Protocol:** SCHEDULE_TIMER 49, SCHEDULE_EVENT 50, SCHEDULE_DELETE 51,
  SCHEDULE_RUN 52 (try an event now / stop it) and SCHEDULE 53. The SCHEDULE
  frame `[0x88]` also follows every LIBRARY frame, so it's pushed with it.
- **App:** a Timer card on Home (what the timer says and until when, "by
  hand", the running event with Stop) and a Schedule page: on/off times with
  time pickers and day chips, and events with date, time to the second, what
  to play, length, "Try now". The Home lights switch follows the tree.
- 124 engine tests (6 new: the timer's windows, New Year's Eve, a DST gap, a
  jumping clock, storage), 44 app tests.

**On the tree** (against its real clock):
- A timer set to switch on 15 s later turned the lights off at once, then
  on and off on the second.
- The lights, turned on by hand, stayed on.
- An event started a show on its second with the lights on. After its 20 s
  the tree went back to "Snow on rainbow", with the lights off, as the timer
  said.
- Try-now and stop worked.
- The schedule survived a reboot, and at power-up the lights were as the
  schedule said.

## 16. Memory estimate

| Item | Size |
|---|---|
| LED geometry (xyz, cylindrical, normalized, z-sort index) | ~40 KB |
| Entity pool (256 × ~128 B) | ~32 KB |
| Working framebuffer (float RGB) | 12 KB |
| Persistence buffers and transition snapshots (up to ~6 × 12 KB) | ~72 KB |
| Rules, templates, emitters, layers, slots | < 16 KB |
| **Total** | **~170 KB of 520 KB** (to be checked against current usage in M1) |

**LED positions from the tree (2026-12-06):** the app no longer bakes
`sim/data/tree_positions.csv` into the APK.
- **Protocol:** POSITIONS 54 `[u16 first LED]` → `[0x89][u32 fingerprint][u16
  total][u16 first][u16 count]` then `count × [i16 x][i16 y][i16 z][u8 source]`
  (mm, LE; source 0 none / 1 mapped / 2 synthetic). Answered on core1 from the
  engine's own geometry (`engine_host_positions`), up to 500 LEDs a page.
  All 1000 come in two pages, ~36 ms over WiFi, within 0.5 mm of the header.
- **Fingerprint:** CRC-32 (IEEE, = zlib.crc32) of `[u16 total]` plus every
  LED's 7 bytes exactly as sent, recomputed whenever the geometry is rebuilt
  (boot, CONFIG_RELOAD, RESET_POS_CONFIG_TO_DEFAULT). HELLO carries it (now
  11 bytes), and a client that SUBSCRIBEs with bit 2 gets
  POSITIONS_CHANGED `[0x8A][u32 fingerprint]` when it changes. A rebuild
  from the same data gives the same fingerprint and no push (checked
  2026-12-06 with CONFIG_RELOAD: `a5e1719f` before and after).
- **App:** keeps a copy in the app's files as a tree_positions.csv-format
  file plus its fingerprint (prefs `positions_crc`), shown while not
  connected. It fetches (`TreeConnection.fetchPositions`,
  `PositionsAssembler`) only when the tree's fingerprint differs from the
  kept one: on connecting after a reflash with a new map, or on a
  POSITIONS_CHANGED push while connected. Pages with different fingerprints
  mean the positions changed mid-fetch: it starts again. Firmware without
  fingerprints (10-byte HELLO) is fetched from once per connect; firmware
  without POSITIONS (UNKNOWN_TYPE) keeps the copy; with none, the Renderer
  and Play pages say why. `neotree_net.positions()` does the same from
  Python and checks the pages agree.

**Live LED colors in the app (2026-12-06):** the Renderer page shows what the
tree's LEDs are actually doing.
- **Protocol:** FRAMES 55 `[fps]` (0 stops, capped at 30) → FRAME pushes
  `[0x8B][u32 frame number][u8 flags: bit 0 lights on][u16 count]` then
  `count × [r][g][b]`: the bytes sent to the LEDs (after brightness and gamma).
  One connection streams at a time; a new FRAMES takes it over.
- **Firmware:** no copy of the frame (RAM is tight, see below). core1 reads
  the engine's `frame` directly under a seqlock (`frames_seq`, odd while core0
  renders); a torn or mid-render read is just retried 2 ms later. Frames are
  never queued: one is held back while the client's replies are backlogged or
  two are unacknowledged, and the next attempt sends whatever is newest.
  `net.frames_sent` / `net.frames_held` in the status report.
- **Measured from the Pi at 20 fps:** 17.6 fps delivered (the in-flight
  limit), LED output unchanged (~60 fps, no underflows, no new loop stalls),
  lwIP heap peak 9.8 KB of 16 KB. A second client asking takes the stream over
  after at most one more frame to the first.
- **App:** `TreeFrameSource` asks for 20 fps while the Renderer page is
  collecting (lifecycle STARTED, so not in the background; 2 s grace for
  rotations), again after reconnects, and sends FRAMES 0 when it stops. The
  LED bytes are linear light, so they're drawn through an sRGB table
  (`DisplayGamma`); raw, dim LEDs look far too dark on a screen.
- **RAM at boot:** the C heap (RAM after .bss, ~24 KB) must keep room for
  libstdc++'s emergency exception pool, allocated at startup; with 9 or 17 KB
  free, `malloc` panicked before USB came up and the safety net parked the
  board in BOOTSEL. Check `__bss_end__` in `build_pico2w/neo_tree.elf.map`
  (heap = 0x20080000 minus it) before adding static buffers.
