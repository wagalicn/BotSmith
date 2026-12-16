"""
botkit 配置加载层

职责：
- 读取 bot 目录下的 bot.yaml
- 加载同目录 .env，并把 YAML 里的 ${VAR} 占位符替换成环境变量
- 校验字段合法性，转成带类型的 dataclass
- 提示词从独立文件（prompt.md）或 inline 读入

设计约定：
- bot.yaml 里只写非敏感的结构化配置，密钥统一用 ${VAR} 占位，实际值放 .env
- 所有相对路径都相对 bot.yaml 所在目录解析
"""

from __future__ import annotations

import logging
import os
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml
from dotenv import dotenv_values

logger = logging.getLogger("botkit.config")

# --------------------------------------------------------------------------
# 报错/摘要的语言（给配置页面的英文界面用）
#
# 默认中文：CLI（botkit validate/run）和运行时不设置它，行为完全不变。
# 只有配置页面在处理请求时，会按浏览器选的语言临时设成 "en"。
# 用 ContextVar 而不是全局变量，异步/并发下各请求互不串台。
# --------------------------------------------------------------------------
_MESSAGE_LANG: ContextVar[str] = ContextVar("botkit_message_lang", default="zh")


def set_message_lang(lang: str) -> object:
    """设置当前上下文的报错语言（"zh" / "en"），返回 token 供 reset 用。"""
    return _MESSAGE_LANG.set("en" if lang == "en" else "zh")


def reset_message_lang(token: object) -> None:
    """把语言恢复到 set 之前的值。"""
    try:
        _MESSAGE_LANG.reset(token)  # type: ignore[arg-type]
    except (ValueError, LookupError):
        pass


def get_message_lang() -> str:
    return _MESSAGE_LANG.get()


def _m(zh: str, en: str) -> str:
    """按当前语言选中文或英文消息。默认中文。"""
    return en if _MESSAGE_LANG.get() == "en" else zh

# ${VAR} 占位符
_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

VALID_LLM_CLIENTS = ("openai", "aiohttp", "anthropic")
VALID_SESSION_SCOPES = ("group_user", "group", "user")
VALID_SESSION_MODES = ("group", "chat")
# 会话模式的默认值。只影响 bot.yaml 里没写的项，写了的以写的为准。
SESSION_PRESETS: dict[str, dict[str, Any]] = {
    "group": {
        "max_turns": 10,
        "ttl_seconds": 1800,
        "context_tokens": 0,
        "keep_tool_history": False,
        "summarize": False,
    },
    "chat": {
        "max_turns": 100,
        "ttl_seconds": 7 * 86400,
        "context_tokens": 24000,
        "keep_tool_history": True,
        "summarize": True,
    },
}
# context_tokens 不为 0 时的取值范围
MIN_CONTEXT_TOKENS = 1000
MAX_CONTEXT_TOKENS = 1_000_000
VALID_IDENTITY_SOURCES = ("wecom_userid", "hook")
VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
# 框架自带、可在 local_tools.enabled 里启用的本地工具
VALID_LOCAL_TOOLS = (
    "write_text_file",
    "read_text_file",
    "list_files",
    # Word / Excel，需要安装可选依赖：pip install 'botsmith[office]'
    "write_docx",
    "read_docx",
    "edit_docx",
    "write_xlsx",
    "read_xlsx",
    "edit_xlsx",
    # 把 mermaid 源码渲染成 PNG（要先运行 python -m botkit setup-mermaid）
    "render_mermaid",
)

# 顶层允许的 key，写错会直接报错而不是被静默忽略
_TOP_LEVEL_KEYS = {
    "name",
    "wecom",
    "api",
    "card",
    "llm",
    "prompt",
    "skills",
    "mcp",
    "local_tools",
    "identity",
    "session",
    "messages",
    "intercepts",
    "hooks",
    "logging",
}


class ConfigError(Exception):
    """配置文件有问题时抛出，消息里必须能定位到具体字段"""


# prompt.file / hooks.file 允许的扩展名。限定扩展名是为了让「提示词」永远写不成 .py：
# 配置页的保存/导入会把提示词内容写到 prompt.file，若允许 hooks.py 就等于能写出可执行代码。
PROMPT_FILE_SUFFIXES: tuple[str, ...] = (".md", ".txt")
HOOKS_FILE_SUFFIXES: tuple[str, ...] = (".py",)


def safe_bot_file(bot_dir: Path | str, rel: str, *, suffixes: tuple[str, ...]) -> Path:
    """
    把 bot.yaml 里填的相对路径解析成 bot 目录内的真实路径。

    以下情况一律拒绝（抛 ConfigError）：
    - 空值、绝对路径、带盘符或根（C:/x、/x、\\x）
    - 路径里有 ..
    - resolve() 之后不在 bot 目录内（含软链接逃逸）
    - 扩展名不在 suffixes 里

    用 is_relative_to 而不是字符串 startswith：后者会把 bots/hr-bot2 误判成
    bots/hr-bot 的子路径。prompt.file / hooks.file 的加载、配置页的读写都走这里。
    """
    rel = str(rel or "").strip()
    p = Path(rel)
    # ":" 一并拒绝：Windows 盘符相对路径（C:x.md）和 NTFS 备用数据流（x.md:evil）
    if not rel or ":" in rel or p.is_absolute() or p.drive or p.root or ".." in p.parts:
        raise ConfigError(_m(
            f"文件路径不合法（必须是 Agent 目录内的相对路径）：{rel}",
            f"Invalid file path (must be a relative path inside the Agent directory): {rel}",
        ))
    base = Path(bot_dir).resolve()
    target = (base / p).resolve()
    if not target.is_relative_to(base):
        raise ConfigError(_m(
            f"文件路径不合法（解析后跑出了 Agent 目录）：{rel}",
            f"Invalid file path (resolves outside the Agent directory): {rel}",
        ))
    if target.suffix.lower() not in suffixes:
        raise ConfigError(_m(
            f"文件路径不合法（只允许 {'/'.join(suffixes)} 文件）：{rel}",
            f"Invalid file path (only {'/'.join(suffixes)} files are allowed): {rel}",
        ))
    return target


# --------------------------------------------------------------------------
# 数据结构
# --------------------------------------------------------------------------


@dataclass
class WecomConfig:
    # 只做 chat API、不连企微时，这两项可以留空
    bot_id: str = ""
    bot_secret: str = ""


@dataclass
class ApiConfig:
    """对外 HTTP chat 接口（/chat）。"""

    enabled: bool = False
    port: int = 9000
    # 请求头 Authorization: Bearer <token> 的校验值。API 启用时必须配置。
    token: str = ""
    # 本 Agent 对外可访问的根地址，用来拼产出物下载链接，如 https://agent.example.com。
    # 网关模式下要带上 Agent 前缀（https://host/my-agent）。留空 = 企微回复里不带链接，
    # /chat 的返回会按本次请求的主机推一个地址。不要写进仓库，每个部署自己配。
    public_base_url: str = ""


@dataclass
class CardSkill:
    """Agent 名片里的一项技能说明。字段对应 A2A 协议的 AgentSkill。"""

    id: str
    name: str
    description: str
    tags: list[str] = field(default_factory=list)
    examples: list[str] = field(default_factory=list)


@dataclass
class CardConfig:
    """
    Agent 名片（Agent Card）里由作者填写的部分，整段可省略。

    名片是 Agent 的自我介绍：做什么、擅长什么、怎么调用。字段参考 A2A 协议的
    AgentCard，将来要和其他系统的 Agent 互联时可以直接沿用。

    注意：这里的 skills 是对外介绍的「技能说明」，和顶层 skills（把补充文档
    拼进提示词）是两回事。
    """

    description: str = ""
    version: str = "1.0.0"
    skills: list[CardSkill] = field(default_factory=list)


@dataclass
class LlmConfig:
    api_url: str
    api_key: str
    model: str
    client: str = "openai"
    timeout_seconds: float = 60.0
    max_tool_rounds: int = 6
    # 单个工具结果最多把多少字符交给模型，超出的部分截掉并注明。
    # 防止一个工具返回整张大表就撑爆上下文、烧掉 token。对所有工具（MCP 和本地）生效。
    max_tool_result_chars: int = 20000
    # 模型能不能看图。开着时，用户在企微里发的图片会连同文字一起交给模型；
    # 关着时回复「暂时看不了图片」，不会把图片发给不支持的模型导致报错
    vision: bool = False
    # 单次回复最多生成多少 token。None = 不限制（由端点自己的默认值决定）。
    #
    # 各模型上限差异很大（旧 Claude 3 只有 4096，当前 Claude 新模型可到 128000），
    # 所以这里不设框架级默认值：
    #   - anthropic 后端：Messages API 要求必填，没配时后端兜底成 8192
    #   - openai 后端：没配就不传这个参数，行为和以前完全一致
    max_tokens: int | None = None
    # 走代理访问 LLM 端点。形如 http://host:port 或 http://user:pass@host:port。
    # 留空 = 不走代理。用于端点有地区/网络访问限制、需要经指定出口转发的场景。
    # 两个后端都支持；值可用 ${VAR} 占位存 .env。
    http_proxy: str | None = None


@dataclass
class McpServerConfig:
    name: str
    url: str
    identity_header: str | None = "X-MCP-Identity"
    allow_tools: list[str] = field(default_factory=list)
    deny_tools: list[str] = field(default_factory=list)
    # 额外固定请求头，探测和运行时都会带上。用于服务端要求的鉴权，
    # 比如 {"Authorization": "Bearer xxx"}。值可用 ${VAR} 占位存 .env。
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class McpConfig:
    servers: list[McpServerConfig] = field(default_factory=list)


@dataclass
class LocalToolsConfig:
    """
    框架自带的本地工具（进程内执行，不需要另起 MCP 服务）。

    enabled 为空 = 不启用任何本地工具。文件类工具只能读写 workdir 目录内的文件，
    workdir 是 Agent 目录下的相对路径，不存在时首次写入会自动创建。
    """

    enabled: list[str] = field(default_factory=list)
    workdir: str = "files"
    # 单个文件读、写、上传的字节上限
    max_file_bytes: int = 5 * 1024 * 1024
    # 用户上传：一次最多几个文件、一次合计多少字节
    max_upload_files: int = 5
    max_upload_total_bytes: int = 20 * 1024 * 1024
    # 每个会话目录（关隔离时是整个 workdir）里文件总量的上限，写入、追加、上传都检查
    max_workspace_bytes: int = 50 * 1024 * 1024
    # 每个会话一个独立子目录，只能看到自己会话的文件。关闭则所有会话共用 workdir。
    session_isolation: bool = True
    # 产出物保留天数，也是下载链接的有效期：超过这个时间没更新的产出物会被清理，
    # 链接同时失效。清理只动登记在索引里的产出物，不碰别人手放进来的文件。
    retention_days: int = 7


@dataclass
class IdentityInject:
    """把可信身份强制写进某个工具的某个参数，覆盖 LLM 生成的值"""

    tool: str
    arg: str


@dataclass
class IdentityConfig:
    source: str = "wecom_userid"
    pattern: str | None = None
    inject: list[IdentityInject] = field(default_factory=list)


@dataclass
class SessionConfig:
    # 会话模式，决定下面几项没写时用哪套默认值（见 SESSION_PRESETS）：
    #   group 群机器人：只记最近几轮文字，半小时不说话就忘（原来的行为）
    #   chat  个人对话（类似 ChatGPT）：上下文按 token 预算管理，超出的早期内容
    #         压成滚动摘要，工具调用和结果也记住，七天不说话才忘
    mode: str = "group"
    scope: str = "group_user"
    max_turns: int = 10
    ttl_seconds: int = 1800
    # 每轮带给模型的历史上下文最多约多少 token（估算值）。0 = 不按 token 管，只按 max_turns
    context_tokens: int = 0
    # 是否把工具调用和结果也记进历史（下一轮模型知道自己调过什么、拿到过什么）
    keep_tool_history: bool = False
    # 历史超过 context_tokens 时，是否把最早的部分让模型压成一段摘要，而不是直接丢掉。
    # 要求 context_tokens > 0。压缩会额外调一次模型，token 计入本轮用量。
    summarize: bool = False
    # 会话落盘：开着时，上下文重启后能恢复，历史记录也会保留在 Agent 目录下的
    # sessions/ 里。关掉就退回纯内存（重启即丢，不写任何文件）。
    persist: bool = True
    # 落盘的历史记录保留多少天，超过的被清掉。0 = 永久保留。
    retention_days: int = 30


@dataclass
class MessagesConfig:
    welcome: str = "你好，@我描述一下你的问题，我来帮你处理。"
    empty_input: str = "请描述一下你的问题。"
    thinking: str = "正在处理，请稍候..."
    reset_done: str = "已清空对话，我们重新开始吧。"
    error: str = "抱歉，处理过程中发生异常，请查看Agent日志。"
    identity_invalid: str = "无法识别你的工号，请联系管理员确认企微账号配置。"
    tool_rounds_exceeded: str = "处理超时（工具调用轮次过多），请把问题描述得更具体一些再试。"
    # 自动追加到每条 LLM 正常回复末尾的固定后缀（署名、帮助入口等）。
    # 只作用于模型产生的回复，不影响报错、拦截等固定文案。留空 = 不追加。
    reply_suffix: str = ""
    reset_keywords: list[str] = field(
        default_factory=lambda: ["重新开始", "重来", "清空对话", "重置", "reset"]
    )
    tool_progress: dict[str, str] = field(
        default_factory=lambda: {"default": "正在调用工具..."}
    )

    def progress_for(self, tool_name: str) -> str:
        """取某工具的进度文案，没配就回退到 default"""
        return self.tool_progress.get(
            tool_name, self.tool_progress.get("default", "正在调用工具...")
        )


@dataclass
class Intercept:
    """
    前置拦截规则：命中就直接用 reply 回复，不进 LLM。

    match       精确匹配（去空格后完全相等）的关键词列表
    match_regex 正则匹配（用 re.search，即匹配到子串就算命中）
    reply       命中时的回复文本

    match 和 match_regex 至少配一个；两个都配时任一命中即可。
    """

    reply: str
    match: list[str] = field(default_factory=list)
    match_regex: str | None = None

    def hit(self, text: str) -> bool:
        """text 是否命中本规则。text 已经过 strip_mention 处理"""
        stripped = text.strip()
        if stripped in self.match:
            return True
        if self.match_regex is not None and re.search(self.match_regex, stripped):
            return True
        return False


@dataclass
class BotConfig:
    name: str
    bot_dir: Path
    wecom: WecomConfig
    llm: LlmConfig
    prompt_text: str
    mcp: McpConfig
    identity: IdentityConfig
    session: SessionConfig
    messages: MessagesConfig
    hooks_file: Path | None
    log_level: str
    prompt_source: str
    # 本地工具（可选，默认不启用）
    local_tools: LocalToolsConfig = field(default_factory=LocalToolsConfig)
    # 前置拦截规则（可选，默认无）。命中就直接回固定文案，不进 LLM。
    intercepts: list[Intercept] = field(default_factory=list)
    # 技能：启用且选了文件时，把共享 skill 文档拼进系统提示词。
    skills_enabled: bool = False
    skills_files: list[str] = field(default_factory=list)
    skills_text: str = ""
    # 对外 chat HTTP 接口
    api: ApiConfig = field(default_factory=ApiConfig)
    # Agent 名片（自我介绍）。GET /.well-known/agent-card.json 据此生成。
    card: CardConfig = field(default_factory=CardConfig)
    # 本 Agent 的 .env 快照。不会写入 repr，避免调试输出泄露密钥。
    # 多 Agent 模式下 hook 应通过 env_value() 读取，不能依赖全局 os.environ。
    env_values: dict[str, str] = field(default_factory=dict, repr=False)

    def env_value(self, name: str, default: str = "") -> str:
        """读取本 Agent 的环境值；进程显式注入仍优先于 .env。"""
        if name in self.env_values:
            return self.env_values[name]
        return os.environ.get(name, default)

    def inject_for(self, tool_name: str) -> list[str]:
        """该工具需要被强制注入身份的参数名列表"""
        return [i.arg for i in self.identity.inject if i.tool == tool_name]

    @property
    def has_wecom(self) -> bool:
        """是否配了企微凭证（配了才连企微长连接）"""
        return bool(self.wecom.bot_id and self.wecom.bot_secret)


# --------------------------------------------------------------------------
# ${VAR} 替换
# --------------------------------------------------------------------------


def _substitute_env(
    node: Any,
    path: str,
    missing: list[str],
    environ: Mapping[str, str] | None = None,
) -> Any:
    """
    递归替换配置树里的 ${VAR}。

    environ 默认使用当前进程环境；加载 bot 时会传入“进程环境 + 该 bot 的
    .env 快照”，避免为了替换占位符而永久修改全局 os.environ。
    缺失变量全部收集后一次性报出。
    """
    values = os.environ if environ is None else environ

    if isinstance(node, str):
        found: list[str] = []

        def _replace(m: re.Match[str]) -> str:
            var = m.group(1)
            val = values.get(var)
            if val is None:
                found.append(var)
                return ""
            return val

        result = _ENV_PATTERN.sub(_replace, node)
        for var in found:
            missing.append(_m(
                f"{path} 引用了未定义的环境变量 ${{{var}}}",
                f"{path} references undefined environment variable ${{{var}}}",
            ))
        return result

    if isinstance(node, dict):
        return {
            k: _substitute_env(
                v, f"{path}.{k}" if path else str(k), missing, values
            )
            for k, v in node.items()
        }

    if isinstance(node, list):
        return [
            _substitute_env(v, f"{path}[{i}]", missing, values)
            for i, v in enumerate(node)
        ]

    return node


# --------------------------------------------------------------------------
# 取值辅助
# --------------------------------------------------------------------------


def _as_dict(raw: Any, path: str) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(_m(
            f"{path} 应该是一个对象（键值对），当前是 {type(raw).__name__}",
            f"{path} should be an object (key-value pairs), but is {type(raw).__name__}",
        ))
    return raw


def _require_str(data: dict[str, Any], key: str, path: str) -> str:
    val = data.get(key)
    if val is None or (isinstance(val, str) and not val.strip()):
        raise ConfigError(_m(
            f"缺少必填配置 {path}.{key}（若是密钥，请检查 .env 里对应的变量是否已填）",
            f"Missing required config {path}.{key} (if it's a secret, check the matching variable in .env)",
        ))
    if not isinstance(val, str):
        raise ConfigError(_m(
            f"{path}.{key} 应该是字符串，当前是 {type(val).__name__}",
            f"{path}.{key} should be a string, but is {type(val).__name__}",
        ))
    return val.strip()


def _opt_str(data: dict[str, Any], key: str, path: str, default: str | None) -> str | None:
    if key not in data or data[key] is None:
        return default
    val = data[key]
    if not isinstance(val, str):
        raise ConfigError(_m(
            f"{path}.{key} 应该是字符串，当前是 {type(val).__name__}",
            f"{path}.{key} should be a string, but is {type(val).__name__}",
        ))
    val = val.strip()
    return val or None


def _opt_number(data: dict[str, Any], key: str, path: str, default: float) -> float:
    if key not in data or data[key] is None:
        return default
    val = data[key]
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ConfigError(_m(
            f"{path}.{key} 应该是数字，当前是 {type(val).__name__}",
            f"{path}.{key} should be a number, but is {type(val).__name__}",
        ))
    if val <= 0:
        raise ConfigError(_m(
            f"{path}.{key} 必须大于 0，当前是 {val}",
            f"{path}.{key} must be greater than 0, but is {val}",
        ))
    return float(val)


def _opt_int(data: dict[str, Any], key: str, path: str, default: int) -> int:
    if key not in data or data[key] is None:
        return default
    val = data[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ConfigError(_m(
            f"{path}.{key} 应该是整数，当前是 {type(val).__name__}",
            f"{path}.{key} should be an integer, but is {type(val).__name__}",
        ))
    if val <= 0:
        raise ConfigError(_m(
            f"{path}.{key} 必须大于 0，当前是 {val}",
            f"{path}.{key} must be greater than 0, but is {val}",
        ))
    return val


def _opt_str_list(data: dict[str, Any], key: str, path: str) -> list[str]:
    if key not in data or data[key] is None:
        return []
    val = data[key]
    if not isinstance(val, list):
        raise ConfigError(_m(
            f"{path}.{key} 应该是字符串列表，当前是 {type(val).__name__}",
            f"{path}.{key} should be a list of strings, but is {type(val).__name__}",
        ))
    out: list[str] = []
    for i, item in enumerate(val):
        if not isinstance(item, str):
            raise ConfigError(_m(
                f"{path}.{key}[{i}] 应该是字符串，当前是 {type(item).__name__}",
                f"{path}.{key}[{i}] should be a string, but is {type(item).__name__}",
            ))
        item = item.strip()
        if item:
            out.append(item)
    return out


def _opt_str_dict(data: dict[str, Any], key: str, path: str) -> dict[str, str]:
    """解析一个 {字符串: 字符串} 的可选映射，比如 MCP 服务端的额外请求头。"""
    if key not in data or data[key] is None:
        return {}
    val = data[key]
    if not isinstance(val, dict):
        raise ConfigError(_m(
            f"{path}.{key} 应该是键值对（字符串到字符串），当前是 {type(val).__name__}",
            f"{path}.{key} should be key-value pairs (string to string), but is {type(val).__name__}",
        ))
    out: dict[str, str] = {}
    for hk, hv in val.items():
        if not isinstance(hk, str) or not hk.strip():
            raise ConfigError(_m(
                f"{path}.{key} 里有个请求头名是空的或不是字符串",
                f"{path}.{key} has a header name that is empty or not a string",
            ))
        if not isinstance(hv, str):
            raise ConfigError(_m(
                f"{path}.{key}.{hk} 的值应该是字符串，当前是 {type(hv).__name__}",
                f"The value of {path}.{key}.{hk} should be a string, but is {type(hv).__name__}",
            ))
        out[hk.strip()] = hv
    return out


def _reject_unknown(data: dict[str, Any], allowed: set[str], path: str) -> None:
    unknown = sorted(set(data) - allowed)
    if unknown:
        hint = "、".join(sorted(allowed))
        hint_en = ", ".join(sorted(allowed))
        raise ConfigError(_m(
            f"{path} 下有无法识别的配置项：{'、'.join(unknown)}。可用的配置项是：{hint}",
            f"{path} has unrecognized config keys: {', '.join(unknown)}. Allowed keys are: {hint_en}",
        ))


def _one_of(value: str, choices: tuple[str, ...], path: str) -> str:
    if value not in choices:
        raise ConfigError(_m(
            f"{path} 只能是 {'、'.join(choices)} 之一，当前是 {value!r}",
            f"{path} must be one of {', '.join(choices)}, but is {value!r}",
        ))
    return value


# --------------------------------------------------------------------------
# 各段解析
# --------------------------------------------------------------------------


def _parse_wecom(raw: Any) -> WecomConfig:
    # wecom 段整段可省略：只做 chat API、不连企微时不需要它。
    data = _as_dict(raw, "wecom")
    _reject_unknown(data, {"bot_id", "bot_secret"}, "wecom")
    return WecomConfig(
        bot_id=_opt_str(data, "bot_id", "wecom", "") or "",
        bot_secret=_opt_str(data, "bot_secret", "wecom", "") or "",
    )


def _parse_api(raw: Any) -> ApiConfig:
    """对外 chat 接口配置。整段可省略 = 不启用。"""
    data = _as_dict(raw, "api")
    if not data:
        return ApiConfig()
    _reject_unknown(data, {"enabled", "port", "token", "public_base_url"}, "api")
    enabled = bool(data.get("enabled", False))
    port = ApiConfig().port
    if data.get("port") is not None:
        port = _opt_int(data, "port", "api", ApiConfig().port)
    token = _opt_str(data, "token", "api", "") or ""
    if enabled and not token:
        raise ConfigError(_m(
            "api.enabled=true 时必须配置非空的 api.token。请在 .env 中设置 "
            "CHAT_API_TOKEN，并在 bot.yaml 使用 ${CHAT_API_TOKEN}",
            "api.token must be non-empty when api.enabled=true. Set "
            "CHAT_API_TOKEN in .env and use ${CHAT_API_TOKEN} in bot.yaml",
        ))
    base_url = (_opt_str(data, "public_base_url", "api", "") or "").strip().rstrip("/")
    # 只收 http(s)://主机[:端口][/前缀]，不带查询串和锚点；主机名里可以有 - 和 _（内网机器名）
    if base_url and not re.fullmatch(r"https?://[^\s/?#]+(?:/[^\s?#]*)?", base_url):
        raise ConfigError(_m(
            f"api.public_base_url 不合法：{base_url}。应该形如 https://host 或 http://host:9000，"
            "不能带空格、? 或 #",
            f"api.public_base_url is invalid: {base_url}. It should look like https://host or "
            "http://host:9000, with no spaces, ? or #",
        ))
    return ApiConfig(enabled=enabled, port=port, token=token, public_base_url=base_url)


# 名片技能的 id：字母或数字开头，只含字母、数字、-、_、.，最长 64 个字符。
# 先收紧，将来要放宽很容易，收紧就会让已有配置失效。
_CARD_SKILL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _parse_card_skills(raw: Any) -> list[CardSkill]:
    """名片里的技能说明列表。id 省略时按顺序补成 skill-1、skill-2……"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(_m(
            f"card.skills 应该是列表，当前是 {type(raw).__name__}",
            f"card.skills should be a list, but is {type(raw).__name__}",
        ))

    skills: list[CardSkill] = []
    seen: set[str] = set()
    for i, item in enumerate(raw):
        path = f"card.skills[{i}]"
        data = _as_dict(item, path)
        _reject_unknown(data, {"id", "name", "description", "tags", "examples"}, path)
        name = _require_str(data, "name", path)
        description = _require_str(data, "description", path)
        skill_id = _opt_str(data, "id", path, None) or f"skill-{i + 1}"
        if not _CARD_SKILL_ID.fullmatch(skill_id):
            raise ConfigError(_m(
                f"{path}.id 只能包含字母、数字、-、_、.，以字母或数字开头，"
                f"最长 64 个字符，当前是 {skill_id!r}",
                f"{path}.id may only contain letters, digits, -, _ and ., must start with "
                f"a letter or digit and be at most 64 characters, but is {skill_id!r}",
            ))
        if skill_id in seen:
            raise ConfigError(_m(
                f"{path}.id 重复了：{skill_id!r}。同一个 Agent 里每项技能的 id 必须不同",
                f"{path}.id is duplicated: {skill_id!r}. Each skill of one Agent needs a distinct id",
            ))
        seen.add(skill_id)
        skills.append(CardSkill(
            id=skill_id,
            name=name,
            description=description,
            tags=_opt_str_list(data, "tags", path),
            examples=_opt_str_list(data, "examples", path),
        ))
    return skills


def _parse_card(raw: Any) -> CardConfig:
    """Agent 名片。整段可省略，省略时简介为空、版本 1.0.0、没有技能说明。"""
    data = _as_dict(raw, "card")
    if not data:
        return CardConfig()
    _reject_unknown(data, {"description", "version", "skills"}, "card")

    defaults = CardConfig()
    version = data.get("version")
    if version is not None and not isinstance(version, str):
        # YAML 里 1.0 是浮点数、1.10 会变成 1.1，必须提醒用户加引号，不能悄悄转成字符串
        raise ConfigError(_m(
            f"card.version 应该是字符串，当前是 {type(version).__name__}。版本号请加引号，"
            f'例如 version: "1.0"',
            f"card.version should be a string, but is {type(version).__name__}. "
            f'Quote the version number, e.g. version: "1.0"',
        ))

    return CardConfig(
        description=_opt_str(data, "description", "card", "") or "",
        version=_opt_str(data, "version", "card", defaults.version) or defaults.version,
        skills=_parse_card_skills(data.get("skills")),
    )


def _parse_llm(raw: Any) -> LlmConfig:
    data = _as_dict(raw, "llm")
    if not data:
        raise ConfigError(_m(
            "缺少必填配置段 llm（需要 api_url、api_key、model）",
            "Missing required config section llm (needs api_url, api_key, model)",
        ))
    _reject_unknown(
        data,
        {
            "client",
            "api_url",
            "api_key",
            "model",
            "timeout_seconds",
            "max_tool_rounds",
            "max_tool_result_chars",
            "max_tokens",
            "http_proxy",
            "vision",
        },
        "llm",
    )
    client = _one_of((_opt_str(data, "client", "llm", "openai") or "openai"), VALID_LLM_CLIENTS, "llm.client")
    api_url = _require_str(data, "api_url", "llm")

    # openai 后端要的是 base_url（到 /v1 为止），填成 /chat/completions 会 404
    if client == "openai" and api_url.rstrip("/").endswith("/chat/completions"):
        fixed = api_url.rstrip("/")[: -len("/chat/completions")]
        raise ConfigError(_m(
            "llm.client=openai 时，llm.api_url 应该填到 /v1 为止（不含 /chat/completions），"
            "官方 SDK 会自己拼接路径。当前值：" + api_url + "\n"
            "  改成： " + fixed + "\n"
            "  或者把 llm.client 改成 aiohttp（裸 HTTP 后端接受完整 URL）",
            "When llm.client=openai, llm.api_url should go up to /v1 (without /chat/completions); "
            "the official SDK appends the path itself. Current value: " + api_url + "\n"
            "  change to: " + fixed + "\n"
            "  or set llm.client to aiohttp (the raw HTTP backend accepts a full URL)",
        ))

    # anthropic 后端同理：api_url 到 /v1 为止，后端自己拼 /messages
    if client == "anthropic" and api_url.rstrip("/").endswith("/messages"):
        fixed = api_url.rstrip("/")[: -len("/messages")]
        raise ConfigError(_m(
            "llm.client=anthropic 时，llm.api_url 应该填到 /v1 为止（不含 /messages），"
            "后端会自己拼接路径。当前值：" + api_url + "\n"
            "  改成： " + fixed,
            "When llm.client=anthropic, llm.api_url should go up to /v1 (without /messages); "
            "the backend appends the path itself. Current value: " + api_url + "\n"
            "  change to: " + fixed,
        ))

    vision = data.get("vision", False)
    if vision is None:
        vision = False
    if not isinstance(vision, bool):
        raise ConfigError(_m(
            f"llm.vision 应该是 true 或 false，当前是 {type(vision).__name__}",
            f"llm.vision should be true or false, but is {type(vision).__name__}",
        ))

    # max_tokens 省略 = 不限制（见 LlmConfig 里的说明）。配了就必须是正整数。
    max_tokens: int | None = None
    if data.get("max_tokens") is not None:
        max_tokens = _opt_int(data, "max_tokens", "llm", 0)
        if max_tokens < 1:
            raise ConfigError(_m(
                f"llm.max_tokens 应该是正整数，当前是 {max_tokens}。"
                "留空表示不限制（由端点默认值决定）",
                f"llm.max_tokens should be a positive integer, but is {max_tokens}. "
                "Leave it empty for no limit (the endpoint's default applies)",
            ))

    return LlmConfig(
        client=client,
        api_url=api_url,
        api_key=_require_str(data, "api_key", "llm"),
        model=_require_str(data, "model", "llm"),
        timeout_seconds=_opt_number(data, "timeout_seconds", "llm", 60.0),
        max_tool_rounds=_opt_int(data, "max_tool_rounds", "llm", 6),
        max_tool_result_chars=_opt_int(
            data, "max_tool_result_chars", "llm", LlmConfig.max_tool_result_chars
        ),
        max_tokens=max_tokens,
        http_proxy=_opt_str(data, "http_proxy", "llm", None),
        vision=vision,
    )


def _parse_prompt(raw: Any, bot_dir: Path) -> tuple[str, str]:
    """返回 (提示词正文, 来源描述)"""
    data = _as_dict(raw, "prompt")
    if not data:
        raise ConfigError(_m(
            "缺少必填配置段 prompt（用 file 指向提示词文件，或用 inline 直接写）",
            "Missing required config section prompt (use file to point to a prompt file, or inline to write it directly)",
        ))
    _reject_unknown(data, {"file", "inline"}, "prompt")

    has_file = bool(data.get("file"))
    has_inline = bool(data.get("inline"))
    if has_file and has_inline:
        raise ConfigError(_m(
            "prompt.file 和 prompt.inline 只能配一个",
            "Only one of prompt.file and prompt.inline may be set",
        ))
    if not has_file and not has_inline:
        raise ConfigError(_m(
            "prompt 段需要 file 或 inline 其中之一",
            "The prompt section needs either file or inline",
        ))

    if has_inline:
        text = str(data["inline"]).strip()
        if not text:
            raise ConfigError(_m(
                "prompt.inline 不能是空内容",
                "prompt.inline cannot be empty",
            ))
        return text, "inline"

    rel = str(data["file"]).strip()
    prompt_path = safe_bot_file(bot_dir, rel, suffixes=PROMPT_FILE_SUFFIXES)
    return _read_prompt_file(prompt_path), str(prompt_path)


def _read_prompt_file(prompt_path: Path) -> str:
    """读提示词文件。启动加载和运行中热加载共用，读完即关闭文件。"""
    if not prompt_path.is_file():
        raise ConfigError(_m(
            f"prompt.file 指向的文件不存在：{prompt_path}",
            f"The file pointed to by prompt.file does not exist: {prompt_path}",
        ))
    text = prompt_path.read_text(encoding="utf-8").strip()
    if not text:
        raise ConfigError(_m(
            f"提示词文件是空的：{prompt_path}",
            f"The prompt file is empty: {prompt_path}",
        ))
    return text


# 共享 skill 目录名（在 bots/ 下，多个 bot 共用）
SKILLS_DIRNAME = "_skills"


def skills_dir_for(bot_dir: Path) -> Path:
    """某个 bot 对应的共享 skill 目录：bots/_skills/"""
    return bot_dir.parent / SKILLS_DIRNAME


def _parse_skills(raw: Any, bot_dir: Path) -> tuple[bool, list[str], str]:
    """
    解析 skills 段，返回 (enabled, files, 拼好的正文)。

    skills:
      enabled: true
      files: [it-faq.md, glossary.md]

    整段可省略 = 不启用。enabled=false 时也不读文件。
    文件放在共享目录 bots/_skills/，多个 bot 可引用同一份。
    """
    data = _as_dict(raw, "skills")
    if not data:
        return False, [], ""
    _reject_unknown(data, {"enabled", "files"}, "skills")

    enabled = bool(data.get("enabled", False))
    files = _opt_str_list(data, "files", "skills")

    if not enabled or not files:
        return enabled, files, ""

    return enabled, files, _read_skill_files(bot_dir, files)


def _skill_path(bot_dir: Path, fname: str) -> Path:
    """技能文件名 → 共享目录下的绝对路径。只允许纯文件名，防止 ../ 逃出共享目录"""
    sdir = skills_dir_for(bot_dir)
    if "/" in fname or "\\" in fname or fname.startswith("."):
        raise ConfigError(_m(
            f"skills.files 里的名字不合法：{fname}（只能是 _skills/ 下的文件名）",
            f"Invalid name in skills.files: {fname} (must be a file name under _skills/)",
        ))
    fpath = (sdir / fname).resolve()
    if not str(fpath).startswith(str(sdir.resolve())):
        raise ConfigError(_m(
            f"skills.files 里的名字越界了：{fname}",
            f"Name in skills.files escapes the shared directory: {fname}",
        ))
    return fpath


def _read_skill_files(bot_dir: Path, files: list[str]) -> str:
    """
    按顺序读技能文件并拼成正文。启动加载和运行中热加载共用。

    每个文件都是打开、读完、立即关闭，不长期占着文件句柄 —— Windows 下被占着的
    文件无法被原子替换，会让发布方（如 Demand 系统）的替换失败。
    """
    sdir = skills_dir_for(bot_dir)
    parts: list[str] = []
    for fname in files:
        fpath = _skill_path(bot_dir, fname)
        if not fpath.is_file():
            raise ConfigError(_m(
                f"技能文件不存在：{fpath}（放到 {sdir} 下，或在页面上取消勾选）",
                f"Skill file does not exist: {fpath} (put it under {sdir}, or uncheck it on the page)",
            ))
        content = fpath.read_text(encoding="utf-8").strip()
        if content:
            parts.append(f"## {fname}\n\n{content}")
    return "\n\n".join(parts)


def _parse_mcp(raw: Any) -> McpConfig:
    # mcp 段可选：不配 servers 时Agent就是纯 LLM 对话，不接任何工具。
    data = _as_dict(raw, "mcp")
    if not data:
        return McpConfig(servers=[])
    _reject_unknown(data, {"servers"}, "mcp")

    servers_raw = data.get("servers")
    if not servers_raw:
        return McpConfig(servers=[])
    if not isinstance(servers_raw, list):
        raise ConfigError(_m(
            f"mcp.servers 应该是列表，当前是 {type(servers_raw).__name__}",
            f"mcp.servers should be a list, but is {type(servers_raw).__name__}",
        ))

    servers: list[McpServerConfig] = []
    seen: set[str] = set()
    for i, item in enumerate(servers_raw):
        path = f"mcp.servers[{i}]"
        sd = _as_dict(item, path)
        _reject_unknown(
            sd,
            {"name", "url", "identity_header", "allow_tools", "deny_tools", "headers"},
            path,
        )

        # 没填 url 的条目视为「还没配好的空行」，跳过而不是报错。
        # 页面新建 bot 时会预置一个空的 server 行，纯对话 bot 用不到工具、
        # 不会去填地址，这种情况不应该拦住保存。
        # 注意：直接读原始值判空，不走 _opt_str —— 后者对空串会返回 None。
        url_raw = sd.get("url")
        if url_raw is not None and not isinstance(url_raw, str):
            raise ConfigError(_m(
                f"{path}.url 应该是字符串，当前是 {type(url_raw).__name__}",
                f"{path}.url should be a string, but is {type(url_raw).__name__}",
            ))
        url = (url_raw or "").strip()
        name_val = sd.get("name")
        name_raw = (name_val or "").strip() if isinstance(name_val, str) else ""
        if not url:
            if name_raw:
                logger.info(
                    "MCP 服务端 %s 没填 url，视为未启用已跳过", name_raw
                )
            continue

        # 填了 url 就必须有 name（要用于工具路由和日志）
        name = _require_str(sd, "name", path)
        if name in seen:
            raise ConfigError(_m(
                f"{path}.name 重复：{name}（每个 MCP 服务端的 name 要唯一）",
                f"{path}.name is duplicated: {name} (each MCP server's name must be unique)",
            ))
        seen.add(name)
        servers.append(
            McpServerConfig(
                name=name,
                url=url,
                identity_header=_opt_str(sd, "identity_header", path, "X-MCP-Identity"),
                allow_tools=_opt_str_list(sd, "allow_tools", path),
                deny_tools=_opt_str_list(sd, "deny_tools", path),
                headers=_opt_str_dict(sd, "headers", path),
            )
        )
    return McpConfig(servers=servers)


def _parse_local_tools(raw: Any) -> LocalToolsConfig:
    """本地工具。整段可省略 = 不启用。"""
    data = _as_dict(raw, "local_tools")
    if not data:
        return LocalToolsConfig()
    _reject_unknown(
        data,
        {
            "enabled", "workdir", "max_file_bytes", "session_isolation", "retention_days",
            "max_upload_files", "max_upload_total_bytes", "max_workspace_bytes",
        },
        "local_tools",
    )

    isolation = data.get("session_isolation", True)
    if isolation is None:
        isolation = True
    if not isinstance(isolation, bool):
        raise ConfigError(_m(
            f"local_tools.session_isolation 应该是 true 或 false，当前是 {type(isolation).__name__}",
            f"local_tools.session_isolation should be true or false, but is {type(isolation).__name__}",
        ))

    enabled = _opt_str_list(data, "enabled", "local_tools")
    for name in enabled:
        if name not in VALID_LOCAL_TOOLS:
            raise ConfigError(_m(
                f"local_tools.enabled 里的 {name} 不是自带工具，可选：{', '.join(VALID_LOCAL_TOOLS)}",
                f"{name} in local_tools.enabled is not a built-in tool; choose from: {', '.join(VALID_LOCAL_TOOLS)}",
            ))
    if len(set(enabled)) != len(enabled):
        raise ConfigError(_m(
            "local_tools.enabled 里有重复的工具名",
            "local_tools.enabled contains duplicate tool names",
        ))

    defaults = LocalToolsConfig()
    workdir = (_opt_str(data, "workdir", "local_tools", defaults.workdir) or defaults.workdir).strip()
    # 和 safe_bot_file 同一套规则：必须是 Agent 目录内的相对路径
    wp = Path(workdir)
    if ":" in workdir or wp.is_absolute() or wp.drive or wp.root or ".." in wp.parts:
        raise ConfigError(_m(
            f"local_tools.workdir 不合法（必须是 Agent 目录内的相对路径）：{workdir}",
            f"local_tools.workdir is invalid (must be a relative path inside the Agent directory): {workdir}",
        ))
    if wp.parts in ((), (".",)):
        raise ConfigError(_m(
            "local_tools.workdir 不能是 Agent 目录本身，请用子目录（如 files）",
            "local_tools.workdir cannot be the Agent directory itself; use a subdirectory (e.g. files)",
        ))

    max_file = _opt_int(data, "max_file_bytes", "local_tools", defaults.max_file_bytes)
    upload_total = _opt_int(
        data, "max_upload_total_bytes", "local_tools", defaults.max_upload_total_bytes
    )
    workspace = _opt_int(data, "max_workspace_bytes", "local_tools", defaults.max_workspace_bytes)
    # 单个文件的上限不能大过它所在的更大范围，否则这个上限永远用不满
    for key, value in (("max_upload_total_bytes", upload_total), ("max_workspace_bytes", workspace)):
        if value < max_file:
            raise ConfigError(_m(
                f"local_tools.{key}（{value}）不能小于 local_tools.max_file_bytes（{max_file}）",
                f"local_tools.{key} ({value}) cannot be smaller than local_tools.max_file_bytes ({max_file})",
            ))

    return LocalToolsConfig(
        enabled=enabled,
        workdir=workdir,
        max_file_bytes=max_file,
        session_isolation=isolation,
        retention_days=_opt_int(data, "retention_days", "local_tools", defaults.retention_days),
        max_upload_files=_opt_int(data, "max_upload_files", "local_tools", defaults.max_upload_files),
        max_upload_total_bytes=upload_total,
        max_workspace_bytes=workspace,
    )


def _parse_identity(raw: Any) -> IdentityConfig:
    data = _as_dict(raw, "identity")
    if not data:
        return IdentityConfig()
    _reject_unknown(data, {"source", "pattern", "inject"}, "identity")

    source = _one_of(
        (_opt_str(data, "source", "identity", "wecom_userid") or "wecom_userid"),
        VALID_IDENTITY_SOURCES,
        "identity.source",
    )

    pattern = _opt_str(data, "pattern", "identity", None)
    if pattern is not None:
        try:
            re.compile(pattern)
        except re.error as e:
            raise ConfigError(_m(
                f"identity.pattern 不是合法的正则表达式：{e}",
                f"identity.pattern is not a valid regular expression: {e}",
            )) from e

    inject: list[IdentityInject] = []
    inject_raw = data.get("inject") or []
    if not isinstance(inject_raw, list):
        raise ConfigError(_m(
            f"identity.inject 应该是列表，当前是 {type(inject_raw).__name__}",
            f"identity.inject should be a list, but is {type(inject_raw).__name__}",
        ))
    for i, item in enumerate(inject_raw):
        path = f"identity.inject[{i}]"
        idata = _as_dict(item, path)
        _reject_unknown(idata, {"tool", "arg"}, path)
        inject.append(
            IdentityInject(
                tool=_require_str(idata, "tool", path),
                arg=_require_str(idata, "arg", path),
            )
        )

    return IdentityConfig(source=source, pattern=pattern, inject=inject)


def _parse_session(raw: Any) -> SessionConfig:
    data = _as_dict(raw, "session")
    if not data:
        return SessionConfig()
    _reject_unknown(
        data,
        {
            "mode", "scope", "max_turns", "ttl_seconds", "persist", "retention_days",
            "context_tokens", "keep_tool_history", "summarize",
        },
        "session",
    )
    defaults = SessionConfig()
    mode = _one_of(
        (_opt_str(data, "mode", "session", defaults.mode) or defaults.mode),
        VALID_SESSION_MODES,
        "session.mode",
    )
    preset = SESSION_PRESETS[mode]

    def opt_bool(key: str) -> bool:
        val = data.get(key)
        if val is None:
            return preset[key]
        if not isinstance(val, bool):
            raise ConfigError(_m(
                f"session.{key} 应该是 true 或 false，当前是 {type(val).__name__}",
                f"session.{key} should be true or false, but is {type(val).__name__}",
            ))
        return val

    # context_tokens 允许 0（不按 token 管），所以不能用要求大于 0 的 _opt_int
    context_tokens = data.get("context_tokens")
    if context_tokens is None:
        context_tokens = preset["context_tokens"]
    elif isinstance(context_tokens, bool) or not isinstance(context_tokens, int):
        raise ConfigError(_m(
            f"session.context_tokens 应该是整数，当前是 {type(context_tokens).__name__}",
            f"session.context_tokens should be an integer, but is {type(context_tokens).__name__}",
        ))
    elif context_tokens != 0 and not MIN_CONTEXT_TOKENS <= context_tokens <= MAX_CONTEXT_TOKENS:
        raise ConfigError(_m(
            f"session.context_tokens 应该是 0（不按 token 管）或 {MIN_CONTEXT_TOKENS} 到 "
            f"{MAX_CONTEXT_TOKENS} 之间，当前是 {context_tokens}",
            f"session.context_tokens should be 0 (no token budget) or between {MIN_CONTEXT_TOKENS} "
            f"and {MAX_CONTEXT_TOKENS}, but is {context_tokens}",
        ))

    keep_tool_history = opt_bool("keep_tool_history")
    summarize = opt_bool("summarize")
    if summarize and not context_tokens:
        raise ConfigError(_m(
            "session.summarize 开着时，session.context_tokens 不能是 0："
            "要有一个 token 预算，才知道什么时候该把早期对话压成摘要",
            "session.context_tokens cannot be 0 when session.summarize is on: "
            "a token budget is needed to know when to fold early turns into a summary",
        ))

    persist = data.get("persist")
    if persist is None:
        persist = defaults.persist
    elif not isinstance(persist, bool):
        raise ConfigError(_m(
            f"session.persist 应该是 true 或 false，当前是 {type(persist).__name__}",
            f"session.persist should be true or false, but is {type(persist).__name__}",
        ))

    # retention_days 允许 0（永久保留），所以不能用要求大于 0 的 _opt_int
    retention = data.get("retention_days")
    if retention is None:
        retention = defaults.retention_days
    elif isinstance(retention, bool) or not isinstance(retention, int):
        raise ConfigError(_m(
            f"session.retention_days 应该是整数，当前是 {type(retention).__name__}",
            f"session.retention_days should be an integer, but is {type(retention).__name__}",
        ))
    elif retention < 0:
        raise ConfigError(_m(
            f"session.retention_days 不能是负数，当前是 {retention}（0 表示永久保留）",
            f"session.retention_days cannot be negative, but is {retention} (0 means keep forever)",
        ))

    ttl_seconds = _opt_int(data, "ttl_seconds", "session", preset["ttl_seconds"])
    # 记录保留期比上下文空闲过期还短，恢复出来的上下文会被清理悄悄截断。提前报错。
    if persist and retention and retention * 86400 < ttl_seconds:
        raise ConfigError(_m(
            f"session.retention_days（{retention} 天）不能短于 session.ttl_seconds"
            f"（{ttl_seconds} 秒）：记录比上下文先被清掉，重启后恢复的上下文会不完整",
            f"session.retention_days ({retention} days) cannot be shorter than "
            f"session.ttl_seconds ({ttl_seconds} s): records would be purged before the "
            f"context expires, so the context restored after a restart would be incomplete",
        ))

    return SessionConfig(
        scope=_one_of(
            (_opt_str(data, "scope", "session", "group_user") or "group_user"),
            VALID_SESSION_SCOPES,
            "session.scope",
        ),
        max_turns=_opt_int(data, "max_turns", "session", preset["max_turns"]),
        ttl_seconds=ttl_seconds,
        persist=persist,
        retention_days=retention,
        mode=mode,
        context_tokens=context_tokens,
        keep_tool_history=keep_tool_history,
        summarize=summarize,
    )


def _parse_messages(raw: Any) -> MessagesConfig:
    data = _as_dict(raw, "messages")
    defaults = MessagesConfig()
    if not data:
        return defaults

    text_keys = {
        "welcome",
        "empty_input",
        "thinking",
        "reset_done",
        "error",
        "identity_invalid",
        "tool_rounds_exceeded",
    }
    _reject_unknown(
        data,
        text_keys | {"reply_suffix", "reset_keywords", "tool_progress"},
        "messages",
    )

    kwargs: dict[str, Any] = {}
    for key in text_keys:
        val = _opt_str(data, key, "messages", getattr(defaults, key))
        kwargs[key] = val if val else getattr(defaults, key)

    # reply_suffix 不 strip：署名常带前导换行（如 "\n\n—— 名字"），strip 会吃掉。
    suffix_raw = data.get("reply_suffix")
    if suffix_raw is None:
        kwargs["reply_suffix"] = defaults.reply_suffix
    elif isinstance(suffix_raw, str):
        kwargs["reply_suffix"] = suffix_raw
    else:
        raise ConfigError(_m(
            f"messages.reply_suffix 应该是字符串，当前是 {type(suffix_raw).__name__}",
            f"messages.reply_suffix should be a string, but is {type(suffix_raw).__name__}",
        ))

    if "reset_keywords" in data and data["reset_keywords"] is not None:
        kwargs["reset_keywords"] = _opt_str_list(data, "reset_keywords", "messages")
    else:
        kwargs["reset_keywords"] = defaults.reset_keywords

    tp_raw = data.get("tool_progress")
    if tp_raw is None:
        kwargs["tool_progress"] = defaults.tool_progress
    else:
        tp = _as_dict(tp_raw, "messages.tool_progress")
        progress: dict[str, str] = {}
        for k, v in tp.items():
            if not isinstance(v, str):
                raise ConfigError(_m(
                    f"messages.tool_progress.{k} 应该是字符串，当前是 {type(v).__name__}",
                    f"messages.tool_progress.{k} should be a string, but is {type(v).__name__}",
                ))
            progress[str(k)] = v
        progress.setdefault("default", defaults.tool_progress["default"])
        kwargs["tool_progress"] = progress

    return MessagesConfig(**kwargs)


def _parse_intercepts(raw: Any) -> list[Intercept]:
    """
    前置拦截规则（可选）。命中就直接回固定文案，不进 LLM。

    每项：
      match       精确匹配的关键词列表（可选）
      match_regex 正则（可选）
      reply       命中时的回复（必填）
    match / match_regex 至少要有一个。
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(_m(
            f"intercepts 应该是列表，当前是 {type(raw).__name__}",
            f"intercepts should be a list, but is {type(raw).__name__}",
        ))

    out: list[Intercept] = []
    for i, item in enumerate(raw):
        path = f"intercepts[{i}]"
        idata = _as_dict(item, path)
        _reject_unknown(idata, {"match", "match_regex", "reply"}, path)

        reply = _require_str(idata, "reply", path)
        match = _opt_str_list(idata, "match", path)
        match_regex = _opt_str(idata, "match_regex", path, None)

        if not match and not match_regex:
            raise ConfigError(_m(
                f"{path} 至少要配 match（关键词列表）或 match_regex（正则）中的一个",
                f"{path} needs at least one of match (keyword list) or match_regex (regex)",
            ))
        if match_regex is not None:
            try:
                re.compile(match_regex)
            except re.error as e:
                raise ConfigError(_m(
                    f"{path}.match_regex 不是合法的正则表达式：{e}",
                    f"{path}.match_regex is not a valid regular expression: {e}",
                )) from e

        out.append(Intercept(reply=reply, match=match, match_regex=match_regex))
    return out


def _parse_hooks(raw: Any, bot_dir: Path) -> Path | None:
    """
    hooks 段省略时，自动在 bot 目录找 hooks.py（找不到就是没有 hook）。
    显式配了但文件不存在时不报错（按约定跳过），但会打 WARNING 提醒，避免静默失效。
    """
    data = _as_dict(raw, "hooks")
    if not data:
        implicit = bot_dir / "hooks.py"
        return implicit if implicit.is_file() else None

    _reject_unknown(data, {"file"}, "hooks")
    rel = _opt_str(data, "file", "hooks", None)
    if not rel:
        return None

    # 越界 / 非 .py 直接报错（以前是 resolve 后不做约束，能指向任意 .py 并被执行）
    path = safe_bot_file(bot_dir, rel, suffixes=HOOKS_FILE_SUFFIXES)
    if not path.is_file():
        logger.warning("hooks.file 指向的文件不存在，将不加载任何 hook：%s", path)
        return None
    return path


def _parse_logging(raw: Any) -> str:
    data = _as_dict(raw, "logging")
    if not data:
        return "INFO"
    _reject_unknown(data, {"level"}, "logging")
    level = (_opt_str(data, "level", "logging", "INFO") or "INFO").upper()
    return _one_of(level, VALID_LOG_LEVELS, "logging.level")


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def resolve_bot_dir(bot_dir: str | Path) -> Path:
    path = Path(bot_dir).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    else:
        path = path.resolve()
    if not path.is_dir():
        raise ConfigError(_m(
            f"bot 目录不存在：{path}",
            f"bot directory does not exist: {path}",
        ))
    if not (path / "bot.yaml").is_file():
        raise ConfigError(_m(
            f"目录里没有 bot.yaml：{path}",
            f"no bot.yaml in the directory: {path}",
        ))
    return path


def _load_env_file(env_file: Path) -> dict[str, str]:
    """
    解析 bot 目录下的 .env，返回这个 Agent 自己的环境快照。

    已存在的进程环境变量优先，方便容器/CI 注入。这里不再调用
    load_dotenv，也不会永久修改 os.environ；否则同一进程顺序加载多个 Agent
    时，第一个 Agent 的同名变量会污染后续 Agent。
    """
    try:
        raw_values = dotenv_values(env_file)
    except Exception:
        raw_values = {}

    file_values = {
        str(name): str(value)
        for name, value in raw_values.items()
        if value is not None
    }
    shadowed = [
        name
        for name, value in file_values.items()
        if name in os.environ and os.environ[name] != value
    ]
    resolved = {
        name: os.environ.get(name, value)
        for name, value in file_values.items()
    }

    logger.debug("已解析环境变量文件 %s（未写入全局环境）", env_file)

    if shadowed:
        logger.warning(
            "%s 里这些变量被已存在的进程环境变量盖住了，用的是环境里的值："
            "%s。如果不是有意的（比如容器注入），检查一下 shell 里是不是残留了同名变量",
            env_file,
            "、".join(sorted(shadowed)),
        )

    return resolved


def load_bot_config(bot_dir: str | Path, *, load_env: bool = True) -> BotConfig:
    """
    加载一个 bot 目录的配置。

    bot_dir 里应该有 bot.yaml，通常还有 prompt.md / .env / hooks.py。
    load_env=False 用于测试，跳过 .env 文件加载（只用进程已有的环境变量）。
    """
    path = resolve_bot_dir(bot_dir)
    config_path = path / "bot.yaml"

    bot_env: dict[str, str] = {}
    if load_env:
        env_file = path / ".env"
        if env_file.is_file():
            bot_env = _load_env_file(env_file)
        else:
            logger.debug("bot 目录下没有 .env，只使用进程环境变量：%s", path)

    # 配置替换读取进程环境和本 Agent 的 .env 快照。bot_env 中同名值已经按
    # “进程环境优先”解析，因此合并不会改变容器/CI 注入的优先级。
    substitution_env = dict(os.environ)
    substitution_env.update(bot_env)

    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except OSError as e:
        raise ConfigError(_m(
            f"读不到配置文件 {config_path}：{e}",
            f"Cannot read config file {config_path}: {e}",
        )) from e

    try:
        raw = yaml.safe_load(raw_text)
    except yaml.YAMLError as e:
        raise ConfigError(_m(
            f"{config_path} 不是合法的 YAML：{e}",
            f"{config_path} is not valid YAML: {e}",
        )) from e

    if raw is None:
        raise ConfigError(_m(
            f"配置文件是空的：{config_path}",
            f"The config file is empty: {config_path}",
        ))
    if not isinstance(raw, dict):
        raise ConfigError(_m(
            f"{config_path} 顶层应该是键值对，当前是 {type(raw).__name__}",
            f"The top level of {config_path} should be key-value pairs, but is {type(raw).__name__}",
        ))

    # 占位符替换：把所有缺失的环境变量一次性报出来
    missing: list[str] = []
    raw = _substitute_env(raw, "", missing, substitution_env)
    if missing:
        detail = "\n".join(f"  - {m}" for m in missing)
        raise ConfigError(_m(
            f"{config_path} 里有占位符没有对应的环境变量：\n{detail}\n"
            f"请在 {path / '.env'} 里补上这些变量（可参考同目录的 .env.example）",
            f"{config_path} has placeholders without matching environment variables:\n{detail}\n"
            f"Please add these variables in {path / '.env'} (see the .env.example in the same directory)",
        ))

    _top = _m("配置文件顶层", "the top level of the config file")
    _reject_unknown(raw, _TOP_LEVEL_KEYS, _top)

    name = _require_str(raw, "name", _top).replace(" ", "-")
    prompt_text, prompt_source = _parse_prompt(raw.get("prompt"), path)
    skills_enabled, skills_files, skills_text = _parse_skills(raw.get("skills"), path)
    wecom = _parse_wecom(raw.get("wecom"))
    api = _parse_api(raw.get("api"))

    # 一个 bot 至少得有一种对外方式：连企微，或开 chat 接口。
    has_wecom = bool(wecom.bot_id and wecom.bot_secret)
    if not has_wecom and not api.enabled:
        raise ConfigError(_m(
            "这个 bot 既没填企微凭证、也没开对外接口 —— 至少要有一种：\n"
            "  - 在「密钥」页填企微 bot_id / bot_secret（连企微群使用），或\n"
            "  - 在「对外接口」页开启 chat 接口（给 Dify / 门户调用）",
            "This bot has neither WeCom credentials nor an external API —— it needs at least one:\n"
            "  - fill WeCom bot_id / bot_secret on the \"Keys\" tab (to use in WeCom groups), or\n"
            "  - enable the chat API on the \"External API\" tab (for Dify / a portal)",
        ))

    return BotConfig(
        name=name,
        bot_dir=path,
        wecom=wecom,
        llm=_parse_llm(raw.get("llm")),
        prompt_text=prompt_text,
        prompt_source=prompt_source,
        mcp=_parse_mcp(raw.get("mcp")),
        local_tools=_parse_local_tools(raw.get("local_tools")),
        identity=_parse_identity(raw.get("identity")),
        session=_parse_session(raw.get("session")),
        messages=_parse_messages(raw.get("messages")),
        intercepts=_parse_intercepts(raw.get("intercepts")),
        hooks_file=_parse_hooks(raw.get("hooks"), path),
        log_level=_parse_logging(raw.get("logging")),
        skills_enabled=skills_enabled,
        skills_files=skills_files,
        skills_text=skills_text,
        api=api,
        card=_parse_card(raw.get("card")),
        env_values=bot_env,
    )


# --------------------------------------------------------------------------
# 多 Agent 发现（门户网关用）
# --------------------------------------------------------------------------


@dataclass
class DiscoveredBot:
    """
    网关扫描一个 bots/ 目录时，对其中每个 Agent 的发现结果。

    config 为 None 表示这个 Agent 加载失败（error 里有原因），网关不把它挂上去，
    但会在 GET /agents 里标为不可用——一个 Agent 配置坏了不该拖垮整个网关。
    """

    name: str
    config: BotConfig | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.config is not None


def discover_api_bots(
    bots_dir: str | Path, *, load_env: bool = True
) -> list[DiscoveredBot]:
    """
    扫描一个 bots/ 父目录，找出所有「开了对外接口（api.enabled）」的 Agent，
    供门户网关一次挂多个 Agent 用。

    规则：
    - 只看直接子目录里含 bot.yaml 的，按名字排序；
    - 跳过以 . 或 _ 开头的目录（.trash 回收站、_skills 共享技能目录等）；
    - 逐个 load_bot_config，单个失败只记录 error、不中断，保证坏一个不拖垮整体；
    - 只有加载成功且 api.enabled=true 的才算「可挂载」（config 非 None）；
      加载失败的也返回（config=None + error），让 GET /agents 能标为不可用；
    - 加载成功但没开 api.enabled 的，直接忽略（不进结果，它本就不该对外）。

    返回按 Agent 名字排序的 DiscoveredBot 列表。
    """
    parent = Path(bots_dir).expanduser()
    if not parent.is_absolute():
        parent = (Path.cwd() / parent).resolve()
    else:
        parent = parent.resolve()

    if not parent.is_dir():
        raise ConfigError(_m(
            f"bots 目录不存在：{parent}",
            f"bots directory not found: {parent}",
        ))

    result: list[DiscoveredBot] = []
    for child in sorted(parent.iterdir()):
        if child.name.startswith((".", "_")):
            continue
        if not child.is_dir() or not (child / "bot.yaml").is_file():
            continue

        try:
            cfg = load_bot_config(child, load_env=load_env)
        except ConfigError as e:
            result.append(DiscoveredBot(name=child.name, error=str(e)))
            continue
        except Exception as e:  # 配置以外的意外错误也不能拖垮扫描
            logger.exception("加载 Agent %s 时出现意外错误", child.name)
            result.append(
                DiscoveredBot(
                    name=child.name,
                    error=f"意外错误（{type(e).__name__}）：{e}",
                )
            )
            continue

        if not cfg.api.enabled:
            # 没开对外接口的 Agent 不纳入网关（它本就不该暴露 /chat）
            logger.debug("Agent %s 未开启 api.enabled，网关跳过", child.name)
            continue

        result.append(DiscoveredBot(name=child.name, config=cfg))

    return result


# --------------------------------------------------------------------------
# 运行中热加载提示词 / 技能文件
# --------------------------------------------------------------------------

class ContentWatcher:
    """
    盯着提示词文件和技能文件，有变化就把新内容写回配置对象。

    背景：技能文件（如 Demand 系统发布的锚点集）会在 Agent 运行期间被更新。
    只在启动时读一次的话，要重启 Agent 才能看到新内容，而且配置页的预览
    （每次都重读）会和线上结果对不上。

    做法：每次拼 system prompt 前调用 refresh()，只取一下各文件的修改时间和大小，
    和上次比较；没变就什么都不读，变了才重新读。

    约定：
    - 只读 bot.yaml 里明确列出的文件，不扫描目录，发布方的临时文件
      （如 .xxx.md.tmp）不会被读到。
    - 读文件都是打开、读完、立即关闭，不长期占着文件。
    - 读失败（文件缺失、内容为空、编码错误等）时保留上一版内容，不让请求失败；
      同一个失败状态只记一次 WARNING，下次请求还会重试，文件恢复后自动生效。
    - 只热加载提示词正文和技能正文。bot.yaml 本身的改动（比如新勾选一个技能）
      仍需重启。
    - 第一次 refresh() 一定会重读一遍，避免启动加载与建立基线之间文件被替换造成的遗漏。
    """

    def __init__(self, config: BotConfig):
        self.config = config
        self._sigs: dict[str, Any] | None = None
        self._failed_sigs: dict[str, Any] | None = None

    def _prompt_path(self) -> Path | None:
        if self.config.prompt_source == "inline":
            return None
        return Path(self.config.prompt_source)

    def _skill_files(self) -> list[str]:
        cfg = self.config
        if not (cfg.skills_enabled and cfg.skills_files):
            return []
        return list(cfg.skills_files)

    def _signature(self) -> dict[str, Any]:
        paths: list[Path] = []
        prompt_path = self._prompt_path()
        if prompt_path is not None:
            paths.append(prompt_path)
        for fname in self._skill_files():
            try:
                paths.append(_skill_path(self.config.bot_dir, fname))
            except ConfigError:
                continue
        sigs: dict[str, Any] = {}
        for p in paths:
            try:
                st = p.stat()
                sigs[str(p)] = (st.st_mtime_ns, st.st_size)
            except OSError:
                sigs[str(p)] = None
        return sigs

    def refresh(self) -> bool:
        """
        文件有变化就重新读。返回 True 表示本次确实更新了配置里的内容。
        """
        sigs = self._signature()
        if sigs == self._sigs:
            return False

        cfg = self.config
        try:
            prompt_path = self._prompt_path()
            new_prompt = _read_prompt_file(prompt_path) if prompt_path is not None else None
            files = self._skill_files()
            new_skills = _read_skill_files(cfg.bot_dir, files) if files else None
        except (ConfigError, OSError, UnicodeDecodeError) as e:
            if sigs != self._failed_sigs:
                logger.warning("提示词/技能文件重新加载失败，继续使用上一版内容：%s", e)
                self._failed_sigs = sigs
            return False

        first_time = self._sigs is None
        self._sigs = sigs
        self._failed_sigs = None

        changed = False
        if new_prompt is not None and new_prompt != cfg.prompt_text:
            cfg.prompt_text = new_prompt
            changed = True
        if new_skills is not None and new_skills != cfg.skills_text:
            cfg.skills_text = new_skills
            changed = True
        if changed and not first_time:
            logger.info("检测到提示词/技能文件有更新，已重新加载（%s）", "、".join(sigs))
        elif changed:
            logger.info("提示词/技能文件在启动后有更新，已按最新内容加载")
        return changed


# --------------------------------------------------------------------------
# 摘要输出（供 validate 命令用）
# --------------------------------------------------------------------------


def mask_secret(value: str, keep: int = 4) -> str:
    """密钥打码，只留前几位便于确认是不是填对了那一个"""
    if not value:
        return "(空)"
    if len(value) <= keep:
        return "*" * len(value)
    return value[:keep] + "*" * (len(value) - keep)


def config_summary(cfg: BotConfig) -> str:
    """人可读的配置摘要，密钥打码。给 `botkit validate` 用。

    默认中文（CLI/运行时）。配置页面英文界面下会按 Accept-Language 输出英文。
    """
    if get_message_lang() == "en":
        return _config_summary_en(cfg)

    lines: list[str] = []
    lines.append(f"bot 名称         : {cfg.name}")
    lines.append(f"bot 目录         : {cfg.bot_dir}")
    lines.append(f"日志级别         : {cfg.log_level}")
    lines.append("")
    lines.append("[企微]")
    if cfg.has_wecom:
        lines.append(f"  bot_id         : {mask_secret(cfg.wecom.bot_id)}")
        lines.append(f"  bot_secret     : {mask_secret(cfg.wecom.bot_secret)}")
    else:
        lines.append("  (未配企微凭证，不连企微长连接)")
    lines.append("")
    lines.append("[对外接口]")
    if cfg.api.enabled:
        lines.append(f"  chat 接口      : 已开启，端口 {cfg.api.port}")
        lines.append(f"  鉴权 token     : {mask_secret(cfg.api.token) if cfg.api.token else '(缺失，配置无效)'}")
    else:
        lines.append("  chat 接口      : 未开启")
    lines.append("")
    lines.append("[名片]")
    if cfg.card.description:
        lines.append(f"  简介           : {cfg.card.description.splitlines()[0][:60]}")
    else:
        lines.append("  简介           : (未填写，建议在 card.description 里用一句话说明这个 Agent 做什么)")
    lines.append(f"  版本           : {cfg.card.version}")
    if cfg.card.skills:
        lines.append(f"  技能说明       : {len(cfg.card.skills)} 项（{'、'.join(s.name for s in cfg.card.skills)}）")
    else:
        lines.append("  技能说明       : (无)")
    lines.append("")
    lines.append("[LLM]")
    lines.append(f"  后端           : {cfg.llm.client}")
    lines.append(f"  api_url        : {cfg.llm.api_url}")
    lines.append(f"  api_key        : {mask_secret(cfg.llm.api_key)}")
    lines.append(f"  模型           : {cfg.llm.model}")
    lines.append(f"  超时(秒)       : {cfg.llm.timeout_seconds:g}")
    lines.append(f"  最大工具轮次   : {cfg.llm.max_tool_rounds}")
    lines.append(f"  工具结果上限   : {cfg.llm.max_tool_result_chars} 字")
    lines.append(f"  识图           : {'开（企微里发的图片会交给模型）' if cfg.llm.vision else '关'}")
    lines.append("")
    lines.append("[提示词]")
    lines.append(f"  来源           : {cfg.prompt_source}")
    lines.append(f"  长度           : {len(cfg.prompt_text)} 字")
    first_line = cfg.prompt_text.splitlines()[0] if cfg.prompt_text else ""
    lines.append(f"  首行           : {first_line[:60]}")
    lines.append("")
    lines.append("[技能]")
    if cfg.skills_enabled and cfg.skills_files:
        lines.append(f"  启用           : 是（{len(cfg.skills_files)} 个，{len(cfg.skills_text)} 字）")
        lines.append(f"  文件           : {'、'.join(cfg.skills_files)}")
    else:
        lines.append("  启用           : 否")
    lines.append("")
    lines.append("[MCP 服务端]")
    if not cfg.mcp.servers:
        lines.append("  （未配置，纯 LLM 对话，不接任何工具）")
    for s in cfg.mcp.servers:
        lines.append(f"  - {s.name}")
        lines.append(f"      url        : {s.url}")
        lines.append(f"      身份头     : {s.identity_header or '(不发送)'}")
        if s.headers:
            masked = "、".join(f"{k}: {mask_secret(v)}" for k, v in s.headers.items())
            lines.append(f"      额外请求头 : {masked}")
        allow = "、".join(s.allow_tools) if s.allow_tools else "(全部放开)"
        lines.append(f"      白名单     : {allow}")
        if s.deny_tools:
            lines.append(f"      黑名单     : {'、'.join(s.deny_tools)}")
    lines.append("")
    lines.append("[本地工具]")
    if cfg.local_tools.enabled:
        lines.append(f"  启用           : {'、'.join(cfg.local_tools.enabled)}")
        lines.append(f"  工作目录       : {cfg.local_tools.workdir}")
        lines.append(f"  单文件上限     : {cfg.local_tools.max_file_bytes} 字节")
        lines.append(
            f"  上传限额       : 一次最多 {cfg.local_tools.max_upload_files} 个、合计 "
            f"{cfg.local_tools.max_upload_total_bytes} 字节；会话目录总量 {cfg.local_tools.max_workspace_bytes} 字节"
        )
        lines.append(f"  会话隔离       : {'是' if cfg.local_tools.session_isolation else '否（所有会话共用工作目录）'}")
        lines.append(f"  产出物保留     : {cfg.local_tools.retention_days} 天（下载链接同样有效这么久）")
        lines.append(f"  下载地址       : {cfg.api.public_base_url or '(未配置 api.public_base_url，企微回复不带下载链接)'}")
    else:
        lines.append("  启用           : (无)")
    lines.append("")
    lines.append("[身份]")
    lines.append(f"  来源           : {cfg.identity.source}")
    lines.append(f"  校验正则       : {cfg.identity.pattern or '(不校验)'}")
    if cfg.identity.inject:
        for inj in cfg.identity.inject:
            lines.append(f"  强制注入       : {inj.tool}.{inj.arg}")
    else:
        lines.append("  强制注入       : (无)")
    lines.append("")
    lines.append("[会话]")
    lines.append(f"  模式           : {cfg.session.mode}（{'群机器人' if cfg.session.mode == 'group' else '个人对话'}）")
    lines.append(f"  隔离粒度       : {cfg.session.scope}")
    lines.append(f"  保留轮数       : {cfg.session.max_turns}")
    lines.append(f"  空闲过期(秒)   : {cfg.session.ttl_seconds}")
    lines.append(
        f"  上下文预算     : {cfg.session.context_tokens or '不限（只按轮数）'}"
        f"{' token' if cfg.session.context_tokens else ''}"
    )
    lines.append(f"  工具调用历史   : {'保留' if cfg.session.keep_tool_history else '不保留'}")
    lines.append(f"  滚动摘要       : {'开（早期内容压成摘要）' if cfg.session.summarize else '关（早期内容直接丢掉）'}")
    if cfg.session.persist:
        keep = (
            "永久" if cfg.session.retention_days == 0
            else f"{cfg.session.retention_days} 天"
        )
        lines.append(f"  会话落盘       : 开（重启可恢复，记录保留 {keep}）")
    else:
        lines.append("  会话落盘       : 关（重启即丢）")
    lines.append("")
    lines.append("[文案]")
    lines.append(f"  重置关键词     : {'、'.join(cfg.messages.reset_keywords) or '(无)'}")
    lines.append(f"  工具进度文案   : {len(cfg.messages.tool_progress)} 条")
    suffix_preview = cfg.messages.reply_suffix.strip().replace("\n", " ")
    lines.append(f"  回复后缀       : {suffix_preview[:40] if suffix_preview else '(无)'}")
    lines.append("")
    lines.append("[前置拦截]")
    if cfg.intercepts:
        for idx, rule in enumerate(cfg.intercepts, 1):
            conds = list(rule.match)
            if rule.match_regex:
                conds.append(f"正则:{rule.match_regex}")
            lines.append(f"  规则 {idx}        : {'、'.join(conds)}")
    else:
        lines.append("  (无，所有消息都进 LLM)")
    lines.append("")
    lines.append("[Hook]")
    lines.append(f"  文件           : {cfg.hooks_file or '(无)'}")
    return "\n".join(lines)


def _config_summary_en(cfg: BotConfig) -> str:
    """config_summary 的英文版（配置页面英文界面用）。"""
    lines: list[str] = []
    lines.append(f"bot name        : {cfg.name}")
    lines.append(f"bot directory   : {cfg.bot_dir}")
    lines.append(f"log level       : {cfg.log_level}")
    lines.append("")
    lines.append("[WeCom]")
    if cfg.has_wecom:
        lines.append(f"  bot_id        : {mask_secret(cfg.wecom.bot_id)}")
        lines.append(f"  bot_secret    : {mask_secret(cfg.wecom.bot_secret)}")
    else:
        lines.append("  (no WeCom credentials, not connecting to WeCom)")
    lines.append("")
    lines.append("[External API]")
    if cfg.api.enabled:
        lines.append(f"  chat API      : enabled, port {cfg.api.port}")
        lines.append(f"  auth token    : {mask_secret(cfg.api.token) if cfg.api.token else '(missing; invalid config)'}")
    else:
        lines.append("  chat API      : disabled")
    lines.append("")
    lines.append("[Card]")
    if cfg.card.description:
        lines.append(f"  description   : {cfg.card.description.splitlines()[0][:60]}")
    else:
        lines.append("  description   : (empty; set card.description to say in one line what this Agent does)")
    lines.append(f"  version       : {cfg.card.version}")
    if cfg.card.skills:
        lines.append(f"  skills        : {len(cfg.card.skills)} ({', '.join(s.name for s in cfg.card.skills)})")
    else:
        lines.append("  skills        : (none)")
    lines.append("")
    lines.append("[LLM]")
    lines.append(f"  backend       : {cfg.llm.client}")
    lines.append(f"  api_url       : {cfg.llm.api_url}")
    lines.append(f"  api_key       : {mask_secret(cfg.llm.api_key)}")
    lines.append(f"  model         : {cfg.llm.model}")
    lines.append(f"  timeout (s)   : {cfg.llm.timeout_seconds:g}")
    lines.append(f"  max tool rounds: {cfg.llm.max_tool_rounds}")
    lines.append(f"  tool result cap: {cfg.llm.max_tool_result_chars} chars")
    lines.append(f"  vision        : {'on (images sent in WeCom go to the model)' if cfg.llm.vision else 'off'}")
    lines.append("")
    lines.append("[Prompt]")
    lines.append(f"  source        : {cfg.prompt_source}")
    lines.append(f"  length        : {len(cfg.prompt_text)} chars")
    first_line = cfg.prompt_text.splitlines()[0] if cfg.prompt_text else ""
    lines.append(f"  first line    : {first_line[:60]}")
    lines.append("")
    lines.append("[Skills]")
    if cfg.skills_enabled and cfg.skills_files:
        lines.append(f"  enabled       : yes ({len(cfg.skills_files)} files, {len(cfg.skills_text)} chars)")
        lines.append(f"  files         : {', '.join(cfg.skills_files)}")
    else:
        lines.append("  enabled       : no")
    lines.append("")
    lines.append("[MCP servers]")
    if not cfg.mcp.servers:
        lines.append("  (none configured, pure LLM chat, no tools)")
    for s in cfg.mcp.servers:
        lines.append(f"  - {s.name}")
        lines.append(f"      url       : {s.url}")
        lines.append(f"      id header : {s.identity_header or '(not sent)'}")
        if s.headers:
            masked = ", ".join(f"{k}: {mask_secret(v)}" for k, v in s.headers.items())
            lines.append(f"      extra hdrs: {masked}")
        allow = ", ".join(s.allow_tools) if s.allow_tools else "(all open)"
        lines.append(f"      allowlist : {allow}")
        if s.deny_tools:
            lines.append(f"      denylist  : {', '.join(s.deny_tools)}")
    lines.append("")
    lines.append("[Local tools]")
    if cfg.local_tools.enabled:
        lines.append(f"  enabled       : {', '.join(cfg.local_tools.enabled)}")
        lines.append(f"  workdir       : {cfg.local_tools.workdir}")
        lines.append(f"  max file bytes: {cfg.local_tools.max_file_bytes}")
        lines.append(
            f"  upload limits : up to {cfg.local_tools.max_upload_files} files, "
            f"{cfg.local_tools.max_upload_total_bytes} bytes per batch; "
            f"{cfg.local_tools.max_workspace_bytes} bytes per session directory"
        )
        lines.append(f"  session isolation: {'yes' if cfg.local_tools.session_isolation else 'no (all sessions share the workdir)'}")
        lines.append(f"  artifact retention: {cfg.local_tools.retention_days} days (download links last as long)")
        lines.append(f"  download base : {cfg.api.public_base_url or '(api.public_base_url not set; WeCom replies carry no download link)'}")
    else:
        lines.append("  enabled       : (none)")
    lines.append("")
    lines.append("[Identity]")
    lines.append(f"  source        : {cfg.identity.source}")
    lines.append(f"  pattern       : {cfg.identity.pattern or '(not validated)'}")
    if cfg.identity.inject:
        for inj in cfg.identity.inject:
            lines.append(f"  inject        : {inj.tool}.{inj.arg}")
    else:
        lines.append("  inject        : (none)")
    lines.append("")
    lines.append("[Session]")
    lines.append(f"  mode          : {cfg.session.mode} ({'group bot' if cfg.session.mode == 'group' else 'personal chat'})")
    lines.append(f"  scope         : {cfg.session.scope}")
    lines.append(f"  max turns     : {cfg.session.max_turns}")
    lines.append(f"  idle ttl (s)  : {cfg.session.ttl_seconds}")
    lines.append(
        f"  context budget: {cfg.session.context_tokens or 'none (turn count only)'}"
        f"{' tokens' if cfg.session.context_tokens else ''}"
    )
    lines.append(f"  tool history  : {'kept' if cfg.session.keep_tool_history else 'not kept'}")
    lines.append(f"  summary       : {'fold early turns into a rolling summary' if cfg.session.summarize else 'off (drop early turns)'}")
    if cfg.session.persist:
        keep = (
            "forever" if cfg.session.retention_days == 0
            else f"{cfg.session.retention_days} days"
        )
        lines.append(f"  persistence   : on (restored after restart, records kept {keep})")
    else:
        lines.append("  persistence   : off (lost on restart)")
    lines.append("")
    lines.append("[Copy]")
    lines.append(f"  reset keywords: {', '.join(cfg.messages.reset_keywords) or '(none)'}")
    lines.append(f"  tool progress : {len(cfg.messages.tool_progress)} entries")
    suffix_preview = cfg.messages.reply_suffix.strip().replace("\n", " ")
    lines.append(f"  reply suffix  : {suffix_preview[:40] if suffix_preview else '(none)'}")
    lines.append("")
    lines.append("[Intercepts]")
    if cfg.intercepts:
        for idx, rule in enumerate(cfg.intercepts, 1):
            conds = list(rule.match)
            if rule.match_regex:
                conds.append(f"regex:{rule.match_regex}")
            lines.append(f"  rule {idx}       : {', '.join(conds)}")
    else:
        lines.append("  (none, all messages go to the LLM)")
    lines.append("")
    lines.append("[Hook]")
    lines.append(f"  file          : {cfg.hooks_file or '(none)'}")
    return "\n".join(lines)
