# Canvas Tool Rail and Command Surfaces

Current command-surface contract. [ADR 0016](../adr/0016-keep-the-left-rail-dedicated-to-canvas-tools.md) records the fixed-rail decision; [menu information architecture](menu-information-architecture.md) owns the complete menu catalog.

## Outcome

LabelImg Enhanced uses a single-image annotation workbench with one stable command layout. The left edge is a compact Canvas tool rail rather than a general shortcut catalog. Commands are placed according to what they act on: Canvas tools on the left, current-image workflow at the top, annotation-object commands in the annotation panel and context menu, and view scale in the unified full-window status bar.

Beginner and advanced layouts are removed. Routine commands never move or disappear because of an interface mode, and the application does not restore a different command layout at the next launch.

## Left Canvas tool rail

The rail is fixed to the left edge and is not movable, floatable, closable, or rotatable. It is 52 logical pixels wide and uses 44-by-44 icon-only targets with 24-by-24 icons.

Its complete top-to-bottom order is:

1. Selection/Edit — default tool, `V`.
2. Draw Box — one-shot tool, `W`.
3. Pan — persistent tool, `H`.
4. Separator.
5. Crop — checked while its Canvas session is active, `C`.

Selection and Edit are one tool. It selects annotation boxes and directly edits their geometry and properties without a separate Edit mode. Draw Box returns to Selection/Edit after one valid box is committed or creation is canceled. Leaving Crop after apply or cancel also returns to Selection/Edit. `Esc` cancels the active Canvas operation and returns to Selection/Edit; legacy `Ctrl+J` remains a temporary compatibility alias for entering the default tool.

Pan allows left-button dragging from any image position without selecting or moving annotation boxes. Middle-button dragging temporarily pans from any other Canvas tool and then restores that tool. `Space` remains the current-image Verified shortcut and is not reassigned to temporary pan.

### Direct single-box label editing

An unmodified double-click on a visible box or its visible label in Selection/Edit opens the shared single-box label editor. [Annotation interaction](annotation-interaction.md) owns target resolution, transaction behavior, and all equivalent entry points; the bilingual Help catalog documents the gesture without changing the tool tooltip.

### Near-duplicate box feedback

Passive Canvas and annotation-list signals identify closely aligned boxes and open a non-modal member chooser. [Annotation interaction](annotation-interaction.md) owns detection thresholds, grouping, marker/list appearance, chooser commands, and session dismissal. The signals are interactive only in Selection/Edit and never block Save, navigation, or export.

Copy, Delete, Hide All, Show All, workspace entry, navigation, review state, Save, annotation format, Rotate, Flip, and zoom do not appear in the rail. The rail never uses automatic overflow; all four tools remain visible at every supported window height.

## Top command surface

The top command surface has four task groups in reading order:

1. Workspace entry: Open Image Directory as the primary split command, with Open File in its menu.
2. Current-image navigation: Previous, image position and count, Next.
3. Image quick actions: separate Rotate and Flip split commands. Their default clicks remain Rotate Clockwise 90 Degrees and Flip Horizontally; their menus expose the approved alternatives.
4. Saving context: explicit annotation-format selector, a labeled **Autosave: On/Off** toggle, and the separate Save action. The tightest responsive tier uses an icon for Autosave while retaining its checked state, full state name for accessibility, and command tooltip; wider layouts keep the visible state text.

Current-image review belongs to the Canvas viewport rather than the top toolbar. A compact three-state control stays flush with the viewport's upper-right corner, independently of dock placement, zoom, and pan. All three buttons retain their icons and state names; inactive states use neutral outlines and text, with bilingual accessible names and shortcut tooltips. Button widths depend on language, font and viewport width, never on the selected state, so neither the group nor its segments jump during switching. When a narrow viewport or larger interface scale cannot fit the complete names in one row, the buttons stack vertically in the same corner. No image means both the controls and their ribbon are hidden.

Draw Box mode temporarily hides both the upper-right review controls and the full-width gradient ribbon from tool activation, before the first corner, through geometry drawing and initial category confirmation. Returning to Selection/Edit or Pan restores their normal visibility for the current review state; an absent image keeps both hidden. Theme, language, interface scaling and review-state refreshes must preserve this suppression. This is presentation only and does not change the review state or its existing commands and shortcuts.

Selected review text uses bold weight and a stronger semantic foreground, independently of the ribbon tint. Inactive text uses regular weight and a readable neutral foreground. Unreviewed retains neutral colors and distinguishes selection by weight. Measure every label at the bold weight before reserving button widths so the difference in emphasis never moves the controls.

The controls have no separate card, border, local reading scrim, or persistent selected-button fill. Questioned and verified states use one continuous ribbon across the full viewport width, without reserving layout space. Its theme surface incorporates an amber or green tint (approximately 26% in light mode and 22% in dark mode). Opacity decreases linearly from 210/255 at the very top to full transparency 44 logical pixels below the command row, scaled with the interface; there is no solid command-height section or bottom edge. Buttons are transparent and share exactly the same vertical gradient as the rest of the ribbon. Unreviewed hides the entire ribbon and retains only the transparent upper-right controls, without a state tint or accent. Foregrounds adapt to light and dark theme canvases; the shared translucent material deliberately preserves source-image pixels rather than guaranteeing contrast through a local opaque backing. Keyboard focus and transient hover/press feedback remain visible. Only button hit areas accept input; the remaining ribbon is mouse-transparent so drawing, selection, pan, zoom, and Canvas context commands continue underneath. Review requests retain the existing guarded editing and persistence paths, shortcuts, and undo/redo projection.

The annotation-format selector sits beside Save, displays the current format, and directly lists Pascal VOC, YOLO, and CreateML. It replaces the command that cycles formats on each click and continues to use the existing pending-edit and storage-transition safeguards.

## Responsive priority

The top surface reflows by explicit priority without increasing the application's minimum width, adding horizontal scrolling, or exposing Qt's automatic toolbar overflow arrow.

When horizontal space becomes insufficient:

1. Rotate and Flip collapse into one labeled Image Quick Actions menu.
2. Open Image Directory becomes an icon-only split button without changing its primary or secondary action.
3. At the tightest tier, annotation format and Autosave use icon-only buttons with complete tooltips and accessible state. Navigation, image position and count, annotation format, Autosave, and Save remain directly visible. Canvas review controls size independently of this toolbar.

The 1024-by-720 layout is a required supported baseline. The same logical hierarchy must remain usable at device-pixel ratios 1, 1.5, and 2 and in both Simplified Chinese and English.

## Annotation commands and visibility

Clipboard Copy (`Ctrl+C`), in-image Duplicate (`Ctrl+D`), and Delete (`Delete`) remain in Edit and the Canvas context menu. The annotation panel's selection bar exposes Duplicate and Delete, plus label editing and Difficult for a single box. These actions follow selection capabilities and are never styled as active Canvas tools.

### Canvas context command surface

[Annotation interaction](annotation-interaction.md) owns the transient, target-scoped Canvas menu, keyboard invocation, and native menu behavior. Crop exposes its own adjustment/apply/cancel commands, Draw uses secondary click to cancel, and Pan has no context menu.

Hide All and Show All become one all-annotations-visible state button in the annotation-panel header. The icon and accessible state change with the result, while the View menu retains separate explicit Hide All and Show All commands and their shortcuts.

## Unified workbench status

Keeping the pointer stationary over the Canvas never opens a floating tooltip, including over boxes, handles, blank space, and risk markers in any tool mode. Interaction guidance and marker details remain in the status bar. Tooltips on toolbar buttons, panels, and status-bar controls remain available.

One full-window status bar spans beneath the Canvas and all docked panels. It replaces the separate Canvas strip and application message row. Three regions share one background and top divider: original-image coordinates and annotation size on the left, flexible task feedback in the middle, and the magnifier plus zoom on the right. Zoom follows the window's right edge rather than the Canvas edge. Dock resizing, moving, floating, tabbing, and restoring do not create another bar or change its horizontal extent.

The right region remains `magnifier | minus | slider | plus | percentage menu`. The percentage menu offers Actual Size, Fit to Window, and Fit to Width. The existing view-scale semantics, range behavior, and cursor anchoring remain unchanged. At the default application scale, the ordinary footer targets 36–40 logical pixels in height; larger fonts and application scaling determine the actual content height without clipping. Qt maps logical dimensions to the operating system's device-pixel ratio.

Important failure/action-required feedback and active directory tasks take precedence over ordinary feedback. An operation result is shown until its timeout or the next pointer/tool interaction, whichever comes first. Fresh Canvas or menu instructions replace ordinary results immediately; stopping a timer never restores a cached category or an older menu hint. Pointer handlers discard the previous result before processing the gesture, so a new commit result produced by that same gesture remains visible. Directory progress persists until completion, stop, failure, or invalidation; stop/failure offers Resume, and completion clears the task state and any queued old results. Resume restarts the original image-directory or annotation-directory request. Loading controls belong inside the middle region rather than becoming separate permanent widgets beside zoom.

Canvas instructions are projected synchronously from the current mode, pointer target, modifiers, and gesture through a dedicated signal. They do not depend on native Qt StatusTip timing. Selection, box/vertex/edge manipulation, Ctrl multi-selection, drawing the first/opposite corner, keyboard movement, Pan and temporary middle-button Pan have distinct localized instructions. Crop provides persistent overlay instructions until apply/cancel. Moving to blank space, leaving the Canvas, hiding/deleting an annotation, changing image, and closing the image invalidate the previous target text. View-geometry changes refresh the target under a stationary pointer without discarding a just-produced operation result.

Live language switching reprojects Canvas/tool guidance and directory progress, translates Stop/Resume and source-backed important errors, and clears opaque transient results/menu hints. Paths, user category names, and verbatim system diagnostics remain unchanged. External-annotation failures stay visible with Details until successfully repaired or the image context changes; unrelated task/hover events cannot clear them.

Ordinary long feedback is elided within the middle region, with the entire message retained in its tooltip and accessible description. Important feedback also exposes a localized Details command that opens the complete message. Directory-loading failures retain their failure prefix and diagnostic details rather than being replaced by hover text. All readouts and view controls remain visible; showing messages, Details, or Stop/Resume must not move the slider or increase the bar's height.

The middle region's desired text budget is not a minimum window-width constraint. At narrow widths or large application scales, its task and Details commands use the existing themed refresh/close/more icons with full localized tooltips and accessible names. The commands remain directly clickable; feedback text gives up width rather than pushing the window past its available screen.

When important feedback cannot fit in that compact region, its visible text falls back to Failed or Attention while the full message remains in the tooltip, accessibility description, and Details dialog. This keeps the actionable state identifiable even when a long failure prefix would otherwise display only `Directory…`.

X/Y are zero-based original-image pixel indices, independent of zoom and pan. Only points inside the rendered image have valid indices, from zero through width minus one and height minus one; outside the image or after leaving the Canvas, the fields display unavailable placeholders rather than stale, negative, or out-of-range values. Refreshes after view changes apply the same validity rule.

W/H remain separate from X/Y and describe the actual annotation rectangle, including the current drawing preview after image-boundary and square constraints. While drawing or adjusting a box, moving outside the image does not hide W/H or substitute raw pointer displacement: unchanged geometry retains the same size, and genuine changes in the constrained rectangle update it. This readout change does not freeze annotation interaction or alter its existing boundary rules.

Crop owns pointer coordinates while its overlay is active: X/Y follow the pointer before and after creating a crop region, and become unavailable on leaving the overlay or image. Annotation W/H are empty throughout Crop; crop dimensions remain in the crop controls. Automatic Canvas refreshes cannot restore a previous annotation's coordinates or size over the overlay. Exiting Crop reprojects the real pointer and returns both readouts to the current Selection/Edit context.

When no rectangle is being drawn, adjusted, or hovered, W/H have no visible text, including no labels or unavailable placeholders. The empty readout retains its reserved space so showing or clearing dimensions never moves the zoom slider.

Responsive layout uses the full window width, independently of side-panel widths. The middle text gives up surplus width first while retaining space for task actions. The slider then shortens from 112 to 80 or 64 baseline logical pixels; if necessary, only X/Y and W/H stack within the left region. Zoom never moves into a second footer row. Readout values are neither hidden nor truncated. Digit changes, empty W/H, percentage changes, and feedback/button changes must not move the slider while it is dragged. Font/theme and application-scale changes recompute content-derived widths from the final font metrics and scale only design spacing. The bar reserves layout space below the workbench rather than overlaying the image or the display-adjustment overlay.

Zoom is view state. It does not change image dimensions, annotation geometry, or the selected annotation storage format.

### Zoom scale and navigation

`100%` means one image pixel per logical screen pixel. Fit to Window shows the complete image without enlarging a small image beyond `100%`; fit commands report their actual native-pixel-relative scale. The logarithmic slider has nominal bounds of `1%`–`600%`, with safe per-image bounds expanded for exact Fit to Window, Fit to Width, and retained manual scales. That active range applies to every manual zoom input. Zoom remains inactive without an image.

All standard incremental zoom commands multiply or divide by `1.10` and snap to `100%` for one step when crossing it. High-precision wheel deltas retain proportional continuous scaling. On the canvas, the mouse wheel zooms around the pointer without a modifier. Ctrl+wheel still zooms and takes precedence over other modifiers. Alt+wheel scrolls vertically and Shift+wheel scrolls horizontally. Zoom gestures are ignored while a mouse button is held.

Qt on Windows can report Alt+wheel on the horizontal axis. The canvas accepts either axis for this gesture and scrolls vertically only, including for pixel deltas.

Cursor-anchored zoom keeps the same image point at the same viewport position, using the nearest image-boundary point when the pointer lies outside the image. Exact anchoring takes priority over automatic centering even when the scaled image fits inside the viewport. Image search uses `Ctrl+F`; Canvas Fit to Window uses `Ctrl+Alt+0`. Canvas zoom in/out use `Ctrl+Alt+=` / `Ctrl+Alt+-`; `Ctrl+1` retains actual size and `Ctrl+Shift+F` retains fit width. [Interface zoom](ui-scaling.md) owns `Ctrl+=`, `Ctrl+-`, and `Ctrl+0`. The bar's controls and percentage continue to target Canvas zoom exclusively; their chrome follows interface zoom.

### Crosshair magnifier control

A checkable magnifier button sits immediately before zoom in the right region of the unified workbench status bar, with a 28-by-28 baseline target and localized name, checked state, and `M` tooltip. It shares its action with View, is unavailable without an image, remembers the user's preference, and only presents the loupe during drawing. This is a view aid rather than a mutually exclusive tool, so it is kept out of the left rail. Its width participates in the bar's responsive width budget; readout changes still do not move controls. [Annotation interaction](annotation-interaction.md) owns the loupe's content and edge positioning.

## Icon and state system

Canvas-rail and top quick-action icons follow the shared [24-by-24 duotone operation icon system](../icon-design-system.md), including its stroke, optical bounds, semantic motifs, and palette. Legacy raster icons and mismatched SVG styles are excluded.

Buttons implement six visible states: default, hover, pressed, selected or checked, disabled, and keyboard focus. Button surfaces are neutral by default; the selected Canvas tool uses the theme accent. Disabled never means selected. Focus uses a visible focus indicator that does not depend on color alone.

Every icon-only target provides a localized accessible name and description. Hover and keyboard focus expose a tooltip in the form `Action name (shortcut) — result`, using the same translated action terminology. Split commands identify both the default action and the availability of additional choices.

## Compatibility and behavior preservation

The change reorganizes command surfaces but preserves the underlying file, annotation, image-processing, history, selection, and save behaviors. File and Image menus remain complete catalogs. Existing shortcuts remain unless this document explicitly adds or aliases one.

The persisted beginner or advanced setting no longer changes command placement. Existing installations that contain it migrate to the single stable layout without losing unrelated window, dock, language, or annotation settings.

## Acceptance criteria

Validate the surface and state contracts above at 1024 by 720, device-pixel ratios 1, 1.5, and 2, and in both languages, including label expansion and contraction without stale shared button sizes. Text inputs retain their native shortcuts; Canvas, navigation, review, and zoom shortcuts activate only in their documented contexts. Source and installed-package validation must both cover icons, accessibility, localization, and layout.

## Non-goals

This document owns command placement, Canvas readouts, and view navigation. [Annotation interaction](annotation-interaction.md), [image tools](image-tools.md), [history and recovery](undo-redo-and-file-recovery.md), and [file-list interaction](workspace-file-list.md) own their respective behavioral contracts.
