# rex-ios-simulator

The iOS simulator, live in a [Rex](https://www.superlogical.com/rex) pane. Press a key and the simulator opens to the right of the pane you're in; press it again and it closes. No more switching between your terminal and the Simulator window.

- **Xcode only:** a live view at about 2 frames a second.
- **With [AXe](https://github.com/cameroncooke/AXe) installed:** about 10 frames a second, and the pane is interactive: click to tap, hold for a long press, drag to swipe, scroll, and type.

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
  args = { "--fps", "5" },  -- viewer arguments: --udid UDID, --fps N, --view-only
})
```

You can also run the viewer by hand in any Rex pane: `python3 ~/.config/rex/rex-ios-simulator/sim-view.py --help`.

## Let an agent drive it

The viewer only shows the screen, so an agent in another pane can control the same simulator directly and you watch what it does. Give the agent the UDID from the viewer's bottom line.

- **With AXe:** `axe describe-ui --udid <UDID>` lists what's on screen, then `axe tap --label Continue --udid <UDID>`, `axe type 'hello' --udid <UDID>`, and so on.
- **Xcode only:** `xcrun simctl` can install and launch apps, open URLs, send pushes and take screenshots, but it can't tap or type. For that, an agent can write an XCUITest and run it with `xcodebuild test`.

## How it works

Frames are PNG screenshots, from `axe serve` when AXe is installed and from `xcrun simctl io screenshot` otherwise. They're drawn with the [Kitty graphics protocol](https://sw.kovidgoyal.net/kitty/graphics-protocol/), and Rex reads each frame from disk, so Rex must run on the Mac with the simulator. Mouse reports, with pixel precision where the terminal supports it, are mapped through the letterbox to simulator points and sent through a second `axe serve`, one command at a time, in order.

Set `SIM_VIEW_LOG=/path/to/log` to log frames, terminal replies and input.

## Limits

- One finger only: no pinch or other multi-touch.
- The Simulator app runs in the background; this hides its window, not the app.
- Without AXe, the pane is view only.

## License

MIT
