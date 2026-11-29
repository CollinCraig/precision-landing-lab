-- hello.lua: an inert test script. It proves that Lua scripting loads and runs in SITL.
-- It only sends a text message to the ground station, three times. It reads nothing from the
-- vehicle and commands nothing. It is not a landing controller and not a starting point for one.
-- Test card: docs/lua-scripting.md.

local MAV_SEVERITY_INFO = 6
local count = 0

local function update()
    count = count + 1
    gcs:send_text(MAV_SEVERITY_INFO, string.format("pll-hello: Lua scripting works (%d/3)", count))
    if count < 3 then
        return update, 1000  -- call update again after 1000 ms
    end
    -- No return value: the script ends here.
end

return update, 1000
