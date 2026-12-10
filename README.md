# rex-ios-simulator

> **Moved:** this now lives in [saldanaj97/rex-toolkit](https://github.com/saldanaj97/rex-toolkit/tree/main/simulator), with its history. This repo is archived.

The iOS simulator, live in a [Rex](https://www.superlogical.com/rex) pane. Press a key and the simulator opens to the right of the pane you're in; press it again and it closes. No more switching between your terminal and the Simulator window.

- **Xcode only:** a live view at about 2 frames a second.
- **With [AXe](https://github.com/cameroncooke/AXe) installed:** up to 24 frames a second, and the pane is interactive: click to tap, hold for a long press, drag to swipe, scroll, and type.

An idle screen costs almost nothing: unchanged frames are dropped before they reach Rex.

The viewer is one Python script with no dependencies. It runs on the `python3` that ships with Xcode.

## Install

1. Clone the repo into your Rex config folder:

   ```sh
   git clone https://github.com/saldanaj97/rex-ios-simulator ~/.config/rex/rex-ios-simulator
   ```

2. Add this line to `~/.config/rex/init.lua`:

   ```lua
   require("rex-ios-simulator").setup()
   ```

3. Reload Rex's config: `rex config reload`.

4. Optional, for input and a faster picture: `brew install cameroncooke/axe/axe`.

## Use

Press **shift+cmd+i**, or run **iOS Simulator** from the command palette. The viewer shows the booted iPhone; if none is booted, it boots an iPhone on the newest iOS runtime.

| Key | Does |
|---|---|
| ctrl+q or ctrl+c | Close the viewer; the simulator keeps running |
| ctrl+x | Shut the simulator down and close the viewer |
| ctrl+o | Press the Home button |
| ctrl+e | Inspect mode on or off: clicks copy elements instead of tapping (AXe) |
| ctrl+r | Redraw |
| anything else | Typed into the simulator (with AXe) |

The bottom line shows the simulator's UDID.

**iOS Simulator: Shut Down** in the command palette does the same as ctrl+x from any pane: it shuts down the simulator in this session's simulator pane (the one in the focused window first) and closes the pane. It has no key by default; set one with `shutdown_key`.

## Options

```lua
require("rex-ios-simulator").setup({
  key = "ctrl+alt+cmd+i",   -- another key, or false for the palette only
  shutdown_key = "ctrl+alt+cmd+x",  -- a key for iOS Simulator: Shut Down (default none)
  share = 0.4,              -- the simulator's share of the pane's width (default 0.35)
  args = { "--fps", "15" }, -- viewer arguments: --udid UDID, --fps N, --view-only, --no-stream
})
```

You can also run the viewer by hand in any Rex pane: `python3 ~/.config/rex/rex-ios-simulator/sim-view.py --help`.

## Point an agent at an element

Alt+click an element in the pane (or click it in inspect mode, ctrl+e) to copy a description an agent can act on, and the element is outlined for a moment:

```
iOS simulator element (iPhone 18 Pro, A031DF45-…):
  Button "Settings"
  id: Settings
  role: AXButton
  frame: x=305.7 y=389 w=68.3 h=90.7 (points); centre 339.8,434.3
  inside: Group "Home screen icons"
  tap it: sim-view.py act tap --id Settings
```

Paste it into your agent's prompt ("make this button bigger", "tap this and check the next screen"). It picks the smallest element under the click that has a label, id or value. Needs AXe.

## Let an agent drive it

An agent in another pane can drive the same simulator while you watch. Have it send AXe commands through `sim-view.py act` instead of calling `axe` directly: the viewer marks the spot in the pane (a dot for a tap, a dotted line for a swipe) and names the action on the bottom line, waits half a second so you can follow along, then runs it and prints AXe's JSON result.

```sh
python3 ~/.config/rex/rex-ios-simulator/sim-view.py act tap --label Continue
python3 ~/.config/rex/rex-ios-simulator/sim-view.py act swipe --start-x 200 --start-y 600 --end-x 200 --end-y 300
python3 ~/.config/rex/rex-ios-simulator/sim-view.py act type 'hello'
```

- `act` takes any AXe command that `axe serve` runs (tap, swipe, drag, touch, type, key, button, describe-ui, ...), with the same options. `--udid` is optional while one viewer is open; with several, pass the UDID shown on the viewer's bottom line.
- Label, id and value taps get a marker when exactly one element matches.
- The result and exit code match `axe --output json`, so `act` drops in wherever an agent used `axe`.
- With no viewer open, `act` runs AXe directly.
- `--lead SECONDS` on the viewer changes the pause before each agent action (default 0.5).

Without AXe, agents can still use `xcrun simctl` to install and launch apps, open URLs, send pushes and take screenshots, but it can't tap or type. For that, an agent can write an XCUITest and run it with `xcodebuild test`.

## How it works

- **With AXe:** frames come from `axe stream-video --format bgra`, scaled to the pane's real pixel size, and reach Rex as raw RGBA through POSIX shared memory ([Kitty graphics protocol](https://sw.kovidgoyal.net/kitty/graphics-protocol/), `t=s`), so no PNG is encoded or decoded. Rex must run on the Mac with the simulator. If the stream misbehaves, or with `--no-stream`, the viewer falls back to `axe serve` screenshots.
- **Xcode only:** PNG screenshots from `xcrun simctl io screenshot`, read by Rex from disk.
- **Idle screens:** unchanged frames are dropped, and screenshot capture slows to two a second until something changes or you give input.
- **Input:** mouse reports, with pixel precision where the terminal supports it, are mapped to simulator points and sent through a separate `axe serve`, one command at a time, in order. Agent commands from `act` arrive on a Unix socket in `/tmp/sim-view-<uid>/` and join the same queue.

Measured on an iPhone simulator in a Rex pane:

| | Before | Now |
|---|---|---|
| Frame rate while scrolling (AXe) | ~9/s | ~22–25/s |
| CPU on an idle screen (AXe) | ~88% (screenshots) | ~2% stream, ~1% viewer |
| Frames sent to Rex on an idle screen | ~9/s | 0 |

Set `SIM_VIEW_LOG=/path/to/log` to log frames, terminal replies and input.

## Limits

- One finger only: no pinch or other multi-touch.
- The Simulator app runs in the background; this hides its window, not the app.
- Without AXe, the pane is view only.

## License

MIT
