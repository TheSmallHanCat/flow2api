"""Database storage layer for Flow2API"""

import asyncio
import aiosqlite
import json
import os
import sqlite3
import sys
import time
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Optional, List, Dict, Any, Tuple, Iterable, Union
from pathlib import Path
from .account_tiers import (
    PAYGATE_TIER_TIER1P5,
    PAYGATE_TIER_TWO,
    canonicalize_paygate_tier,
    get_paygate_tier_rank,
)
from .config import DEFAULT_YESCAPTCHA_TASK_TYPE, normalize_yescaptcha_task_type
from .models import (
    Token,
    TokenStats,
    Task,
    RequestLog,
    AdminConfig,
    ProxyConfig,
    GenerationConfig,
    CacheConfig,
    Project,
    CaptchaConfig,
    DebugConfig,
    PluginConfig,
    CallLogicConfig,
    TokenRefreshConfig,
)

_UNSET = object()


def _evict_uploaded_image_l1_cache(
    *,
    token_id: Optional[int] = None,
    project_id: Optional[str] = None,
) -> None:
    """Keep the process-local L1 uploaded-image cache aligned with L2 deletions."""
    root_pkg = (__package__ or "src.core").rpartition(".")[0] or "src"
    gh_mod = sys.modules.get(f"{root_pkg}.services.generation_handler")
    if gh_mod is None:
        return
    if token_id is not None:
        evict_token = getattr(gh_mod, "evict_uploaded_image_cache_for_token", None)
        if callable(evict_token):
            evict_token(token_id)
    if project_id is not None:
        evict_project = getattr(gh_mod, "evict_uploaded_image_cache_for_project", None)
        if callable(evict_project):
            evict_project(project_id)


class Database:
    """SQLite database manager"""

    def __init__(self, db_path: str = None, *, pool_connections: Optional[bool] = None):
        explicit_db_path = db_path is not None
        if db_path is None:
            # Store database in data directory
            data_dir = Path(__file__).parent.parent.parent / "data"
            data_dir.mkdir(exist_ok=True)
            db_path = str(data_dir / "flow.db")
        self.db_path = db_path
        self._pool_enabled = (not explicit_db_path) if pool_connections is None else bool(pool_connections)
        self._write_lock: Optional[asyncio.Lock] = None
        self._connect_timeout = 30
        self._busy_timeout_ms = 30000
        self._pool_loop: Optional[asyncio.AbstractEventLoop] = None
        self._pool_db_stat: Optional[Tuple[int, int]] = None
        self._write_conn: Optional[aiosqlite.Connection] = None
        self._read_pool: Optional[asyncio.Queue] = None
        self._read_pool_size = 4
        self._pool_init_lock: Optional[asyncio.Lock] = None
        self._owner_loop: Optional[asyncio.AbstractEventLoop] = None

    def db_exists(self) -> bool:
        """Check if database file exists"""
        return Path(self.db_path).exists()

    def _is_memory_db(self) -> bool:
        path = str(self.db_path or "")
        return path == ":memory:" or path.startswith("file::memory:")

    def _current_file_stat(self) -> Optional[Tuple[int, int]]:
        if self._is_memory_db():
            return None
        try:
            st = os.stat(self.db_path)
            return (int(st.st_dev), int(st.st_ino))
        except OSError:
            return None

    async def _configure_connection(self, db, *, enable_wal: bool = False):
        """Apply SQLite runtime settings for better concurrent behavior."""
        await db.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
        await db.execute("PRAGMA foreign_keys = ON")
        if enable_wal and not self._is_memory_db():
            await db.execute("PRAGMA journal_mode = WAL")
        await db.execute("PRAGMA synchronous = NORMAL")
        await db.execute("PRAGMA temp_store = MEMORY")
        await db.execute("PRAGMA cache_size = -32000")
        if not self._is_memory_db():
            await db.execute("PRAGMA mmap_size = 134217728")

    async def _open_configured_connection(self, *, enable_wal: bool = False) -> aiosqlite.Connection:
        conn = aiosqlite.connect(self.db_path, timeout=self._connect_timeout)
        # aiosqlite 0.20 starts its worker on first await.
        conn.daemon = True
        db = await conn
        try:
            await self._configure_connection(db, enable_wal=enable_wal)
            return db
        except (Exception, asyncio.CancelledError):
            try:
                await db.close()
            except Exception:
                pass
            raise

    @staticmethod
    async def _close_conn_quietly(conn: Optional[aiosqlite.Connection]) -> None:
        if conn is None:
            return
        try:
            await conn.close()
        except Exception:
            pass

    async def _close_pool_connections(self) -> None:
        writer, readers = self._write_conn, self._read_pool
        self._write_conn = None
        self._read_pool = None
        self._pool_db_stat = None
        # aiosqlite uses the calling loop for close(), even after a loop change.
        await self._close_conn_quietly(writer)
        while readers is not None and not readers.empty():
            await self._close_conn_quietly(readers.get_nowait())

    async def _reset_pool_for_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._pool_loop = loop
        await self._close_pool_connections()
        self._read_pool = asyncio.Queue(maxsize=self._read_pool_size)
        self._pool_db_stat = self._current_file_stat()

    def _needs_pool_reset(
        self,
        loop: asyncio.AbstractEventLoop,
        current_stat: Optional[Tuple[int, int]],
    ) -> bool:
        return (
            self._pool_loop is not loop
            or self._read_pool is None
            or (
                self._pool_db_stat is not None
                and current_stat is not None
                and current_stat != self._pool_db_stat
            )
            or (
                self._pool_db_stat is not None
                and current_stat is None
                and not self._is_memory_db()
            )
        )

    def _bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        if self._owner_loop is not loop:
            if self._has_foreign_owner(loop):
                raise RuntimeError("The database pool belongs to another event loop")
            self._owner_loop = loop
            self._pool_init_lock = asyncio.Lock()
            self._write_lock = asyncio.Lock()

    async def _ensure_pool_ready(self) -> None:
        loop = asyncio.get_running_loop()
        current_stat = self._current_file_stat()
        if not self._needs_pool_reset(loop, current_stat):
            if self._pool_db_stat is None and current_stat is not None:
                self._pool_db_stat = current_stat
            return

        self._bind_loop(loop)
        async with self._pool_init_lock:
            current_stat = self._current_file_stat()
            if self._needs_pool_reset(loop, current_stat):
                await self._reset_pool_for_loop(loop)
            elif self._pool_db_stat is None and current_stat is not None:
                self._pool_db_stat = current_stat

    async def close(self) -> None:
        """Close all pooled SQLite connections."""
        self._bind_loop(asyncio.get_running_loop())
        await self._close_pool_connections()
        self._pool_loop = None
        self._owner_loop = None

    def _has_foreign_owner(self, loop: asyncio.AbstractEventLoop) -> bool:
        owner = self._owner_loop
        return owner is not None and owner is not loop and not owner.is_closed()

    def _current_stats_date(self) -> str:
        """Return the logical date used by daily token statistics."""
        return date.today().isoformat()

    @asynccontextmanager
    async def _connect(self, *, write: bool = False):
        """Borrow a configured pooled SQLite connection (serializing writes)."""
        loop = asyncio.get_running_loop()
        foreign = self._has_foreign_owner(loop)
        if not foreign:
            self._bind_loop(loop)
        elif self._is_memory_db():
            raise RuntimeError("Access the in-memory database on its owning event loop")

        if foreign or (not self._pool_enabled and not self._is_memory_db()):
            if write and not foreign:
                async with self._write_lock:
                    db = await self._open_configured_connection(enable_wal=True)
                    try:
                        yield db
                    finally:
                        await self._close_conn_quietly(db)
                return
            db = await self._open_configured_connection(enable_wal=write)
            try:
                yield db
            finally:
                await self._close_conn_quietly(db)
            return

        if write or self._is_memory_db():
            async with self._write_lock:
                await self._ensure_pool_ready()
                db = self._write_conn
                if db is None:
                    db = await self._open_configured_connection(enable_wal=True)
                    self._write_conn = db
                    self._pool_db_stat = self._current_file_stat()
                broken = False
                try:
                    yield db
                except (sqlite3.ProgrammingError, sqlite3.OperationalError):
                    broken = True
                    raise
                except (Exception, asyncio.CancelledError) as exc:
                    # Cancellation can arrive while SQLite is still executing the write.
                    if isinstance(exc, asyncio.CancelledError) or db.in_transaction:
                        try:
                            await db.rollback()
                        except Exception:
                            broken = True
                    raise
                finally:
                    if not broken and getattr(db, "in_transaction", False):
                        try:
                            await db.rollback()
                        except Exception:
                            broken = True
                    if broken:
                        if self._write_conn is db:
                            self._write_conn = None
                        await self._close_conn_quietly(db)
                    else:
                        db.row_factory = None
            return

        await self._ensure_pool_ready()
        pool = self._read_pool
        db: Optional[aiosqlite.Connection] = None
        if pool is not None and not pool.empty():
            try:
                db = pool.get_nowait()
            except asyncio.QueueEmpty:
                db = None
        if db is None:
            db = await self._open_configured_connection(enable_wal=False)
            self._pool_db_stat = self._current_file_stat()

        broken = False
        try:
            yield db
        except (asyncio.CancelledError, sqlite3.ProgrammingError, sqlite3.OperationalError):
            broken = True
            raise
        finally:
            if not broken:
                db.row_factory = None
                current_pool = self._read_pool
                if current_pool is pool and current_pool is not None:
                    try:
                        current_pool.put_nowait(db)
                        db = None
                    except asyncio.QueueFull:
                        pass
            if db is not None:
                await self._close_conn_quietly(db)

    async def _table_exists(self, db, table_name: str) -> bool:
        """Check if a table exists in the database"""
        cursor = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        result = await cursor.fetchone()
        return result is not None

    async def _column_exists(self, db, table_name: str, column_name: str) -> bool:
        """Check if a column exists in a table"""
        try:
            cursor = await db.execute(f"PRAGMA table_info({table_name})")
            columns = await cursor.fetchall()
            return any(col[1] == column_name for col in columns)
        except:
            return False

    async def _ensure_config_rows(self, db, config_dict: dict = None):
        """Ensure all config tables have their default rows

        Args:
            db: Database connection
            config_dict: Configuration dictionary from setting.toml (optional)
                        If None, use default values instead of reading from TOML.
        """
        # Ensure admin_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM admin_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            admin_username = "admin"
            admin_password = "admin"
            api_key = "han1234"
            error_ban_threshold = 3

            if config_dict:
                global_config = config_dict.get("global", {})
                admin_username = global_config.get("admin_username", "admin")
                admin_password = global_config.get("admin_password", "admin")
                api_key = global_config.get("api_key", "han1234")

                admin_config = config_dict.get("admin", {})
                error_ban_threshold = admin_config.get("error_ban_threshold", 3)

            await db.execute(
                """
                INSERT INTO admin_config (id, username, password, api_key, error_ban_threshold)
                VALUES (1, ?, ?, ?, ?)
            """,
                (admin_username, admin_password, api_key, error_ban_threshold),
            )

        # Ensure proxy_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM proxy_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            proxy_enabled = False
            proxy_url = None
            media_proxy_enabled = False
            media_proxy_url = None

            if config_dict:
                proxy_config = config_dict.get("proxy", {})
                proxy_enabled = proxy_config.get("proxy_enabled", False)
                proxy_url = proxy_config.get("proxy_url", "")
                proxy_url = proxy_url if proxy_url else None
                media_proxy_enabled = proxy_config.get(
                    "media_proxy_enabled",
                    proxy_config.get("image_io_proxy_enabled", False),
                )
                media_proxy_url = proxy_config.get(
                    "media_proxy_url", proxy_config.get("image_io_proxy_url", "")
                )
                media_proxy_url = media_proxy_url if media_proxy_url else None

            await db.execute(
                """
                INSERT INTO proxy_config (id, enabled, proxy_url, media_proxy_enabled, media_proxy_url)
                VALUES (1, ?, ?, ?, ?)
            """,
                (proxy_enabled, proxy_url, media_proxy_enabled, media_proxy_url),
            )

        # Ensure generation_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM generation_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            image_timeout = 300
            video_timeout = 1500
            max_retries = 3

            if config_dict:
                generation_config = config_dict.get("generation", {})
                flow_config = config_dict.get("flow", {})
                image_timeout = generation_config.get("image_timeout", 300)
                video_timeout = generation_config.get("video_timeout", 1500)
                max_retries = flow_config.get("max_retries", 3)

            try:
                max_retries = max(1, int(max_retries))
            except Exception:
                max_retries = 3

            await db.execute(
                """
                INSERT INTO generation_config (id, image_timeout, video_timeout, max_retries)
                VALUES (1, ?, ?, ?)
            """,
                (image_timeout, video_timeout, max_retries),
            )

        # Ensure call_logic_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM call_logic_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            call_mode = "default"
            polling_mode_enabled = False

            if config_dict:
                call_logic_config = config_dict.get("call_logic", {})
                call_mode = call_logic_config.get("call_mode", "default")
                if call_mode not in ("default", "polling"):
                    polling_mode_enabled = call_logic_config.get(
                        "polling_mode_enabled", False
                    )
                    call_mode = "polling" if polling_mode_enabled else "default"
                else:
                    polling_mode_enabled = call_mode == "polling"

            await db.execute(
                """
                INSERT INTO call_logic_config (id, call_mode, polling_mode_enabled)
                VALUES (1, ?, ?)
            """,
                (call_mode, polling_mode_enabled),
            )

        # Ensure cache_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM cache_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            cache_enabled = False
            cache_timeout = 7200
            cache_base_url = None

            if config_dict:
                cache_config = config_dict.get("cache", {})
                cache_enabled = cache_config.get("enabled", False)
                cache_timeout = cache_config.get("timeout", 7200)
                cache_base_url = cache_config.get("base_url", "")
                # Convert empty string to None
                cache_base_url = cache_base_url if cache_base_url else None

            await db.execute(
                """
                INSERT INTO cache_config (id, cache_enabled, cache_timeout, cache_base_url)
                VALUES (1, ?, ?, ?)
            """,
                (cache_enabled, cache_timeout, cache_base_url),
            )

        # Ensure debug_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM debug_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            debug_enabled = False
            log_requests = True
            log_responses = True
            mask_token = True

            if config_dict:
                debug_config = config_dict.get("debug", {})
                debug_enabled = debug_config.get("enabled", False)
                log_requests = debug_config.get("log_requests", True)
                log_responses = debug_config.get("log_responses", True)
                mask_token = debug_config.get("mask_token", True)

            await db.execute(
                """
                INSERT INTO debug_config (id, enabled, log_requests, log_responses, mask_token)
                VALUES (1, ?, ?, ?, ?)
            """,
                (debug_enabled, log_requests, log_responses, mask_token),
            )

        # Ensure captcha_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM captcha_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            captcha_method = "yescaptcha"
            yescaptcha_api_key = ""
            yescaptcha_base_url = "https://api.yescaptcha.com"
            yescaptcha_task_type = DEFAULT_YESCAPTCHA_TASK_TYPE
            twocaptcha_api_key = ""
            twocaptcha_base_url = "https://api.2captcha.com"
            remote_browser_base_url = ""
            remote_browser_api_key = ""
            remote_browser_timeout = 60
            browser_count = 1
            personal_project_pool_size = 4
            personal_max_resident_tabs = 5
            browser_personal_fresh_restart_every_n_solves = 10
            personal_idle_tab_ttl_seconds = 600

            if config_dict:
                captcha_config = config_dict.get("captcha", {})
                captcha_method = captcha_config.get("captcha_method", "yescaptcha")
                yescaptcha_api_key = captcha_config.get("yescaptcha_api_key", "")
                yescaptcha_base_url = captcha_config.get(
                    "yescaptcha_base_url", "https://api.yescaptcha.com"
                )
                yescaptcha_task_type = normalize_yescaptcha_task_type(
                    captcha_config.get("yescaptcha_task_type")
                )
                twocaptcha_api_key = captcha_config.get("twocaptcha_api_key", "")
                twocaptcha_base_url = captcha_config.get(
                    "twocaptcha_base_url", "https://api.2captcha.com"
                )
                remote_browser_base_url = captcha_config.get(
                    "remote_browser_base_url", ""
                )
                remote_browser_api_key = captcha_config.get(
                    "remote_browser_api_key", ""
                )
                remote_browser_timeout = captcha_config.get(
                    "remote_browser_timeout", 60
                )
                browser_count = captcha_config.get("browser_count", 1)
                personal_project_pool_size = captcha_config.get(
                    "personal_project_pool_size", 4
                )
                personal_max_resident_tabs = captcha_config.get(
                    "personal_max_resident_tabs", 5
                )
                browser_personal_fresh_restart_every_n_solves = captcha_config.get(
                    "browser_personal_fresh_restart_every_n_solves", 10
                )
                personal_idle_tab_ttl_seconds = captcha_config.get(
                    "personal_idle_tab_ttl_seconds", 600
                )
            try:
                remote_browser_timeout = max(5, int(remote_browser_timeout))
            except Exception:
                remote_browser_timeout = 60
            try:
                browser_count = max(1, int(browser_count))
            except Exception:
                browser_count = 1
            try:
                personal_project_pool_size = max(
                    1, min(50, int(personal_project_pool_size))
                )
            except Exception:
                personal_project_pool_size = 4
            try:
                personal_max_resident_tabs = max(
                    1, min(50, int(personal_max_resident_tabs))
                )
            except Exception:
                personal_max_resident_tabs = 5
            try:
                browser_personal_fresh_restart_every_n_solves = max(
                    0, int(browser_personal_fresh_restart_every_n_solves)
                )
            except Exception:
                browser_personal_fresh_restart_every_n_solves = 10
            try:
                personal_idle_tab_ttl_seconds = max(
                    60, int(personal_idle_tab_ttl_seconds)
                )
            except Exception:
                personal_idle_tab_ttl_seconds = 600

            await db.execute(
                """
                INSERT INTO captcha_config (
                    id, captcha_method, yescaptcha_api_key, yescaptcha_base_url,
                    yescaptcha_task_type,
                    remote_browser_base_url, remote_browser_api_key, remote_browser_timeout,
                    browser_count, personal_project_pool_size,
                    personal_max_resident_tabs, browser_personal_fresh_restart_every_n_solves,
                    personal_idle_tab_ttl_seconds, twocaptcha_api_key, twocaptcha_base_url
                )
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                captcha_method,
                yescaptcha_api_key,
                yescaptcha_base_url,
                yescaptcha_task_type,
                remote_browser_base_url,
                remote_browser_api_key,
                remote_browser_timeout,
                browser_count,
                personal_project_pool_size,
                personal_max_resident_tabs,
                browser_personal_fresh_restart_every_n_solves,
                personal_idle_tab_ttl_seconds,
                twocaptcha_api_key,
                twocaptcha_base_url,
                ),
            )

        # 清理历史版本的邮箱不匹配报错记录（现在邮箱按 Flow 页面自动更正）
        try:
            await db.execute(
                "UPDATE tokens SET last_st_refresh_result = '' "
                "WHERE last_st_refresh_result LIKE '%登录账号与当前%'"
            )
        except Exception:
            pass

        # Ensure plugin_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM plugin_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            await db.execute("""
                INSERT INTO plugin_config (id, connection_token, auto_enable_on_update)
                VALUES (1, '', 1)
            """)

        # Ensure token_refresh_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM token_refresh_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            await db.execute("""
                INSERT INTO token_refresh_config (id, enabled, refresh_interval_minutes)
                VALUES (1, 1, 30)
            """)

    async def check_and_migrate_db(self, config_dict: dict = None):
        """Check database integrity and perform migrations if needed

        This method is called during upgrade mode to:
        1. Create missing tables (if they don't exist)
        2. Add missing columns to existing tables
        3. Ensure all config tables have default rows

        Args:
            config_dict: Configuration dictionary from setting.toml (optional)
                        Used only to initialize missing config rows with default values.
                        Existing config rows will NOT be overwritten.
        """
        async with self._connect(write=True) as db:
            print("Checking database integrity and performing migrations...")
            await db.execute("PRAGMA journal_mode = WAL")
            await db.execute("PRAGMA synchronous = NORMAL")

            # ========== Step 1: Create missing tables ==========
            # Check and create cache_config table if missing
            if not await self._table_exists(db, "cache_config"):
                print("  ✓ Creating missing table: cache_config")
                await db.execute("""
                    CREATE TABLE cache_config (
                        id INTEGER PRIMARY KEY DEFAULT 1,
                        cache_enabled BOOLEAN DEFAULT 0,
                        cache_timeout INTEGER DEFAULT 7200,
                        cache_base_url TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

            # Check and create proxy_config table if missing
            if not await self._table_exists(db, "proxy_config"):
                print("  ✓ Creating missing table: proxy_config")
                await db.execute("""
                    CREATE TABLE proxy_config (
                        id INTEGER PRIMARY KEY DEFAULT 1,
                        enabled BOOLEAN DEFAULT 0,
                        proxy_url TEXT,
                        media_proxy_enabled BOOLEAN DEFAULT 0,
                        media_proxy_url TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

            # Check and create call_logic_config table if missing
            if not await self._table_exists(db, "call_logic_config"):
                print("  Creating missing table: call_logic_config")
                await db.execute("""
                    CREATE TABLE call_logic_config (
                        id INTEGER PRIMARY KEY DEFAULT 1,
                        call_mode TEXT DEFAULT 'default',
                        polling_mode_enabled BOOLEAN DEFAULT 0,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

            # Check and create captcha_config table if missing
            if not await self._table_exists(db, "captcha_config"):
                print("  ✓ Creating missing table: captcha_config")
                await db.execute("""
                    CREATE TABLE captcha_config (
                        id INTEGER PRIMARY KEY DEFAULT 1,
                        captcha_method TEXT DEFAULT 'yescaptcha',
                        yescaptcha_api_key TEXT DEFAULT '',
                        yescaptcha_base_url TEXT DEFAULT 'https://api.yescaptcha.com',
                        yescaptcha_task_type TEXT DEFAULT 'RecaptchaV3TaskProxylessM1S9',
                        capmonster_api_key TEXT DEFAULT '',
                        capmonster_base_url TEXT DEFAULT 'https://api.capmonster.cloud',
                        ezcaptcha_api_key TEXT DEFAULT '',
                        ezcaptcha_base_url TEXT DEFAULT 'https://api.ez-captcha.com',
                        capsolver_api_key TEXT DEFAULT '',
                        capsolver_base_url TEXT DEFAULT 'https://api.capsolver.com',
                        captcharun_api_key TEXT DEFAULT '',
                        captcharun_base_url TEXT DEFAULT 'https://api.captcha-run.com',
                        twocaptcha_api_key TEXT DEFAULT '',
                        twocaptcha_base_url TEXT DEFAULT 'https://api.2captcha.com',
                        remote_browser_base_url TEXT DEFAULT '',
                        remote_browser_api_key TEXT DEFAULT '',
                        remote_browser_timeout INTEGER DEFAULT 60,
                        website_key TEXT DEFAULT '6LdsFiUsAAAAAIjVDZcuLhaHiDn5nnHVXVRQGeMV',
                        page_action TEXT DEFAULT 'IMAGE_GENERATION',
                        browser_proxy_enabled BOOLEAN DEFAULT 0,
                        browser_proxy_url TEXT,
                        browser_count INTEGER DEFAULT 1,
                        personal_project_pool_size INTEGER DEFAULT 4,
                        personal_max_resident_tabs INTEGER DEFAULT 5,
                        browser_personal_fresh_restart_every_n_solves INTEGER DEFAULT 10,
                        personal_idle_tab_ttl_seconds INTEGER DEFAULT 600,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

            # Check and create plugin_config table if missing
            if not await self._table_exists(db, "plugin_config"):
                print("  ✓ Creating missing table: plugin_config")
                await db.execute("""
                    CREATE TABLE plugin_config (
                        id INTEGER PRIMARY KEY DEFAULT 1,
                        connection_token TEXT DEFAULT '',
                        auto_enable_on_update BOOLEAN DEFAULT 1,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

            if not await self._table_exists(db, "token_refresh_config"):
                print("  ✓ Creating missing table: token_refresh_config")
                await db.execute("""
                    CREATE TABLE token_refresh_config (
                        id INTEGER PRIMARY KEY DEFAULT 1,
                        enabled BOOLEAN DEFAULT 1,
                        refresh_interval_minutes INTEGER DEFAULT 30,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

            # ========== Step 2: Add missing columns to existing tables ==========
            # Check and add missing columns to tokens table
            if await self._table_exists(db, "tokens"):
                columns_to_add = [
                    ("at", "TEXT"),  # Access Token
                    ("at_expires", "TIMESTAMP"),  # AT expiration time
                    ("credits", "INTEGER DEFAULT 0"),  # Balance
                    ("user_paygate_tier", "TEXT"),  # User tier
                    ("current_project_id", "TEXT"),  # Current project UUID
                    ("current_project_name", "TEXT"),  # Project name
                    ("image_enabled", "BOOLEAN DEFAULT 1"),
                    ("video_enabled", "BOOLEAN DEFAULT 1"),
                    ("image_concurrency", "INTEGER DEFAULT -1"),
                    ("video_concurrency", "INTEGER DEFAULT -1"),
                    ("captcha_proxy_url", "TEXT"),  # token级打码代理
                    ("extension_route_key", "TEXT"),  # extension 模式路由键
                    ("protocol_mode", "TEXT DEFAULT 'session'"),  # ST 刷新模式
                    ("google_cookies", "TEXT DEFAULT ''"),  # 协议登录 Google Cookies
                    ("login_account", "TEXT DEFAULT ''"),  # 协议登录账号提示
                    ("login_password", "TEXT DEFAULT ''"),  # 预留
                    ("proxy_url", "TEXT DEFAULT ''"),  # 协议刷新代理
                    ("auto_refresh_enabled", "BOOLEAN DEFAULT 1"),
                    ("refresh_interval_minutes", "INTEGER DEFAULT 30"),
                    ("last_st_refresh_at", "TIMESTAMP"),
                    ("last_st_refresh_result", "TEXT DEFAULT ''"),
                    ("ban_reason", "TEXT"),  # 禁用原因
                    ("banned_at", "TIMESTAMP"),  # 禁用时间
                ]

                for col_name, col_type in columns_to_add:
                    if not await self._column_exists(db, "tokens", col_name):
                        try:
                            await db.execute(
                                f"ALTER TABLE tokens ADD COLUMN {col_name} {col_type}"
                            )
                            print(f"  ✓ Added column '{col_name}' to tokens table")
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            # Check and add missing columns to admin_config table
            if await self._table_exists(db, "admin_config"):
                if not await self._column_exists(
                    db, "admin_config", "error_ban_threshold"
                ):
                    try:
                        await db.execute(
                            "ALTER TABLE admin_config ADD COLUMN error_ban_threshold INTEGER DEFAULT 3"
                        )
                        print(
                            "  ✓ Added column 'error_ban_threshold' to admin_config table"
                        )
                    except Exception as e:
                        print(f"  ✗ Failed to add column 'error_ban_threshold': {e}")

            # Check and add missing columns to proxy_config table
            if await self._table_exists(db, "proxy_config"):
                proxy_columns_to_add = [
                    ("media_proxy_enabled", "BOOLEAN DEFAULT 0"),
                    ("media_proxy_url", "TEXT"),
                ]

                for col_name, col_type in proxy_columns_to_add:
                    if not await self._column_exists(db, "proxy_config", col_name):
                        try:
                            await db.execute(
                                f"ALTER TABLE proxy_config ADD COLUMN {col_name} {col_type}"
                            )
                            print(
                                f"  ✓ Added column '{col_name}' to proxy_config table"
                            )
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            # Check and add missing columns to generation_config table
            if await self._table_exists(db, "generation_config"):
                generation_columns_to_add = [
                    ("max_retries", "INTEGER DEFAULT 3"),
                ]

                for col_name, col_type in generation_columns_to_add:
                    if not await self._column_exists(db, "generation_config", col_name):
                        try:
                            await db.execute(
                                f"ALTER TABLE generation_config ADD COLUMN {col_name} {col_type}"
                            )
                            print(
                                f"  ✓ Added column '{col_name}' to generation_config table"
                            )
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            # Check and add missing columns to captcha_config table
            if await self._table_exists(db, "captcha_config"):
                captcha_columns_to_add = [
                    ("browser_proxy_enabled", "BOOLEAN DEFAULT 0"),
                    ("browser_proxy_url", "TEXT"),
                    (
                        "yescaptcha_task_type",
                        "TEXT DEFAULT 'RecaptchaV3TaskProxylessM1S9'",
                    ),
                    ("capmonster_api_key", "TEXT DEFAULT ''"),
                    (
                        "capmonster_base_url",
                        "TEXT DEFAULT 'https://api.capmonster.cloud'",
                    ),
                    ("ezcaptcha_api_key", "TEXT DEFAULT ''"),
                    ("ezcaptcha_base_url", "TEXT DEFAULT 'https://api.ez-captcha.com'"),
                    ("capsolver_api_key", "TEXT DEFAULT ''"),
                    ("capsolver_base_url", "TEXT DEFAULT 'https://api.capsolver.com'"),
                    ("twocaptcha_api_key", "TEXT DEFAULT ''"),
                    ("twocaptcha_base_url", "TEXT DEFAULT 'https://api.2captcha.com'"),
                    ("captcharun_api_key", "TEXT DEFAULT ''"),
                    (
                        "captcharun_base_url",
                        "TEXT DEFAULT 'https://api.captcha-run.com'",
                    ),
                    ("browser_count", "INTEGER DEFAULT 1"),
                    ("remote_browser_base_url", "TEXT DEFAULT ''"),
                    ("remote_browser_api_key", "TEXT DEFAULT ''"),
                    ("remote_browser_timeout", "INTEGER DEFAULT 60"),
                ]

                for col_name, col_type in captcha_columns_to_add:
                    if not await self._column_exists(db, "captcha_config", col_name):
                        try:
                            await db.execute(
                                f"ALTER TABLE captcha_config ADD COLUMN {col_name} {col_type}"
                            )
                            print(
                                f"  ✓ Added column '{col_name}' to captcha_config table"
                            )
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            # Check and add missing columns to token_stats table
            if await self._table_exists(db, "token_stats"):
                stats_columns_to_add = [
                    ("today_image_count", "INTEGER DEFAULT 0"),
                    ("today_video_count", "INTEGER DEFAULT 0"),
                    ("today_error_count", "INTEGER DEFAULT 0"),
                    ("today_date", "DATE"),
                    ("consecutive_error_count", "INTEGER DEFAULT 0"),  # 🆕 连续错误计数
                ]

                for col_name, col_type in stats_columns_to_add:
                    if not await self._column_exists(db, "token_stats", col_name):
                        try:
                            await db.execute(
                                f"ALTER TABLE token_stats ADD COLUMN {col_name} {col_type}"
                            )
                            print(f"  ✓ Added column '{col_name}' to token_stats table")
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            # Check and add missing columns to plugin_config table
            if await self._table_exists(db, "plugin_config"):
                plugin_columns_to_add = [
                    ("auto_enable_on_update", "BOOLEAN DEFAULT 1"),  # 默认开启
                ]

                for col_name, col_type in plugin_columns_to_add:
                    if not await self._column_exists(db, "plugin_config", col_name):
                        try:
                            await db.execute(
                                f"ALTER TABLE plugin_config ADD COLUMN {col_name} {col_type}"
                            )
                            print(
                                f"  ✓ Added column '{col_name}' to plugin_config table"
                            )
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            if await self._table_exists(db, "token_refresh_config"):
                token_refresh_columns_to_add = [
                    ("enabled", "BOOLEAN DEFAULT 1"),
                    ("refresh_interval_minutes", "INTEGER DEFAULT 30"),
                    ("updated_at", "TIMESTAMP DEFAULT CURRENT_TIMESTAMP"),
                ]

                for col_name, col_type in token_refresh_columns_to_add:
                    if not await self._column_exists(
                        db, "token_refresh_config", col_name
                    ):
                        try:
                            await db.execute(
                                f"ALTER TABLE token_refresh_config ADD COLUMN {col_name} {col_type}"
                            )
                            print(
                                f"  ✓ Added column '{col_name}' to token_refresh_config table"
                            )
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            # Check and add missing columns to captcha_config table
            if await self._table_exists(db, "captcha_config"):
                captcha_columns_to_add = [
                    ("personal_project_pool_size", "INTEGER DEFAULT 4"),
                    ("personal_max_resident_tabs", "INTEGER DEFAULT 5"),
                    (
                        "browser_personal_fresh_restart_every_n_solves",
                        "INTEGER DEFAULT 10",
                    ),
                    ("personal_idle_tab_ttl_seconds", "INTEGER DEFAULT 600"),
                ]

                for col_name, col_type in captcha_columns_to_add:
                    if not await self._column_exists(db, "captcha_config", col_name):
                        try:
                            await db.execute(
                                f"ALTER TABLE captcha_config ADD COLUMN {col_name} {col_type}"
                            )
                            print(
                                f"  ✓ Added column '{col_name}' to captcha_config table"
                            )
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            # ========== Step 3: Ensure all config tables have default rows ==========
            # Note: This will NOT overwrite existing config rows
            # It only ensures missing rows are created with default values from setting.toml
            await self._ensure_config_rows(db, config_dict=config_dict)

            await db.commit()
            print("Database migration check completed.")

    async def init_db(self):
        """Initialize database tables"""
        async with self._connect(write=True) as db:
            await db.execute("PRAGMA journal_mode = WAL")
            await db.execute("PRAGMA synchronous = NORMAL")
            # Tokens table (Flow2API版本)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS tokens (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    st TEXT UNIQUE NOT NULL,
                    at TEXT,
                    at_expires TIMESTAMP,
                    email TEXT NOT NULL,
                    name TEXT,
                    remark TEXT,
                    is_active BOOLEAN DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_used_at TIMESTAMP,
                    use_count INTEGER DEFAULT 0,
                    credits INTEGER DEFAULT 0,
                    user_paygate_tier TEXT,
                    current_project_id TEXT,
                    current_project_name TEXT,
                    image_enabled BOOLEAN DEFAULT 1,
                    video_enabled BOOLEAN DEFAULT 1,
                    image_concurrency INTEGER DEFAULT -1,
                    video_concurrency INTEGER DEFAULT -1,
                    captcha_proxy_url TEXT,
                    extension_route_key TEXT,
                    protocol_mode TEXT DEFAULT 'session',
                    google_cookies TEXT DEFAULT '',
                    login_account TEXT DEFAULT '',
                    login_password TEXT DEFAULT '',
                    proxy_url TEXT DEFAULT '',
                    auto_refresh_enabled BOOLEAN DEFAULT 1,
                    refresh_interval_minutes INTEGER DEFAULT 30,
                    last_st_refresh_at TIMESTAMP,
                    last_st_refresh_result TEXT DEFAULT '',
                    ban_reason TEXT,
                    banned_at TIMESTAMP
                )
            """)

            # Projects table (新增)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id TEXT UNIQUE NOT NULL,
                    token_id INTEGER NOT NULL,
                    project_name TEXT NOT NULL,
                    tool_name TEXT DEFAULT 'PINHOLE',
                    is_active BOOLEAN DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (token_id) REFERENCES tokens(id)
                )
            """)

            # Token stats table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS token_stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token_id INTEGER NOT NULL,
                    image_count INTEGER DEFAULT 0,
                    video_count INTEGER DEFAULT 0,
                    success_count INTEGER DEFAULT 0,
                    error_count INTEGER DEFAULT 0,
                    last_success_at TIMESTAMP,
                    last_error_at TIMESTAMP,
                    today_image_count INTEGER DEFAULT 0,
                    today_video_count INTEGER DEFAULT 0,
                    today_error_count INTEGER DEFAULT 0,
                    today_date DATE,
                    consecutive_error_count INTEGER DEFAULT 0,
                    FOREIGN KEY (token_id) REFERENCES tokens(id)
                )
            """)

            # Tasks table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT UNIQUE NOT NULL,
                    token_id INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'processing',
                    progress INTEGER DEFAULT 0,
                    result_urls TEXT,
                    error_message TEXT,
                    scene_id TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    completed_at TIMESTAMP,
                    FOREIGN KEY (token_id) REFERENCES tokens(id)
                )
            """)

            # Request logs table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS request_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token_id INTEGER,
                    operation TEXT NOT NULL,
                    request_body TEXT,
                    response_body TEXT,
                    status_code INTEGER NOT NULL,
                    duration FLOAT NOT NULL,
                    status_text TEXT DEFAULT '',
                    progress INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (token_id) REFERENCES tokens(id)
                )
            """)

            # Admin config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS admin_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    username TEXT DEFAULT 'admin',
                    password TEXT DEFAULT 'admin',
                    api_key TEXT DEFAULT 'han1234',
                    error_ban_threshold INTEGER DEFAULT 3,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Proxy config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS proxy_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    enabled BOOLEAN DEFAULT 0,
                    proxy_url TEXT,
                    media_proxy_enabled BOOLEAN DEFAULT 0,
                    media_proxy_url TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Generation config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS generation_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    image_timeout INTEGER DEFAULT 300,
                    video_timeout INTEGER DEFAULT 1500,
                    max_retries INTEGER DEFAULT 3,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Call logic config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS call_logic_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    call_mode TEXT DEFAULT 'default',
                    polling_mode_enabled BOOLEAN DEFAULT 0,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Cache config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS cache_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    cache_enabled BOOLEAN DEFAULT 0,
                    cache_timeout INTEGER DEFAULT 7200,
                    cache_base_url TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Debug config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS debug_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    enabled BOOLEAN DEFAULT 0,
                    log_requests BOOLEAN DEFAULT 1,
                    log_responses BOOLEAN DEFAULT 1,
                    mask_token BOOLEAN DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Captcha config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS captcha_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    captcha_method TEXT DEFAULT 'yescaptcha',
                    yescaptcha_api_key TEXT DEFAULT '',
                    yescaptcha_base_url TEXT DEFAULT 'https://api.yescaptcha.com',
                    yescaptcha_task_type TEXT DEFAULT 'RecaptchaV3TaskProxylessM1S9',
                    capmonster_api_key TEXT DEFAULT '',
                    capmonster_base_url TEXT DEFAULT 'https://api.capmonster.cloud',
                    ezcaptcha_api_key TEXT DEFAULT '',
                    ezcaptcha_base_url TEXT DEFAULT 'https://api.ez-captcha.com',
                    capsolver_api_key TEXT DEFAULT '',
                    capsolver_base_url TEXT DEFAULT 'https://api.capsolver.com',
                    captcharun_api_key TEXT DEFAULT '',
                    captcharun_base_url TEXT DEFAULT 'https://api.captcha-run.com',
                    twocaptcha_api_key TEXT DEFAULT '',
                    twocaptcha_base_url TEXT DEFAULT 'https://api.2captcha.com',
                    remote_browser_base_url TEXT DEFAULT '',
                    remote_browser_api_key TEXT DEFAULT '',
                    remote_browser_timeout INTEGER DEFAULT 60,
                    website_key TEXT DEFAULT '6LdsFiUsAAAAAIjVDZcuLhaHiDn5nnHVXVRQGeMV',
                    page_action TEXT DEFAULT 'IMAGE_GENERATION',

                    browser_proxy_enabled BOOLEAN DEFAULT 0,
                    browser_proxy_url TEXT,
                    browser_count INTEGER DEFAULT 1,
                    personal_project_pool_size INTEGER DEFAULT 4,
                    personal_max_resident_tabs INTEGER DEFAULT 5,
                    browser_personal_fresh_restart_every_n_solves INTEGER DEFAULT 10,
                    personal_idle_tab_ttl_seconds INTEGER DEFAULT 600,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Plugin config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS plugin_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    connection_token TEXT DEFAULT '',
                    auto_enable_on_update BOOLEAN DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS token_refresh_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    enabled BOOLEAN DEFAULT 1,
                    refresh_interval_minutes INTEGER DEFAULT 30,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS video_media_origins (
                    media_id TEXT PRIMARY KEY,
                    token_id INTEGER,
                    project_id TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS uploaded_image_cache (
                    token_id INTEGER NOT NULL,
                    project_id TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    media_id TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (token_id, project_id, sha256)
                )
            """)

            # Create indexes
            await db.execute("CREATE INDEX IF NOT EXISTS idx_task_id ON tasks(task_id)")
            await db.execute(
                "DROP INDEX IF EXISTS idx_video_media_origins_updated_at"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_video_media_origins_updated_at_media_id "
                "ON video_media_origins(updated_at, media_id)"
            )
            await db.execute("""
                CREATE TABLE IF NOT EXISTS media_origins (
                    media_id TEXT PRIMARY KEY,
                    token_id INTEGER NOT NULL,
                    project_id TEXT,
                    source TEXT DEFAULT 'unknown',
                    created_at INTEGER NOT NULL
                )
            """)
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_media_origins_created_at "
                "ON media_origins(created_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_uploaded_image_cache_updated_at "
                "ON uploaded_image_cache(updated_at, token_id, project_id, sha256)"
            )
            await db.execute("CREATE INDEX IF NOT EXISTS idx_token_st ON tokens(st)")
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_project_id ON projects(project_id)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_tokens_email ON tokens(email)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_tokens_is_active_last_used_at ON tokens(is_active, last_used_at)"
            )

            # Migrate request_logs table if needed
            await self._migrate_request_logs(db)

            # Request logs query indexes (列表按 created_at 排序 / token 过滤)
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_request_logs_created_at ON request_logs(created_at DESC)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_request_logs_token_id_created_at ON request_logs(token_id, created_at DESC)"
            )

            # Token stats lookup index
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_token_stats_token_id ON token_stats(token_id)"
            )

            await db.commit()

    async def _migrate_request_logs(self, db):
        """Migrate request_logs table from old schema to new schema"""
        try:
            has_model = await self._column_exists(db, "request_logs", "model")
            has_operation = await self._column_exists(db, "request_logs", "operation")

            if has_model and not has_operation:
                print("?? ?????request_logs???,????...")
                await db.execute("ALTER TABLE request_logs RENAME TO request_logs_old")
                await db.execute("""
                    CREATE TABLE request_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        token_id INTEGER,
                        operation TEXT NOT NULL,
                        request_body TEXT,
                        response_body TEXT,
                        status_code INTEGER NOT NULL,
                        duration FLOAT NOT NULL,
                        status_text TEXT DEFAULT '',
                        progress INTEGER DEFAULT 0,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (token_id) REFERENCES tokens(id)
                    )
                """)
                await db.execute("""
                    INSERT INTO request_logs (token_id, operation, request_body, status_code, duration, status_text, progress, created_at, updated_at)
                    SELECT
                        token_id,
                        model as operation,
                        json_object('model', model, 'prompt', substr(prompt, 1, 100)) as request_body,
                        CASE
                            WHEN status = 'completed' THEN 200
                            WHEN status = 'failed' THEN 500
                            ELSE 102
                        END as status_code,
                        response_time as duration,
                        CASE
                            WHEN status = 'completed' THEN 'completed'
                            WHEN status = 'failed' THEN 'failed'
                            ELSE 'processing'
                        END as status_text,
                        CASE
                            WHEN status = 'completed' THEN 100
                            WHEN status = 'failed' THEN 0
                            ELSE 0
                        END as progress,
                        created_at,
                        created_at
                    FROM request_logs_old
                """)
                await db.execute("DROP TABLE request_logs_old")
                print("? request_logs?????")

            if not await self._column_exists(db, "request_logs", "status_text"):
                await db.execute(
                    "ALTER TABLE request_logs ADD COLUMN status_text TEXT DEFAULT ''"
                )
            if not await self._column_exists(db, "request_logs", "progress"):
                await db.execute(
                    "ALTER TABLE request_logs ADD COLUMN progress INTEGER DEFAULT 0"
                )
            if not await self._column_exists(db, "request_logs", "updated_at"):
                await db.execute(
                    "ALTER TABLE request_logs ADD COLUMN updated_at TIMESTAMP"
                )
            await db.execute(
                "UPDATE request_logs SET updated_at = created_at WHERE updated_at IS NULL"
            )
        except Exception as e:
            print(f"?? request_logs?????: {e}")
            # Continue even if migration fails

    async def _ensure_token_identity_available(
        self,
        db,
        *,
        email: Optional[str] = None,
        login_account: Optional[str] = None,
        exclude_token_id: Optional[int] = None,
    ) -> None:
        identities = sorted(
            {
                str(value or "").strip().lower()
                for value in (email, login_account)
                if str(value or "").strip()
            }
        )
        if not identities:
            return
        clauses = []
        params: List[Any] = []
        for identity in identities:
            clauses.append(
                "(email = ? COLLATE NOCASE OR login_account = ? COLLATE NOCASE)"
            )
            params.extend((identity, identity))
        query = "SELECT id FROM tokens WHERE (" + " OR ".join(clauses) + ")"
        if exclude_token_id is not None:
            query += " AND id != ?"
            params.append(exclude_token_id)
        query += " LIMIT 1"
        cursor = await db.execute(query, params)
        if await cursor.fetchone():
            raise ValueError(f"账号已存在: {identities[0]}")

    # Token operations
    async def add_token(self, token: Token) -> int:
        """Add a new token"""
        async with self._connect(write=True) as db:
            await db.execute("BEGIN IMMEDIATE")
            await self._ensure_token_identity_available(
                db,
                email=token.email,
                login_account=token.login_account,
            )
            cursor = await db.execute(
                """
                INSERT INTO tokens (st, at, at_expires, email, name, remark, is_active,
                                   credits, user_paygate_tier, current_project_id, current_project_name,
                                   image_enabled, video_enabled, image_concurrency, video_concurrency,
                                   captcha_proxy_url, extension_route_key,
                                   protocol_mode, google_cookies, login_account, login_password,
                                   proxy_url, auto_refresh_enabled, refresh_interval_minutes,
                                   last_st_refresh_at, last_st_refresh_result)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    token.st,
                    token.at,
                    token.at_expires,
                    token.email,
                    token.name,
                    token.remark,
                    token.is_active,
                    token.credits,
                    token.user_paygate_tier,
                    token.current_project_id,
                    token.current_project_name,
                    token.image_enabled,
                    token.video_enabled,
                    token.image_concurrency,
                    token.video_concurrency,
                    token.captcha_proxy_url,
                    token.extension_route_key,
                    token.protocol_mode,
                    token.google_cookies,
                    token.login_account,
                    token.login_password,
                    token.proxy_url,
                    token.auto_refresh_enabled,
                    token.refresh_interval_minutes,
                    token.last_st_refresh_at,
                    token.last_st_refresh_result,
                ),
            )
            await db.commit()
            token_id = cursor.lastrowid

            # Create stats entry
            await db.execute(
                """
                INSERT INTO token_stats (token_id) VALUES (?)
            """,
                (token_id,),
            )
            await db.commit()

            return token_id

    async def get_token(self, token_id: int) -> Optional[Token]:
        """Get token by ID"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM tokens WHERE id = ?", (token_id,))
            row = await cursor.fetchone()
            if row:
                return Token(**dict(row))
            return None

    async def get_token_by_st(self, st: str) -> Optional[Token]:
        """Get token by ST"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM tokens WHERE st = ?", (st,))
            row = await cursor.fetchone()
            if row:
                return Token(**dict(row))
            return None

    async def get_token_by_email(self, email: str) -> Optional[Token]:
        """Get token by email"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT * FROM tokens
                WHERE email = ? COLLATE NOCASE
                   OR login_account = ? COLLATE NOCASE
                ORDER BY id DESC
                LIMIT 1
                """,
                (email, email),
            )
            row = await cursor.fetchone()
            if row:
                return Token(**dict(row))
            return None

    async def get_all_tokens(self) -> List[Token]:
        """Get all tokens"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM tokens ORDER BY created_at DESC")
            rows = await cursor.fetchall()
            return [Token(**dict(row)) for row in rows]

    async def get_all_tokens_with_stats(self) -> List[Dict[str, Any]]:
        """Get all tokens with merged statistics in one query"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            today = self._current_stats_date()
            cursor = await db.execute(
                """
                SELECT
                    t.*,
                    COALESCE(ts.image_count, 0) AS image_count,
                    COALESCE(ts.video_count, 0) AS video_count,
                    COALESCE(ts.error_count, 0) AS error_count,
                    COALESCE(CASE WHEN ts.today_date = ? THEN ts.today_image_count ELSE 0 END, 0) AS today_image_count,
                    COALESCE(CASE WHEN ts.today_date = ? THEN ts.today_video_count ELSE 0 END, 0) AS today_video_count,
                    COALESCE(CASE WHEN ts.today_date = ? THEN ts.today_error_count ELSE 0 END, 0) AS today_error_count,
                    COALESCE(ts.consecutive_error_count, 0) AS consecutive_error_count,
                    ts.last_error_at AS last_error_at
                FROM tokens t
                LEFT JOIN token_stats ts ON ts.token_id = t.id
                ORDER BY t.created_at DESC
            """,
                (today, today, today),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_dashboard_stats(self) -> Dict[str, int]:
        """Get dashboard counters with aggregated SQL queries"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            today = self._current_stats_date()

            token_cursor = await db.execute("""
                SELECT
                    COUNT(*) AS total_tokens,
                    COALESCE(SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END), 0) AS active_tokens
                FROM tokens
            """)
            token_row = await token_cursor.fetchone()

            stats_cursor = await db.execute(
                """
                SELECT
                    COALESCE(SUM(image_count), 0) AS total_images,
                    COALESCE(SUM(video_count), 0) AS total_videos,
                    COALESCE(SUM(error_count), 0) AS total_errors,
                    COALESCE(SUM(CASE WHEN today_date = ? THEN today_image_count ELSE 0 END), 0) AS today_images,
                    COALESCE(SUM(CASE WHEN today_date = ? THEN today_video_count ELSE 0 END), 0) AS today_videos,
                    COALESCE(SUM(CASE WHEN today_date = ? THEN today_error_count ELSE 0 END), 0) AS today_errors
                FROM token_stats
            """,
                (today, today, today),
            )
            stats_row = await stats_cursor.fetchone()

            token_data = dict(token_row) if token_row else {}
            stats_data = dict(stats_row) if stats_row else {}

            return {
                "total_tokens": int(token_data.get("total_tokens") or 0),
                "active_tokens": int(token_data.get("active_tokens") or 0),
                "total_images": int(stats_data.get("total_images") or 0),
                "total_videos": int(stats_data.get("total_videos") or 0),
                "total_errors": int(stats_data.get("total_errors") or 0),
                "today_images": int(stats_data.get("today_images") or 0),
                "today_videos": int(stats_data.get("today_videos") or 0),
                "today_errors": int(stats_data.get("today_errors") or 0),
            }

    async def get_system_info_stats(self) -> Dict[str, int]:
        """Get lightweight system counters used by admin dashboard"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("""
                SELECT
                    COUNT(*) AS total_tokens,
                    COALESCE(SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END), 0) AS active_tokens,
                    COALESCE(SUM(CASE WHEN is_active = 1 THEN credits ELSE 0 END), 0) AS total_credits
                FROM tokens
            """)
            row = await cursor.fetchone()
            data = dict(row) if row else {}
            return {
                "total_tokens": int(data.get("total_tokens") or 0),
                "active_tokens": int(data.get("active_tokens") or 0),
                "total_credits": int(data.get("total_credits") or 0),
            }

    async def get_active_tokens(self) -> List[Token]:
        """Get all active tokens"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM tokens WHERE is_active = 1 ORDER BY last_used_at ASC"
            )
            rows = await cursor.fetchall()
            return [Token(**dict(row)) for row in rows]

    async def update_token(self, token_id: int, **kwargs):
        """Update token fields"""
        async with self._connect(write=True) as db:
            if "email" in kwargs or "login_account" in kwargs:
                await db.execute("BEGIN IMMEDIATE")
                await self._ensure_token_identity_available(
                    db,
                    email=kwargs.get("email"),
                    login_account=kwargs.get("login_account"),
                    exclude_token_id=token_id,
                )
            updates = []
            params = []

            for key, value in kwargs.items():
                updates.append(f"{key} = ?")
                params.append(value)

            if updates:
                params.append(token_id)
                query = f"UPDATE tokens SET {', '.join(updates)} WHERE id = ?"
                await db.execute(query, params)
                await db.commit()

    @staticmethod
    def _build_preserve_paygate_tier_assignment(
        incoming_tier: Optional[str],
    ) -> Tuple[str, List[Any]]:
        """Build an atomic SQL assignment preserving confirmed high tiers in DB."""
        incoming_value = canonicalize_paygate_tier(incoming_tier)
        incoming_rank = (
            get_paygate_tier_rank(incoming_value) if incoming_value is not None else -1
        )
        higher_confirmed_tiers = [
            tier
            for tier in (PAYGATE_TIER_TIER1P5, PAYGATE_TIER_TWO)
            if get_paygate_tier_rank(tier) > incoming_rank
        ]
        if not higher_confirmed_tiers:
            return "user_paygate_tier = ?", [incoming_value]

        when_clauses: List[str] = []
        params: List[Any] = []
        for tier in higher_confirmed_tiers:
            when_clauses.append(
                "WHEN UPPER(TRIM(COALESCE(user_paygate_tier, ''))) = ? THEN ?"
            )
            params.extend([tier, tier])
        params.append(incoming_value)
        return (
            f"user_paygate_tier = CASE {' '.join(when_clauses)} ELSE ? END",
            params,
        )

    async def update_token_if_cookie_matches(
        self,
        token_id: int,
        expected_cookies: str,
        *,
        preserve_confirmed_paygate_tier: bool = False,
        expected_email: Any = _UNSET,
        expected_login_account: Any = _UNSET,
        **kwargs,
    ) -> bool:
        """Save a refresh without overwriting a newer account Cookie push or identity change."""
        allowed = {
            "google_cookies", "st", "at", "at_expires", "credits",
            "user_paygate_tier", "last_st_refresh_at", "last_st_refresh_result",
            "email", "login_account", "name",
        }
        if not kwargs or not set(kwargs).issubset(allowed):
            raise ValueError("Invalid cookie refresh fields")
        async with self._connect(write=True) as db:
            assignments: List[str] = []
            params: List[Any] = []
            for key, value in kwargs.items():
                if key == "user_paygate_tier" and preserve_confirmed_paygate_tier:
                    clause, clause_params = self._build_preserve_paygate_tier_assignment(
                        value
                    )
                    assignments.append(clause)
                    params.extend(clause_params)
                else:
                    assignments.append(f"{key} = ?")
                    params.append(value)

            where_clauses = ["id = ?", "COALESCE(google_cookies, '') = ?"]
            where_params: List[Any] = [token_id, expected_cookies or ""]
            if expected_email is not _UNSET:
                where_clauses.append("LOWER(TRIM(COALESCE(email, ''))) = ?")
                where_params.append(str(expected_email or "").strip().lower())
            if expected_login_account is not _UNSET:
                where_clauses.append("LOWER(TRIM(COALESCE(login_account, ''))) = ?")
                where_params.append(str(expected_login_account or "").strip().lower())

            cursor = await db.execute(
                f"UPDATE tokens SET {', '.join(assignments)} WHERE {' AND '.join(where_clauses)}",
                [*params, *where_params],
            )
            await db.commit()
            return cursor.rowcount > 0

    async def delete_token(self, token_id: int):
        """Delete token and related data"""
        async with self._connect(write=True) as db:
            await db.execute(
                "UPDATE request_logs SET token_id = NULL WHERE token_id = ?",
                (token_id,),
            )
            await db.execute("DELETE FROM tasks WHERE token_id = ?", (token_id,))
            await db.execute("DELETE FROM token_stats WHERE token_id = ?", (token_id,))
            await db.execute("DELETE FROM projects WHERE token_id = ?", (token_id,))
            await db.execute(
                "DELETE FROM uploaded_image_cache WHERE token_id = ?", (token_id,)
            )
            await db.execute("DELETE FROM tokens WHERE id = ?", (token_id,))
            await db.commit()
        _evict_uploaded_image_l1_cache(token_id=token_id)

    # Project operations
    async def add_project(self, project: Project) -> int:
        """Add a new project"""
        async with self._connect(write=True) as db:
            cursor = await db.execute(
                """
                INSERT INTO projects (project_id, token_id, project_name, tool_name, is_active)
                VALUES (?, ?, ?, ?, ?)
            """,
                (
                    project.project_id,
                    project.token_id,
                    project.project_name,
                    project.tool_name,
                    project.is_active,
                ),
            )
            await db.commit()
            return cursor.lastrowid

    async def get_project_by_id(self, project_id: str) -> Optional[Project]:
        """Get project by UUID"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM projects WHERE project_id = ?", (project_id,)
            )
            row = await cursor.fetchone()
            if row:
                return Project(**dict(row))
            return None

    async def list_active_projects(
        self, token_id: Optional[int] = None, *, project_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        query = """
            SELECT p.project_id, p.project_name, p.token_id,
                   p.project_id = t.current_project_id AS is_current
            FROM projects p JOIN tokens t ON t.id = p.token_id
            WHERE p.is_active = 1 AND t.is_active = 1
        """
        params = []
        if token_id is not None:
            query += " AND p.token_id = ?"
            params.append(token_id)
        if project_id is not None:
            query += " AND p.project_id = ?"
            params.append(project_id)
        query += " ORDER BY t.created_at DESC, t.id, p.id"
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(query, params)
            return [
                {**dict(row), "is_current": bool(row["is_current"])}
                async for row in cursor
            ]

    async def get_projects_by_token(self, token_id: int) -> List[Project]:
        """Get all projects for a token"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM projects WHERE token_id = ? ORDER BY created_at DESC",
                (token_id,),
            )
            rows = await cursor.fetchall()
            return [Project(**dict(row)) for row in rows]

    async def delete_project(self, project_id: str):
        """Delete project"""
        async with self._connect(write=True) as db:
            await db.execute(
                "DELETE FROM uploaded_image_cache WHERE project_id = ?", (project_id,)
            )
            await db.execute("DELETE FROM projects WHERE project_id = ?", (project_id,))
            await db.commit()
        _evict_uploaded_image_l1_cache(project_id=project_id)

    # Task operations
    async def create_task(self, task: Task) -> int:
        """Create a new task"""
        async with self._connect(write=True) as db:
            cursor = await db.execute(
                """
                INSERT INTO tasks (task_id, token_id, model, prompt, status, progress, scene_id)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    task.task_id,
                    task.token_id,
                    task.model,
                    task.prompt,
                    task.status,
                    task.progress,
                    task.scene_id,
                ),
            )
            await db.commit()
            return cursor.lastrowid

    async def get_task(self, task_id: str) -> Optional[Task]:
        """Get task by ID"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            )
            row = await cursor.fetchone()
            if row:
                task_dict = dict(row)
                # Parse result_urls from JSON
                if task_dict.get("result_urls"):
                    task_dict["result_urls"] = json.loads(task_dict["result_urls"])
                return Task(**task_dict)
            return None

    async def interrupt_video_polling(self, task_id: str) -> None:
        """Stop local tracking without overwriting a completed upstream result."""
        async with self._connect(write=True) as db:
            await db.execute(
                """
                UPDATE tasks SET status = 'failed', error_message = ?,
                    completed_at = CURRENT_TIMESTAMP
                WHERE task_id = ? AND status = 'processing'
                """,
                ("客户端连接已断开，已停止本地轮询，远端生成状态未知。", task_id),
            )
            await db.commit()

    async def update_task(self, task_id: str, **kwargs):
        """Update task"""
        async with self._connect(write=True) as db:
            updates = []
            params = []

            for key, value in kwargs.items():
                if value is not None:
                    # Convert list to JSON string for result_urls
                    if key == "result_urls" and isinstance(value, list):
                        value = json.dumps(value)
                    updates.append(f"{key} = ?")
                    params.append(value)

            if updates:
                params.append(task_id)
                query = f"UPDATE tasks SET {', '.join(updates)} WHERE task_id = ?"
                await db.execute(query, params)
                await db.commit()

    # Video media origin persistence (keeps video_media_id -> (token_id, project_id) across restarts)
    async def upsert_video_media_origin(
        self,
        media_id: str,
        token_id: Optional[int],
        project_id: str,
        max_entries: int = 5000,
    ) -> None:
        """Persist origin (token_id, project_id) for a generated video media ID."""
        normalized_media_id = str(media_id or "").strip()
        normalized_project_id = str(project_id or "").strip()
        if not normalized_media_id or not normalized_project_id:
            return

        now = time.time()
        async with self._connect(write=True) as db:
            await db.execute(
                """
                INSERT INTO video_media_origins (media_id, token_id, project_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(media_id) DO UPDATE SET
                    token_id = excluded.token_id,
                    project_id = excluded.project_id,
                    updated_at = excluded.updated_at
                """,
                (normalized_media_id, token_id, normalized_project_id, now),
            )
            if max_entries and max_entries > 0:
                cursor = await db.execute("SELECT COUNT(*) FROM video_media_origins")
                row = await cursor.fetchone()
                total_rows = int(row[0]) if row else 0
                if total_rows > max_entries:
                    await db.execute(
                        """
                        DELETE FROM video_media_origins
                        WHERE media_id IN (
                            SELECT media_id
                            FROM video_media_origins
                            ORDER BY updated_at ASC, media_id ASC
                            LIMIT ?
                        )
                        """,
                        (total_rows - max_entries,),
                    )
            await db.commit()

    async def save_media_origin(
        self,
        media_id: str,
        token_id: int,
        project_id: Optional[str] = None,
        source: str = "unknown",
        max_rows: int = 20000,
    ) -> None:
        """Persist media_id -> (token_id, project_id) ownership for multi-account routing."""
        cleaned = str(media_id or "").strip()
        if not cleaned or token_id is None:
            return
        now = int(time.time())
        async with self._connect(write=True) as db:
            await db.execute(
                """
                INSERT INTO media_origins (media_id, token_id, project_id, source, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(media_id) DO UPDATE SET
                    token_id = excluded.token_id,
                    project_id = COALESCE(excluded.project_id, media_origins.project_id),
                    source = excluded.source,
                    created_at = excluded.created_at
                """,
                (
                    cleaned,
                    int(token_id),
                    str(project_id or "").strip() or None,
                    str(source or "unknown"),
                    now,
                ),
            )
            if max_rows > 0:
                cursor = await db.execute("SELECT COUNT(*) FROM media_origins")
                row = await cursor.fetchone()
                total = int(row[0]) if row else 0
                if total > max_rows:
                    excess = total - max_rows
                    await db.execute(
                        """
                        DELETE FROM media_origins
                        WHERE media_id IN (
                            SELECT media_id FROM media_origins
                            ORDER BY created_at ASC, media_id ASC
                            LIMIT ?
                        )
                        """,
                        (excess,),
                    )
            await db.commit()

    async def get_media_origin(self, media_id: str) -> Optional[dict]:
        """Look up owning token_id and project_id for a Flow media_id."""
        cleaned = str(media_id or "").strip()
        if not cleaned:
            return None
        async with self._connect() as db:
            cursor = await db.execute(
                "SELECT media_id, token_id, project_id, source, created_at "
                "FROM media_origins WHERE media_id = ?",
                (cleaned,),
            )
            row = await cursor.fetchone()
            if not row:
                return None
            return {
                "media_id": row[0],
                "token_id": int(row[1]),
                "project_id": row[2],
                "source": row[3],
                "created_at": int(row[4]),
            }

    async def get_video_media_origin(
        self, media_id: str
    ) -> Optional[Tuple[Optional[int], str]]:
        """Look up persisted (token_id, project_id) for a video media ID."""
        normalized_media_id = str(media_id or "").strip()
        if not normalized_media_id:
            return None

        async with self._connect() as db:
            cursor = await db.execute(
                "SELECT token_id, project_id FROM video_media_origins WHERE media_id = ?",
                (normalized_media_id,),
            )
            row = await cursor.fetchone()
            if not row:
                return None
            project_id = str(row[1] or "").strip()
            if not project_id:
                return None
            token_id = int(row[0]) if row[0] is not None else None
            return (token_id, project_id)

    # Uploaded reference image cache (token_id, project_id, sha256) -> media_id
    async def get_uploaded_image_cache(
        self,
        token_id: int,
        project_id: str,
        sha256: str,
        *,
        max_age_seconds: Optional[int] = 1800,
        include_updated_at: bool = False,
    ) -> Optional[Union[str, Tuple[str, float]]]:
        """Look up cached media_id for (token_id, project_id, sha256) if unexpired."""
        if token_id is None:
            return None
        normalized_project_id = str(project_id or "").strip()
        normalized_sha256 = str(sha256 or "").strip().lower()
        if not normalized_project_id or not normalized_sha256:
            return None
        if max_age_seconds is not None and max_age_seconds <= 0:
            return None

        normalized_token_id = int(token_id)
        async with self._connect() as db:
            cursor = await db.execute(
                """
                SELECT media_id, updated_at
                FROM uploaded_image_cache
                WHERE token_id = ? AND project_id = ? AND sha256 = ?
                """,
                (normalized_token_id, normalized_project_id, normalized_sha256),
            )
            row = await cursor.fetchone()

        if not row:
            return None
        media_id = str(row[0] or "").strip()
        if not media_id:
            return None
        updated_at = float(row[1]) if row[1] is not None else 0.0
        if max_age_seconds is not None and (time.time() - updated_at) > float(
            max_age_seconds
        ):
            return None
        return (media_id, updated_at) if include_updated_at else media_id

    async def upsert_uploaded_image_cache(
        self,
        token_id: int,
        project_id: str,
        sha256: str,
        media_id: str,
        *,
        max_entries: Optional[int] = None,
    ) -> None:
        """Persist (token_id, project_id, sha256) -> media_id and prune oldest rows."""
        if max_entries is None:
            try:
                max_entries = max(
                    1000,
                    int(
                        os.environ.get("FLOW2API_UPLOAD_CACHE_MAX_ENTRIES", "20000")
                        or 20000
                    ),
                )
            except Exception:
                max_entries = 20000
        if token_id is None:
            return
        normalized_project_id = str(project_id or "").strip()
        normalized_sha256 = str(sha256 or "").strip().lower()
        normalized_media_id = str(media_id or "").strip()
        if not normalized_project_id or not normalized_sha256 or not normalized_media_id:
            return

        normalized_token_id = int(token_id)
        now = time.time()
        async with self._connect(write=True) as db:
            await db.execute(
                """
                INSERT INTO uploaded_image_cache (
                    token_id, project_id, sha256, media_id, updated_at
                )
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(token_id, project_id, sha256) DO UPDATE SET
                    media_id = excluded.media_id,
                    updated_at = excluded.updated_at
                """,
                (
                    normalized_token_id,
                    normalized_project_id,
                    normalized_sha256,
                    normalized_media_id,
                    now,
                ),
            )
            if max_entries and max_entries > 0:
                cursor = await db.execute("SELECT COUNT(*) FROM uploaded_image_cache")
                row = await cursor.fetchone()
                total_rows = int(row[0]) if row else 0
                if total_rows > max_entries:
                    await db.execute(
                        """
                        DELETE FROM uploaded_image_cache
                        WHERE rowid IN (
                            SELECT rowid
                            FROM uploaded_image_cache
                            ORDER BY updated_at ASC, token_id ASC, project_id ASC, sha256 ASC
                            LIMIT ?
                        )
                        """,
                        (total_rows - max_entries,),
                    )
            await db.commit()

    async def delete_uploaded_image_cache(
        self,
        token_id: int,
        project_id: str,
        sha256s: Union[str, Iterable[str]],
    ) -> int:
        """Delete cached media_id entries for stale-cache invalidation."""
        if token_id is None:
            return 0
        normalized_project_id = str(project_id or "").strip()
        raw_items = (sha256s,) if isinstance(sha256s, str) else (sha256s or ())
        hashes = list(
            dict.fromkeys(
                str(item or "").strip().lower()
                for item in raw_items
                if str(item or "").strip()
            )
        )
        if not normalized_project_id or not hashes:
            return 0

        normalized_token_id = int(token_id)
        deleted = 0
        async with self._connect(write=True) as db:
            chunk_size = 500
            for offset in range(0, len(hashes), chunk_size):
                chunk = hashes[offset : offset + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                cursor = await db.execute(
                    f"""
                    DELETE FROM uploaded_image_cache
                    WHERE token_id = ? AND project_id = ? AND sha256 IN ({placeholders})
                    """,
                    (normalized_token_id, normalized_project_id, *chunk),
                )
                deleted += max(0, int(cursor.rowcount or 0))
            await db.commit()
        return deleted

    async def prune_uploaded_image_cache(
        self,
        *,
        max_age_seconds: Optional[int] = None,
        max_entries: Optional[int] = None,
    ) -> int:
        """Remove expired and/or excess oldest entries from uploaded_image_cache."""
        deleted = 0
        async with self._connect(write=True) as db:
            if max_age_seconds is not None and max_age_seconds >= 0:
                cutoff = time.time() - float(max_age_seconds)
                cursor = await db.execute(
                    "DELETE FROM uploaded_image_cache WHERE updated_at < ?",
                    (cutoff,),
                )
                deleted += max(0, int(cursor.rowcount or 0))
            if max_entries is not None and max_entries >= 0:
                cursor = await db.execute("SELECT COUNT(*) FROM uploaded_image_cache")
                row = await cursor.fetchone()
                total_rows = int(row[0]) if row else 0
                if total_rows > max_entries:
                    cursor = await db.execute(
                        """
                        DELETE FROM uploaded_image_cache
                        WHERE rowid IN (
                            SELECT rowid
                            FROM uploaded_image_cache
                            ORDER BY updated_at ASC, token_id ASC, project_id ASC, sha256 ASC
                            LIMIT ?
                        )
                        """,
                        (total_rows - max_entries,),
                    )
                    deleted += max(0, int(cursor.rowcount or 0))
            await db.commit()
        return deleted

    # Token stats operations (kept for compatibility, now delegates to specific methods)
    async def increment_token_stats(self, token_id: int, stat_type: str):
        """Increment token statistics (delegates to specific methods)"""
        if stat_type == "image":
            await self.increment_image_count(token_id)
        elif stat_type == "video":
            await self.increment_video_count(token_id)
        elif stat_type == "error":
            await self.increment_error_count(token_id)

    async def get_token_stats(self, token_id: int) -> Optional[TokenStats]:
        """Get token statistics"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM token_stats WHERE token_id = ?", (token_id,)
            )
            row = await cursor.fetchone()
            if row:
                return TokenStats(**dict(row))
            return None

    async def increment_image_count(self, token_id: int):
        """Increment image generation count with daily reset"""
        async with self._connect(write=True) as db:
            today = self._current_stats_date()
            # Get current stats
            cursor = await db.execute(
                "SELECT today_date FROM token_stats WHERE token_id = ?", (token_id,)
            )
            row = await cursor.fetchone()

            # If date changed, reset all daily counters before recording today's image usage.
            if row and row[0] != today:
                await db.execute(
                    """
                    UPDATE token_stats
                    SET image_count = image_count + 1,
                        today_image_count = 1,
                        today_video_count = 0,
                        today_error_count = 0,
                        today_date = ?
                    WHERE token_id = ?
                """,
                    (today, token_id),
                )
            else:
                # Same day, just increment both
                await db.execute(
                    """
                    UPDATE token_stats
                    SET image_count = image_count + 1,
                        today_image_count = today_image_count + 1,
                        today_date = ?
                    WHERE token_id = ?
                """,
                    (today, token_id),
                )
            await db.commit()

    async def increment_video_count(self, token_id: int):
        """Increment video generation count with daily reset"""
        async with self._connect(write=True) as db:
            today = self._current_stats_date()
            # Get current stats
            cursor = await db.execute(
                "SELECT today_date FROM token_stats WHERE token_id = ?", (token_id,)
            )
            row = await cursor.fetchone()

            # If date changed, reset all daily counters before recording today's video usage.
            if row and row[0] != today:
                await db.execute(
                    """
                    UPDATE token_stats
                    SET video_count = video_count + 1,
                        today_image_count = 0,
                        today_video_count = 1,
                        today_error_count = 0,
                        today_date = ?
                    WHERE token_id = ?
                """,
                    (today, token_id),
                )
            else:
                # Same day, just increment both
                await db.execute(
                    """
                    UPDATE token_stats
                    SET video_count = video_count + 1,
                        today_video_count = today_video_count + 1,
                        today_date = ?
                    WHERE token_id = ?
                """,
                    (today, token_id),
                )
            await db.commit()

    async def increment_error_count(self, token_id: int):
        """Increment error count with daily reset

        Updates two counters:
        - error_count: Historical total errors (never reset)
        - consecutive_error_count: Consecutive errors (reset on success/enable)
        - today_error_count: Today's errors (reset on date change)
        """
        async with self._connect(write=True) as db:
            today = self._current_stats_date()
            # Get current stats
            cursor = await db.execute(
                "SELECT today_date FROM token_stats WHERE token_id = ?", (token_id,)
            )
            row = await cursor.fetchone()

            # If date changed, reset all daily counters before recording today's error.
            if row and row[0] != today:
                await db.execute(
                    """
                    UPDATE token_stats
                    SET error_count = error_count + 1,
                        consecutive_error_count = consecutive_error_count + 1,
                        today_image_count = 0,
                        today_video_count = 0,
                        today_error_count = 1,
                        today_date = ?,
                        last_error_at = CURRENT_TIMESTAMP
                    WHERE token_id = ?
                """,
                    (today, token_id),
                )
            else:
                # Same day, just increment all counters
                await db.execute(
                    """
                    UPDATE token_stats
                    SET error_count = error_count + 1,
                        consecutive_error_count = consecutive_error_count + 1,
                        today_error_count = today_error_count + 1,
                        today_date = ?,
                        last_error_at = CURRENT_TIMESTAMP
                    WHERE token_id = ?
                """,
                    (today, token_id),
                )
            await db.commit()

    async def reset_error_count(self, token_id: int):
        """Reset consecutive error count (only reset consecutive_error_count, keep error_count and today_error_count)

        This is called when:
        - Token is manually enabled by admin
        - Request succeeds (resets consecutive error counter)

        Note: error_count (total historical errors) is NEVER reset
        """
        async with self._connect(write=True) as db:
            await db.execute(
                """
                UPDATE token_stats SET consecutive_error_count = 0 WHERE token_id = ?
            """,
                (token_id,),
            )
            await db.commit()

    # Config operations
    async def get_admin_config(self) -> Optional[AdminConfig]:
        """Get admin configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM admin_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return AdminConfig(**dict(row))
            return None

    async def update_admin_config(self, **kwargs):
        """Update admin configuration"""
        async with self._connect(write=True) as db:
            updates = []
            params = []

            for key, value in kwargs.items():
                if value is not None:
                    updates.append(f"{key} = ?")
                    params.append(value)

            if updates:
                updates.append("updated_at = CURRENT_TIMESTAMP")
                query = f"UPDATE admin_config SET {', '.join(updates)} WHERE id = 1"
                await db.execute(query, params)
                await db.commit()

    async def get_proxy_config(self) -> Optional[ProxyConfig]:
        """Get proxy configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM proxy_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return ProxyConfig(**dict(row))
            return None

    async def update_proxy_config(
        self,
        enabled: bool,
        proxy_url: Optional[str] = None,
        media_proxy_enabled: Optional[bool] = None,
        media_proxy_url: Optional[str] = None,
    ):
        """Update proxy configuration"""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM proxy_config WHERE id = 1")
            row = await cursor.fetchone()

            if row:
                current = dict(row)
                new_media_proxy_enabled = (
                    media_proxy_enabled
                    if media_proxy_enabled is not None
                    else current.get("media_proxy_enabled", False)
                )
                new_media_proxy_url = (
                    media_proxy_url
                    if media_proxy_url is not None
                    else current.get("media_proxy_url")
                )

                await db.execute(
                    """
                    UPDATE proxy_config
                    SET enabled = ?, proxy_url = ?,
                        media_proxy_enabled = ?, media_proxy_url = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """,
                    (enabled, proxy_url, new_media_proxy_enabled, new_media_proxy_url),
                )
            else:
                new_media_proxy_enabled = (
                    media_proxy_enabled if media_proxy_enabled is not None else False
                )
                new_media_proxy_url = media_proxy_url
                await db.execute(
                    """
                    INSERT INTO proxy_config (id, enabled, proxy_url, media_proxy_enabled, media_proxy_url)
                    VALUES (1, ?, ?, ?, ?)
                """,
                    (enabled, proxy_url, new_media_proxy_enabled, new_media_proxy_url),
                )

            await db.commit()

    async def get_generation_config(self) -> Optional[GenerationConfig]:
        """Get generation configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM generation_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return GenerationConfig(**dict(row))
            return None

    async def update_generation_config(
        self,
        image_timeout: Optional[int] = None,
        video_timeout: Optional[int] = None,
        max_retries: Optional[int] = None,
    ):
        """Update generation configuration"""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM generation_config WHERE id = 1")
            row = await cursor.fetchone()
            current = dict(row) if row else {}

            normalized_image_timeout = (
                image_timeout
                if image_timeout is not None
                else current.get("image_timeout", 300)
            )
            normalized_video_timeout = (
                video_timeout
                if video_timeout is not None
                else current.get("video_timeout", 1500)
            )
            try:
                normalized_max_retries = (
                    max(1, int(max_retries))
                    if max_retries is not None
                    else max(1, int(current.get("max_retries", 3)))
                )
            except Exception:
                normalized_max_retries = 3

            if row:
                await db.execute(
                    """
                    UPDATE generation_config
                    SET image_timeout = ?, video_timeout = ?, max_retries = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """,
                    (
                        normalized_image_timeout,
                        normalized_video_timeout,
                        normalized_max_retries,
                    ),
                )
            else:
                await db.execute(
                    """
                    INSERT INTO generation_config (id, image_timeout, video_timeout, max_retries)
                    VALUES (1, ?, ?, ?)
                """,
                    (
                        normalized_image_timeout,
                        normalized_video_timeout,
                        normalized_max_retries,
                    ),
                )
            await db.commit()

    async def get_call_logic_config(self) -> CallLogicConfig:
        """Get token call logic configuration."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM call_logic_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                row_dict = dict(row)
                mode = row_dict.get("call_mode")
                if mode not in ("default", "polling"):
                    row_dict["call_mode"] = (
                        "polling" if row_dict.get("polling_mode_enabled") else "default"
                    )
                return CallLogicConfig(**row_dict)
            return CallLogicConfig(call_mode="default", polling_mode_enabled=False)

    async def update_call_logic_config(self, call_mode: str):
        """Update token call logic configuration."""
        normalized = "polling" if call_mode == "polling" else "default"
        polling_mode_enabled = normalized == "polling"
        async with self._connect(write=True) as db:
            await db.execute(
                """
                INSERT OR REPLACE INTO call_logic_config (id, call_mode, polling_mode_enabled, updated_at)
                VALUES (1, ?, ?, CURRENT_TIMESTAMP)
            """,
                (normalized, polling_mode_enabled),
            )
            await db.commit()

    # Request log operations
    async def add_request_log(self, log: RequestLog) -> int:
        """Add request log and return log id"""
        async with self._connect(write=True) as db:
            cursor = await db.execute(
                """
                INSERT INTO request_logs (token_id, operation, request_body, response_body, status_code, duration, status_text, progress)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                log.token_id,
                log.operation,
                log.request_body,
                log.response_body,
                log.status_code,
                log.duration,
                log.status_text or "",
                log.progress,
                ),
            )
            await db.commit()
            return cursor.lastrowid

    async def update_request_log(self, log_id: int, **kwargs):
        """Update an existing request log row."""
        if not kwargs:
            return

        allowed_fields = {
            "token_id",
            "operation",
            "request_body",
            "response_body",
            "status_code",
            "duration",
            "status_text",
            "progress",
        }
        update_fields = {
            key: value for key, value in kwargs.items() if key in allowed_fields
        }
        if not update_fields:
            return

        clauses = []
        values = []
        for key, value in update_fields.items():
            clauses.append(f"{key} = ?")
            values.append(value)
        clauses.append("updated_at = CURRENT_TIMESTAMP")
        values.append(log_id)

        async with self._connect(write=True) as db:
            await db.execute(
                f"UPDATE request_logs SET {', '.join(clauses)} WHERE id = ?",
                values,
            )
            await db.commit()

    async def get_logs(
        self,
        limit: int = 100,
        token_id: Optional[int] = None,
        include_payload: bool = False,
    ):
        """Get request logs with token info, optionally including payload fields"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            payload_columns = (
                "rl.request_body, rl.response_body," if include_payload else ""
            )
            response_excerpt_column = "substr(COALESCE(rl.response_body, ''), 1, 2048) as response_body_excerpt,"
            has_status_text = await self._column_exists(
                db, "request_logs", "status_text"
            )
            has_progress = await self._column_exists(db, "request_logs", "progress")
            has_updated_at = await self._column_exists(db, "request_logs", "updated_at")
            status_text_column = (
                "rl.status_text," if has_status_text else "'' as status_text,"
            )
            progress_column = "rl.progress," if has_progress else "0 as progress,"
            updated_at_column = (
                "rl.updated_at," if has_updated_at else "rl.created_at as updated_at,"
            )

            if token_id:
                cursor = await db.execute(
                    f"""
                    SELECT
                        rl.id,
                        rl.token_id,
                        rl.operation,
                        {payload_columns}
                        {response_excerpt_column}
                        rl.status_code,
                        rl.duration,
                        {status_text_column}
                        {progress_column}
                        rl.created_at,
                        {updated_at_column}
                        t.email as token_email,
                        t.name as token_username
                    FROM request_logs rl
                    LEFT JOIN tokens t ON rl.token_id = t.id
                    WHERE rl.token_id = ?
                    ORDER BY rl.created_at DESC
                    LIMIT ?
                """,
                    (token_id, limit),
                )
            else:
                cursor = await db.execute(
                    f"""
                    SELECT
                        rl.id,
                        rl.token_id,
                        rl.operation,
                        {payload_columns}
                        {response_excerpt_column}
                        rl.status_code,
                        rl.duration,
                        {status_text_column}
                        {progress_column}
                        rl.created_at,
                        {updated_at_column}
                        t.email as token_email,
                        t.name as token_username
                    FROM request_logs rl
                    LEFT JOIN tokens t ON rl.token_id = t.id
                    ORDER BY rl.created_at DESC
                    LIMIT ?
                """,
                    (limit,),
                )

            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_log_detail(self, log_id: int) -> Optional[Dict[str, Any]]:
        """Get single request log detail including payload fields"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            has_status_text = await self._column_exists(
                db, "request_logs", "status_text"
            )
            has_progress = await self._column_exists(db, "request_logs", "progress")
            has_updated_at = await self._column_exists(db, "request_logs", "updated_at")
            status_text_column = (
                "rl.status_text," if has_status_text else "'' as status_text,"
            )
            progress_column = "rl.progress," if has_progress else "0 as progress,"
            updated_at_column = (
                "rl.updated_at," if has_updated_at else "rl.created_at as updated_at,"
            )
            cursor = await db.execute(
                f"""
                SELECT
                    rl.id,
                    rl.token_id,
                    rl.operation,
                    rl.request_body,
                    rl.response_body,
                    rl.status_code,
                    rl.duration,
                    {status_text_column}
                    {progress_column}
                    rl.created_at,
                    {updated_at_column}
                    t.email as token_email,
                    t.name as token_username
                FROM request_logs rl
                LEFT JOIN tokens t ON rl.token_id = t.id
                WHERE rl.id = ?
                LIMIT 1
            """,
                (log_id,),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def clear_all_logs(self):
        """Clear all request logs"""
        async with self._connect(write=True) as db:
            await db.execute("DELETE FROM request_logs")
            await db.commit()

    async def fail_orphaned_request_logs(self) -> int:
        """Finalize interrupted requests before opening the service's WAL connection pool."""
        if not self._pool_enabled or self._is_memory_db() or not self.db_exists():
            return 0

        # Set locking_mode before the first WAL access. Another running service
        # keeps its pool open even between writes, so skip overlapping restarts.
        async with aiosqlite.connect(self.db_path, timeout=0) as db:
            await db.execute("PRAGMA locking_mode = EXCLUSIVE")
            try:
                await db.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                    return 0
                raise

            if not await self._column_exists(db, "request_logs", "updated_at"):
                return 0  # The startup migration has not run on legacy databases yet.
            cursor = await db.execute(
                "SELECT id, response_body, status_text FROM request_logs WHERE status_code = 102"
            )
            updates = []
            for log_id, body, stage in await cursor.fetchall():
                try:
                    payload = json.loads(body or "{}")
                except json.JSONDecodeError:
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                previous_stage = stage or payload.get("status_text")
                if previous_stage:
                    payload["interrupted_stage"] = previous_stage
                payload.update(
                    status="failed",
                    status_text="interrupted_by_restart",
                    error="Server restarted before request completed",
                )
                updates.append((json.dumps(payload, ensure_ascii=False), log_id))

            if not updates:
                return 0
            result = await db.executemany(
                """
                UPDATE request_logs SET status_code = 503,
                    status_text = 'interrupted_by_restart', response_body = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status_code = 102
                """,
                updates,
            )
            await db.commit()
            return result.rowcount

    async def init_config_from_toml(
        self, config_dict: dict, is_first_startup: bool = True
    ):
        """
        Initialize database configuration from setting.toml

        Args:
            config_dict: Configuration dictionary from setting.toml
            is_first_startup: If True, initialize all config rows from setting.toml.
                            If False (upgrade mode), only ensure missing config rows exist with default values.
        """
        async with self._connect(write=True) as db:
            if is_first_startup:
                # First startup: Initialize all config tables with values from setting.toml
                await self._ensure_config_rows(db, config_dict)
            else:
                # Upgrade mode: Only ensure missing config rows exist (with default values, not from TOML)
                await self._ensure_config_rows(db, config_dict=None)

            await db.commit()

    async def reload_config_to_memory(self):
        """
        Reload all configuration from database to in-memory Config instance.
        This should be called after any configuration update to ensure hot-reload.

        Includes:
        - Admin config (username, password, api_key)
        - Cache config (enabled, timeout, base_url)
        - Generation config (image_timeout, video_timeout)
        - Proxy config will be handled by ProxyManager
        """
        from .config import config

        # Reload admin config
        admin_config = await self.get_admin_config()
        if admin_config:
            config.set_admin_username_from_db(admin_config.username)
            config.set_admin_password_from_db(admin_config.password)
            config.api_key = admin_config.api_key

        # Reload cache config
        cache_config = await self.get_cache_config()
        if cache_config:
            config.set_cache_enabled(cache_config.cache_enabled)
            config.set_cache_timeout(cache_config.cache_timeout)
            config.set_cache_base_url(cache_config.cache_base_url or "")

        # Reload generation config
        generation_config = await self.get_generation_config()
        if generation_config:
            config.set_image_timeout(generation_config.image_timeout)
            config.set_video_timeout(generation_config.video_timeout)
            config.set_flow_max_retries(generation_config.max_retries)

        # Reload call logic config
        call_logic_config = await self.get_call_logic_config()
        if call_logic_config:
            config.set_call_logic_mode(call_logic_config.call_mode)

        # Reload debug config
        debug_config = await self.get_debug_config()
        if debug_config:
            config.set_debug_enabled(debug_config.enabled)

        # Reload captcha config
        captcha_config = await self.get_captcha_config()
        if captcha_config:
            config.set_captcha_method(captcha_config.captcha_method)
            config.set_yescaptcha_api_key(captcha_config.yescaptcha_api_key)
            config.set_yescaptcha_base_url(captcha_config.yescaptcha_base_url)
            config.set_yescaptcha_task_type(captcha_config.yescaptcha_task_type)
            config.set_capmonster_api_key(captcha_config.capmonster_api_key)
            config.set_capmonster_base_url(captcha_config.capmonster_base_url)
            config.set_ezcaptcha_api_key(captcha_config.ezcaptcha_api_key)
            config.set_ezcaptcha_base_url(captcha_config.ezcaptcha_base_url)
            config.set_capsolver_api_key(captcha_config.capsolver_api_key)
            config.set_capsolver_base_url(captcha_config.capsolver_base_url)
            config.set_captcharun_api_key(captcha_config.captcharun_api_key)
            config.set_captcharun_base_url(captcha_config.captcharun_base_url)
            config.set_twocaptcha_api_key(captcha_config.twocaptcha_api_key)
            config.set_twocaptcha_base_url(captcha_config.twocaptcha_base_url)
            config.set_remote_browser_base_url(captcha_config.remote_browser_base_url)
            config.set_remote_browser_api_key(captcha_config.remote_browser_api_key)
            config.set_remote_browser_timeout(captcha_config.remote_browser_timeout)
            config.set_browser_count(captcha_config.browser_count)
            config.set_personal_project_pool_size(
                captcha_config.personal_project_pool_size
            )
            config.set_personal_max_resident_tabs(
                captcha_config.personal_max_resident_tabs
            )
            config.set_browser_personal_fresh_restart_every_n_solves(
                captcha_config.browser_personal_fresh_restart_every_n_solves
            )
            config.set_personal_idle_tab_ttl_seconds(
                captcha_config.personal_idle_tab_ttl_seconds
            )

    # Cache config operations
    async def get_cache_config(self) -> CacheConfig:
        """Get cache configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM cache_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return CacheConfig(**dict(row))
            # Return default if not found
            return CacheConfig(cache_enabled=False, cache_timeout=7200)

    async def update_cache_config(
        self, enabled: bool = None, timeout: int = None, base_url: Optional[str] = None
    ):
        """Update cache configuration"""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            # Get current values
            cursor = await db.execute("SELECT * FROM cache_config WHERE id = 1")
            row = await cursor.fetchone()

            if row:
                current = dict(row)
                # Use new values if provided, otherwise keep existing
                new_enabled = (
                    enabled
                    if enabled is not None
                    else current.get("cache_enabled", False)
                )
                new_timeout = (
                    timeout
                    if timeout is not None
                    else current.get("cache_timeout", 7200)
                )
                new_base_url = (
                    base_url if base_url is not None else current.get("cache_base_url")
                )

                # If base_url is explicitly set to empty string, treat as None
                if base_url == "":
                    new_base_url = None

                await db.execute(
                    """
                    UPDATE cache_config
                    SET cache_enabled = ?, cache_timeout = ?, cache_base_url = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """,
                    (new_enabled, new_timeout, new_base_url),
                )
            else:
                # Insert default row if not exists
                new_enabled = enabled if enabled is not None else False
                new_timeout = timeout if timeout is not None else 7200
                new_base_url = base_url if base_url is not None else None

                await db.execute(
                    """
                    INSERT INTO cache_config (id, cache_enabled, cache_timeout, cache_base_url)
                    VALUES (1, ?, ?, ?)
                """,
                    (new_enabled, new_timeout, new_base_url),
                )

            await db.commit()

    # Debug config operations
    async def get_debug_config(self) -> "DebugConfig":
        """Get debug configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM debug_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return DebugConfig(**dict(row))
            # Return default if not found
            return DebugConfig(
                enabled=False, log_requests=True, log_responses=True, mask_token=True
            )

    async def update_debug_config(
        self,
        enabled: bool = None,
        log_requests: bool = None,
        log_responses: bool = None,
        mask_token: bool = None,
    ):
        """Update debug configuration"""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            # Get current values
            cursor = await db.execute("SELECT * FROM debug_config WHERE id = 1")
            row = await cursor.fetchone()

            if row:
                current = dict(row)
                # Use new values if provided, otherwise keep existing
                new_enabled = (
                    enabled if enabled is not None else current.get("enabled", False)
                )
                new_log_requests = (
                    log_requests
                    if log_requests is not None
                    else current.get("log_requests", True)
                )
                new_log_responses = (
                    log_responses
                    if log_responses is not None
                    else current.get("log_responses", True)
                )
                new_mask_token = (
                    mask_token
                    if mask_token is not None
                    else current.get("mask_token", True)
                )

                await db.execute(
                    """
                    UPDATE debug_config
                    SET enabled = ?, log_requests = ?, log_responses = ?, mask_token = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """,
                    (new_enabled, new_log_requests, new_log_responses, new_mask_token),
                )
            else:
                # Insert default row if not exists
                new_enabled = enabled if enabled is not None else False
                new_log_requests = log_requests if log_requests is not None else True
                new_log_responses = log_responses if log_responses is not None else True
                new_mask_token = mask_token if mask_token is not None else True

                await db.execute(
                    """
                    INSERT INTO debug_config (id, enabled, log_requests, log_responses, mask_token)
                    VALUES (1, ?, ?, ?, ?)
                """,
                    (new_enabled, new_log_requests, new_log_responses, new_mask_token),
                )

            await db.commit()

    # Captcha config operations
    async def get_captcha_config(self) -> CaptchaConfig:
        """Get captcha configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM captcha_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return CaptchaConfig(**dict(row))
            return CaptchaConfig()

    async def update_captcha_config(
        self,
        captcha_method: str = None,
        yescaptcha_api_key: str = None,
        yescaptcha_base_url: str = None,
        yescaptcha_task_type: str = None,
        capmonster_api_key: str = None,
        capmonster_base_url: str = None,
        ezcaptcha_api_key: str = None,
        ezcaptcha_base_url: str = None,
        capsolver_api_key: str = None,
        capsolver_base_url: str = None,
        captcharun_api_key: str = None,
        captcharun_base_url: str = None,
        twocaptcha_api_key: str = None,
        twocaptcha_base_url: str = None,
        remote_browser_base_url: str = None,
        remote_browser_api_key: str = None,
        remote_browser_timeout: int = None,
        browser_proxy_enabled: bool = None,
        browser_proxy_url: str = None,
        browser_count: int = None,
        personal_project_pool_size: int = None,
        personal_max_resident_tabs: int = None,
        browser_personal_fresh_restart_every_n_solves: int = None,
        personal_idle_tab_ttl_seconds: int = None,
    ):
        """Update captcha configuration"""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM captcha_config WHERE id = 1")
            row = await cursor.fetchone()

            if row:
                current = dict(row)
                new_method = (
                    captcha_method
                    if captcha_method is not None
                    else current.get("captcha_method", "yescaptcha")
                )
                new_yes_key = (
                    yescaptcha_api_key
                    if yescaptcha_api_key is not None
                    else current.get("yescaptcha_api_key", "")
                )
                new_yes_url = (
                    yescaptcha_base_url
                    if yescaptcha_base_url is not None
                    else current.get(
                        "yescaptcha_base_url", "https://api.yescaptcha.com"
                    )
                )
                new_yes_task_type = normalize_yescaptcha_task_type(
                    yescaptcha_task_type
                    if yescaptcha_task_type is not None
                    else current.get("yescaptcha_task_type")
                )
                new_cap_key = (
                    capmonster_api_key
                    if capmonster_api_key is not None
                    else current.get("capmonster_api_key", "")
                )
                new_cap_url = (
                    capmonster_base_url
                    if capmonster_base_url is not None
                    else current.get(
                        "capmonster_base_url", "https://api.capmonster.cloud"
                    )
                )
                new_ez_key = (
                    ezcaptcha_api_key
                    if ezcaptcha_api_key is not None
                    else current.get("ezcaptcha_api_key", "")
                )
                new_ez_url = (
                    ezcaptcha_base_url
                    if ezcaptcha_base_url is not None
                    else current.get("ezcaptcha_base_url", "https://api.ez-captcha.com")
                )
                new_cs_key = (
                    capsolver_api_key
                    if capsolver_api_key is not None
                    else current.get("capsolver_api_key", "")
                )
                new_cs_url = (
                    capsolver_base_url
                    if capsolver_base_url is not None
                    else current.get("capsolver_base_url", "https://api.capsolver.com")
                )
                new_run_key = (
                    captcharun_api_key
                    if captcharun_api_key is not None
                    else current.get("captcharun_api_key", "")
                )
                new_run_url = (
                    captcharun_base_url
                    if captcharun_base_url is not None
                    else current.get(
                        "captcharun_base_url", "https://api.captcha-run.com"
                    )
                )
                new_remote_base_url = (
                    remote_browser_base_url
                    if remote_browser_base_url is not None
                    else current.get("remote_browser_base_url", "")
                )
                new_remote_api_key = (
                    remote_browser_api_key
                    if remote_browser_api_key is not None
                    else current.get("remote_browser_api_key", "")
                )
                new_remote_timeout = (
                    remote_browser_timeout
                    if remote_browser_timeout is not None
                    else current.get("remote_browser_timeout", 60)
                )
                new_proxy_enabled = (
                    browser_proxy_enabled
                    if browser_proxy_enabled is not None
                    else current.get("browser_proxy_enabled", False)
                )
                new_proxy_url = (
                    browser_proxy_url
                    if browser_proxy_url is not None
                    else current.get("browser_proxy_url")
                )
                new_browser_count = (
                    browser_count
                    if browser_count is not None
                    else current.get("browser_count", 1)
                )
                new_personal_project_pool_size = (
                    personal_project_pool_size
                    if personal_project_pool_size is not None
                    else current.get("personal_project_pool_size", 4)
                )
                new_personal_max_tabs = (
                    personal_max_resident_tabs
                    if personal_max_resident_tabs is not None
                    else current.get("personal_max_resident_tabs", 5)
                )
                new_personal_fresh_restart_every = (
                    browser_personal_fresh_restart_every_n_solves
                    if browser_personal_fresh_restart_every_n_solves is not None
                    else current.get(
                        "browser_personal_fresh_restart_every_n_solves", 10
                    )
                )
                new_personal_idle_ttl = (
                    personal_idle_tab_ttl_seconds
                    if personal_idle_tab_ttl_seconds is not None
                    else current.get("personal_idle_tab_ttl_seconds", 600)
                )
                new_remote_timeout = (
                    max(5, int(new_remote_timeout))
                    if new_remote_timeout is not None
                    else 60
                )
                new_browser_count = max(1, min(20, int(new_browser_count)))
                new_personal_project_pool_size = max(
                    1, min(50, int(new_personal_project_pool_size))
                )
                new_personal_max_tabs = max(
                    1, min(50, int(new_personal_max_tabs))
                )  # 限制1-50
                new_personal_fresh_restart_every = max(
                    0, int(new_personal_fresh_restart_every)
                )
                new_personal_idle_ttl = max(60, int(new_personal_idle_ttl))  # 最少60秒

                await db.execute(
                    """
                    UPDATE captcha_config
                    SET captcha_method = ?, yescaptcha_api_key = ?, yescaptcha_base_url = ?,
                        yescaptcha_task_type = ?,
                        capmonster_api_key = ?, capmonster_base_url = ?,
                        ezcaptcha_api_key = ?, ezcaptcha_base_url = ?,
                        capsolver_api_key = ?, capsolver_base_url = ?,
                        captcharun_api_key = ?, captcharun_base_url = ?,
                        remote_browser_base_url = ?, remote_browser_api_key = ?, remote_browser_timeout = ?,
                        browser_proxy_enabled = ?, browser_proxy_url = ?, browser_count = ?,
                        personal_project_pool_size = ?,
                        personal_max_resident_tabs = ?,
                        browser_personal_fresh_restart_every_n_solves = ?,
                        personal_idle_tab_ttl_seconds = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """,
                    (
                        new_method,
                        new_yes_key,
                        new_yes_url,
                        new_yes_task_type,
                        new_cap_key,
                        new_cap_url,
                        new_ez_key,
                        new_ez_url,
                        new_cs_key,
                        new_cs_url,
                        new_run_key,
                        new_run_url,
                        (new_remote_base_url or "").strip(),
                        (new_remote_api_key or "").strip(),
                        new_remote_timeout,
                        new_proxy_enabled,
                        new_proxy_url,
                        new_browser_count,
                        new_personal_project_pool_size,
                        new_personal_max_tabs,
                        new_personal_fresh_restart_every,
                        new_personal_idle_ttl,
                    ),
                )
            else:
                new_method = (
                    captcha_method if captcha_method is not None else "yescaptcha"
                )
                new_yes_key = (
                    yescaptcha_api_key if yescaptcha_api_key is not None else ""
                )
                new_yes_url = (
                    yescaptcha_base_url
                    if yescaptcha_base_url is not None
                    else "https://api.yescaptcha.com"
                )
                new_yes_task_type = normalize_yescaptcha_task_type(yescaptcha_task_type)
                new_cap_key = (
                    capmonster_api_key if capmonster_api_key is not None else ""
                )
                new_cap_url = (
                    capmonster_base_url
                    if capmonster_base_url is not None
                    else "https://api.capmonster.cloud"
                )
                new_ez_key = ezcaptcha_api_key if ezcaptcha_api_key is not None else ""
                new_ez_url = (
                    ezcaptcha_base_url
                    if ezcaptcha_base_url is not None
                    else "https://api.ez-captcha.com"
                )
                new_cs_key = capsolver_api_key if capsolver_api_key is not None else ""
                new_cs_url = (
                    capsolver_base_url
                    if capsolver_base_url is not None
                    else "https://api.capsolver.com"
                )
                new_run_key = (
                    captcharun_api_key if captcharun_api_key is not None else ""
                )
                new_run_url = (
                    captcharun_base_url
                    if captcharun_base_url is not None
                    else "https://api.captcha-run.com"
                )
                new_remote_base_url = (
                    remote_browser_base_url
                    if remote_browser_base_url is not None
                    else ""
                )
                new_remote_api_key = (
                    remote_browser_api_key if remote_browser_api_key is not None else ""
                )
                new_remote_timeout = (
                    remote_browser_timeout if remote_browser_timeout is not None else 60
                )
                new_proxy_enabled = (
                    browser_proxy_enabled
                    if browser_proxy_enabled is not None
                    else False
                )
                new_proxy_url = browser_proxy_url
                new_browser_count = browser_count if browser_count is not None else 1
                new_personal_project_pool_size = (
                    personal_project_pool_size
                    if personal_project_pool_size is not None
                    else 4
                )
                new_personal_max_tabs = (
                    personal_max_resident_tabs
                    if personal_max_resident_tabs is not None
                    else 5
                )
                new_personal_fresh_restart_every = (
                    browser_personal_fresh_restart_every_n_solves
                    if browser_personal_fresh_restart_every_n_solves is not None
                    else 10
                )
                new_personal_idle_ttl = (
                    personal_idle_tab_ttl_seconds
                    if personal_idle_tab_ttl_seconds is not None
                    else 600
                )
                new_remote_timeout = max(5, int(new_remote_timeout))
                new_browser_count = max(1, min(20, int(new_browser_count)))
                new_personal_project_pool_size = max(
                    1, min(50, int(new_personal_project_pool_size))
                )
                new_personal_max_tabs = max(1, min(50, int(new_personal_max_tabs)))
                new_personal_fresh_restart_every = max(
                    0, int(new_personal_fresh_restart_every)
                )
                new_personal_idle_ttl = max(60, int(new_personal_idle_ttl))

                await db.execute(
                    """
                    INSERT INTO captcha_config (id, captcha_method, yescaptcha_api_key, yescaptcha_base_url,
                        yescaptcha_task_type,
                        capmonster_api_key, capmonster_base_url, ezcaptcha_api_key, ezcaptcha_base_url,
                        capsolver_api_key, capsolver_base_url,
                        captcharun_api_key, captcharun_base_url,
                        remote_browser_base_url, remote_browser_api_key, remote_browser_timeout,
                        browser_proxy_enabled, browser_proxy_url, browser_count,
                        personal_project_pool_size,
                        personal_max_resident_tabs, browser_personal_fresh_restart_every_n_solves,
                        personal_idle_tab_ttl_seconds)
                    VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                    (
                        new_method,
                        new_yes_key,
                        new_yes_url,
                        new_yes_task_type,
                        new_cap_key,
                        new_cap_url,
                        new_ez_key,
                        new_ez_url,
                        new_cs_key,
                        new_cs_url,
                        new_run_key,
                        new_run_url,
                        (new_remote_base_url or "").strip(),
                        (new_remote_api_key or "").strip(),
                        new_remote_timeout,
                        new_proxy_enabled,
                        new_proxy_url,
                        new_browser_count,
                        new_personal_project_pool_size,
                        new_personal_max_tabs,
                        new_personal_fresh_restart_every,
                        new_personal_idle_ttl,
                    ),
                )

            # Keep the new provider update in the same transaction as the existing fields.
            previous_captcha = dict(row) if row else {}
            await db.execute(
                "UPDATE captcha_config SET twocaptcha_api_key = ?, twocaptcha_base_url = ? WHERE id = 1",
                (
                    twocaptcha_api_key
                    if twocaptcha_api_key is not None
                    else previous_captcha.get("twocaptcha_api_key", ""),
                    twocaptcha_base_url
                    if twocaptcha_base_url is not None
                    else previous_captcha.get("twocaptcha_base_url", "https://api.2captcha.com"),
                ),
            )
            await db.commit()

    # Plugin config operations
    async def get_plugin_config(self) -> PluginConfig:
        """Get plugin configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM plugin_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return PluginConfig(**dict(row))
            return PluginConfig()

    async def update_plugin_config(
        self, connection_token: str, auto_enable_on_update: bool = True
    ):
        """Update plugin configuration"""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM plugin_config WHERE id = 1")
            row = await cursor.fetchone()

            if row:
                await db.execute(
                    """
                    UPDATE plugin_config
                    SET connection_token = ?, auto_enable_on_update = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """,
                    (connection_token, auto_enable_on_update),
                )
            else:
                await db.execute(
                    """
                    INSERT INTO plugin_config (id, connection_token, auto_enable_on_update)
                    VALUES (1, ?, ?)
                """,
                    (connection_token, auto_enable_on_update),
                )

            await db.commit()

    async def get_token_refresh_config(self) -> TokenRefreshConfig:
        """Get protocol ST refresh configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM token_refresh_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return TokenRefreshConfig(**dict(row))
            return TokenRefreshConfig()

    async def update_all_tokens_refresh_interval(self, minutes: int) -> int:
        """Apply one Cookie refresh interval to every account."""
        try:
            normalized = max(1, int(minutes))
        except Exception:
            raise ValueError("refresh_interval_minutes must be a positive integer")
        async with self._connect(write=True) as db:
            cursor = await db.execute(
                "UPDATE tokens SET refresh_interval_minutes = ?", (normalized,)
            )
            await db.commit()
            return cursor.rowcount

    async def update_token_refresh_config(
        self,
        enabled: Optional[bool] = None,
        refresh_interval_minutes: Optional[int] = None,
    ) -> TokenRefreshConfig:
        """Update protocol ST refresh configuration."""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM token_refresh_config WHERE id = 1")
            row = await cursor.fetchone()
            current = dict(row) if row else {}
            new_enabled = (
                enabled if enabled is not None else bool(current.get("enabled", True))
            )
            try:
                new_interval = int(
                    refresh_interval_minutes
                    if refresh_interval_minutes is not None
                    else current.get("refresh_interval_minutes", 30)
                )
            except Exception:
                new_interval = 30
            new_interval = max(1, new_interval)

            if row:
                await db.execute(
                    """
                    UPDATE token_refresh_config
                    SET enabled = ?, refresh_interval_minutes = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """,
                    (new_enabled, new_interval),
                )
            else:
                await db.execute(
                    """
                    INSERT INTO token_refresh_config (id, enabled, refresh_interval_minutes)
                    VALUES (1, ?, ?)
                """,
                    (new_enabled, new_interval),
                )
            await db.commit()

        return await self.get_token_refresh_config()
