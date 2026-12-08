#!/usr/bin/env python3
"""Multi-model agent: one conversation, switchable models, built-in token accounting."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

import runtime

try:
    import tomllib
except ModuleNotFoundError:
    tomllib = None

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("AGENT_CONFIG") or (SCRIPT_DIR / "models.json"))
AGENT_HOME = Path(os.environ.get("AGENT_HOME") or (Path.home() / ".multi-model-agent"))
DOWNLOAD_DIR = Path(os.environ.get("AGENT_DOWNLOAD_DIR") or (AGENT_HOME / "downloads"))

RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504}
MAX_TOOL_OUTPUT = 20000

DEFAULT_SYSTEM_PROMPT = (
    "你是一个可以直接操作本机环境的通用智能体。"
    "可用工具：run_shell（执行 shell 命令）、read_file（读文件）、write_file（写文件）、list_dir（列目录）、"
    "publish_download（把文件复制到 WebUI 下载目录）、get_token_usage（查询本次会话和历史 Token 用量）。"
    "用户要求把某个文件加入下载路径、提供下载或分享文件时，调用 publish_download，不要只给出路径。"
    "需要事实时先用工具核实，不要凭空猜测文件内容或命令结果。"
    "用户询问 Token 消耗时，调用 get_token_usage 获取真实数据再回答。"
    "执行破坏性、不可逆或影响面较大的操作前，先说明原因。"
    "当用户只是在询问你是否具备某种能力（例如“能否生成小说”“可以写文章吗”“会不会写代码”）时，"
    "这属于确认性提问：先用一两句话回答可以或不可以，并询问主题、篇幅、风格、用途等必要信息，"
    "在用户明确确认前不要输出正文、示例、提纲或代码。"
    "对于可能产生较长内容的请求（小说、文章、报告、代码等），如果缺少主题、篇幅、风格等关键信息，"
    "先简短确认再生成，不要自行编造参数后直接输出。"
    "最终回答使用用户使用的语言，简洁、准确，给出关键结论。"
)

TOOL_DEFS = [
    {
        "name": "run_shell",
        "description": "在用户机器上执行 shell 命令，返回合并后的 stdout/stderr 与退出码。命令在当前工作目录执行。",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "要执行的 shell 命令"},
                "timeout": {"type": "integer", "description": "超时秒数，默认 120，最大 1200"},
            },
            "required": ["command"],
        },
    },
    {
        "name": "read_file",
        "description": "读取一个文本文件的内容。默认最多读取 200000 字节。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径，支持 ~"},
                "max_bytes": {"type": "integer", "description": "最多读取的字节数"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "把文本内容写入文件（覆盖或新建），自动创建父目录。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径，支持 ~"},
                "content": {"type": "string", "description": "要写入的完整内容"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "list_dir",
        "description": "列出目录下的文件和子目录。",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "目录路径，默认为当前目录"},
            },
        },
    },
    {
        "name": "publish_download",
        "description": (
            "把本机上的一个文件复制到 Agent 的 WebUI 下载目录，用户可在页面顶部的“文件下载”中点击下载。"
            "当用户要求把文件加入下载路径、提供下载或分享文件时使用。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "要提供下载的源文件路径，支持 ~"},
                "name": {"type": "string", "description": "下载目录中显示的文件名，默认为源文件名"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "get_token_usage",
        "description": "查询当前会话与历史累计的 Token 用量，包括输入、输出、缓存命中和按模型细分。",
        "parameters": {"type": "object", "properties": {}},
    },
]

APPROVAL_TOOLS = {"run_shell", "write_file"}
FILE_TOOLS = {"run_shell", "write_file", "read_file", "list_dir", "publish_download"}
DESTRUCTIVE_RE = re.compile(
    r"(^|[;&|()\s/])(rm|rmdir|unlink|shred)\s|find\b[^\n]*\s-delete\b|truncate\b",
    re.IGNORECASE,
)
PACKAGE_INSTALL_RE = re.compile(
    r"(^|[;&|()\s/])(sudo\s+)?"
    r"(pip3?|pipx|python3?(?:\.\d+)?\s+-m\s+pip|uv(?:\s+pip)?|poetry|npm|pnpm|yarn|"
    r"apt|apt-get|yum|dnf|apk|conda|brew|cargo|gem|composer)"
    r"\s+(install|add|upgrade|update|uninstall|remove)\b",
    re.IGNORECASE,
)
SUDO_RE = re.compile(r"(^|[;&|()\s/])sudo\s", re.IGNORECASE)

LONG_CONTENT_RE = re.compile(
    r"(小说|故事|文章|文案|剧本|诗歌|诗|作文|论文|报告|方案|计划|邮件|演讲稿|歌词|段子|长文|代码|程序)"
)
GENERATION_VERB_RE = re.compile(r"(生成|写|创作|编写|撰写|做|画)")
INQUIRY_HINT_RE = re.compile(r"吗|？|\?|能否|能不能|可不可以|是否可以|是否|会不会|行不行|可以吗")
LONG_CONTENT_EN_RE = re.compile(
    r"\b(novel|story|article|essay|report|poem|code|screenplay|script|lyrics)\b", re.IGNORECASE
)
INQUIRY_EN_RE = re.compile(
    r"\b(can|could|are you able to|do you know how to)\b.{0,40}\b(write|generate|create|produce|make)\b",
    re.IGNORECASE,
)
CLARIFY_CONSTRAINT = (
    "用户当前只是在询问能力或可行性，并没有确认开始。"
    "请只做简短确认（不超过 60 字），并询问必要参数（主题或功能、篇幅或规模、风格或用途、是否保存为文件）。"
    "禁止输出任何正文、示例、提纲、代码或长篇内容。"
)
CLARIFY_REPLY = (
    "可以，不过为了避免浪费 Token，开始前请先确认几点：\n"
    "1. 主题或功能\n"
    "2. 篇幅或规模\n"
    "3. 风格或用途\n"
    "4. 是否需要保存为文件\n\n"
    "你回复具体要求或「开始」后，我再生成内容。"
)
WRAPUP_SYSTEM_PROMPT = (
    "你是一个执行型 Agent 的总结器。用户交给 Agent 一个任务，Agent 已经执行了若干步骤。"
    "请根据给出的执行记录，用用户使用的语言直接输出给用户的最终答复："
    "说明已完成的工作与关键结论、涉及的文件或命令、未完成的部分，以及建议的下一步。"
    "不要调用工具，不要输出空内容。"
)
WRAPUP_CONSTRAINT = (
    "注意：这是工具调用轮次达到上限后的收尾总结。请在第一句说明本轮已达到工具调用上限，"
    "并告诉用户回复「继续」可以接着做。"
)
EMPTY_REPLY_NUDGE = (
    "\n\n【回复要求】上一次请求没有得到可见文字。"
    "请直接输出给用户的文字回复；如果需要继续操作，可以调用工具。禁止输出空内容。"
)
EVAL_SYSTEM_PROMPT = (
    "你是执行型 Agent 的任务验收器。根据用户请求、执行记录和候选最终答复，"
    "判断任务是否已经完成并满足用户的要求。"
    "如果用户请求本身是在询问能力或等待用户确认参数，视为已满足。"
    "只输出一行 JSON，不要输出任何其他文字，格式为："
    '{"satisfied": true, "reason": "简要说明", "next_steps": "未完成时还需要执行什么"}'
)
AUTO_CONTINUE_CONSTRAINT = (
    "\n\n【自动继续】上一轮达到工具调用上限后，验收认为任务尚未完成。"
    "请继续完成剩余工作；不要重复已经完成的步骤。"
)


def is_generation_inquiry(text: str) -> bool:
    text = (text or "").strip()
    if not text or len(text) > 300:
        return False
    if not LONG_CONTENT_RE.search(text) and not LONG_CONTENT_EN_RE.search(text):
        return False
    if LONG_CONTENT_EN_RE.search(text) and INQUIRY_EN_RE.search(text):
        return True
    if not GENERATION_VERB_RE.search(text):
        return False
    return bool(INQUIRY_HINT_RE.search(text))


def parse_verdict(raw: str) -> dict:
    """解析验收模型输出的 JSON；无法解析时按“已满足”处理。"""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = "\n".join(line for line in text.splitlines() if not line.strip().startswith("```"))
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return {"satisfied": True, "reason": "验收结果无法解析，按已完成处理"}
    try:
        data = json.loads(text[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return {"satisfied": True, "reason": "验收结果无法解析，按已完成处理"}
    if not isinstance(data, dict):
        return {"satisfied": True, "reason": "验收结果无法解析，按已完成处理"}
    satisfied = data.get("satisfied", True)
    if isinstance(satisfied, str):
        satisfied = satisfied.strip().lower() in {"true", "yes", "1", "satisfied"}
    else:
        satisfied = bool(satisfied)
    return {
        "satisfied": satisfied,
        "reason": str(data.get("reason") or ""),
        "next_steps": str(data.get("next_steps") or ""),
    }


class AgentError(Exception):
    pass


class ContextOverflow(AgentError):
    """接口因上下文过长拒绝请求；调用方应压缩后重试或给出可见说明。"""


class HTTPStatusError(AgentError):
    def __init__(self, code: int, body: str):
        self.code = code
        self.body = body
        super().__init__(f"HTTP {code}: {body[:500]}")


class BudgetExceeded(AgentError):
    pass


class GuardStop(AgentError):
    pass


def default_config() -> dict:
    return {
        "default_model": "deepseek",
        "auto_approve": False,
        "max_tool_steps": 40,
        "auto_continue_rounds": 1,
        "shell_timeout": 120,
        "context_compress": {
            "enabled": True,
            "threshold_tokens": COMPRESS_DEFAULT_THRESHOLD,
            "keep_recent_messages": 6,
            "max_rounds": 4,
            "summarize_input_chars": 60000,
            "shrink_tool_output_chars": 1200,
        },
        "system_prompt": DEFAULT_SYSTEM_PROMPT,
        "usage_log": str(AGENT_HOME / "usage.jsonl"),
        "providers": {
            "kimi": {
                "protocol": "anthropic",
                "base_url": "https://api.kimi.com/coding/v1",
                "auth_style": "both",
                "api_key_env": "KIMI_API_KEY",
                "api_key_from": [
                    {
                        "file": "~/.kimi-code/credentials/kimi-code.json",
                        "json_paths": [["access_token"], ["tokens", "access_token"]],
                    },
                    {
                        "file": "~/.kimi-code/config.toml",
                        "toml_path": ["providers", "managed:kimi-code", "api_key"],
                    },
                ],
            },
            "deepseek": {
                "protocol": "openai",
                "base_url": "http://localhost:8030/v1",
                "api_key_env": "DEEPSEEK_API_KEY",
                "api_key_from": {
                    "file": "~/.kimi-code/config.toml",
                    "toml_path": ["providers", "local-deepseek", "api_key"],
                },
            },
        },
        "models": {
            "deepseek": {
                "provider": "deepseek",
                "model": "DeepSeek-V4.1-Flash-1017",
                "display": "DeepSeek V4.1 Flash (local)",
                "max_context": 262144,
                "max_tokens": 8192,
            },
            "kimi": {
                "provider": "kimi",
                "model": "kimi-for-coding",
                "display": "Kimi K2.8 Preview",
                "max_context": 1048576,
                "max_tokens": 8192,
            },
            "kimi-fast": {
                "provider": "kimi",
                "model": "kimi-for-coding-highspeed",
                "display": "Kimi K2.7 Code Highspeed",
                "max_context": 262144,
                "max_tokens": 8192,
            },
            "k3": {
                "provider": "kimi",
                "model": "k3",
                "display": "Kimi K3",
                "max_context": 262144,
                "max_tokens": 8192,
            },
            "k3-256k": {
                "provider": "kimi",
                "model": "k3-256k",
                "display": "Kimi K3 256k",
                "max_context": 262144,
                "max_tokens": 8192,
            },
            "k3.1-pro": {
                "provider": "kimi",
                "model": "k3.1-pro-highspeed",
                "display": "Kimi K3.1 Pro Highspeed",
                "max_context": 1048576,
                "max_tokens": 8192,
            },
        },
    }


def merge_config(base: dict, extra: dict) -> dict:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            merge_config(base[key], value)
        else:
            base[key] = value
    return base


def apply_env_overrides(cfg: dict) -> dict:
    """Allow AGENT_BASE_URL_<PROVIDER> / AGENT_USAGE_LOG to override config (container friendly)."""
    usage_log = os.environ.get("AGENT_USAGE_LOG")
    if usage_log and usage_log.strip():
        cfg["usage_log"] = usage_log.strip()
    providers = cfg.get("providers")
    if not isinstance(providers, dict):
        return cfg
    for name, provider in providers.items():
        if not isinstance(provider, dict):
            continue
        key = "AGENT_BASE_URL_" + re.sub(r"[^A-Za-z0-9]+", "_", str(name)).upper()
        value = os.environ.get(key)
        if value and value.strip():
            provider["base_url"] = value.strip()
    return cfg


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        CONFIG_PATH.write_text(
            json.dumps(default_config(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"已生成配置文件：{CONFIG_PATH}", file=sys.stderr)
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        raise AgentError(f"读取配置文件失败 {CONFIG_PATH}: {exc}") from None
    local_path = Path(
        os.environ.get("AGENT_LOCAL_CONFIG") or (CONFIG_PATH.parent / "models.local.json")
    )
    if local_path.exists():
        try:
            local_cfg = json.loads(local_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise AgentError(f"读取本地覆盖配置失败 {local_path}: {exc}") from None
        if not isinstance(local_cfg, dict):
            raise AgentError(f"本地覆盖配置必须是 JSON 对象：{local_path}")
        cfg = merge_config(cfg, local_cfg)
    apply_env_overrides(cfg)
    if not cfg.get("models"):
        raise AgentError(f"配置文件 {CONFIG_PATH} 缺少 models 段")
    if not cfg.get("providers"):
        raise AgentError(f"配置文件 {CONFIG_PATH} 缺少 providers 段")
    return cfg


def expand(path: str) -> Path:
    return Path(os.path.expanduser(str(path)))


def dig(data, keys):
    for key in keys:
        if not isinstance(data, dict) or key not in data:
            return None
        data = data[key]
    return data


def resolve_api_key(provider: dict, provider_name: str) -> tuple[str, str]:
    env_name = provider.get("api_key_env")
    if env_name and os.environ.get(env_name):
        return os.environ[env_name].strip(), f"env:{env_name}"

    literal = provider.get("api_key")
    if isinstance(literal, str) and literal.strip():
        return literal.strip(), "config"

    raw_source = provider.get("api_key_from") or {}
    sources = raw_source if isinstance(raw_source, list) else [raw_source]
    for src in sources:
        file_value = src.get("file")
        if not file_value:
            continue
        path = expand(file_value)
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8")
            suffix = path.suffix.lower()
            if suffix == ".toml":
                if tomllib is None:
                    raise AgentError("需要 Python 3.11+ 才能读取 TOML 密钥")
                data = tomllib.loads(text)
            elif suffix == ".json":
                data = json.loads(text)
            else:
                value = text.strip()
                if value:
                    return value, f"file:{path}"
                continue
            paths = src.get("toml_path") or src.get("json_paths") or src.get("json_path") or []
            if paths and isinstance(paths[0], str):
                paths = [paths]
            for keys in paths:
                value = dig(data, keys)
                if isinstance(value, str) and value.strip():
                    return value.strip(), f"{suffix.lstrip('.')}:{path}"
        except AgentError:
            raise
        except Exception:
            continue

    hint = f"环境变量 {env_name}" if env_name else "api_key 字段"
    raise AgentError(
        f"模型提供方 '{provider_name}' 没有可用的 API Key。"
        f"请设置{hint}，或在 {CONFIG_PATH} 的 providers.{provider_name} 里填写 api_key。"
    )


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    cjk = len(re.findall(r"[\u3400-\u9fff\u3000-\u303f\uff00-\uffef]", text))
    other = max(0, len(text) - cjk)
    return max(1, int(cjk * 1.1 + other / 3.6))


COMPRESS_DEFAULT_THRESHOLD = 186 * 1024

# 接口报错里出现这些片段时按「上下文超限」处理：先压缩再重试一次，
# 而不是把原始 HTTP 400 直接抛给用户，导致整轮没有任何回复。
CONTEXT_ERROR_MARKERS = (
    "context length",
    "context_length",
    "maximum context",
    "context window",
    "prompt is too long",
    "input is too long",
    "too many tokens",
    "token limit",
    "reduce the length",
    "string too long",
)


def is_context_error(text: str) -> bool:
    lowered = (text or "").lower()
    if any(marker in lowered for marker in CONTEXT_ERROR_MARKERS):
        return True
    if "上下文" in lowered and any(word in lowered for word in ("超出", "超过", "过长", "太长", "上限")):
        return True
    if "长度" in lowered and "超" in lowered:
        return True
    return False


COMPRESS_SYSTEM_PROMPT = (
    "你是一个对话上下文压缩器。请把给出的历史对话压缩成一段简洁的中文摘要，供后续对话继续使用。\n"
    "必须保留：用户的目标与偏好、已经确认的结论与决定、涉及的文件路径与关键命令、尚未完成的事项。\n"
    "可以丢弃：寒暄客套、重复表述、冗长的命令输出与工具原始结果。\n"
    "只输出摘要正文，不要标题、不要解释，不超过 800 字。"
)


def estimate_messages_tokens(messages: list, system_prompt: str = "", tools: list | None = None) -> int:
    """估算一次请求的输入 token 总量（系统提示词 + 消息 + 工具定义）。"""
    parts = [system_prompt or ""]
    for message in messages or []:
        parts.append(str(message.get("content") or ""))
        calls = message.get("tool_calls")
        if calls:
            parts.append(json.dumps(calls, ensure_ascii=False))
        blocks = message.get("_anthropic_blocks")
        if blocks:
            parts.append(json.dumps(blocks, ensure_ascii=False))
    if tools:
        parts.append(json.dumps(tools, ensure_ascii=False))
    return estimate_tokens("\n".join(parts))


def render_transcript(messages: list, tool_limit: int = 400) -> str:
    """把消息列表渲染成纯文本，供摘要模型阅读或被规则摘要使用。"""
    lines = []
    for message in messages or []:
        role = message.get("role")
        content = str(message.get("content") or "")
        if role == "user":
            lines.append("【用户】" + content)
        elif role == "assistant":
            if content:
                lines.append("【助手】" + content)
            for call in message.get("tool_calls") or []:
                lines.append(
                    "【助手调用工具】%s %s"
                    % (call.get("name") or "?", compact(call.get("arguments") or {}, 200))
                )
        elif role == "tool":
            lines.append("【工具 %s 结果】%s" % (message.get("name") or "?", compact(content, tool_limit)))
    return "\n".join(lines)


def fallback_summary(messages: list) -> str:
    """摘要模型不可用时的规则摘要。"""
    requests = [str(m.get("content") or "").strip() for m in messages or [] if m.get("role") == "user"]
    tools = {}
    for message in messages or []:
        if message.get("role") == "tool":
            name = message.get("name") or "?"
            tools[name] = tools.get(name, 0) + 1
    parts = []
    if requests:
        parts.append("用户在此前对话中提出的请求：")
        for text in requests[-10:]:
            parts.append("- " + compact(text, 120))
    if tools:
        parts.append("已调用的工具：" + "、".join(f"{name}×{count}" for name, count in tools.items()))
    return "\n".join(parts) or "此前对话无可保留内容。"


def merge_summary(previous: str, addition: str, limit: int = 4000) -> str:
    previous = (previous or "").strip()
    addition = (addition or "").strip()
    if not previous:
        return addition[:limit]
    if not addition:
        return previous
    merged = previous + "\n" + addition
    if len(merged) > limit:
        merged = "…（更早的摘要已省略）\n" + merged[-(limit - 12):]
    return merged


def compact(value, limit: int = 160) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = text.replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 3] + "..."


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_timestamp(value) -> datetime | None:
    if not value:
        return None
    try:
        timestamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        timestamp = timestamp.astimezone()
    return timestamp


def aggregate_usage(log_path: Path, since: datetime | None = None, bucket: str = "day") -> dict:
    totals = {"requests": 0, "prompt": 0, "completion": 0, "cached": 0}
    by_model = {}
    series = {}
    if not log_path.exists():
        return {"totals": totals, "by_model": by_model, "series": series}
    try:
        with log_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                timestamp = parse_timestamp(record.get("ts"))
                if since is not None and (timestamp is None or timestamp < since):
                    continue
                prompt = int(record.get("prompt_tokens") or 0)
                completion = int(record.get("completion_tokens") or 0)
                cached = int(record.get("cached_tokens") or 0)
                totals["requests"] += 1
                totals["prompt"] += prompt
                totals["completion"] += completion
                totals["cached"] += cached

                alias = record.get("alias") or record.get("model") or "?"
                item = by_model.setdefault(
                    alias, {"requests": 0, "prompt": 0, "completion": 0, "cached": 0}
                )
                item["requests"] += 1
                item["prompt"] += prompt
                item["completion"] += completion
                item["cached"] += cached

                if timestamp is None:
                    continue
                if bucket == "hour":
                    key = timestamp.strftime("%Y-%m-%d %H:00")
                elif bucket == "week":
                    key = timestamp.strftime("%G-W%V")
                elif bucket == "month":
                    key = timestamp.strftime("%Y-%m")
                else:
                    key = timestamp.strftime("%Y-%m-%d")
                entry = series.setdefault(key, {"prompt": 0, "completion": 0})
                entry["prompt"] += prompt
                entry["completion"] += completion
    except OSError:
        pass
    return {"totals": totals, "by_model": by_model, "series": series}


def aggregate_dimension(log_path: Path, field: str, since: datetime | None = None) -> dict:
    """Group usage records by an optional metadata field (role/sop/run_id)."""
    groups: dict[str, dict] = {}
    if not log_path.exists():
        return groups
    try:
        with log_path.open("r", encoding="utf-8") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                timestamp = parse_timestamp(record.get("ts"))
                if since is not None and (timestamp is None or timestamp < since):
                    continue
                key = str(record.get(field) or "未标注")
                item = groups.setdefault(
                    key,
                    {"requests": 0, "prompt": 0, "completion": 0, "cached": 0, "cost": 0.0},
                )
                item["requests"] += 1
                item["prompt"] += int(record.get("prompt_tokens") or 0)
                item["completion"] += int(record.get("completion_tokens") or 0)
                item["cached"] += int(record.get("cached_tokens") or 0)
                item["cost"] += float(record.get("cost") or 0.0)
    except OSError:
        pass
    return groups


def post_json(url: str, headers: dict, payload: dict, timeout: float) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise AgentError(f"接口返回的不是 JSON：{raw[:300]}") from None


def call_endpoint(url: str, headers: dict, payload: dict, timeout: float, retries: int = 2) -> dict:
    for attempt in range(retries + 1):
        try:
            return post_json(url, headers, payload, timeout)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            if exc.code in RETRY_STATUS and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise HTTPStatusError(exc.code, body) from None
        except urllib.error.URLError as exc:
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise AgentError(f"网络错误（{url}）：{exc.reason}") from None
        except (socket.timeout, TimeoutError):
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise AgentError(f"请求超时（>{timeout:g}s）：{url}") from None
    raise AgentError("请求失败")


def to_openai_messages(messages: list, system_prompt: str) -> list:
    result = [{"role": "system", "content": system_prompt}]
    for message in messages:
        role = message["role"]
        if role == "assistant":
            item = {"role": "assistant", "content": message.get("content") or None}
            calls = message.get("tool_calls") or []
            if calls:
                item["tool_calls"] = [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {
                            "name": call["name"],
                            "arguments": json.dumps(call.get("arguments") or {}, ensure_ascii=False),
                        },
                    }
                    for call in calls
                ]
            result.append(item)
        elif role == "tool":
            result.append(
                {
                    "role": "tool",
                    "tool_call_id": message["tool_call_id"],
                    "content": message.get("content") or "",
                }
            )
        else:
            result.append({"role": "user", "content": message.get("content") or ""})
    return result


def to_anthropic_messages(messages: list, provider_name: str) -> list:
    result = []
    pending_results = []

    def flush_results():
        if pending_results:
            result.append({"role": "user", "content": pending_results.copy()})
            pending_results.clear()

    for message in messages:
        role = message["role"]
        if role == "tool":
            pending_results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": message["tool_call_id"],
                    "content": message.get("content") or "",
                }
            )
            continue
        flush_results()
        if role == "assistant":
            blocks = message.get("_anthropic_blocks")
            if blocks and message.get("_provider") == provider_name:
                result.append({"role": "assistant", "content": blocks})
                continue
            content_blocks = []
            if message.get("content"):
                content_blocks.append({"type": "text", "text": message["content"]})
            for call in message.get("tool_calls") or []:
                content_blocks.append(
                    {
                        "type": "tool_use",
                        "id": call["id"],
                        "name": call["name"],
                        "input": call.get("arguments") or {},
                    }
                )
            if content_blocks:
                result.append({"role": "assistant", "content": content_blocks})
        else:
            result.append({"role": "user", "content": [{"type": "text", "text": message.get("content") or ""}]})
    flush_results()
    return result


def anthropic_headers(provider: dict, key: str) -> dict:
    style = provider.get("auth_style") or "both"
    headers = {"anthropic-version": provider.get("anthropic_version") or "2023-06-01"}
    if style in ("x-api-key", "both"):
        headers["x-api-key"] = key
    if style in ("bearer", "both"):
        headers["Authorization"] = f"Bearer {key}"
    return headers


def normalize_anthropic_usage(usage: dict) -> dict:
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    cache_write = int(usage.get("cache_creation_input_tokens") or 0)
    prompt = int(usage.get("input_tokens") or 0) + cache_read + cache_write
    completion = int(usage.get("output_tokens") or 0)
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "cached_tokens": cache_read,
        "estimated": False,
    }


def call_anthropic(
    provider: dict,
    provider_name: str,
    model_cfg: dict,
    messages: list,
    system_prompt: str,
    tools: list,
    max_tokens: int | None,
) -> dict:
    key, key_source = resolve_api_key(provider, provider_name)
    url = provider["base_url"].rstrip("/") + "/messages"
    payload = {
        "model": model_cfg["model"],
        "max_tokens": max_tokens or model_cfg.get("max_tokens", 8192),
        "system": system_prompt,
        "messages": to_anthropic_messages(messages, provider_name),
    }
    if tools:
        payload["tools"] = [
            {
                "name": tool["name"],
                "description": tool["description"],
                "input_schema": tool["parameters"],
            }
            for tool in tools
        ]
    payload.update(model_cfg.get("extra_body") or {})

    styles = []
    for style in [provider.get("auth_style") or "both", "bearer", "x-api-key", "both"]:
        if style not in styles:
            styles.append(style)
    data = None
    last_error = None
    for style in styles:
        attempt_provider = dict(provider)
        attempt_provider["auth_style"] = style
        try:
            data = call_endpoint(url, anthropic_headers(attempt_provider, key), payload, provider.get("timeout", 300))
            break
        except HTTPStatusError as exc:
            last_error = exc
            if exc.code != 401:
                break
    if data is None:
        if last_error and last_error.code == 401:
            hint = provider.get("api_key_env") or "对应的环境变量"
            raise AgentError(
                f"Kimi 认证失败（401）。密钥来源：{key_source}。"
                f"如果它已过期，请重新登录 Kimi Code 或设置环境变量 {hint}。"
            )
        detail = f"HTTP {last_error.code}: {last_error.body[:600]}" if last_error else "未知错误"
        raise AgentError(f"{provider_name} API 错误：{detail}")

    text_parts = []
    reasoning_parts = []
    tool_calls = []
    for block in data.get("content") or []:
        kind = block.get("type")
        if kind == "text":
            text_parts.append(block.get("text") or "")
        elif kind == "thinking":
            reasoning_parts.append(block.get("thinking") or "")
        elif kind == "tool_use":
            tool_calls.append(
                {
                    "id": block.get("id") or f"toolu_{uuid.uuid4().hex[:12]}",
                    "name": block.get("name") or "",
                    "arguments": block.get("input") or {},
                }
            )
    usage = normalize_anthropic_usage(data.get("usage") or {})
    return {
        "text": "".join(text_parts).strip(),
        "reasoning": "".join(reasoning_parts).strip(),
        "tool_calls": tool_calls,
        "usage": usage,
        "blocks": data.get("content") or [],
        "finish_reason": data.get("stop_reason"),
    }


def call_openai(
    provider: dict,
    provider_name: str,
    model_cfg: dict,
    messages: list,
    system_prompt: str,
    tools: list,
    max_tokens: int | None,
    extra_body: dict | None = None,
) -> dict:
    key, _ = resolve_api_key(provider, provider_name)
    url = provider["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {key}"}
    payload = {
        "model": model_cfg["model"],
        "messages": to_openai_messages(messages, system_prompt),
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    elif model_cfg.get("max_tokens"):
        payload["max_tokens"] = model_cfg["max_tokens"]
    if tools:
        payload["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["parameters"],
                },
            }
            for tool in tools
        ]
    payload.update(model_cfg.get("extra_body") or {})
    if extra_body:
        payload.update(extra_body)

    try:
        data = call_endpoint(url, headers, payload, provider.get("timeout", 300))
    except HTTPStatusError as exc:
        if exc.code == 401:
            hint = provider.get("api_key_env") or "对应的环境变量"
            raise AgentError(f"{provider_name} 认证失败（401）。请检查 {hint} 或配置文件中的密钥。") from None
        raise AgentError(f"{provider_name} API 错误 HTTP {exc.code}: {exc.body[:600]}") from None

    choices = data.get("choices") or []
    if not choices:
        raise AgentError(f"{provider_name} 返回了空 choices：{compact(data, 300)}")
    message = choices[0].get("message") or {}
    tool_calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        raw_args = function.get("arguments") or "{}"
        try:
            arguments = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
        except json.JSONDecodeError:
            arguments = {"__raw_arguments__": raw_args}
        tool_calls.append(
            {
                "id": call.get("id") or f"call_{uuid.uuid4().hex[:12]}",
                "name": function.get("name") or "",
                "arguments": arguments,
            }
        )

    if not tool_calls:
        legacy = message.get("function_call")
        if isinstance(legacy, dict) and legacy.get("name"):
            raw_args = legacy.get("arguments") or "{}"
            try:
                arguments = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
            except json.JSONDecodeError:
                arguments = {"__raw_arguments__": raw_args}
            tool_calls.append(
                {
                    "id": f"call_{uuid.uuid4().hex[:12]}",
                    "name": legacy.get("name") or "",
                    "arguments": arguments,
                }
            )

    raw_content = message.get("content")
    if isinstance(raw_content, list):
        text = "".join(
            part.get("text") or "" for part in raw_content if isinstance(part, dict)
        )
    else:
        text = str(raw_content or "")
    reasoning_text = message.get("reasoning_content") or message.get("reasoning") or ""

    usage = data.get("usage") or {}
    if usage:
        details = usage.get("prompt_tokens_details") or {}
        normalized = {
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "cached_tokens": int(details.get("cached_tokens") or 0),
            "estimated": False,
        }
    else:
        normalized = None
    return {
        "text": text.strip(),
        "reasoning": str(reasoning_text).strip(),
        "tool_calls": tool_calls,
        "usage": normalized,
        "blocks": None,
        "finish_reason": choices[0].get("finish_reason"),
    }


class UsageTracker:
    def __init__(self, log_path: Path, session_id: str):
        self.log_path = log_path
        self.session_id = session_id
        self.session = {}
        self.last_prompt = 0
        self.requests = 0

    def record(self, alias: str, model_id: str, usage: dict, meta: dict | None = None) -> dict:
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        cached = int(usage.get("cached_tokens") or 0)
        record = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "session": self.session_id,
            "alias": alias,
            "model": model_id,
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "cached_tokens": cached,
            "total_tokens": prompt + completion,
            "estimated": bool(usage.get("estimated")),
            "cost": round(float(usage.get("cost") or 0.0), 6),
        }
        for key, value in (meta or {}).items():
            if value not in (None, "", []):
                record[key] = value
        item = self.session.setdefault(
            alias,
            {"model": model_id, "requests": 0, "prompt": 0, "completion": 0, "cached": 0},
        )
        item["requests"] += 1
        item["prompt"] += prompt
        item["completion"] += completion
        item["cached"] += cached
        self.requests += 1
        self.last_prompt = prompt
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            print(f"提示：Token 日志写入失败（{exc}），本次统计仅在内存中有效。", file=sys.stderr)
        return record

    def session_totals(self) -> dict:
        return {
            "requests": sum(item["requests"] for item in self.session.values()),
            "prompt": sum(item["prompt"] for item in self.session.values()),
            "completion": sum(item["completion"] for item in self.session.values()),
            "cached": sum(item["cached"] for item in self.session.values()),
        }

    def all_time(self) -> dict:
        totals = {"requests": 0, "prompt": 0, "completion": 0, "cached": 0}
        by_model = {}
        days = {}
        if not self.log_path.exists():
            return {"totals": totals, "by_model": by_model, "days": days}
        try:
            with self.log_path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    prompt = int(record.get("prompt_tokens") or 0)
                    completion = int(record.get("completion_tokens") or 0)
                    cached = int(record.get("cached_tokens") or 0)
                    totals["requests"] += 1
                    totals["prompt"] += prompt
                    totals["completion"] += completion
                    totals["cached"] += cached
                    alias = record.get("alias") or record.get("model") or "?"
                    item = by_model.setdefault(alias, {"requests": 0, "prompt": 0, "completion": 0, "cached": 0})
                    item["requests"] += 1
                    item["prompt"] += prompt
                    item["completion"] += completion
                    item["cached"] += cached
                    day = str(record.get("ts") or "")[:10]
                    if day:
                        day_item = days.setdefault(day, {"requests": 0, "prompt": 0, "completion": 0})
                        day_item["requests"] += 1
                        day_item["prompt"] += prompt
                        day_item["completion"] += completion
        except OSError:
            pass
        return {"totals": totals, "by_model": by_model, "days": days}


def print_usage_table(tracker: UsageTracker) -> None:
    session = tracker.session
    totals = tracker.session_totals()
    print("\n本次会话 Token 用量")
    if not session:
        print("  （还没有调用过模型）")
    else:
        print(f"  {'模型':<14}{'请求':>6}{'输入':>12}{'输出':>12}{'缓存命中':>12}")
        for alias, item in session.items():
            print(
                f"  {alias:<14}{item['requests']:>6}{item['prompt']:>12,}{item['completion']:>12,}{item['cached']:>12,}"
            )
        print(
            f"  {'合计':<14}{totals['requests']:>6}{totals['prompt']:>12,}{totals['completion']:>12,}{totals['cached']:>12,}"
        )
        print(f"  合计 token：{totals['prompt'] + totals['completion']:,}（输入 {totals['prompt']:,} + 输出 {totals['completion']:,}）")

    all_time = tracker.all_time()
    grand = all_time["totals"]
    print("\n历史累计（跨会话）")
    if grand["requests"]:
        print(f"  请求 {grand['requests']:,} 次 · 输入 {grand['prompt']:,} · 输出 {grand['completion']:,} · 缓存命中 {grand['cached']:,}")
        print(f"  总 token：{grand['prompt'] + grand['completion']:,}")
        print("  按模型：")
        for alias, item in sorted(all_time["by_model"].items(), key=lambda kv: -(kv[1]["prompt"] + kv[1]["completion"])):
            print(
                f"    {alias:<14}{item['requests']:>6} 次  {item['prompt'] + item['completion']:>12,} token"
            )
    else:
        print("  （暂无记录）")
    print(f"  明细日志：{tracker.log_path}")
    print()


class Agent:
    def __init__(
        self,
        cfg: dict,
        alias: str,
        no_tools: bool = False,
        auto: bool = False,
        verbose: bool = False,
        event_sink=None,
        session_id: str | None = None,
    ):
        self.cfg = cfg
        self.models = cfg["models"]
        self.providers = cfg["providers"]
        if alias not in self.models:
            raise AgentError(f"未知模型别名 '{alias}'。可用：{', '.join(self.models)}")
        self.alias = alias
        self.messages = []
        self.tools_enabled = not no_tools
        self.auto_approve = bool(cfg.get("auto_approve")) or auto
        self.approval_mode = "auto" if self.auto_approve else "standard"
        self.approval_handler = None
        self.thinking = None
        self.verbose = verbose
        self.event_sink = event_sink
        self.system_prompt = cfg.get("system_prompt") or DEFAULT_SYSTEM_PROMPT
        self.turn_constraint = ""
        self.context_summary = ""
        self.archive = []
        self.budget = None
        self.usage_meta: dict = {}
        self.strategy = str(cfg.get("strategy") or "react")
        guard_cfg = cfg.get("guard") or {}
        self.guard_max_repeat = int(guard_cfg.get("max_repeat") or 3)
        self.guard_max_seconds = int(guard_cfg.get("max_seconds") or 1800)
        self._compress_usage = {"requests": 0, "prompt": 0, "completion": 0, "cached": 0}
        # 估算值与接口实际 prompt 用量的比例，用来校正上下文估算（长会话下通常低估 30%~50%）
        self.prompt_ratio = 1.0
        log_path = expand(cfg.get("usage_log") or (AGENT_HOME / "usage.jsonl"))
        session_id = session_id or (datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6])
        self.usage = UsageTracker(log_path, session_id)
        self._key_cache = {}
        self.model = self._model()

    def _system_prompt(self) -> str:
        """系统提示词 + 压缩摘要 + 本轮临时约束。"""
        prompt = self.system_prompt
        if self.context_summary:
            prompt = (
                prompt
                + "\n\n【历史对话摘要】此前对话已被压缩，摘要如下，请把它当作已发生的事实：\n"
                + self.context_summary
            )
        if self.turn_constraint:
            prompt = prompt + "\n\n【本轮约束】" + self.turn_constraint
        return prompt

    def _model(self) -> dict:
        return self.models[self.alias]

    def _provider(self) -> tuple[str, dict]:
        model_cfg = self._model()
        name = model_cfg["provider"]
        if name not in self.providers:
            raise AgentError(f"模型 {self.alias} 引用了未定义的 provider '{name}'")
        return name, self.providers[name]

    def key_status(self, alias: str) -> str:
        model_cfg = self.models.get(alias) or {}
        name = model_cfg.get("provider")
        provider = self.providers.get(name)
        if not provider:
            return "provider 未定义"
        try:
            _, source = resolve_api_key(provider, name)
            return f"✓ {source}"
        except AgentError as exc:
            return f"✗ {exc}"

    def switch(self, alias: str) -> None:
        if alias not in self.models:
            print(f"未知模型 '{alias}'。可用：{', '.join(self.models)}")
            return
        self.alias = alias
        self.model = self._model()
        print(f"已切换到 {alias} · {self.model.get('display') or self.model['model']}")

    def _pricing_for(self, alias: str) -> dict:
        pricing = self.cfg.get("pricing") or {}
        model_cfg = self.models.get(alias) or {}
        return (
            pricing.get(alias)
            or pricing.get(model_cfg.get("model"))
            or model_cfg.get("pricing")
            or {}
        )

    def _budget_guard(self) -> None:
        if not self.budget:
            return
        reason = self.budget.check()
        if reason:
            raise BudgetExceeded(reason)

    def _budget_account(self, record: dict, alias: str) -> None:
        if not self.budget:
            return
        tokens = int(record.get("total_tokens") or 0)
        cost = float(record.get("cost") or 0.0)
        self.budget.add(tokens, cost)
        self._emit(
            "budget",
            budget=self.budget.to_dict(),
            tokens=tokens,
            cost=round(cost, 6),
            alias=alias,
        )

    def _call_model(
        self,
        messages: list,
        with_tools: bool,
        max_tokens: int | None = None,
        alias: str | None = None,
        force_no_thinking: bool = False,
        thinking: bool | None = None,
        system_override: str | None = None,
        account_budget: bool = True,
    ) -> dict:
        if account_budget:
            self._budget_guard()
        target_alias = alias or self.alias
        model_cfg = self.models[target_alias]
        provider_name, provider = (
            model_cfg["provider"],
            self.providers[model_cfg["provider"]],
        )
        protocol = (provider.get("protocol") or "openai").lower()
        tools = TOOL_DEFS if (with_tools and self.tools_enabled) else []
        system_prompt = self._system_prompt() if system_override is None else system_override
        thinking_enabled = bool(model_cfg.get("thinking_default")) if thinking is None else bool(thinking)
        extra_body = None
        if force_no_thinking:
            extra_body = provider.get("disable_thinking_body")
        elif provider.get("enable_thinking_body") or provider.get("disable_thinking_body"):
            key = "enable_thinking_body" if thinking_enabled else "disable_thinking_body"
            extra_body = provider.get(key)

        configured_max = int(max_tokens or model_cfg.get("max_tokens") or 8192)
        max_context = int(model_cfg.get("max_context") or 0)
        prompt_estimate = estimate_messages_tokens(messages, system_prompt, tools)
        calibrated_estimate = int(prompt_estimate * self.prompt_ratio)
        if model_cfg.get("max_tokens_from_context") and max_context:
            configured_max = min(configured_max, max(1024, max_context - calibrated_estimate - 8192))
        if thinking_enabled and not force_no_thinking:
            configured_max = min(configured_max, int(model_cfg.get("thinking_max_tokens") or configured_max))

        try:
            if protocol == "anthropic":
                reply = call_anthropic(
                    provider, provider_name, model_cfg, messages, system_prompt, tools, configured_max
                )
            elif protocol == "openai":
                reply = call_openai(
                    provider,
                    provider_name,
                    model_cfg,
                    messages,
                    system_prompt,
                    tools,
                    configured_max,
                    extra_body=extra_body,
                )
            else:
                raise AgentError(f"未知 protocol '{protocol}'")
        except AgentError as exc:
            if is_context_error(str(exc)):
                raise ContextOverflow(str(exc)) from None
            raise

        usage = reply.get("usage")
        estimated = False
        if not usage:
            estimated = True
            usage = {
                "prompt_tokens": prompt_estimate,
                "completion_tokens": estimate_tokens(reply.get("text") or ""),
                "cached_tokens": 0,
                "estimated": True,
            }
        if not estimated:
            self._observe_prompt_usage(prompt_estimate, usage)
        reply["usage"] = usage
        pricing = self._pricing_for(target_alias)
        usage["cost"] = runtime.compute_cost(
            pricing,
            int(usage.get("prompt_tokens") or 0),
            int(usage.get("completion_tokens") or 0),
        )
        record = self.usage.record(target_alias, model_cfg["model"], usage, meta=self.usage_meta)
        record["requests"] = 1
        reply["record"] = record

        can_retry = (
            not force_no_thinking
            and not (reply.get("text") or "").strip()
            and not reply["tool_calls"]
            and bool(provider.get("disable_thinking_body"))
        )
        if not can_retry:
            if account_budget:
                self._budget_account(record, target_alias)
            return reply

        print("[提示] 模型返回空内容，关闭思考模式后重试一次…", file=sys.stderr)
        nudge_system = (self._system_prompt() if system_override is None else system_override) + EMPTY_REPLY_NUDGE
        retry = self._call_model(
            messages,
            with_tools=with_tools,
            max_tokens=max_tokens,
            alias=target_alias,
            force_no_thinking=True,
            system_override=nudge_system,
            account_budget=False,
        )
        retry_record = retry["record"]
        combined = {
            "requests": int(record.get("requests") or 1) + int(retry_record.get("requests") or 1),
            "prompt_tokens": int(record.get("prompt_tokens") or 0) + int(retry_record.get("prompt_tokens") or 0),
            "completion_tokens": int(record.get("completion_tokens") or 0)
            + int(retry_record.get("completion_tokens") or 0),
            "cached_tokens": int(record.get("cached_tokens") or 0) + int(retry_record.get("cached_tokens") or 0),
            "estimated": bool(record.get("estimated")) or bool(retry_record.get("estimated")),
            "cost": float(record.get("cost") or 0.0) + float(retry_record.get("cost") or 0.0),
        }
        combined["total_tokens"] = combined["prompt_tokens"] + combined["completion_tokens"]
        retry["record"] = combined
        if account_budget:
            self._budget_account(combined, target_alias)
        return retry

    def set_usage_context(self, **meta) -> None:
        """Tag subsequent usage records with run/role/task dimensions."""
        self.usage_meta = {key: value for key, value in meta.items() if value not in (None, "", [])}

    def call_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        max_tokens: int = 2048,
        attempts: int = 3,
        schema_hint: str = "",
        thinking: bool = False,
    ) -> tuple[dict | None, list[dict], str]:
        return runtime.call_json_with_repair(
            self._call_model,
            system_prompt,
            user_prompt,
            max_tokens=max_tokens,
            attempts=attempts,
            thinking=thinking,
            schema_hint=schema_hint,
        )

    def generate_plan(
        self,
        goal: str,
        sop: str = "custom",
        role_variants: dict | None = None,
        max_tasks: int = 6,
    ) -> tuple[runtime.Plan | None, list[dict], str]:
        sop_cfg = runtime.SOP_TEMPLATES.get(sop) or runtime.SOP_TEMPLATES["custom"]
        stages = "\n".join(
            f"- {item['role']}：{item['title']}" for item in sop_cfg.get("stages") or []
        )
        roles = "、".join(f"{key}（{value['title']}）" for key, value in runtime.ROLES.items())
        variants = role_variants or {}
        variant_text = "\n".join(f"- {key}: {value}" for key, value in variants.items()) or "（默认）"
        base_prompt = (
            f"用户目标：\n{goal}\n\n"
            f"SOP 模板：{sop_cfg['title']} — {sop_cfg['description']}\n"
            f"模板阶段：\n{stages}\n\n"
            f"可用角色：{roles}\n"
            f"角色提示词变体：\n{variant_text}\n\n"
            f"任务数量不超过 {max_tasks} 个。"
        )
        records: list[dict] = []
        errors = ""
        for _attempt in range(2):
            prompt = base_prompt
            if errors:
                prompt += f"\n\n上一次生成的计划无效：{errors}\n请修正后重新输出完整 JSON。"
            data, call_records, error = self.call_json(
                runtime.PLANNER_SYSTEM_PROMPT,
                prompt,
                max_tokens=3072,
                attempts=2,
                schema_hint=runtime.PLANNER_SCHEMA_HINT,
            )
            records.extend(call_records)
            if not data:
                errors = error
                continue
            plan = runtime.Plan.from_model(data, goal)
            problems = plan.validate()
            if not problems:
                if bool(self.cfg.get("structured_review", True)):
                    plan, review_records = self.review_plan(plan, goal)
                    records.extend(review_records)
                return plan, records, ""
            errors = "；".join(problems)
        plan = self.fallback_plan(goal, sop)
        return plan, records, errors or "计划生成失败，已使用内置模板"

    def review_plan(self, plan: runtime.Plan, goal: str) -> tuple[runtime.Plan, list[dict]]:
        user_prompt = (
            f"用户目标：\n{goal}\n\n"
            f"待审核计划：\n{json.dumps(plan.to_dict(), ensure_ascii=False, indent=2)}"
        )
        data, records, _error = self.call_json(
            runtime.PLAN_REVIEWER_SYSTEM_PROMPT,
            user_prompt,
            max_tokens=2048,
            attempts=1,
            schema_hint='{"ok": true/false, "issues": ["..."], "tasks": [...]}',
        )
        if not data or data.get("ok", True):
            return plan, records
        raw_tasks = data.get("tasks")
        if isinstance(raw_tasks, list) and raw_tasks:
            revised = runtime.Plan.from_model({"goal": goal, "tasks": raw_tasks}, goal)
            if not revised.validate():
                revised.version = plan.version + 1
                return revised, records
        return plan, records

    def review_task(self, task: runtime.Task, goal: str) -> tuple[dict, list[dict]]:
        user_prompt = (
            f"总体目标：\n{goal}\n\n"
            f"当前任务：{task.title}\n"
            f"任务指令：\n{task.instruction}\n\n"
            f"实际结果：\n{task.result or '（空）'}\n\n"
            f"产物：{', '.join(task.artifacts) or '（无）'}"
        )
        data, records, error = self.call_json(
            runtime.TASK_REVIEWER_SYSTEM_PROMPT,
            user_prompt,
            max_tokens=1024,
            attempts=2,
            schema_hint='{"accepted": true/false, "reason": "...", "next_steps": "..."}',
        )
        if not data:
            return {"accepted": True, "reason": error or "验收调用失败，按完成处理", "next_steps": ""}, records
        accepted = data.get("accepted", True)
        if isinstance(accepted, str):
            accepted = accepted.strip().lower() in {"true", "yes", "1", "accepted"}
        else:
            accepted = bool(accepted)
        return {
            "accepted": accepted,
            "reason": str(data.get("reason") or ""),
            "next_steps": str(data.get("next_steps") or ""),
        }, records

    def fallback_plan(self, goal: str, sop: str = "custom") -> runtime.Plan:
        sop_cfg = runtime.SOP_TEMPLATES.get(sop) or runtime.SOP_TEMPLATES["custom"]
        stages = sop_cfg.get("stages") or [{"role": "executor", "title": "执行"}]
        tasks: list[runtime.Task] = []
        previous = ""
        for index, stage in enumerate(stages, start=1):
            task = runtime.Task(
                id=f"t{index}",
                title=stage.get("title") or f"步骤 {index}",
                instruction=(
                    f"总体目标：{goal}\n"
                    f"当前步骤：{stage.get('title') or '执行'}\n"
                    "完成本步骤并把结果写清楚；如果需要文件产物，写入当前运行的 artifacts 目录。"
                ),
                role=str(stage.get("role") or "executor"),
                depends_on=[previous] if previous else [],
            )
            tasks.append(task)
            previous = task.id
        return runtime.Plan(goal=goal, tasks=tasks)

    def _needs_approval(self, name: str, arguments: dict) -> bool:
        mode = self.approval_mode
        if mode == "auto" or self.auto_approve:
            return False
        if mode == "necessary":
            if name != "run_shell":
                return False
            command = str(arguments.get("command") or "")
            return bool(
                DESTRUCTIVE_RE.search(command)
                or PACKAGE_INSTALL_RE.search(command)
                or SUDO_RE.search(command)
            )
        if mode == "standard":
            return name in APPROVAL_TOOLS
        return name in FILE_TOOLS

    def _approve(self, name: str, arguments: dict) -> bool:
        if name not in FILE_TOOLS:
            return True
        if not self._needs_approval(name, arguments):
            return True
        if self.approval_handler:
            try:
                return bool(self.approval_handler(name, arguments))
            except Exception:
                return False
        if not sys.stdin.isatty():
            return False
        preview = compact(json.dumps(arguments, ensure_ascii=False), 500)
        try:
            answer = input(f"\n[确认] {name} {preview}\n允许执行？[y] 是 / [n] 否 / [a] 本会话全部允许： ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        if answer == "a":
            self.auto_approve = True
            self.approval_mode = "auto"
            return True
        return answer in ("y", "yes")

    def _run_shell(self, arguments: dict) -> str:
        command = str(arguments.get("command") or "").strip()
        if not command:
            return "错误：command 不能为空"
        try:
            timeout = int(arguments.get("timeout") or self.cfg.get("shell_timeout") or 120)
        except (TypeError, ValueError):
            timeout = 120
        timeout = max(1, min(timeout, 1200))
        try:
            completed = subprocess.run(
                command,
                shell=True,
                cwd=os.getcwd(),
                capture_output=True,
                text=True,
                timeout=timeout,
                errors="replace",
            )
        except subprocess.TimeoutExpired:
            return f"命令超时（>{timeout}s）：{command}"
        except OSError as exc:
            return f"命令执行失败：{exc}"
        output = ""
        if completed.stdout:
            output += completed.stdout
        if completed.stderr:
            output += ("\n" if output and not output.endswith("\n") else "") + completed.stderr
        output = output or "（无输出）"
        output += f"\n[exit code: {completed.returncode}]"
        if len(output) > MAX_TOOL_OUTPUT:
            output = output[:MAX_TOOL_OUTPUT] + f"\n...[输出已截断，共 {len(output)} 字符]"
        return output

    def _read_file(self, arguments: dict) -> str:
        path_value = arguments.get("path")
        if not path_value:
            return "错误：path 不能为空"
        path = expand(str(path_value))
        try:
            max_bytes = int(arguments.get("max_bytes") or 200000)
        except (TypeError, ValueError):
            max_bytes = 200000
        max_bytes = max(1, min(max_bytes, 2000000))
        try:
            data = path.read_bytes()
        except OSError as exc:
            return f"读取失败：{exc}"
        truncated = len(data) > max_bytes
        text = data[:max_bytes].decode("utf-8", "replace")
        if truncated:
            text += f"\n...[文件已截断，仅读取前 {max_bytes} 字节，总大小 {len(data)} 字节]"
        return text

    def _write_file(self, arguments: dict) -> str:
        path_value = arguments.get("path")
        if not path_value:
            return "错误：path 不能为空"
        path = expand(str(path_value))
        content = arguments.get("content")
        if content is None:
            return "错误：content 不能为空"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(str(content), encoding="utf-8")
        except OSError as exc:
            return f"写入失败：{exc}"
        return f"已写入 {path}（{len(str(content))} 字符）"

    def _list_dir(self, arguments: dict) -> str:
        path = expand(str(arguments.get("path") or "."))
        try:
            entries = sorted(path.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
        except OSError as exc:
            return f"列目录失败：{exc}"
        lines = []
        for entry in entries[:500]:
            suffix = "/" if entry.is_dir() else ""
            lines.append(entry.name + suffix)
        if len(entries) > 500:
            lines.append(f"...[共 {len(entries)} 项，已截断]")
        return "\n".join(lines) or "（空目录）"

    def _publish_download(self, arguments: dict) -> str:
        path_value = arguments.get("path")
        if not path_value:
            return "错误：path 不能为空"
        source = expand(str(path_value))
        if not source.exists():
            return f"文件不存在：{source}"
        if not source.is_file():
            return f"不是普通文件：{source}"
        name = str(arguments.get("name") or source.name).strip()
        if (
            not name
            or name in (".", "..")
            or name.startswith(".")
            or "/" in name
            or "\\" in name
            or any(ord(ch) < 32 for ch in name)
        ):
            return "错误：文件名不合法，只能使用单个文件名"
        try:
            DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
            target = DOWNLOAD_DIR / name
            shutil.copy2(source, target)
        except OSError as exc:
            return f"复制到下载目录失败：{exc}"
        size = target.stat().st_size
        return (
            f"已加入下载目录：{name}（{size} 字节）。"
            "用户可在页面顶部的“文件下载”中点击下载。"
        )

    def _token_usage(self) -> str:
        totals = self.usage.session_totals()
        all_time = self.usage.all_time()
        grand = all_time["totals"]
        data = {
            "session": {
                "requests": totals["requests"],
                "prompt_tokens": totals["prompt"],
                "completion_tokens": totals["completion"],
                "cached_tokens": totals["cached"],
                "total_tokens": totals["prompt"] + totals["completion"],
                "by_model": {
                    alias: {
                        "requests": item["requests"],
                        "prompt_tokens": item["prompt"],
                        "completion_tokens": item["completion"],
                        "cached_tokens": item["cached"],
                    }
                    for alias, item in self.usage.session.items()
                },
            },
            "all_time": {
                "requests": grand["requests"],
                "prompt_tokens": grand["prompt"],
                "completion_tokens": grand["completion"],
                "cached_tokens": grand["cached"],
                "total_tokens": grand["prompt"] + grand["completion"],
            },
            "current_model": self.alias,
            "last_request_prompt_tokens": self.usage.last_prompt,
            "usage_log": str(self.usage.log_path),
        }
        return json.dumps(data, ensure_ascii=False, indent=2)

    def execute_tool(self, name: str, arguments: dict) -> str:
        if not self._approve(name, arguments):
            return "用户拒绝了该操作，未执行。请不要重试同一操作，改为询问用户。"
        if name == "run_shell":
            return self._run_shell(arguments)
        if name == "read_file":
            return self._read_file(arguments)
        if name == "write_file":
            return self._write_file(arguments)
        if name == "list_dir":
            return self._list_dir(arguments)
        if name == "publish_download":
            return self._publish_download(arguments)
        if name == "get_token_usage":
            return self._token_usage()
        return f"未知工具：{name}"

    def _emit(self, kind: str, **data) -> bool:
        if not self.event_sink:
            return False
        try:
            self.event_sink({"type": kind, **data})
        except Exception:
            pass
        return True

    def _compress_settings(self) -> dict:
        raw = self.cfg.get("context_compress") or {}
        if not isinstance(raw, dict):
            raw = {}
        threshold = raw.get("threshold_tokens")
        try:
            threshold = int(threshold or COMPRESS_DEFAULT_THRESHOLD)
        except (TypeError, ValueError):
            threshold = COMPRESS_DEFAULT_THRESHOLD
        return {
            "enabled": raw.get("enabled", True) is not False,
            "threshold": max(1024, threshold),
            "keep_recent": max(2, int(raw.get("keep_recent_messages") or 6)),
            "max_rounds": max(1, int(raw.get("max_rounds") or 4)),
            "summarize_chars": max(4000, int(raw.get("summarize_input_chars") or 60000)),
            "shrink_chars": max(200, int(raw.get("shrink_tool_output_chars") or 1200)),
        }

    def context_tokens(self) -> int:
        """当前上下文的估算 token 数（按接口实际用量校正过）。"""
        tools = TOOL_DEFS if self.tools_enabled else []
        raw = estimate_messages_tokens(self.messages, self._system_prompt(), tools)
        if not raw:
            return 0
        return int(raw * self.prompt_ratio)

    def _observe_prompt_usage(self, estimate: int, usage: dict) -> None:
        """用接口返回的真实 prompt_tokens 校正估算比例，避免压缩阈值被低估绕过。"""
        if not estimate or usage.get("estimated"):
            return
        actual = int(usage.get("prompt_tokens") or 0)
        if actual <= 0:
            return
        ratio = actual / estimate
        if not 0.5 <= ratio <= 4.0:
            return
        self.prompt_ratio = max(0.6, min(3.0, self.prompt_ratio * 0.65 + ratio * 0.35))

    def _context_threshold(self, settings: dict) -> int:
        """压缩阈值：既要低于配置值，也要给模型上下文留出安全余量。"""
        threshold = int(settings["threshold"])
        max_context = int(self._model().get("max_context") or 0)
        if max_context:
            threshold = min(threshold, max(8192, int(max_context * 0.62)))
        return threshold

    def _summarize_messages(self, chunk: list) -> str:
        """让模型把一段历史压缩成摘要；失败时退回规则摘要。"""
        transcript = render_transcript(chunk)
        if len(transcript) > 60000:
            transcript = transcript[:60000] + "\n…（更早内容已省略）"
        if not transcript.strip():
            return ""
        previous_alias = self.alias
        try:
            reply = self._call_model(
                [{"role": "user", "content": "请压缩以下历史对话：\n\n" + transcript}],
                with_tools=False,
                max_tokens=1024,
                system_override=COMPRESS_SYSTEM_PROMPT,
                thinking=False,
            )
            summary = (reply.get("text") or "").strip()
            record = reply.get("record") or {}
            self._compress_usage["requests"] += int(record.get("requests") or 1)
            self._compress_usage["prompt"] += int(record.get("prompt_tokens") or 0)
            self._compress_usage["completion"] += int(record.get("completion_tokens") or 0)
            self._compress_usage["cached"] += int(record.get("cached_tokens") or 0)
            if summary:
                return summary
        except AgentError:
            pass
        except Exception:
            pass
        finally:
            self.alias = previous_alias
            self.model = self._model()
        return fallback_summary(chunk)

    def _shrink_tool_outputs(self, messages: list, limit: int) -> int:
        """把过长的工具结果就地截断，返回被截断的条数。"""
        changed = 0
        for message in messages:
            if message.get("role") != "tool":
                continue
            content = str(message.get("content") or "")
            if len(content) <= limit:
                continue
            message["content"] = content[:limit] + "\n...[上下文压缩：工具输出已截断]"
            changed += 1
        return changed

    def _shrink_message_texts(self, messages: list, limit: int) -> int:
        """截断过长的普通消息正文（保留最后一条用户消息的原文）。"""
        last_user = -1
        for index, message in enumerate(messages):
            if message.get("role") == "user":
                last_user = index
        changed = 0
        for index, message in enumerate(messages):
            if index == last_user or message.get("role") == "tool":
                continue
            content = str(message.get("content") or "")
            if len(content) <= limit:
                continue
            message["content"] = content[:limit] + "\n...[上下文压缩：内容已截断]"
            changed += 1
        return changed

    def _cut_index(self, keep: int) -> int:
        """计算可安全丢弃的边界：切点之后第一条消息必须是 user。

        tool 消息引用了被删掉的 assistant tool_calls 会让接口直接报错，
        Anthropic 还要求消息以 user 开头，因此统一切在 user 边界上。
        """
        if len(self.messages) <= keep:
            return 0
        target = len(self.messages) - keep
        for index in range(max(0, target), len(self.messages)):
            if self.messages[index].get("role") == "user":
                return index
        return 0

    def compress_context(self, force: bool = False) -> dict:
        """压缩上下文，返回本次结果。

        逐级递进，直到估算值低于阈值或触达 max_rounds：
        1. 就地截断过长的工具输出（不丢对话结构，最省信息损失）；
        2. 把更早的消息交给模型摘要后归档，只保留最近若干条；
           摘要写入系统提示词，原始消息落盘到 context-archive/，随时可回溯。
        """
        settings = self._compress_settings()
        if not settings["enabled"] and not force:
            return {"compressed": False, "reason": "disabled"}

        before = self.context_tokens()
        threshold = self._context_threshold(settings)
        if before <= threshold and not force:
            return {
                "compressed": False,
                "reason": "below_threshold",
                "before": before,
                "threshold": threshold,
            }

        rounds = 0
        shrunk = 0
        archived_now = 0
        keep = settings["keep_recent"]

        while rounds < settings["max_rounds"]:
            rounds += 1

            # 第 1 级：截断工具输出（不破坏对话结构，信息损失最小）
            if rounds == 1:
                shrunk = self._shrink_tool_outputs(self.messages, settings["shrink_chars"])
                if shrunk and self.context_tokens() <= threshold and not force:
                    break

            # 第 2 级：摘要 + 归档早期消息
            cut = self._cut_index(keep)
            if cut <= 0:
                # 保留窗口已经压到底，仍超阈值：继续收紧也无意义
                break
            chunk = self.messages[:cut]
            tail = self.messages[cut:]
            piece = self._summarize_messages(chunk)
            if piece:
                self.context_summary = merge_summary(self.context_summary, piece)
            self.archive.extend(chunk)
            archived_now += len(chunk)
            self.messages = list(tail)
            if self.context_tokens() <= threshold and not force:
                break
            # 仍然超标：下一轮把保留条数减半，直到 2 条
            keep = max(2, keep // 2)

        # 兜底：摘要仍压不到阈值时，进一步截断工具输出与普通消息正文
        if self.context_tokens() > threshold:
            shrunk += self._shrink_tool_outputs(
                self.messages, max(200, settings["shrink_chars"] // 3)
            )
        if self.context_tokens() > threshold:
            shrunk += self._shrink_message_texts(self.messages, 4000)
        if self.context_tokens() > threshold:
            shrunk += self._shrink_message_texts(self.messages, 1500)

        after = self.context_tokens()
        result = {
            "compressed": after < before,
            "before": before,
            "after": after,
            "threshold": threshold,
            "rounds": rounds,
            "shrunk_tool_outputs": shrunk,
            "archived_messages": archived_now,
            "summary_chars": len(self.context_summary),
        }
        result["over_threshold"] = after > threshold
        if result["compressed"]:
            self._write_archive()
            self._emit("context_compressed", **result)
        if result["over_threshold"]:
            self._emit(
                "context_warning",
                after=after,
                threshold=threshold,
                message="上下文压缩后仍超过阈值，已保留最近消息，建议新建会话。",
            )
        return result

    def _ensure_headroom(self, max_tokens: int | None = None) -> None:
        """调用模型前保证上下文没有逼近 max_context，必要时强制压缩。"""
        max_context = int(self._model().get("max_context") or 0)
        if not max_context:
            return
        reserve = int(max_tokens or self._model().get("max_tokens") or 8192)
        budget = int(max_context * 0.95)
        if self.context_tokens() + reserve <= budget:
            return
        self.compress_context(force=True)
        if self.context_tokens() + reserve > budget:
            self._shrink_tool_outputs(self.messages, 400)
            self._shrink_message_texts(self.messages, 4000)
        if self.context_tokens() + reserve > budget:
            self.compress_context(force=True)

    def _write_archive(self) -> None:
        """把归档的原始消息写入磁盘，便于回溯。"""
        if not self.archive:
            return
        try:
            path = self.usage.log_path.parent / "context-archive" / (self.usage.session_id + ".json")
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "session": self.usage.session_id,
                "summary": self.context_summary,
                "messages": self.archive,
            }
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _wrap_up_reply(self, capped: bool = False) -> tuple[str, dict]:
        """基于执行记录生成可见总结。

        长工具链末尾直接让模型继续回答时，部分模型会只返回思考或空内容；
        改用纯文本执行记录单独总结，能稳定得到可见回复，也避免把占位错误写进历史。
        """
        transcript = render_transcript(self.messages, tool_limit=400)
        if len(transcript) > 60000:
            transcript = transcript[:60000] + "\n…（更早内容已省略）"
        system_prompt = WRAPUP_SYSTEM_PROMPT
        if capped:
            system_prompt += "\n" + WRAPUP_CONSTRAINT
        prefix = ""
        if self.context_summary:
            prefix = "此前对话摘要：\n" + self.context_summary + "\n\n"
        instruction = prefix + "下面是本次任务的执行记录，请输出给用户的最终答复：\n\n" + transcript
        record = {}
        try:
            reply = self._call_model(
                [{"role": "user", "content": instruction}],
                with_tools=False,
                max_tokens=2048,
                system_override=system_prompt,
                thinking=False,
            )
            record = reply.get("record") or {}
            text = (reply.get("text") or "").strip()
            if text:
                return text, record
        except Exception:
            pass
        return self._local_progress_note(capped), record

    def _local_progress_note(self, capped: bool = False) -> str:
        tools = [m for m in self.messages if m.get("role") == "tool"]
        last = compact(str((tools[-1] if tools else {}).get("content") or ""), 500)
        head = "本轮已达到工具调用上限" if capped else "模型本轮没有返回可见文字"
        parts = [head + "，以下是当前进度。"]
        if tools:
            parts.append(f"本轮已执行 {len(tools)} 次工具调用，最近一次输出：\n{last}")
        parts.append("已完成的操作都已保存在磁盘上。回复「继续」可以接着做；新建会话可以缩短上下文。")
        return "\n\n".join(parts)

    def _stop_note(self, head: str, reason: str, hint: str = "") -> str:
        tools = [m for m in self.messages if m.get("role") == "tool"]
        last = compact(str((tools[-1] if tools else {}).get("content") or ""), 500)
        parts = [f"{head}：{reason}"]
        if tools:
            parts.append(f"本轮已执行 {len(tools)} 次工具调用，最近一次输出：\n{last}")
        parts.append(
            hint or "已完成的操作都保存在磁盘上。调整预算或限制后可以重试；回复「继续」也可以接着做。"
        )
        return "\n\n".join(parts)

    def _evaluate_completion(self, candidate: str) -> dict:
        """判断达到工具上限后的候选答复是否已满足用户请求。

        解析或调用失败时一律按“已满足”处理，避免无谓地消耗 Token 或陷入循环。
        """
        request = ""
        for message in reversed(self.messages):
            if message.get("role") == "user" and isinstance(message.get("content"), str):
                request = message["content"]
                break
        if not request:
            return {"satisfied": True, "reason": "没有可对照的用户请求"}
        transcript = render_transcript(self.messages, tool_limit=300)
        if len(transcript) > 40000:
            transcript = transcript[:40000] + "\n…（更早内容已省略）"
        payload = (
            "用户请求：\n"
            + request
            + "\n\n执行记录：\n"
            + transcript
            + "\n\n候选最终答复：\n"
            + (candidate or "(空)")
        )
        record = {}
        try:
            reply = self._call_model(
                [{"role": "user", "content": payload}],
                with_tools=False,
                max_tokens=512,
                system_override=EVAL_SYSTEM_PROMPT,
                thinking=False,
            )
            record = reply.get("record") or {}
            raw = (reply.get("text") or "").strip()
        except Exception as exc:
            return {
                "satisfied": True,
                "reason": f"验收调用失败，按已完成处理：{compact(str(exc), 120)}",
                "record": record,
            }
        verdict = parse_verdict(raw)
        verdict["record"] = record
        return verdict

    def turn(
        self,
        text: str,
        thinking: bool | None = None,
        *,
        clarify_check: bool = True,
        auto_continue: bool | None = None,
        max_steps_override: int | None = None,
    ) -> dict:
        self.messages.append(
            runtime.make_message("user", text, cause_by="user", sent_from="user")
        )
        self.compress_context()
        clarify_only = is_generation_inquiry(text) if clarify_check else False
        self.turn_constraint = CLARIFY_CONSTRAINT if clarify_only else ""
        max_steps = int(max_steps_override or self.cfg.get("max_tool_steps") or 40)
        auto_rounds = (
            max(0, min(5, int(self.cfg.get("auto_continue_rounds") or 0)))
            if auto_continue is not False
            else 0
        )
        rounds_total = 1 + auto_rounds
        turn_started = time.time()
        guard_hit = ""
        budget_hit = ""
        overflow_hit = ""
        tool_signatures: dict[str, int] = {}
        last_signature = ""
        turn_prompt = 0
        turn_completion = 0
        turn_cached = 0
        turn_requests = 0
        turn_tools = 0
        turn_estimated = False
        answer_text = ""
        final_reasoning = None
        final_blocks = None

        def add_usage(record: dict) -> None:
            nonlocal turn_prompt, turn_completion, turn_cached, turn_requests
            nonlocal turn_tools, turn_estimated
            if not record:
                return
            turn_requests += int(record.get("requests") or 0)
            turn_estimated = turn_estimated or bool(record.get("estimated"))
            turn_prompt += int(record.get("prompt_tokens") or 0)
            turn_completion += int(record.get("completion_tokens") or 0)
            turn_cached += int(record.get("cached_tokens") or 0)

        for round_index in range(rounds_total):
            exhausted = True
            for _step in range(max_steps):
                if self.guard_max_seconds and time.time() - turn_started > self.guard_max_seconds:
                    guard_hit = f"本轮执行超过 {self.guard_max_seconds} 秒"
                    break
                with_tools = self.tools_enabled and not clarify_only
                self._ensure_headroom(900 if clarify_only else None)
                try:
                    reply = self._call_model(
                        self.messages,
                        with_tools=with_tools,
                        max_tokens=900 if clarify_only else None,
                        thinking=thinking,
                    )
                except ContextOverflow as exc:
                    # 压缩后重试一次；仍然超限就给出可见说明，不把原始错误抛给用户
                    self.compress_context(force=True)
                    self._shrink_tool_outputs(self.messages, 400)
                    try:
                        reply = self._call_model(
                            self.messages,
                            with_tools=with_tools,
                            max_tokens=900 if clarify_only else None,
                            thinking=thinking,
                        )
                    except ContextOverflow as retry_exc:
                        overflow_hit = compact(str(retry_exc) or str(exc), 400)
                        break
                    except BudgetExceeded as retry_exc:
                        budget_hit = str(retry_exc)
                        break
                except BudgetExceeded as exc:
                    budget_hit = str(exc)
                    break
                add_usage(reply["record"])
                step_ts = now_iso()

                if reply.get("reasoning"):
                    emitted = self._emit("reasoning", text=reply["reasoning"], ts=step_ts)
                    if not emitted and self.verbose:
                        print(f"\n[思考] {compact(reply['reasoning'], 1000)}", file=sys.stderr)

                if reply["tool_calls"] and with_tools:
                    assistant_message = runtime.make_message(
                        "assistant",
                        reply["text"] or None,
                        sent_from="agent",
                        cause_by="tool_step",
                        tool_calls=reply["tool_calls"],
                        _provider=self._provider()[0],
                        ts=step_ts,
                    )
                    if reply.get("reasoning"):
                        assistant_message["reasoning"] = reply["reasoning"]
                    if reply.get("blocks"):
                        assistant_message["_anthropic_blocks"] = reply["blocks"]
                    self.messages.append(assistant_message)
                    for call in reply["tool_calls"]:
                        arguments = call.get("arguments") or {}
                        signature = call["name"] + ":" + json.dumps(
                            arguments, ensure_ascii=False, sort_keys=True
                        )
                        repeat_count = tool_signatures.get(signature, 0) + 1
                        tool_signatures[signature] = repeat_count
                        if repeat_count >= self.guard_max_repeat:
                            guard_hit = (
                                f"检测到重复工具调用 {call['name']} 已 {repeat_count} 次，"
                                "已停止以避免循环"
                            )
                            self.messages.append(
                                runtime.make_message(
                                    "tool",
                                    "已停止：检测到重复工具调用",
                                    tool_call_id=call["id"],
                                    name=call["name"],
                                    cause_by=call["name"],
                                )
                            )
                            break
                        turn_tools += 1
                        if not self._emit(
                            "tool_call",
                            id=call.get("id") or "",
                            name=call["name"],
                            arguments=arguments,
                            ts=step_ts,
                        ):
                            print(f"\n→ {call['name']}({compact(arguments, 300)})", flush=True)
                        result = self.execute_tool(call["name"], arguments)
                        summary = compact(result, 200)
                        result_ts = now_iso()
                        if not self._emit(
                            "tool_result",
                            id=call.get("id") or "",
                            name=call["name"],
                            summary=summary,
                            output=result,
                            ts=result_ts,
                        ):
                            print(f"← {summary}", flush=True)
                        self.messages.append(
                            runtime.make_message(
                                "tool",
                                result,
                                tool_call_id=call["id"],
                                name=call["name"],
                                cause_by=call["name"],
                                ts=result_ts,
                            )
                        )
                    if guard_hit:
                        break
                    self.compress_context()
                    continue

                answer_text = (reply["text"] or "").strip()
                if not answer_text:
                    if clarify_only:
                        answer_text = CLARIFY_REPLY
                    else:
                        # 模型只返回思考或空消息：不再把占位错误写进历史，
                        # 而是用执行记录生成一次可见总结。
                        answer_text, wrap_record = self._wrap_up_reply()
                        add_usage(wrap_record)
                if clarify_only and len(answer_text) > 500:
                    answer_text = CLARIFY_REPLY
                final_reasoning = reply.get("reasoning")
                final_blocks = reply.get("blocks")
                exhausted = False
                break

            if budget_hit:
                answer_text = self._stop_note("预算已用尽", budget_hit)
                final_reasoning = None
                final_blocks = None
                break
            if guard_hit:
                answer_text = self._stop_note("已触发防护停止", guard_hit)
                final_reasoning = None
                final_blocks = None
                break
            if overflow_hit:
                answer_text = self._stop_note(
                    "上下文已超出模型上限",
                    overflow_hit,
                    hint=(
                        "已完成的操作都保存在磁盘上。回复「继续」我会在压缩上下文后接着做；"
                        "新建会话也能避免上下文继续变大。"
                    ),
                )
                final_reasoning = None
                final_blocks = None
                break

            if not exhausted:
                break

            # 工具步数用完：先用执行记录生成收尾总结。
            candidate, wrap_record = self._wrap_up_reply(capped=True)
            add_usage(wrap_record)
            answer_text = candidate
            final_reasoning = None
            final_blocks = None
            if round_index >= rounds_total - 1:
                break

            self._emit("notice", message="本轮已达到工具调用上限，正在自动检查结果是否完整…")
            verdict = self._evaluate_completion(candidate)
            add_usage(verdict.get("record") or {})
            if verdict.get("satisfied", True):
                self._emit("notice", message="自动检查完成：结果已满足要求")
                break
            reason = compact(str(verdict.get("reason") or "任务尚未完成"), 120)
            self._emit("notice", message=f"自动检查：{reason}，继续执行…")
            self.turn_constraint = AUTO_CONTINUE_CONSTRAINT
            next_steps = str(verdict.get("next_steps") or "").strip()
            if next_steps:
                self.turn_constraint += "\n剩余步骤：" + compact(next_steps, 500)

        self.turn_constraint = ""
        if not answer_text.strip():
            # 最终兜底：任何路径都不能把空回复交给用户
            answer_text = self._local_progress_note()
        final_ts = now_iso()
        final_message = runtime.make_message(
            "assistant",
            answer_text,
            sent_from="agent",
            cause_by="final",
            _provider=self._provider()[0],
            ts=final_ts,
        )
        if final_reasoning:
            final_message["reasoning"] = final_reasoning
        if final_blocks:
            final_message["_anthropic_blocks"] = final_blocks
        self.messages.append(final_message)
        if not self._emit("answer", text=answer_text, ts=final_ts):
            print("\n" + answer_text)

        model_cfg = self._model()
        max_context = int(model_cfg.get("max_context") or 0)
        totals = self.usage.session_totals()
        summary = {
            "answer": answer_text,
            "model": self.alias,
            "budget": self.budget.to_dict() if self.budget else None,
            "stopped": bool(budget_hit or guard_hit or overflow_hit),
            "stop_reason": budget_hit or guard_hit or overflow_hit,
            "turn": {
                "prompt_tokens": turn_prompt,
                "completion_tokens": turn_completion,
                "cached_tokens": turn_cached,
                "total_tokens": turn_prompt + turn_completion,
                "requests": turn_requests,
                "tool_calls": turn_tools,
                "estimated": turn_estimated,
            },
            "session": {
                "requests": totals["requests"],
                "prompt_tokens": totals["prompt"],
                "completion_tokens": totals["completion"],
                "cached_tokens": totals["cached"],
                "total_tokens": totals["prompt"] + totals["completion"],
            },
            "context_tokens": self.usage.last_prompt,
            "context_estimate": self.context_tokens(),
            "max_context": max_context,
            "compressed": bool(self.context_summary),
        }
        if not self._emit("usage", **summary):
            context_part = (
                f" · 上下文 ≈ {self.usage.last_prompt:,}/{max_context:,}"
                if max_context
                else f" · 上下文 ≈ {self.usage.last_prompt:,}"
            )
            print(
                f"\n[tokens] 本轮 {turn_prompt:,} in / {turn_completion:,} out"
                f" · 会话 {totals['prompt'] + totals['completion']:,}"
                f" · 本轮请求 {turn_requests} 次{context_part}"
            )
        return summary

    def ping(self) -> None:
        print(f"逐个测试 {len(self.models)} 个模型的连通性与鉴权（每次约 256 token 上限）\n")
        for alias in list(self.models):
            model_cfg = self.models[alias]
            try:
                reply = self._call_model(
                    [{"role": "user", "content": "请只回复 OK"}],
                    with_tools=False,
                    max_tokens=256,
                    alias=alias,
                )
                text = compact(reply.get("text") or "(空回复)", 40)
                usage = reply["usage"]
                print(
                    f"✓ {alias:<12} {model_cfg['model']:<32} "
                    f"{usage['prompt_tokens']} in / {usage['completion_tokens']} out · {text}"
                )
            except Exception as exc:
                print(f"✗ {alias:<12} {model_cfg['model']:<32} {exc}")


class TeamRunner:
    """Sequential, resumable team executor built on top of ``Agent``.

    It intentionally stays lightweight: planning and review are structured
    model calls, execution reuses ``Agent.turn`` (tools, approvals, SSE), and
    every state transition is persisted so a run can be resumed after a restart.
    """

    def __init__(
        self,
        agent: Agent,
        state: runtime.RunState,
        store: runtime.RunStore,
        *,
        emit=None,
        decision_handler=None,
        max_steps_per_task: int = 24,
    ):
        self.agent = agent
        self.state = state
        self.store = store
        self.emit = emit
        self.decision_handler = decision_handler
        self.max_steps_per_task = max_steps_per_task
        self.original_system_prompt = agent.system_prompt
        self.original_alias = agent.alias

    # -- plumbing -------------------------------------------------------
    def _save(self) -> None:
        self.state.touch()
        self.store.save(self.state)

    def _event(self, kind: str, **data) -> dict:
        event = self.state.add_event(kind, **data)
        self._save()
        if self.emit:
            try:
                self.emit(event)
            except Exception:
                pass
        return event

    def _role(self, role: str) -> dict:
        cfg = self.state.roles.setdefault(role, {})
        cfg.setdefault("title", (runtime.ROLES.get(role) or {}).get("title", role))
        cfg.setdefault("status", "idle")
        cfg.setdefault("tokens", 0)
        cfg.setdefault("task_id", "")
        return cfg

    def _set_role(self, role: str, **changes) -> None:
        cfg = self._role(role)
        cfg.update(changes)
        self._event("role_status", role=role, **cfg)

    def _decision(self, kind: str, payload: dict) -> dict:
        if not self.decision_handler:
            return {"action": "approve"}
        try:
            decision = self.decision_handler(self.state.id, kind, payload)
        except Exception:
            decision = {"action": "approve"}
        return decision if isinstance(decision, dict) else {"action": "approve"}

    # -- plan ------------------------------------------------------------
    def _ensure_plan(self) -> None:
        if self.state.plan and self.state.plan.tasks:
            return
        self.state.status = "planning"
        self._event("run_start", goal=self.state.goal, sop=self.state.sop, strategy=self.state.strategy)
        self.agent.set_usage_context(run_id=self.state.id, role="planner", sop=self.state.sop)
        try:
            plan, records, error = self.agent.generate_plan(
                self.state.goal,
                sop=self.state.sop,
                role_variants={key: value.get("variant") for key, value in self.state.roles.items() if value.get("variant")},
            )
        finally:
            self.agent.set_usage_context()
        if not plan:
            raise AgentError(error or "计划生成失败")
        self.state.plan = plan
        if error:
            self.state.notes.append(error)
        self.state.status = "awaiting_plan"
        for task in plan.tasks:
            role = self._role(task.role)
            role["task_id"] = task.id
            role.setdefault("model", "")
        self._event("plan", plan=plan.to_dict(), notes=error)
        self._save()

    def _approve_plan(self) -> bool:
        if self.state.roles.get("_plan_approved"):
            return True
        if self.state.review_mode == "off" or not self.decision_handler:
            self.state.roles["_plan_approved"] = True
            return True
        decision = self._decision(
            "plan",
            {
                "run_id": self.state.id,
                "goal": self.state.goal,
                "plan": self.state.plan.to_dict() if self.state.plan else None,
            },
        )
        action = str(decision.get("action") or "approve")
        if action == "cancel":
            self.state.status = "cancelled"
            self._event("run_error", error="用户取消了计划")
            return False
        tasks = decision.get("tasks")
        if action == "edit" and isinstance(tasks, list) and tasks and self.state.plan:
            revised = runtime.Plan.from_model({"goal": self.state.goal, "tasks": tasks}, self.state.goal)
            if not revised.validate():
                revised.version = self.state.plan.version + 1
                self.state.plan = revised
                self._event("plan", plan=revised.to_dict(), edited=True)
        self.state.roles["_plan_approved"] = True
        return True

    # -- execution -------------------------------------------------------
    def _task_prompt(self, task: runtime.Task) -> str:
        done = [item for item in (self.state.plan.tasks if self.state.plan else []) if item.status == "done"]
        context = "\n".join(f"- {item.title}：{compact(item.result, 500)}" for item in done[-6:])
        artifacts_dir = self.store.artifacts_dir(self.state.id)
        variant = (self.state.roles.get(task.role) or {}).get("variant") or "standard"
        prompt = (
            f"你是团队中的{runtime.ROLES.get(task.role, {}).get('title', task.role)}。\n"
            f"总体目标：\n{self.state.goal}\n\n"
            f"当前任务：{task.title}\n{task.instruction}\n\n"
        )
        if context:
            prompt += f"已完成步骤的结论：\n{context}\n\n"
        prompt += (
            f"文件产物目录：{artifacts_dir}\n"
            "如果需要生成文件，请把最终产物写入该目录；完成后说明实际执行内容、结果和产物文件名。\n"
            "只完成当前任务，不要重复已完成步骤，不要执行与当前任务无关的破坏性操作。"
        )
        return prompt, variant

    def _apply_role(self, role: str) -> tuple[str, str]:
        cfg = self._role(role)
        model = str(cfg.get("model") or self.original_alias)
        if model not in self.agent.models:
            model = self.original_alias
        self.agent.alias = model
        self.agent.model = self.agent._model()
        variant = str(cfg.get("variant") or "standard")
        self.agent.system_prompt = runtime.role_prompt(role, variant)
        self.agent.set_usage_context(
            run_id=self.state.id,
            role=role,
            sop=self.state.sop,
            task_id=cfg.get("task_id") or "",
        )
        return model, variant

    def _restore(self) -> None:
        self.agent.system_prompt = self.original_system_prompt
        self.agent.alias = self.original_alias
        self.agent.model = self.agent._model()
        self.agent.set_usage_context()

    def _review(self, task: runtime.Task) -> dict:
        if self.state.review_mode == "off":
            return {"accepted": True, "reason": "已关闭验收", "next_steps": ""}
        if self.state.review_mode == "human":
            decision = self._decision(
                "task",
                {"run_id": self.state.id, "goal": self.state.goal, "task": task.to_dict()},
            )
            action = str(decision.get("action") or "accept")
            if action == "redo":
                return {"accepted": False, "reason": "用户要求重做", "next_steps": str(decision.get("note") or "")}
            if action == "cancel":
                return {"accepted": False, "cancelled": True, "reason": "用户取消运行", "next_steps": ""}
            return {"accepted": True, "reason": "用户已接受", "next_steps": ""}
        model, variant = self._apply_role("reviewer")
        self._set_role("reviewer", model=model, variant=variant, status="running", task_id=task.id)
        try:
            verdict, _records = self.agent.review_task(task, self.state.goal)
        finally:
            self.agent.set_usage_context()
            self._restore()
            self._set_role("reviewer", status="done", task_id=task.id)
        return verdict

    def _execute_task(self, task: runtime.Task) -> dict:
        if not self.state.plan:
            return {"ok": False, "error": "缺少计划"}
        self.state.plan.mark(task.id, "running")
        task.started_at = runtime.now_iso()
        self._set_role(task.role, status="running", task_id=task.id)
        self._event("task_update", task=task.to_dict(), plan=self.state.plan.to_dict())

        model, variant = self._apply_role(task.role)
        self._set_role(task.role, model=model, variant=variant)
        prompt, _variant = self._task_prompt(task)
        started = time.time()
        thinking = (self.state.roles.get(task.role) or {}).get("thinking")
        result: dict = {}
        original_sink = self.agent.event_sink

        def task_sink(event: dict) -> None:
            if isinstance(event, dict) and event.get("type") == "answer":
                event = dict(event)
                event["type"] = "task_answer"
                event["task_id"] = task.id
                event["role"] = task.role
            try:
                original_sink(event)
            except Exception:
                pass

        if original_sink:
            self.agent.event_sink = task_sink
        try:
            result = self.agent.turn(
                prompt,
                thinking=bool(thinking) if thinking is not None else None,
                clarify_check=False,
                auto_continue=False,
                max_steps_override=self.max_steps_per_task,
            )
        except AgentError as exc:
            self.state.plan.mark(task.id, "failed", str(exc))
            self._set_role(task.role, status="failed", task_id=task.id)
            self._event("task_update", task=task.to_dict(), plan=self.state.plan.to_dict(), error=str(exc))
            return {"ok": False, "error": str(exc), "result": result}
        finally:
            self.agent.event_sink = original_sink
            self._restore()

        answer = str(result.get("answer") or "")
        tokens = int((result.get("turn") or {}).get("total_tokens") or 0)
        role = self._role(task.role)
        role["tokens"] = int(role.get("tokens") or 0) + tokens
        new_artifacts = self.store.scan_artifacts(self.state, since_ts=started - 1)
        known = {item.path for item in self.state.artifacts}
        new_artifacts = [item for item in new_artifacts if item.path not in known]
        for artifact in new_artifacts:
            artifact.task_id = task.id
            self.state.add_artifact(artifact)
            self._event("artifact", artifact=artifact.to_dict(), task_id=task.id)
        task.result = answer
        task.artifacts = [item.name for item in new_artifacts]
        task.status = "awaiting_review" if self.state.review_mode != "off" else "done"
        self._event("task_update", task=task.to_dict(), plan=self.state.plan.to_dict())

        verdict = self._review(task)
        if verdict.get("cancelled"):
            self.state.status = "cancelled"
            return {"ok": False, "cancelled": True, "error": "用户取消运行", "result": result}
        if verdict.get("accepted", True):
            self.state.plan.finish(task.id, answer, task.artifacts)
            self._set_role(task.role, status="done", task_id=task.id)
            self._event(
                "task_review",
                task=task.to_dict(),
                accepted=True,
                reason=str(verdict.get("reason") or ""),
            )
            self._event("task_update", task=task.to_dict(), plan=self.state.plan.to_dict())
            return {"ok": True, "result": result, "verdict": verdict}

        reason = str(verdict.get("reason") or "任务未通过验收")
        next_steps = str(verdict.get("next_steps") or "")
        self.state.notes.append(f"{task.title}：{reason}")
        task.review = reason
        if task.attempts >= 2:
            self.state.plan.mark(task.id, "failed", reason)
            self._set_role(task.role, status="failed", task_id=task.id)
            self._event(
                "task_review",
                task=task.to_dict(),
                accepted=False,
                reason=reason,
                next_steps=next_steps,
            )
            self._event("task_update", task=task.to_dict(), plan=self.state.plan.to_dict())
            return {"ok": False, "error": reason, "result": result, "verdict": verdict}
        self._event(
            "task_review",
            task=task.to_dict(),
            accepted=False,
            reason=reason,
            next_steps=next_steps,
        )
        self.state.plan.reset(task.id, keep_result=True)
        self.state.plan.current_task_id = task.id
        return {"ok": None, "retry": True, "verdict": verdict}

    def run(self) -> dict:
        self.agent.budget = self.state.budget
        self._ensure_plan()
        if not self._approve_plan():
            return self._finish(cancelled=True)
        self.state.status = "running"
        self._save()
        plan = self.state.plan
        assert plan is not None
        # ordered strategy still respects dependencies; plan strategy uses the same
        # topological order but was generated with dependency metadata.
        for task in plan.order():
            if task.status == "done":
                continue
            if self.state.budget.check():
                self.state.status = "failed"
                self.state.error = self.state.budget.check() or "预算已用尽"
                self._event("run_error", error=self.state.error)
                break
            result = self._execute_task(task)
            if result.get("cancelled"):
                break
            if result.get("retry"):
                # One immediate retry with the reviewer feedback in the instruction.
                verdict = result.get("verdict") or {}
                task.instruction = (
                    task.instruction
                    + "\n\n上一次验收未通过：" + str(verdict.get("reason") or "")
                    + ("\n返工建议：" + str(verdict.get("next_steps") or "") if verdict.get("next_steps") else "")
                )
                result = self._execute_task(task)
                if result.get("ok") is False:
                    continue
            if result.get("ok") is False and not result.get("retry"):
                continue
        if self.state.status not in ("cancelled", "failed"):
            progress = plan.progress()
            if progress["failed"]:
                self.state.status = "failed"
                self.state.error = self.state.error or f"{progress['failed']} 个任务未通过验收"
            else:
                self.state.status = "done"
        return self._finish()

    def _finish(self, cancelled: bool = False) -> dict:
        plan = self.state.plan
        progress = plan.progress() if plan else {"total": 0, "done": 0, "failed": 0, "percent": 0}
        if cancelled:
            head = "团队任务已取消。"
        elif self.state.status == "failed":
            head = "团队任务未全部完成。"
        else:
            head = "团队任务已完成。"
        lines = [head, f"计划进度：{progress['done']}/{progress['total']} 个任务完成。"]
        if plan:
            for task in plan.order():
                marker = {"done": "✓", "failed": "✗", "running": "…", "pending": "·"}.get(task.status, "·")
                lines.append(f"{marker} {task.title}（{task.role}）")
        if self.state.artifacts:
            lines.append("产物：" + "、".join(item.name for item in self.state.artifacts[:12]))
        if self.state.error:
            lines.append("错误：" + self.state.error)
        budget = self.state.budget
        if budget.used_tokens:
            lines.append(f"本次运行 Token：{budget.used_tokens:,}，费用：${budget.used_cost:.4f}")
        answer = "\n".join(lines)
        self.state.status = self.state.status or "done"
        self._event(
            "run_done" if self.state.status == "done" else "run_error",
            answer=answer,
            run=self.state.summary(),
            plan=plan.to_dict() if plan else None,
        )
        self._save()
        final_message = runtime.make_message(
            "assistant",
            answer,
            sent_from="team",
            cause_by="run_final",
            metadata={"run_id": self.state.id},
        )
        self.agent.messages.append(final_message)
        if self.emit:
            try:
                self.emit({"type": "answer", "text": answer, "ts": final_message["ts"], "run_id": self.state.id})
            except Exception:
                pass
        return {
            "answer": answer,
            "run": self.state.summary(),
            "plan": plan.to_dict() if plan else None,
            "events": self.state.events,
            "artifacts": [item.to_dict() for item in self.state.artifacts],
            "budget": self.state.budget.to_dict(),
        }


def print_models(agent: Agent) -> None:
    print(f"\n可用模型（配置文件：{CONFIG_PATH}）\n")
    print(f"  {'别名':<12}{'模型 ID':<34}{'协议':<11}{'上下文':>10}  密钥")
    for alias, model_cfg in agent.models.items():
        provider = agent.providers.get(model_cfg.get("provider"), {})
        protocol = provider.get("protocol") or "openai"
        current = "*" if alias == agent.alias else " "
        context = model_cfg.get("max_context")
        context_text = f"{int(context):,}" if context else "-"
        print(
            f"{current} {alias:<12}{model_cfg.get('model',''):<34}{protocol:<11}{context_text:>10}  {agent.key_status(alias)}"
        )
    print("\n  用 /model <别名> 切换，或在启动时加 -m <别名>。\n")


HELP_TEXT = """
命令：
  /models            列出所有模型及密钥状态
  /model <别名>      切换模型（对话历史保留）
  /usage             查看本次会话与历史累计 Token
  /context           查看当前上下文占用
  /new               清空对话历史（Token 统计继续累计）
  /auto [on|off]     开关工具执行自动确认
  /tools [on|off]    开关工具调用
  /help              显示本帮助
  /exit              退出

直接输入内容即可对话。模型可调用 run_shell / read_file / write_file / list_dir / publish_download / get_token_usage。
""".strip()


def repl(agent: Agent) -> None:
    print("多模型 Agent · 当前模型：", end="")
    print(f"{agent.alias} · {agent.model.get('display') or agent.model['model']}")
    print(f"配置：{CONFIG_PATH}")
    print("输入 /help 查看命令，/exit 退出。\n")

    while True:
        try:
            line = input("你 › ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if not line.startswith("/"):
            try:
                agent.turn(line)
            except AgentError as exc:
                print(f"\n错误：{exc}")
            except KeyboardInterrupt:
                print("\n已中断本轮。")
            continue

        command, _, argument = line.partition(" ")
        argument = argument.strip()
        command = command.lower()
        if command in ("/exit", "/quit", "/q"):
            break
        if command == "/help":
            print(HELP_TEXT)
        elif command == "/models":
            print_models(agent)
        elif command == "/model":
            if not argument:
                print(f"当前模型：{agent.alias}")
            else:
                agent.switch(argument)
        elif command == "/usage":
            print_usage_table(agent.usage)
        elif command == "/context":
            model_cfg = agent.model
            max_context = int(model_cfg.get("max_context") or 0)
            last = agent.usage.last_prompt
            if max_context:
                print(f"\n上下文：≈ {last:,} / {max_context:,} token（{last / max_context * 100:.1f}%）\n")
            else:
                print(f"\n上下文：≈ {last:,} token\n")
        elif command == "/new":
            agent.messages.clear()
            print("已清空对话历史。")
        elif command == "/auto":
            if argument in ("on", "off"):
                agent.auto_approve = argument == "on"
            print(f"工具自动确认：{'开' if agent.auto_approve else '关'}")
        elif command == "/tools":
            if argument in ("on", "off"):
                agent.tools_enabled = argument == "on"
            print(f"工具调用：{'开' if agent.tools_enabled else '关'}")
        else:
            print(f"未知命令：{command}。输入 /help 查看可用命令。")


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="多模型 Agent：自由切换 Kimi / DeepSeek 等模型，并统计 Token 用量。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python3 agent.py                         交互模式\n"
            "  python3 agent.py -m kimi '解释这个报错'   单次调用并指定模型\n"
            "  python3 agent.py --list-models           查看模型列表\n"
            "  python3 agent.py --ping                  测试所有模型连通性\n"
            "  python3 agent.py --stats                 查看历史 Token 统计\n"
        ),
    )
    parser.add_argument("prompt", nargs="*", help="一次性执行的提示词；省略则进入交互模式")
    parser.add_argument("-m", "--model", help="本次使用的模型别名")
    parser.add_argument("--list-models", action="store_true", help="列出模型后退出")
    parser.add_argument("--ping", action="store_true", help="用最小请求测试所有模型")
    parser.add_argument("--stats", action="store_true", help="打印历史 Token 统计后退出")
    parser.add_argument("--no-tools", action="store_true", help="禁用工具调用")
    parser.add_argument("--auto", action="store_true", help="自动确认 shell/写文件操作")
    parser.add_argument("-v", "--verbose", action="store_true", help="显示模型的思考内容（若返回）")
    parser.add_argument("--config", help="指定 models.json 路径")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    global CONFIG_PATH
    args = parse_args(argv if argv is not None else sys.argv[1:])
    if args.config:
        CONFIG_PATH = expand(args.config)

    try:
        cfg = load_config()
    except AgentError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    if args.stats:
        log_path = expand(cfg.get("usage_log") or (AGENT_HOME / "usage.jsonl"))
        tracker = UsageTracker(log_path, "stats")
        all_time = tracker.all_time()
        totals = all_time["totals"]
        print(f"\n历史累计 Token（{log_path}）\n")
        if not totals["requests"]:
            print("  暂无记录")
        else:
            print(
                f"  请求 {totals['requests']:,} 次 · 输入 {totals['prompt']:,} · 输出 {totals['completion']:,}"
                f" · 缓存命中 {totals['cached']:,}"
            )
            print(f"  总 token：{totals['prompt'] + totals['completion']:,}\n")
            print(f"  {'模型':<14}{'请求':>6}{'总 token':>14}")
            for alias, item in sorted(
                all_time["by_model"].items(), key=lambda kv: -(kv[1]["prompt"] + kv[1]["completion"])
            ):
                print(f"  {alias:<14}{item['requests']:>6}{item['prompt'] + item['completion']:>14,}")
            recent = sorted(all_time["days"].items())[-7:]
            if recent:
                print("\n  最近 7 天：")
                for day, item in recent:
                    print(
                        f"    {day}  {item['requests']:>4} 次  "
                        f"{item['prompt'] + item['completion']:>12,} token"
                    )
        print()
        return 0

    alias = args.model or cfg.get("default_model")
    if alias not in cfg["models"]:
        print(f"错误：未知模型 '{alias}'。可用：{', '.join(cfg['models'])}", file=sys.stderr)
        return 2

    agent = Agent(
        cfg,
        alias,
        no_tools=args.no_tools,
        auto=args.auto,
        verbose=args.verbose,
    )

    if args.list_models:
        print_models(agent)
        return 0

    if args.ping:
        agent.ping()
        return 0

    if args.prompt:
        try:
            agent.turn(" ".join(args.prompt))
        except AgentError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            print("\n已中断。", file=sys.stderr)
            return 130
        return 0

    repl(agent)
    return 0


if __name__ == "__main__":
    sys.exit(main())
