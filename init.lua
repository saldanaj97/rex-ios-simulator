-- rex-ios-simulator: the iOS simulator, live in a Rex pane.
--
-- In your Rex init.lua:
--   require("rex-ios-simulator").setup()                         -- shift+cmd+i
--   require("rex-ios-simulator").setup({ key = "ctrl+alt+cmd+i" }) -- another key
--   require("rex-ios-simulator").setup({ key = false })            -- palette only
--
-- The action opens the simulator in a pane to the right of the focused one, and
-- closes it when run again. Xcode alone gives a live view; with AXe installed,
-- clicks, drags, scrolling and typing in the pane reach the simulator.

local M = {}

local terminal = "com.superlogical.terminal"

-- This file's folder, so the viewer script is found wherever the repo lives.
local here = debug.getinfo(1, "S").source:gsub("^@", ""):match("^(.*)/[^/]*$") or "."

-- A block's rect (x, y, w, h as fractions of the window) in a layout node.
local function block_rect(node, block_id)
	if not node then
		return nil
	end
	if node.block_id == block_id then
		return node.rect
	end
	if node.split then
		return block_rect(node.split.before, block_id) or block_rect(node.split.after, block_id)
	end
end

-- Options:
--   key    keybinding, or false for none (default "shift+cmd+i")
--   name   action name (default "simulator_pane")
--   share  the simulator's share of the focused pane's width (default 0.35)
--   python interpreter for the viewer (default "/usr/bin/python3", which Xcode provides)
--   args   extra viewer arguments, such as { "--udid", "<UDID>" } or { "--fps", "5" }
function M.setup(opts)
	opts = opts or {}
	local name = opts.name or "simulator_pane"
	local share = opts.share or 0.35
	local label = "simulator"
	local command = { opts.python or "/usr/bin/python3", here .. "/sim-view.py" }
	for _, arg in ipairs(opts.args or {}) do
		command[#command + 1] = arg
	end

	rex.action({
		name = name,
		title = "iOS Simulator",
		keywords = "ios iphone simulator xcode device preview pane split toggle",
		run = function(ctx)
			local view, err = rex.session.view()
			if err then
				error(err)
			end
			local width
			for _, window in ipairs(view.windows or {}) do
				for _, layer in ipairs(window.layers or {}) do
					local rect = layer.kind == "tiled" and block_rect(layer.layout, ctx.block_id)
					if rect then
						-- Toggle: close the simulator pane this window already has.
						for _, block in ipairs(layer.blocks or {}) do
							if block.label == label then
								local _, closed = rex.call("block.close", { session_id = ctx.session_id, block_id = block.block_id })
								if closed then
									error(closed)
								end
								return
							end
						end
						width = rect[3]
					end
				end
			end
			if not width then
				error("can't find the focused pane's window", 0)
			end

			local created, failed = rex.session.new_split({
				anchor_id = ctx.block_id,
				direction = "horizontal",
				side = "after",
				ratio = 1 - share,
				layout = rex.layout.block({
					flavor = terminal .. ".shell",
					label = label,
					options = { command = command },
				}),
				focus = true,
			})
			if failed then
				error(failed)
			end
			local sim_block
			for _, value in pairs(created or {}) do
				if type(value) == "string" and value:match("^block:") then
					sim_block = value
				end
			end
			-- The app's Autobalance Splits evens a new split out once it draws it. For a
			-- few seconds, put the border back whenever that happens. rex.sleep is
			-- missing when the action runs from `rex do`, where this isn't needed.
			local target = width * share
			for _ = 1, 12 do
				if not sim_block or type(rex.sleep) ~= "function" then
					break
				end
				rex.sleep(0.25)
				local now = rex.session.view()
				local current
				for _, w in ipairs(now and now.windows or {}) do
					for _, l in ipairs(w.layers or {}) do
						local rect = block_rect(l.layout, sim_block)
						if rect then
							current = rect[3]
						end
					end
				end
				if not current then
					break
				end
				if math.abs(current - target) > 0.01 then
					rex.call("session.resize_pane", {
						session_id = ctx.session_id,
						before_block_id = ctx.block_id,
						after_block_id = sim_block,
						direction = "horizontal",
						ratio = 1 - share,
					})
				end
			end
		end,
	})

	if opts.key ~= false then
		rex.bind(opts.key or "shift+cmd+i", name)
	end
	return M
end

return M
