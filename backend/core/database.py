"""
Oracle DB connection pool using python-oracledb (thin mode - no Oracle Client needed).
"""
import oracledb
import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator
from backend.core.config import settings

logger = logging.getLogger(__name__)

# Global pool
_pool: oracledb.AsyncConnectionPool | None = None

# Freeze protection: never wait forever for a free pooled connection, and
# never let a single database call (one round trip) hang forever. Both used
# to be unlimited, so a few stuck connections froze every request until a
# reboot.
POOL_WAIT_TIMEOUT_MS = 10_000   # max wait for a free connection from the pool
CALL_TIMEOUT_MS = 30_000        # max time for any single DB call

# python-oracledb error codes for the two timeouts above (DPY-4005: no pooled
# connection became free in time, DPY-4024: a call exceeded call_timeout).
DB_TIMEOUT_ERROR_CODES = {"DPY-4005", "DPY-4024"}


def is_db_timeout(exc: BaseException) -> bool:
    """True if exc is an oracledb error caused by a pool-wait or call timeout."""
    if not isinstance(exc, oracledb.Error) or not exc.args:
        return False
    return getattr(exc.args[0], "full_code", None) in DB_TIMEOUT_ERROR_CODES


async def init_pool(min_size: int | None = None, max_size: int | None = None) -> None:
    """Sizes default to ORACLE_MIN_POOL / ORACLE_MAX_POOL (the web app). The
    scheduled-job subprocess passes 1/1: each job uses one connection at a time."""
    global _pool
    pool_min = settings.ORACLE_MIN_POOL if min_size is None else min_size
    pool_max = settings.ORACLE_MAX_POOL if max_size is None else max_size
    try:
        # Use thin mode — no Oracle Instant Client required
        oracledb.defaults.fetch_lobs = False
        _pool = oracledb.create_pool_async(
            user=settings.ORACLE_USER,
            password=settings.ORACLE_PASSWORD,
            dsn=settings.ORACLE_DSN,
            min=pool_min,
            max=pool_max,
            increment=settings.ORACLE_INCREMENT,
            ping_interval=30,
            getmode=oracledb.POOL_GETMODE_TIMEDWAIT,
            wait_timeout=POOL_WAIT_TIMEOUT_MS,
            config_dir=settings.ORACLE_WALLET_DIR,
            wallet_location=settings.ORACLE_WALLET_DIR,
            wallet_password=settings.ORACLE_WALLET_PASSWORD,
        )
        logger.info("Oracle connection pool created.")
    except Exception as e:
        logger.error(f"Failed to create Oracle pool: {e}")
        raise


async def close_pool() -> None:
    global _pool
    if _pool:
        await _pool.close()
        logger.info("Oracle pool closed.")


@asynccontextmanager
async def get_connection(call_timeout_ms: int = CALL_TIMEOUT_MS) -> AsyncGenerator[oracledb.AsyncConnection, None]:
    if _pool is None:
        raise RuntimeError("Database pool not initialized")
    async with _pool.acquire() as conn:
        # Set on every acquire: a pooled connection keeps whatever value the
        # previous borrower left, so always reset it to this caller's limit.
        conn.call_timeout = call_timeout_ms
        yield conn


async def get_db() -> AsyncGenerator[oracledb.AsyncConnection, None]:
    """FastAPI dependency."""
    async with get_connection() as conn:
        yield conn
