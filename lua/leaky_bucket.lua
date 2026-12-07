-- Leaky bucket (queue length as water level)
-- KEYS[1] = bucket key
-- ARGV[1] = capacity (max queue size)
-- ARGV[2] = leak_rate (requests per second)
-- ARGV[3] = cost (usually 1)
-- Returns: {allowed, remaining, capacity, retry_after_seconds}

local key = KEYS[1]
local capacity = tonumber(ARGV[1])
local leak_rate = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])

local t = redis.call('TIME')
local now = tonumber(t[1]) + tonumber(t[2]) / 1000000

local data = redis.call('HMGET', key, 'level', 'ts')
local level = tonumber(data[1])
local ts = tonumber(data[2])

if level == nil then
  level = 0
  ts = now
end

local elapsed = math.max(0, now - ts)
level = math.max(0, level - elapsed * leak_rate)

local allowed = 0
local retry_after = 0

if level + cost <= capacity then
  allowed = 1
  level = level + cost
else
  retry_after = math.ceil((level + cost - capacity) / math.max(leak_rate, 0.001))
end

redis.call('HMSET', key, 'level', level, 'ts', now)
redis.call('EXPIRE', key, math.ceil(capacity / math.max(leak_rate, 0.001)) * 2 + 10)

local remaining = math.floor(math.max(0, capacity - level))
return {allowed, remaining, capacity, retry_after}
