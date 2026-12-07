-- Atomic Sliding Window Log using Redis server time
-- KEYS[1] = window key
-- ARGV[1] = window_size_ms
-- ARGV[2] = limit
-- ARGV[3] = unique request id
--
-- Returns: {allowed, remaining, limit, retry_after_seconds}

local key = KEYS[1]
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local request_id = ARGV[3]

local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

local clear_before = now_ms - window
redis.call('ZREMRANGEBYSCORE', key, 0, clear_before)

local current = redis.call('ZCARD', key)
local allowed = 0
local remaining = limit - current
local retry_after = 0

if current < limit then
  allowed = 1
  remaining = remaining - 1
  redis.call('ZADD', key, now_ms, request_id)
else
  -- time until the oldest entry falls out of the window
  local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
  if oldest and #oldest >= 2 then
    local oldest_ms = tonumber(oldest[2])
    retry_after = math.max(1, math.ceil((oldest_ms + window - now_ms) / 1000))
  else
    retry_after = math.ceil(window / 1000)
  end
end

redis.call('PEXPIRE', key, window + 1000)

return {allowed, remaining, limit, retry_after}
