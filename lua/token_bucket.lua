-- Atomic Token Bucket using Redis server time (no app-server clock skew)
-- KEYS[1] = bucket key
-- ARGV[1] = capacity
-- ARGV[2] = refill_rate (tokens per second)
-- ARGV[3] = requested_tokens (usually 1)
--
-- Returns: {allowed, remaining, capacity, retry_after_seconds}

local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local refill_rate = tonumber(ARGV[2])
local requested = tonumber(ARGV[3])

local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

local data = redis.call('HMGET', key, 'tokens', 'last_refill')
local tokens = tonumber(data[1])
local last_refill = tonumber(data[2])

if tokens == nil then
  tokens = capacity
  last_refill = now_ms
end

local elapsed = math.max(0, now_ms - last_refill) / 1000.0
local new_tokens = math.min(capacity, tokens + elapsed * refill_rate)

local allowed = 0
local remaining = new_tokens
local retry_after = 0

if new_tokens >= requested then
  allowed = 1
  remaining = new_tokens - requested
else
  -- seconds until we have `requested` tokens again
  local deficit = requested - new_tokens
  retry_after = math.ceil(deficit / math.max(refill_rate, 0.001))
end

local ttl = math.ceil(capacity / math.max(refill_rate, 0.001)) + 60
redis.call('HMSET', key, 'tokens', remaining, 'last_refill', now_ms)
redis.call('EXPIRE', key, ttl)

return {allowed, math.floor(remaining), capacity, retry_after}
