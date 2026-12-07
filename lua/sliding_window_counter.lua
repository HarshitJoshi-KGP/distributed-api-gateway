-- Sliding window counter (approximate, 2 counters)
-- KEYS[1] = current window key
-- KEYS[2] = previous window key
-- ARGV[1] = limit
-- ARGV[2] = window size seconds
-- ARGV[3] = now (unix seconds, from Redis TIME preferred but app can pass)
-- Returns: {allowed, remaining, limit, retry_after_seconds}

local limit = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local now = tonumber(ARGV[3])

local current = tonumber(redis.call('GET', KEYS[1]) or '0')
local previous = tonumber(redis.call('GET', KEYS[2]) or '0')

local elapsed = now % window
local weight = 1 - (elapsed / window)
local estimate = previous * weight + current

local allowed = 0
local remaining = 0
local retry_after = 0

if estimate < limit then
  allowed = 1
  current = redis.call('INCR', KEYS[1])
  if current == 1 then
    redis.call('EXPIRE', KEYS[1], window * 2)
  end
  estimate = previous * weight + current
  remaining = math.max(0, math.floor(limit - estimate))
else
  remaining = 0
  retry_after = math.max(1, math.ceil(window - elapsed))
end

return {allowed, remaining, limit, retry_after}
