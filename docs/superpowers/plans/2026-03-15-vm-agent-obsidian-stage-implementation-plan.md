# VM Agent Obsidian Stage Implementation Plan

Date: 2026-03-15
Project: `vm-agent_final`
Source spec: [`2026-03-15-vm-agent-obsidian-stage-design.md`](/home/eshan/vm-agent_final/docs/superpowers/specs/2026-03-15-vm-agent-obsidian-stage-design.md)
Status: Ready for execution

## Summary

This plan translates the approved `Obsidian Stage` design into an implementation sequence for the current VM Agent web app.

The plan preserves the working chat, model, memory, settings, and terminal behavior while re-architecting the presentation around:

- a single black chat-first stage
- latent utility instead of persistent chrome
- typographic custom-made controls
- an inline terminal reveal
- whisper-motion and black/white atmospheric feedback

This is a frontend-only plan unless a task explicitly calls out a backend dependency.

## Constraints

- Do not introduce a generic component library.
- Do not add a hero, landing page, or marketing shell.
- Do not rework backend WebSocket contracts unless a frontend requirement truly cannot be met otherwise.
- Preserve working auth, chat, terminal, settings, and APCMS behavior while changing presentation.
- Favor custom-built controls over standard-looking tabs, pills, and dropdowns.
- Keep chat visible at all times.

## Execution Order

Tasks should be executed sequentially. Each task changes the visual grammar enough that later tasks depend on the earlier structure being in place.

## Task 1: Establish Obsidian Stage Foundations

### Goal

Create the design-token and UI-state foundation needed to support the redesign without immediately rewriting every visual surface.

### Context

The current frontend already centralizes most behavior in:

- [`index.html`](/home/eshan/vm-agent_final/static/index.html)
- [`styles.css`](/home/eshan/vm-agent_final/static/styles.css)
- [`app.js`](/home/eshan/vm-agent_final/static/app.js)

Before changing major composition, the code needs a cleaner presentation-state model so later tasks do not pile more ad hoc classes onto the existing implementation.

### Requirements

- Introduce explicit root-level UI state hooks for resting, agent-action, memory state, settings state, and any other core presentation mode required by the spec.
- Define a new monochrome token system in CSS for:
  - black depth
  - white text roles
  - glow intensity
  - line/hairline opacity
  - reveal opacity
  - motion timing and easing
- Preserve semantic HTML and accessible interaction behavior while changing presentation.
- Keep all current app features functional during the transition.

### Primary Files

- [`styles.css`](/home/eshan/vm-agent_final/static/styles.css)
- [`app.js`](/home/eshan/vm-agent_final/static/app.js)
- [`index.html`](/home/eshan/vm-agent_final/static/index.html)

### Done When

- The app has a new root-state architecture that later tasks can build on.
- The CSS token layer reflects the approved black/white design language.
- No user-facing behavior is broken.

## Task 2: Recompose the App Shell Into a Single Black Stage

### Goal

Replace the current dashboard-like composition with a chat-first shell where surrounding utility becomes latent instead of visually persistent.

### Context

The approved design direction removes obvious panelization and treats the whole UI as one stage with local deepening rather than multiple equal-weight regions.

### Requirements

- Keep chat permanently visible and central.
- Remove the feeling of a visible multi-panel dashboard.
- Restage sessions, model state, memory signal, settings, reset, and mode controls so they read as perimeter utility rather than toolbar controls.
- Ensure controls are nearly invisible at rest but become legible on intent.
- Do not rely on heavy filled pills, obvious cards, or standard dropdown styling.
- Preserve responsive behavior and avoid horizontal overflow.

### Primary Files

- [`index.html`](/home/eshan/vm-agent_final/static/index.html)
- [`styles.css`](/home/eshan/vm-agent_final/static/styles.css)

### Done When

- The screen reads as one black field with chat as the anchor.
- Utility feels hidden-but-available instead of always shouting for attention.
- The shell can support future sections without reverting to generic dashboard layout patterns.

## Task 3: Rebuild Chat Turns And Utility Controls As Custom Typographic Components

### Goal

Convert the visible UI language from stock controls and container-heavy presentation into custom-made typographic components.

### Context

The user explicitly wants controls designed around behavior rather than behavior squeezed into reusable component shapes.

### Requirements

- Rework turn presentation so it feels less like stacked cards and more like typographic strata within the stage.
- Keep the existing turn-grouped behavior for user message, agent response, model, state, and APCMS context.
- Replace visible tab, button, dropdown, and indicator styling with custom treatments that still preserve semantics and usability.
- Make clickable text identifiable through glow, sharpening, pulse, or comparable light-based cues.
- Keep the model selector usable while removing its stock form-control appearance.
- Restage the memory signal so it feels like energy or current in the interface rather than a blinking lamp.

### Primary Files

- [`styles.css`](/home/eshan/vm-agent_final/static/styles.css)
- [`app.js`](/home/eshan/vm-agent_final/static/app.js)
- [`index.html`](/home/eshan/vm-agent_final/static/index.html)

### Done When

- Chat turns feel authored and typographic rather than card-based.
- Utility controls look bespoke to VM Agent.
- Interaction cues remain clear on both pointer and keyboard navigation.

## Task 4: Convert the Terminal Into an Inline Revealed Action Surface

### Goal

Remove the permanent side-by-side terminal composition and replace it with a terminal reveal that emerges from the chat surface during agent action.

### Context

The approved behavior is that the terminal should feel inline with the conversation when the agent runs commands, but should not keep the whole workspace visually busy at rest.

### Requirements

- Remove the terminal as a permanently equal neighboring panel in the default state.
- Make the terminal emerge within the chat region with spatial continuity.
- Trigger terminal emergence during agent command/tool activity and on explicit user open behavior.
- Let the reveal feel like the surface opening rather than a blunt panel slide.
- Avoid disruptive layout shifts during open and close.
- Keep terminal usability intact once revealed.
- Ensure responsive behavior still works on smaller viewports.

### Primary Files

- [`index.html`](/home/eshan/vm-agent_final/static/index.html)
- [`styles.css`](/home/eshan/vm-agent_final/static/styles.css)
- [`app.js`](/home/eshan/vm-agent_final/static/app.js)

### Done When

- Terminal is no longer the default always-visible neighbor of chat.
- Agent actions can reveal terminal context inline without overwhelming the interface.
- The reveal and withdrawal feel quiet, local, and intentional.

## Task 5: Add Whisper-Motion, Atmospheric Feedback, And State-Specific Presence

### Goal

Introduce the approved motion language and ambient presence system without tipping into decorative animation.

### Context

The target motion is "a whisper turned into movement." That means emergence, deepening, and clarification rather than obvious travel or flashy looping effects.

### Requirements

- Add restrained idle atmosphere only where it improves the sense of presence.
- Keep idle motion environmental, not attention-seeking.
- Add reveal/focus motion for latent controls so they clarify rather than pop in.
- Add local motion for memory and action states without lighting up the whole UI.
- Use `prefers-reduced-motion` fallbacks from the first pass.
- Keep movement low-distance, low-force, and transform/opacity-driven wherever possible.
- Avoid decorative infinite loops except where the effect is truly ambient and subtle enough to disappear into the background.

### Primary Files

- [`styles.css`](/home/eshan/vm-agent_final/static/styles.css)
- [`app.js`](/home/eshan/vm-agent_final/static/app.js)

### Done When

- The app feels alive at rest without looking busy.
- Terminal and utility reveals feel like emergence rather than travel.
- Reduced-motion mode remains clear and usable.

## Task 6: Polish Error States, Accessibility, And Responsive Behavior

### Goal

Bring the redesigned app to a usable, durable state by validating the subtle interaction model under real constraints.

### Context

Highly minimal interfaces often fail not in the first visual pass, but in discoverability, focus behavior, contrast, and mobile interaction.

### Requirements

- Rework error and warning feedback so it remains composed and local where possible.
- Preserve strong clarity for blocking errors.
- Verify keyboard discoverability for latent controls.
- Preserve visible focus behavior even if it remains subtle.
- Verify black/white contrast across all interactive states.
- Validate touch behavior for controls that previously depended on hover.
- Check the layout on narrow widths and ensure terminal reveal remains usable.
- Remove obsolete styling or logic left behind by the old split-panel design where safe to do so.

### Primary Files

- [`styles.css`](/home/eshan/vm-agent_final/static/styles.css)
- [`app.js`](/home/eshan/vm-agent_final/static/app.js)
- [`index.html`](/home/eshan/vm-agent_final/static/index.html)

### Done When

- Errors fit the new visual language without becoming vague.
- Latent controls remain discoverable and accessible.
- The redesigned shell works across desktop and narrow layouts.

## Verification Checklist

- Chat is always visible.
- No hero or marketing structure has been introduced.
- The visual system is black/white only unless a tiny exception is justified and approved.
- Clickable text is expressed through light-based cues rather than stock buttons.
- Terminal reveal feels local and inline with the conversation.
- Sessions, model, settings, and memory controls feel latent at rest.
- The app still supports auth, chat, streaming, settings, APCMS indicators, and terminal usage.
- Reduced-motion behavior exists and is functional.

## Recommended Commit Strategy

- Commit after each task with a focused message.
- Keep structural shell changes separate from motion-heavy polish where possible.
- If the terminal reveal requires large markup changes, isolate them in their own commit.

## Risks To Watch

- Hiding utility too aggressively and hurting discoverability.
- Letting atmospheric motion become decorative noise.
- Making the model selector beautiful but harder to use.
- Breaking the current terminal workflow while restaging its composition.
- Replacing too much at once and losing a stable checkpoint.

## Next Step

Execute Task 1 first, then proceed sequentially through the remaining tasks.
