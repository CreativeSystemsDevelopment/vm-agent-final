# VM Agent UI Design Spec: Theme Control Panel (Obsidian Stage)

Date: 2026-03-17
Project: `vm-agent_final`
Status: Draft approved in conversation, written for review

## Summary

Add a dedicated, right-edge slide-out Theme panel that matches the Obsidian Stage aesthetic. The panel is ultra-minimal, text-led, and nearly invisible at rest, but gives live control over the UI atmosphere. Controls are mapped to CSS variables and applied instantly so future sections can inherit the same visual physics without refactoring.

Chosen placement: a separate header entry that opens a slim slide-out panel (not inside Settings).

## Goals

- Provide live, whisper-level control over the UI atmosphere without introducing visible “dashboard chrome.”
- Keep the Theme panel visually consistent with the rest of the interface (hairline text, black/white only).
- Expose the full control set requested: Contrast, Glow, Motion, Reflection, Grain, Typography Weight, Cursor Glow.
- Persist theme choices and apply them on load without layout shifts.

## Non-Goals

- Introducing color themes or multi-palette support.
- Replacing the existing Settings overlay (this is a separate, minimal panel).
- Building a full design system or reusable component library.

## Approach Chosen

Right-edge slide-out panel with a thin header trigger (text only). This mirrors the terminal reveal behavior and preserves the “single black stage” concept. The panel is narrow, full-height, and visually weightless.

## UX / Interaction

- A new header control labeled `Theme` opens the panel.
- Panel slides in from the right with the same whisper motion as the terminal.
- Panel closes when the header control is toggled again, or on `Esc`.
- Panel never blocks chat input or the terminal state; it overlays softly.
- Controls are minimalist sliders/toggles with hairline labels and no heavy backgrounds.

## Theme Controls (All Options)

Each control updates CSS variables live.

- Contrast: `0–100`
- Glow: `0–100`
- Motion: toggle + intensity `0–100`
- Reflection: `0–100`
- Grain: `0–100`
- Typography Weight: `200–400`
- Cursor Glow: toggle + intensity `0–100`

Defaults should remain restrained and close to current Obsidian Stage baselines.

## Data Flow & Persistence

- Theme state stored in `localStorage` under `vm-agent-theme-v1`.
- On load, values are validated and clamped; invalid values fall back to defaults.
- JS applies derived CSS variables to `:root` and/or `body` for use in selectors.
- Theme state updates are live and debounced (to avoid layout thrash).

## CSS Variable Contract

The Theme panel drives these CSS variables:

- `--ui-contrast` (0–1)
- `--ui-glow` (0–1)
- `--ui-motion` (0–1)
- `--ui-reflection` (0–1)
- `--ui-grain` (0–1)
- `--ui-type-weight` (200–400)
- `--ui-cursor-glow` (0–1)

Derived styling guidelines:

- Contrast adjusts text and border opacity (primary and muted text, hairline borders).
- Glow adjusts ambient glows and hover pulses.
- Motion scales ambient drift, pulse cadence, and subtle ripple effects.
- Reflection scales mirror blur and fade length (used on select surfaces like the input bar).
- Grain scales the `body::after` noise opacity.
- Typography weight updates the UI text weight and tracking for clarity.
- Cursor glow updates terminal cursor halo and chat input focus ring.

Reduced motion support: `prefers-reduced-motion` clamps `--ui-motion` to a low ceiling and disables continuous drift if set.

## Error Handling

- If localStorage is unavailable or corrupted, fall back to defaults and continue.
- Sliders always display current values; toggles reflect stored state.

## Testing (Manual)

- Open/close panel motion and keyboard dismissal (`Esc`).
- Live changes to contrast, glow, and grain are visible immediately.
- Motion toggle/intensity affects ambient drift without breaking layout.
- Refresh preserves chosen values.
- Reduced motion setting clamps motion even if slider is higher.

