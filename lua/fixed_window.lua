-- Fixed window counter
-- KEYS[1] = counter key (app includes window id)
-- ARGV[1] = limit
-- ARGV[2] = window TTL seconds
-- Returns: {allowed, remaining, limit, retry_after_seconds}

local key = KEYS[1]
local limit = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])

local current = redis.call('INCR', key)
if current == 1 then
  redis.call('EXPIRE', key, ttl)
end

local allowed = 0
local remaining = 0
local retry_after = 0

if current <= limit then
  allowed = 1
  remaining = limit - current
else
  remaining = 0
  local pttl = redis.call('PTTL', key)
  if pttl > 0 then
    retry_after = math.ceil(pttl / 1000)
  else
    retry_after = ttl
  end
end

return {allowed, remaining, limit, retry_after}
