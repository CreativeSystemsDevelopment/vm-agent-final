# VM Agent UI Design Spec: Obsidian Stage

Date: 2026-03-15
Project: `vm-agent_final`
Status: Draft approved in conversation, written for review

## Summary

VM Agent should move away from the current panel-based operator console and toward a quieter, more authored web-app shell: almost fully black, typographic first, and emotionally dramatic without becoming busy. The app should feel like a single stage rather than a dashboard.

The chosen direction is `Obsidian Stage`.

Core idea:

- Chat remains permanently visible and acts as the center of gravity.
- Utility does not sit on screen as obvious chrome; it becomes legible only on intent or system activity.
- Motion should feel like a whisper turned into movement: surfaces emerge, deepen, and clarify rather than slide with force.
- The terminal becomes an event-surface revealed from within chat when the agent acts, then recedes cleanly.
- Every future section should be custom-made, but it should still inherit the same visual physics.

This is a web-app redesign only. No landing page, hero section, or marketing surface is in scope.

## Goals

- Replace the current “dark dashboard” feel with a more severe, custom-authored interface.
- Preserve the existing working app behavior while changing the visual grammar and interaction language.
- Create a scalable design system for future sections without relying on generic reusable component patterns.
- Keep the UI dramatic at first glance, calm over time, and clear under real use.

## Non-Goals

- Rewriting backend behavior or WebSocket protocols.
- Introducing a design-system library or component framework.
- Building a hero screen, onboarding sequence, or marketing site.
- Adding ornamental animation that does not serve atmosphere or orientation.

## Design Pillars

### 1. Single Black Stage

The app should read as one field of black with local deepening, not multiple framed regions fighting for attention.

### 2. Typography Before Containers

Controls should be built from words, spacing, light, and alignment first. Surfaces and boundaries should appear only where operationally necessary.

### 3. Latent Utility

Sessions, model selection, memory signal, settings, and secondary controls should remain nearly invisible at rest, clarifying only through intent or activity.

### 4. Whisper Motion

Motion should feel like emergence rather than travel. Interfaces should resolve into view, deepen, or sharpen. They should not bounce, snap, or announce themselves loudly.

### 5. Custom-Made Controls

No control should feel like a stock tab, dropdown, pill, or button with a theme applied on top. Each visible control should be shaped around the behavior it performs.

## Approaches Considered

### Option A: Obsidian Stage

Single black field, latent controls, atmospheric motion, terminal as revealed action layer.

Reason chosen:

- Best match for the user’s black/white, ultra-minimal taste.
- Most compatible with future custom-made sections.
- Preserves enough structure to keep the app usable as it grows.

### Option B: Spectral Console

More visible micro-instrumentation and persistent system feedback.

Why not chosen:

- Slightly too “dashboard” for the desired restraint.

### Option C: Void Typography

Almost entirely typographic separation with minimal surface treatment.

Why not chosen:

- Very beautiful, but riskier for long-term usability as more app capabilities are added.

## Product Architecture

The UI should be treated as a small state machine rather than a static layout.

Primary state groups:

- `resting`: chat visible, utility latent
- `intent`: nearby controls clarifying on hover, focus, keyboard summon, or direct interaction
- `active-chat`: response streaming, input and timeline engaged
- `agent-action`: terminal reveal active
- `memory-signal`: APCMS activity present
- `settings-override`: settings layer open
- `error-local`: affected region changes state without collapsing the whole illusion

These states should drive presentation through root-level state classes or `data-*` attributes rather than hardcoded per-element overrides.

Suggested root state hooks:

- `body[data-ui-state="resting"]`
- `body[data-terminal-state="open|closed"]`
- `body[data-memory-state="idle|reading|writing|error"]`
- `body[data-settings-state="open|closed"]`

This will make future sections easier to add without rewriting visual rules from scratch.

## Shell And Layout

### Overall Shell

The current structure in [`index.html`](/home/eshan/vm-agent_final/static/index.html) should remain behaviorally intact, but its composition should change.

The app should feel like one stage with three hidden strata:

- primary stratum: chat timeline and input
- secondary stratum: latent utility at the perimeter
- event stratum: terminal reveal and modal override states

### Chat

Chat is always visible. It is the anchor and should never disappear behind a “mode switch.”

The conversation area should feel suspended in space rather than boxed into cards. The existing turn structure can remain, but visual separation should move away from obvious rectangular containers and toward:

- spacing
- alignment
- tone shifts in black
- fine internal dividers
- typographic hierarchy

### Utility Controls

The following controls remain in the app but should be visually reframed:

- sessions
- model selection
- memory state
- settings
- reset
- terminal summon/state

At rest, they should feel almost absent. On intent, they should emerge through subtle white glow, higher contrast, slightly sharper text edges, and minimal pulse. They should not depend on heavy background fills or standard chip/pill treatment.

### Terminal

The terminal should no longer live as a permanent neighboring panel.

Instead:

- it emerges from within the chat region
- it extends along the full relevant chat width
- it appears when the agent begins a command or when the user explicitly opens it
- it withdraws when action ends, or remains lightly docked only if explicitly pinned in a future iteration

The reveal should feel like the conversation surface opening rather than a separate panel sliding in.

## Motion System

### Motion Principle

Motion should feel like a whisper turned into movement.

This means:

- low distance
- low contrast
- low force
- high precision

The app should feel alive without feeling animated.

### Idle Motion

Idle motion is allowed, but only if it remains environmental:

- faint drift in the light field
- near-imperceptible reflective distortion under select key text
- slow atmospheric changes in black depth

Idle motion must never look like a loader or like decorative floating UI.

### Interaction Motion

Interactive motion should clarify rather than travel.

Examples:

- text-controls sharpen and glow slightly on intent
- press states feel like compression of light, not button depression
- hidden controls resolve into legibility instead of popping in
- terminal reveal deepens and emerges into focus

### System Motion

System activity can carry slightly stronger motion, but only locally:

- terminal reveal for command execution
- current-like movement through memory labels when APCMS is active
- slight state deepening during agent response streaming

### Motion Rules

- Prefer `transform`, `opacity`, `filter`, and masked light over layout movement.
- Avoid width/height animation where possible.
- Use short transitions for interaction: roughly 150ms to 300ms.
- Use slightly longer entry timing for terminal emergence only when it adds atmosphere.
- Exit transitions should be faster than entry transitions.
- No bounce, no theatrical springiness, no infinite decorative loops.
- Respect `prefers-reduced-motion` from the first implementation pass.

## Typography

The visual identity should be carried primarily by typography.

### Type Roles

Use two typographic voices:

- primary voice: thin, elegant sans for headings, controls, labels, and chat structure
- secondary voice: restrained mono for system traces, timestamps, model identity, and machine context

### Desired Feeling

The primary type should feel:

- thin
- quiet
- slightly elongated
- elegant
- confident without aggression

The mono voice should feel:

- precise
- subordinate
- infrastructural

### Guidance

- Avoid normal-weight UI text as the default mood.
- Avoid fonts that immediately read as “template SaaS.”
- Use spacing, tracking, and scale intentionally so text feels suspended rather than packed.
- Let clickable text express itself with glow, pulse, or sharpening instead of boxed button styling.

Exact font selection should be finalized during implementation using a small shortlist and live comparison, but the criteria above are fixed.

## Component Language

The app should not be built from reusable stock-looking primitives.

Each control should be custom-made for the behavior it performs.

### Chat Turns

Current turn-grouping behavior is good and should remain, but the visuals should be reduced. The existing turn assembly in [`app.js`](/home/eshan/vm-agent_final/static/app.js) can continue to group:

- user text
- agent response
- model identity
- state
- APCMS context

But the presentation should feel less like a card stack and more like typographic strata within a single field.

### Model Selection

The model selector should stop looking like a standard form control. It should feel like selecting an operating mode or voice. Consider a bespoke textual selector, reveal list, or inline mode line rather than a visible boxed dropdown.

### Memory Feedback

The memory signal should not blink like an indicator light. It should read like a current moving through a typographic anchor or hairline.

### Tabs / Navigation

The current `Chat / Terminal / Memory` tab treatment should be replaced with text-led navigation or revealed mode labels that feel authored to the app, not pill buttons.

### Settings

Settings may still use a stronger surfaced state because they are an override layer, but they should inherit the same black-field language and emergence motion.

## State Behavior

Each capability should be treated as a presence state rather than a widget.

Examples:

- sessions: archive presence
- model selector: mode presence
- memory: signal presence
- terminal: action presence
- settings: override presence

This makes future sections easier to add because they can adopt the same behavioral grammar instead of copying an existing component.

## UI State And Event Flow

The current frontend already receives enough runtime information to drive the redesign without inventing new backend contracts.

The key presentation flow should be:

1. user sends a message
2. chat timeline stays primary and enters active state
3. agent streaming updates local chat state
4. command/tool activity triggers terminal emergence within the chat region
5. APCMS activity updates only the local memory signal presence
6. completion returns the interface to resting or near-resting state

This should be implemented by translating existing WebSocket and UI events in [`app.js`](/home/eshan/vm-agent_final/static/app.js) into a smaller set of explicit presentation states instead of layering more one-off classes on individual elements.

## Future Scalability Rules

When adding new sections later, follow these rules:

- New surfaces should emerge from the stage rather than appear as unrelated boxes.
- New controls should first be designed as behaviors, then reduced visually until only intent remains.
- Future features should activate locally instead of increasing global UI noise.
- Reuse visual physics, not component shapes.

Possible future sections that should still fit this system:

- file browser
- deployment view
- memory inspector
- trace timeline
- task lane

## Technical Design Boundaries

This redesign should be implemented in layers, not as a full rewrite.

### Phase 1: Shell

Update the structure and primary composition in:

- [`index.html`](/home/eshan/vm-agent_final/static/index.html)
- [`styles.css`](/home/eshan/vm-agent_final/static/styles.css)

### Phase 2: State Hooks

Refactor visual state wiring in [`app.js`](/home/eshan/vm-agent_final/static/app.js) so presentation is driven by higher-level UI states rather than individual ad hoc class toggles.

### Phase 3: Terminal Emergence

Rework terminal behavior so it becomes an inline revealed layer rather than a permanent adjacent panel.

### Phase 4: Latent Utility

Reduce or restage sessions, model selection, memory signal, and settings triggers so they feel hidden at rest and revealed on intent.

### Phase 5: Atmospheric Motion

Add whisper-motion, reflective effects, and subtle glow logic only after the shell is structurally right.

## Error Handling

Errors should remain clear but composed.

Guidance:

- Do not default to loud red blocks for every issue.
- Prefer local interruption of the affected surface.
- Use sharper text states, local contrast changes, or restrained warning treatments first.
- Reserve strong error surfaces for genuinely blocking or security-relevant failures.

The illusion of the black stage should not collapse every time an operational issue appears.

## Accessibility

Minimal does not mean hidden from assistive use.

Requirements:

- Maintain visible focus states even if subtle.
- Ensure latent controls become discoverable with keyboard navigation, not only hover.
- Keep text contrast compliant against black surfaces.
- Do not rely on glow alone to communicate state.
- Respect `prefers-reduced-motion`.
- Preserve semantic control behavior even when controls are custom-built.

## Testing

Testing should focus on the parts this design style makes easy to get wrong.

### Visual / Interaction

- Chat remains dominant and permanently visible.
- Hidden controls are still discoverable.
- Terminal reveal feels local, quiet, and intentional.
- Memory activity feels integrated, not flashy.
- Clickable text is legible and identifiable without button chrome.

### Accessibility

- Keyboard navigation exposes all latent controls.
- Focus order remains logical.
- Contrast remains acceptable in the black/white palette.
- Reduced-motion mode removes environmental effects without breaking clarity.

### Responsive / Layout

- No horizontal scroll on narrow widths.
- Chat remains the visual anchor on smaller screens.
- Terminal reveal remains legible when space tightens.
- Control reveal behavior still works on touch devices where hover does not exist.

## Implementation Notes For The Current Codebase

Current files already provide a workable behavioral foundation:

- [`index.html`](/home/eshan/vm-agent_final/static/index.html) contains the existing shell and settings structure.
- [`styles.css`](/home/eshan/vm-agent_final/static/styles.css) contains the current midnight-gallery theme and most component styling.
- [`app.js`](/home/eshan/vm-agent_final/static/app.js) already centralizes many of the UI state changes needed for this redesign.

This means the redesign should focus first on:

- reducing visible chrome
- replacing component styling
- rethinking state presentation
- changing terminal composition

It should not begin by dismantling working chat behavior.

## Decision Record

Approved by user in conversation:

- no hero section
- web app only
- chat always visible
- controls mostly invisible at rest
- black/white palette only
- clickable text expressed with glow or glow/pulse
- thin, elegant text with subtle power
- terminal should emerge inline with chat rather than remain permanently adjacent
- motion should feel like “a whisper turned into movement”
- custom-made controls are preferred over generic reusable component shapes

## Open Questions For Implementation

- Which exact font pair best captures the desired thin elegance without harming legibility?
- Should sessions remain partially visible at the edge, or fully hidden behind an intentional reveal state?
- Should the terminal auto-close after command completion, or remain open briefly for context before receding?
- How much reflective text treatment is sustainable in long chat histories without becoming visually repetitive?

## Recommendation

Proceed with a design-led implementation plan that preserves existing functionality while re-architecting the shell, state presentation, and terminal reveal around the `Obsidian Stage` system.
