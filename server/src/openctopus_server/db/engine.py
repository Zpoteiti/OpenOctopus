from functools import lru_cache

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from openctopus_server.config import get_settings


@lru_cache
def get_engine() -> AsyncEngine:
    settings = get_settings()
    return create_async_engine(
        settings.database_url,
        pool_size=settings.database_pool_size,
        max_overflow=settings.database_max_overflow,
        pool_timeout=settings.database_pool_timeout,
        pool_pre_ping=settings.database_pool_pre_ping,
        pool_recycle=1800,
        connect_args={
            "timeout": 10,
            "command_timeout": 30,
            "server_settings": {
                "lock_timeout": "10s",
                "statement_timeout": "60s",
            },
        },
    )
