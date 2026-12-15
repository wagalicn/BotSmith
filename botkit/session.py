"""
会话上下文管理

按会话 key 保存多轮对话历史（user/assistant 消息），支持：
- scope 策略决定谁跟谁共享上下文（群内按人隔离 / 整群共享 / 跨群按人）
- 轮次上限，防止 context 越来越长、token 越来越贵
- 空闲过期清理，防止内存无限膨胀

SessionStore 是会话存储的抽象接口（key_for / get_history / append_turn /
clear / turn_count / active_sessions）。内置两个实现：

- InMemorySessionStore：数据存在进程内的 dict 里，重启即丢。
- PersistentSessionStore：在内存实现之上把每一轮写进 SQLite（标准库，不加依赖），
  重启后把还没过期的会话恢复进内存，历史记录按保留天数留在磁盘上。读路径仍然只走
  内存，磁盘出任何问题都只记日志，不影响回复。

将来门户水平扩展时会再加一个 RedisSessionStore 实现同一接口，调用方（build_pipeline
等）只依赖接口、不感知具体实现，换存储后端无需改动对话逻辑。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from botkit.config import SessionConfig

logger = logging.getLogger("botkit.session")

# 落盘文件放在 Agent 目录下：<bot_dir>/sessions/sessions.db（和 usage/ 同一个约定）
SESSIONS_DIRNAME = "sessions"
SESSIONS_DB_NAME = "sessions.db"
# 表结构版本。以后改表就加迁移；打开比自己新的库时拒绝，退回内存而不是乱写
SCHEMA_VERSION = 1
# 保留期清理最多每小时跑一次
PURGE_INTERVAL_SECONDS = 3600
SECONDS_PER_DAY = 86400

# scope 取值
SCOPE_GROUP_USER = "group_user"
SCOPE_GROUP = "group"
SCOPE_USER = "user"


def build_session_key(frame: dict[str, Any], scope: str) -> str:
    """
    从企微消息帧算出会话隔离 key。

    scope 语义：
      group_user  群聊按「群+人」隔离，单聊按人。同一群里两个人互不干扰。
      group       群聊整群共享一份上下文，单聊按人。适合协作类场景。
      user        同一个人在所有会话里共享一份上下文（跨群记忆）。

    群聊里拿不到 chatid 时（理论上不该发生）退化成按人隔离，
    这样最坏情况是丢了群维度，而不是把不同群的对话混在一起。
    """
    body = frame.get("body") or {}
    userid = (body.get("from") or {}).get("userid") or ""
    chatid = body.get("chatid") or ""
    chattype = body.get("chattype") or ""
    is_group = chattype == "group" and bool(chatid)

    if scope == SCOPE_USER:
        return f"user:{userid}"

    if scope == SCOPE_GROUP:
        if is_group:
            return f"group:{chatid}"
        return f"single:{userid}"

    # 默认 group_user
    if is_group:
        return f"group:{chatid}:{userid}"
    return f"single:{userid}"


class SessionStore(ABC):
    """
    会话存储接口。

    定义多轮对话历史存储应提供的能力，不绑定具体后端。内置实现是
    InMemorySessionStore（进程内 dict）；门户水平扩展阶段会加
    RedisSessionStore，两者实现同一组方法，调用方只依赖本接口。

    from_config 是便捷工厂，当前返回内存实现；将来可按配置
    （session.backend: memory|redis）切换具体实现，调用方代码不变。
    """

    @classmethod
    def from_config(
        cls,
        cfg: SessionConfig,
        *,
        clock: Callable[[], float] | None = None,
        bot_dir: Path | str | None = None,
    ) -> SessionStore:
        """
        按配置建一个会话存储。

        只有同时满足「session.persist 开着」和「传了 bot_dir」才会落盘。不传 bot_dir
        （配置页的预览、测试）一律走纯内存，不会往任何目录写文件。落盘文件打不开
        或损坏时记一条 ERROR 并退回内存：持久化是增强，不能让 Agent 起不来。
        """
        if cfg.persist and bot_dir is not None:
            db_path = Path(bot_dir) / SESSIONS_DIRNAME / SESSIONS_DB_NAME
            try:
                return PersistentSessionStore(
                    db_path,
                    max_turns=cfg.max_turns,
                    ttl_seconds=cfg.ttl_seconds,
                    scope=cfg.scope,
                    retention_days=cfg.retention_days,
                    clock=clock,
                )
            except (sqlite3.Error, OSError) as e:
                logger.error(
                    "会话落盘不可用，已退回纯内存（重启后上下文会丢）：%s —— %s",
                    db_path,
                    e,
                )
        return InMemorySessionStore(
            max_turns=cfg.max_turns,
            ttl_seconds=cfg.ttl_seconds,
            scope=cfg.scope,
            clock=clock,
        )

    @abstractmethod
    def key_for(self, frame: dict[str, Any]) -> str:
        """按本 store 的 scope 算出消息帧对应的会话 key"""
        ...

    @abstractmethod
    def get_history(self, key: str) -> list[dict[str, str]]:
        """取会话历史，返回可直接拼进 LLM messages 的列表（副本）"""
        ...

    @abstractmethod
    def append_turn(self, key: str, user_message: str, assistant_reply: str) -> None:
        """追加一轮对话（1 条 user + 1 条 assistant）"""
        ...

    @abstractmethod
    def clear(self, key: str) -> None:
        """清空某个会话"""
        ...

    @abstractmethod
    def turn_count(self, key: str) -> int:
        """该会话当前保留了几轮"""
        ...

    @abstractmethod
    def active_sessions(self) -> int:
        """当前活跃会话数，用于日志和排查"""
        ...


class InMemorySessionStore(SessionStore):
    """多轮对话历史存储（进程内 dict 实现，重启即丢）"""

    def __init__(
        self,
        max_turns: int = 10,
        ttl_seconds: int = 1800,
        scope: str = SCOPE_GROUP_USER,
        *,
        clock: Callable[[], float] | None = None,
    ):
        """
        max_turns   每个会话最多保留的对话轮数（1 轮 = 1 条 user + 1 条 assistant）
        ttl_seconds 会话空闲多久后过期清理
        scope       会话隔离粒度，见 build_session_key
        clock       取当前时间的函数，测试里可以注入假时钟
        """
        self.max_turns = max_turns
        self.ttl_seconds = ttl_seconds
        self.scope = scope
        self._clock = clock or time.time
        # key -> {"messages": [...], "last_active": ts}
        self._store: dict[str, dict[str, Any]] = {}

    # -- key ---------------------------------------------------------------

    def key_for(self, frame: dict[str, Any]) -> str:
        """按本 store 的 scope 算出消息帧对应的会话 key"""
        return build_session_key(frame, self.scope)

    # -- 读写 --------------------------------------------------------------

    def _now(self) -> float:
        return self._clock()

    def _cleanup(self) -> None:
        now = self._now()
        expired = [
            k
            for k, v in self._store.items()
            if now - v["last_active"] > self.ttl_seconds
        ]
        for k in expired:
            del self._store[k]

    def get_history(self, key: str) -> list[dict[str, str]]:
        """
        取会话历史，返回可直接拼进 LLM messages 的列表。
        过期的会话返回空列表。返回的是副本，调用方改不到内部状态。
        """
        self._cleanup()
        entry = self._store.get(key)
        if not entry:
            return []
        return [dict(m) for m in entry["messages"]]

    def append_turn(self, key: str, user_message: str, assistant_reply: str) -> None:
        """追加一轮对话，并按 max_turns 截断最早的部分"""
        entry = self._store.get(key)
        if entry is None:
            entry = {"messages": [], "last_active": self._now()}
            self._store[key] = entry

        entry["messages"].append({"role": "user", "content": user_message})
        entry["messages"].append({"role": "assistant", "content": assistant_reply})

        limit = self.max_turns * 2
        if len(entry["messages"]) > limit:
            entry["messages"] = entry["messages"][-limit:]

        entry["last_active"] = self._now()

    def clear(self, key: str) -> None:
        """清空某个会话（用户说"重新开始"时用）"""
        self._store.pop(key, None)

    def turn_count(self, key: str) -> int:
        """该会话当前保留了几轮"""
        entry = self._store.get(key)
        if not entry:
            return 0
        return len(entry["messages"]) // 2

    def active_sessions(self) -> int:
        """当前活跃会话数（先清过期）。用于日志和排查内存占用"""
        self._cleanup()
        return len(self._store)


class PersistentSessionStore(InMemorySessionStore):
    """
    带落盘的会话存储：内存实现 + SQLite 写穿。

    - 读（get_history / turn_count / active_sessions）只走内存，和纯内存实现完全一致。
    - 写：每追加一轮、每次清空都同步写一行到 SQLite；写失败只记日志，回复不受影响。
    - 启动：把还没过空闲期（ttl_seconds）的会话从磁盘恢复进内存，所以重启后能接着聊。
    - 过期的会话不再恢复，但记录还留在磁盘上，直到超过 retention_days 才被清掉。
    - clear（用户说「重新开始」）只是结束当前这段对话：上下文清空，记录照样保留，
      清空这件事本身也记一行，重启后不会把已经清掉的对话又恢复出来。

    一行一条记录（表 rows）：kind 是 turn（一问一答）或 reset（清空标记）；
    conv_start=1 表示这一轮是一段新对话的开头（之前没有活着的会话，或已过期）。
    恢复时，从最近一个 reset 或 conv_start=1 的行开始，取最后 max_turns 轮。

    只支持单进程使用：两个进程各自在内存里维护上下文，共用一个文件不会让它们互通。
    """

    def __init__(
        self,
        db_path: Path | str,
        max_turns: int = 10,
        ttl_seconds: int = 1800,
        scope: str = SCOPE_GROUP_USER,
        *,
        retention_days: int = 30,
        clock: Callable[[], float] | None = None,
    ):
        super().__init__(max_turns, ttl_seconds, scope, clock=clock)
        self.db_path = Path(db_path)
        self.retention_days = retention_days
        self._lock = threading.Lock()
        self._last_purge = 0.0
        self._write_failed = False

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self.db_path), check_same_thread=False, timeout=5.0
        )
        try:
            self._init_schema()
            restored = self._restore()
        except BaseException:
            self._conn.close()
            raise

        if os.name == "posix":
            # 里面是用户的对话内容，只给属主访问（尽力而为）。限制目录而不是单个文件，
            # 这样 WAL 模式下之后生成的 -wal / -shm 也一并被保护。
            try:
                os.chmod(self.db_path.parent, 0o700)
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass

        self._maybe_purge(self._now(), force=True)
        logger.info(
            "会话落盘已启用：%s，恢复了 %d 个会话，记录保留%s",
            self.db_path,
            restored,
            "永久" if retention_days == 0 else f" {retention_days} 天",
        )

    # -- 建表与恢复 --------------------------------------------------------

    def _init_schema(self) -> None:
        conn = self._conn
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise sqlite3.DatabaseError(
                f"会话库的版本（{version}）比当前程序认识的（{SCHEMA_VERSION}）新，"
                "请升级 botkit，或把 sessions 目录挪走"
            )
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS rows ("
                " id INTEGER PRIMARY KEY AUTOINCREMENT,"
                " session_key TEXT NOT NULL,"
                " ts REAL NOT NULL,"
                " kind TEXT NOT NULL,"
                " conv_start INTEGER NOT NULL DEFAULT 0,"
                " user_message TEXT NOT NULL DEFAULT '',"
                " assistant_reply TEXT NOT NULL DEFAULT '')"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rows_key ON rows(session_key, id)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_rows_ts ON rows(ts)")
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _restore(self) -> int:
        """把没过空闲期的会话从磁盘恢复进内存，返回恢复的会话数。"""
        conn = self._conn
        cutoff = self._now() - self.ttl_seconds
        keys = [
            r[0]
            for r in conn.execute(
                "SELECT session_key FROM rows GROUP BY session_key HAVING MAX(ts) >= ?",
                (cutoff,),
            )
        ]
        restored = 0
        for key in keys:
            start = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM rows"
                " WHERE session_key = ? AND (kind = 'reset' OR conv_start = 1)",
                (key,),
            ).fetchone()[0]
            turns = conn.execute(
                "SELECT ts, user_message, assistant_reply FROM rows"
                " WHERE session_key = ? AND kind = 'turn' AND id >= ?"
                " ORDER BY id DESC LIMIT ?",
                (key, start, self.max_turns),
            ).fetchall()
            if not turns or turns[0][0] < cutoff:
                continue
            messages: list[dict[str, str]] = []
            for _, user_message, assistant_reply in reversed(turns):
                messages.append({"role": "user", "content": user_message})
                messages.append({"role": "assistant", "content": assistant_reply})
            self._store[key] = {"messages": messages, "last_active": turns[0][0]}
            restored += 1
        return restored

    # -- 写穿 --------------------------------------------------------------

    def _db(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        """执行一次写库操作。任何 sqlite 错误只记日志，绝不抛给对话流程。"""
        try:
            with self._lock, self._conn:
                return fn(self._conn)
        except sqlite3.Error:
            if not self._write_failed:
                self._write_failed = True
                logger.exception(
                    "写会话落盘文件失败（回复不受影响，这一轮不会被保存）：%s",
                    self.db_path,
                )
            else:
                logger.debug("写会话落盘文件失败", exc_info=True)
            return None

    def append_turn(self, key: str, user_message: str, assistant_reply: str) -> None:
        now = self._now()
        entry = self._store.get(key)
        # 没有活着的会话，或已经过了空闲期：这一轮是一段新对话的开头。
        # 过期但还没被清理的旧上下文要丢掉，否则新对话会接在很久以前的话后面。
        new_conversation = entry is None or now - entry["last_active"] > self.ttl_seconds
        if new_conversation and entry is not None:
            del self._store[key]

        super().append_turn(key, user_message, assistant_reply)

        self._db(
            lambda c: c.execute(
                "INSERT INTO rows"
                " (session_key, ts, kind, conv_start, user_message, assistant_reply)"
                " VALUES (?, ?, 'turn', ?, ?, ?)",
                (key, now, 1 if new_conversation else 0, user_message, assistant_reply),
            )
        )
        self._maybe_purge(now)

    def clear(self, key: str) -> None:
        had_context = key in self._store
        super().clear(key)
        if had_context:
            self._db(
                lambda c: c.execute(
                    "INSERT INTO rows (session_key, ts, kind) VALUES (?, ?, 'reset')",
                    (key, self._now()),
                )
            )

    # -- 保留期清理 --------------------------------------------------------

    def _maybe_purge(self, now: float, *, force: bool = False) -> None:
        """删掉超过保留天数的记录。启动时一定跑一次，之后最多每小时一次。"""
        if self.retention_days <= 0:
            return
        if not force and now - self._last_purge < PURGE_INTERVAL_SECONDS:
            return
        self._last_purge = now
        cutoff = now - self.retention_days * SECONDS_PER_DAY
        deleted = self._db(
            lambda c: c.execute("DELETE FROM rows WHERE ts < ?", (cutoff,)).rowcount
        )
        if deleted:
            logger.info("已清理 %d 条超过 %d 天的会话记录", deleted, self.retention_days)

    # -- 生命周期 ----------------------------------------------------------

    def close(self) -> None:
        """关闭落盘文件。进程退出时不关也不会丢数据，主要给测试和脚本用。"""
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
