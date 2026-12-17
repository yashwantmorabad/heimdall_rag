from time import time
import asyncio

from redis.exceptions import RedisError

class RateLimitExceeded(Exception):
    def __init__(self, limit: int, retry_after: int):
        self.limit = limit
        self.retry_after = retry_after
        super().__init__(f"Rate limit exceeded. Limit: {limit}, Retry after: {retry_after} seconds.")

class RateLimitUnavailable(Exception):
    "Redis could not be reached - the request must fail closed."

async def check_rate_limit(
        redis,
        identity:str, 
        limit: int,
        window_seconds: int = 60,
        timeout_seconds: float = 0.5
) -> int:
    if redis is None:
        raise RateLimitUnavailable("Redis is not initialized")

    bucket = int(time() // window_seconds)
    redis_key = f"rl:{identity}:{bucket}"
    try:
        count = await asyncio.wait_for(redis.incr(redis_key), timeout=timeout_seconds)
        if count == 1:
            # First hit in this window: give the key a TTL so it cannot leak.
            await asyncio.wait_for(
                redis.expire(redis_key, window_seconds * 2), timeout=timeout_seconds
            )
    except (RedisError, asyncio.TimeoutError) as e:
        raise RateLimitUnavailable("Redis is unavailable") from e

    if count > limit:
        retry_after = window_seconds - int(time() % window_seconds)
        raise RateLimitExceeded(limit, retry_after)
    return count