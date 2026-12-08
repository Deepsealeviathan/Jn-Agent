#!/usr/bin/env python3
"""Lightweight runtime primitives inspired by MetaGPT.

This module deliberately uses only the Python standard library.  It provides
the data layer for messages, plans, budgets, artifacts and persisted runs, plus
robust JSON extraction/repair used by structured-output actions.

Nothing here imports ``agent`` or ``server`` so both can depend on it without a
circular import.
"""

from __future__ import annotations

import ast
import json
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def new_id(prefix: str = "", size: int = 12) -> str:
    value = uuid.uuid4().hex[:size]
    return f"{prefix}{value}" if prefix else value


def compact(value: Any, limit: int = 160) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] + ("…" if len(text) > limit else "")


# ---------------------------------------------------------------------------
# Message protocol (N01)
# ---------------------------------------------------------------------------

MESSAGE_ROUTE_ALL = "*"


def make_message(
    role: str,
    content: Any = "",
    *,
    msg_id: str | None = None,
    cause_by: str = "",
    sent_from: str = "",
    send_to: list[str] | None = None,
    metadata: dict | None = None,
    **extra: Any,
) -> dict:
    item = {
        "id": msg_id or new_id("m", 10),
        "role": role,
        "content": content,
        "ts": now_iso(),
        "cause_by": cause_by,
        "sent_from": sent_from,
        "send_to": list(send_to or [MESSAGE_ROUTE_ALL]),
        "metadata": dict(metadata or {}),
    }
    item.update(extra)
    return item


def normalize_message(message: dict, *, role: str | None = None) -> dict:
    """Return a protocol-complete copy of an existing message."""
    item = dict(message or {})
    item["id"] = item.get("id") or new_id("m", 10)
    item["role"] = role or item.get("role") or "user"
    item.setdefault("ts", now_iso())
    item.setdefault("cause_by", "")
    item.setdefault("sent_from", "")
    item.setdefault("send_to", [MESSAGE_ROUTE_ALL])
    item.setdefault("metadata", {})
    return item


# ---------------------------------------------------------------------------
# JSON extraction / repair (N03, N04)
# ---------------------------------------------------------------------------


def strip_code_fences(text: str) -> str:
    text = (text or "").strip()
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    if len(lines) >= 2 and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _extract_balanced(text: str) -> str | None:
    start = -1
    for index, char in enumerate(text):
        if char in "{[":
            start = index
            break
    if start < 0:
        return None
    pairs = {"{": "}", "[": "]"}
    stack: list[str] = []
    in_string = False
    escape = False
    quote = ""
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == quote:
                in_string = False
            continue
        if char in ("'", '"'):
            in_string = True
            quote = char
            continue
        if char in pairs:
            stack.append(pairs[char])
        elif char in "}]":
            if stack and char == stack[-1]:
                stack.pop()
                if not stack:
                    return text[start : index + 1]
            elif not stack:
                continue
    return text[start:]


def _remove_trailing_commas(text: str) -> str:
    out: list[str] = []
    in_string = False
    escape = False
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if in_string:
            out.append(char)
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == quote:
                in_string = False
            index += 1
            continue
        if char in ("'", '"'):
            in_string = True
            quote = char
            out.append(char)
            index += 1
            continue
        if char == ",":
            look = index + 1
            while look < len(text) and text[look] in " \t\r\n":
                look += 1
            if look < len(text) and text[look] in "}]":
                index += 1
                continue
        out.append(char)
        index += 1
    return "".join(out)


def _strip_json_comments(text: str) -> str:
    out: list[str] = []
    in_string = False
    escape = False
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if in_string:
            out.append(char)
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == quote:
                in_string = False
            index += 1
            continue
        if char in ("'", '"'):
            in_string = True
            quote = char
            out.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < len(text) and text[index + 1] == "/":
            while index < len(text) and text[index] != "\n":
                index += 1
            continue
        if char == "#":
            while index < len(text) and text[index] != "\n":
                index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def repair_json_text(text: str) -> str:
    """Best-effort cleanup for common LLM JSON mistakes."""
    value = strip_code_fences(text)
    candidate = _extract_balanced(value)
    if candidate is not None:
        value = candidate
    value = _strip_json_comments(value)
    value = value.replace("\u201c", '"').replace("\u201d", '"').replace("\u2018", "'").replace("\u2019", "'")
    value = _remove_trailing_commas(value)
    return value.strip()


def parse_json_text(text: str) -> tuple[Any | None, str]:
    """Return ``(value, error)``; error is empty on success."""
    if not isinstance(text, str) or not text.strip():
        return None, "输出为空"
    attempts = [text.strip(), strip_code_fences(text), repair_json_text(text)]
    last_error = "无法定位 JSON"
    for candidate in attempts:
        if not candidate:
            continue
        try:
            return json.loads(candidate), ""
        except json.JSONDecodeError as exc:
            last_error = str(exc)
    # Python-style dict/list (single quotes, True/False/None)
    for candidate in attempts:
        try:
            value = ast.literal_eval(candidate)
        except (ValueError, SyntaxError):
            continue
        if isinstance(value, (dict, list)):
            return value, ""
    return None, f"JSON 解析失败：{last_error}"


def parse_json_object(text: str) -> tuple[dict | None, str]:
    value, error = parse_json_text(text)
    if isinstance(value, dict):
        return value, ""
    if value is not None:
        return None, "顶层不是 JSON 对象"
    return None, error


# ---------------------------------------------------------------------------
# Budget / cost (N06)
# ---------------------------------------------------------------------------


DEFAULT_PRICING = {"prompt": 0.0, "completion": 0.0}  # USD per 1M tokens


def compute_cost(pricing: dict | None, prompt_tokens: int, completion_tokens: int) -> float:
    pricing = pricing or DEFAULT_PRICING
    prompt_price = float(pricing.get("prompt") or 0.0)
    completion_price = float(pricing.get("completion") or 0.0)
    return (prompt_tokens * prompt_price + completion_tokens * completion_price) / 1_000_000.0


@dataclass
class Budget:
    max_tokens: int = 0
    max_cost: float = 0.0
    max_seconds: int = 0
    used_tokens: int = 0
    used_cost: float = 0.0
    started_at: float = field(default_factory=time.time)

    def check(self) -> str | None:
        if self.max_tokens and self.used_tokens >= self.max_tokens:
            return f"Token 预算已用尽（{self.used_tokens:,}/{self.max_tokens:,}）"
        if self.max_cost and self.used_cost >= self.max_cost:
            return f"费用预算已用尽（${self.used_cost:.4f}/${self.max_cost:.4f}）"
        if self.max_seconds and time.time() - self.started_at >= self.max_seconds:
            return f"时间预算已用尽（{self.max_seconds} 秒）"
        return None

    def add(self, tokens: int, cost: float = 0.0) -> None:
        self.used_tokens += max(0, int(tokens))
        self.used_cost += max(0.0, float(cost))

    @property
    def elapsed(self) -> int:
        return int(time.time() - self.started_at)

    def to_dict(self) -> dict:
        return {
            "max_tokens": self.max_tokens,
            "max_cost": self.max_cost,
            "max_seconds": self.max_seconds,
            "used_tokens": self.used_tokens,
            "used_cost": round(self.used_cost, 6),
            "elapsed": self.elapsed,
            "started_at": self.started_at,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "Budget":
        data = data or {}
        budget = cls(
            max_tokens=int(data.get("max_tokens") or 0),
            max_cost=float(data.get("max_cost") or 0.0),
            max_seconds=int(data.get("max_seconds") or 0),
            used_tokens=int(data.get("used_tokens") or 0),
            used_cost=float(data.get("used_cost") or 0.0),
        )
        if data.get("started_at"):
            budget.started_at = float(data["started_at"])
        return budget


# ---------------------------------------------------------------------------
# Plan / tasks (N11)
# ---------------------------------------------------------------------------


TASK_STATUSES = {"pending", "running", "awaiting_review", "done", "failed", "skipped"}


@dataclass
class Task:
    id: str
    title: str
    instruction: str
    role: str = "executor"
    depends_on: list[str] = field(default_factory=list)
    expected_artifacts: list[str] = field(default_factory=list)
    status: str = "pending"
    result: str = ""
    review: str = ""
    artifacts: list[str] = field(default_factory=list)
    attempts: int = 0
    started_at: str = ""
    ended_at: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "instruction": self.instruction,
            "role": self.role,
            "depends_on": list(self.depends_on),
            "expected_artifacts": list(self.expected_artifacts),
            "status": self.status,
            "result": self.result,
            "review": self.review,
            "artifacts": list(self.artifacts),
            "attempts": self.attempts,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Task":
        return cls(
            id=str(data.get("id") or new_id("t", 4)),
            title=str(data.get("title") or data.get("name") or "").strip() or "未命名任务",
            instruction=str(data.get("instruction") or data.get("description") or "").strip(),
            role=str(data.get("role") or data.get("assignee") or "executor").strip() or "executor",
            depends_on=[str(x) for x in (data.get("depends_on") or data.get("dependent_task_ids") or [])],
            expected_artifacts=[str(x) for x in (data.get("expected_artifacts") or [])],
            status=str(data.get("status") or "pending"),
            result=str(data.get("result") or ""),
            review=str(data.get("review") or ""),
            artifacts=[str(x) for x in (data.get("artifacts") or [])],
            attempts=int(data.get("attempts") or 0),
            started_at=str(data.get("started_at") or ""),
            ended_at=str(data.get("ended_at") or ""),
        )


@dataclass
class Plan:
    goal: str
    tasks: list[Task] = field(default_factory=list)
    current_task_id: str = ""
    version: int = 1

    def validate(self) -> list[str]:
        errors: list[str] = []
        ids = [task.id for task in self.tasks]
        if len(set(ids)) != len(ids):
            errors.append("任务 id 重复")
        known = set(ids)
        for task in self.tasks:
            for dep in task.depends_on:
                if dep not in known:
                    errors.append(f"任务 {task.id} 依赖不存在的任务 {dep}")
            if task.id in task.depends_on:
                errors.append(f"任务 {task.id} 依赖自身")
        if self._has_cycle():
            errors.append("任务依赖存在环")
        if not self.tasks:
            errors.append("计划为空")
        return errors

    def _has_cycle(self) -> bool:
        graph = {task.id: set(task.depends_on) for task in self.tasks}
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(node: str) -> bool:
            if node in visiting:
                return True
            if node in visited:
                return False
            visiting.add(node)
            for dep in graph.get(node, set()):
                if visit(dep):
                    return True
            visiting.remove(node)
            visited.add(node)
            return False

        return any(visit(node) for node in graph)

    def order(self) -> list[Task]:
        by_id = {task.id: task for task in self.tasks}
        pending = list(self.tasks)
        done: set[str] = set()
        ordered: list[Task] = []
        while pending:
            ready = [task for task in pending if all(dep in done for dep in task.depends_on)]
            if not ready:
                # Broken dependency graph: keep original order rather than losing tasks.
                ordered.extend(pending)
                break
            for task in ready:
                ordered.append(task)
                done.add(task.id)
                pending.remove(task)
        return [by_id[task.id] for task in ordered]

    @property
    def current(self) -> Task | None:
        if self.current_task_id:
            for task in self.tasks:
                if task.id == self.current_task_id:
                    return task
        for task in self.order():
            if task.status in ("pending", "failed"):
                self.current_task_id = task.id
                return task
        return None

    def get(self, task_id: str) -> Task | None:
        for task in self.tasks:
            if task.id == task_id:
                return task
        return None

    def finish(self, task_id: str, result: str = "", artifacts: list[str] | None = None) -> None:
        task = self.get(task_id)
        if not task:
            return
        task.status = "done"
        task.result = result or task.result
        task.artifacts = list(artifacts or task.artifacts)
        task.ended_at = now_iso()
        self.current_task_id = ""

    def reset(self, task_id: str, keep_result: bool = False) -> None:
        task = self.get(task_id)
        if not task:
            return
        task.status = "pending"
        task.attempts += 1
        task.review = ""
        task.ended_at = ""
        if not keep_result:
            task.result = ""
            task.artifacts = []

    def mark(self, task_id: str, status: str, review: str = "") -> None:
        task = self.get(task_id)
        if not task:
            return
        task.status = status
        if review:
            task.review = review

    def add_task(self, task: Task) -> None:
        self.tasks.append(task)
        self.version += 1

    def replace_task(self, task_id: str, new_task: Task) -> bool:
        for index, task in enumerate(self.tasks):
            if task.id == task_id:
                self.tasks[index] = new_task
                self.version += 1
                return True
        return False

    def progress(self) -> dict:
        total = len(self.tasks)
        finished = sum(1 for task in self.tasks if task.status == "done")
        failed = sum(1 for task in self.tasks if task.status == "failed")
        return {
            "total": total,
            "done": finished,
            "failed": failed,
            "percent": int(finished * 100 / total) if total else 0,
        }

    def to_dict(self) -> dict:
        return {
            "goal": self.goal,
            "tasks": [task.to_dict() for task in self.tasks],
            "current_task_id": self.current_task_id,
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, data: dict, goal: str = "") -> "Plan":
        return cls(
            goal=str(data.get("goal") or goal or ""),
            tasks=[Task.from_dict(item) for item in (data.get("tasks") or [])],
            current_task_id=str(data.get("current_task_id") or ""),
            version=int(data.get("version") or 1),
        )

    @classmethod
    def from_model(cls, data: dict, goal: str) -> "Plan":
        tasks: list[Task] = []
        for index, item in enumerate(data.get("tasks") or []):
            if not isinstance(item, dict):
                continue
            task = Task.from_dict(item)
            if not task.id or task.id in {t.id for t in tasks}:
                task.id = f"t{index + 1}"
            tasks.append(task)
        return cls(goal=str(data.get("goal") or goal), tasks=tasks)


# ---------------------------------------------------------------------------
# Artifacts / run state / persistence (N14, N18)
# ---------------------------------------------------------------------------


@dataclass
class Artifact:
    name: str
    path: str
    size: int = 0
    task_id: str = ""
    kind: str = "file"
    created_at: str = field(default_factory=now_iso)
    description: str = ""

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "path": self.path,
            "size": self.size,
            "task_id": self.task_id,
            "kind": self.kind,
            "created_at": self.created_at,
            "description": self.description,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Artifact":
        return cls(
            name=str(data.get("name") or ""),
            path=str(data.get("path") or ""),
            size=int(data.get("size") or 0),
            task_id=str(data.get("task_id") or ""),
            kind=str(data.get("kind") or "file"),
            created_at=str(data.get("created_at") or now_iso()),
            description=str(data.get("description") or ""),
        )


@dataclass
class RunState:
    id: str
    conversation_id: str
    goal: str
    mode: str = "team"
    strategy: str = "plan"  # plan | ordered | react
    sop: str = "custom"
    status: str = "planning"  # planning | awaiting_plan | running | awaiting_task | done | failed | cancelled
    review_mode: str = "auto"  # auto | human | off
    plan: Plan | None = None
    roles: dict = field(default_factory=dict)
    budget: Budget = field(default_factory=Budget)
    artifacts: list[Artifact] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: str = ""
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)

    def touch(self) -> None:
        self.updated_at = now_iso()

    def add_event(self, kind: str, **data: Any) -> dict:
        event = {
            "seq": len(self.events) + 1,
            "type": kind,
            "ts": now_iso(),
            **data,
        }
        self.events.append(event)
        if len(self.events) > 800:
            self.events = self.events[-800:]
        self.touch()
        return event

    def add_artifact(self, artifact: Artifact) -> None:
        for existing in self.artifacts:
            if existing.path == artifact.path:
                existing.size = artifact.size
                existing.created_at = artifact.created_at
                existing.task_id = artifact.task_id or existing.task_id
                return
        self.artifacts.append(artifact)

    def summary(self) -> dict:
        return {
            "id": self.id,
            "conversation_id": self.conversation_id,
            "goal": self.goal,
            "mode": self.mode,
            "strategy": self.strategy,
            "sop": self.sop,
            "status": self.status,
            "review_mode": self.review_mode,
            "progress": self.plan.progress() if self.plan else {"total": 0, "done": 0, "failed": 0, "percent": 0},
            "budget": self.budget.to_dict(),
            "artifacts": [item.to_dict() for item in self.artifacts],
            "roles": self.roles,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def to_dict(self) -> dict:
        payload = self.summary()
        payload["plan"] = self.plan.to_dict() if self.plan else None
        payload["events"] = self.events[-500:]
        payload["notes"] = self.notes[-50:]
        return payload

    @classmethod
    def from_dict(cls, data: dict) -> "RunState":
        plan_data = data.get("plan")
        state = cls(
            id=str(data.get("id") or new_id("r", 12)),
            conversation_id=str(data.get("conversation_id") or ""),
            goal=str(data.get("goal") or ""),
            mode=str(data.get("mode") or "team"),
            strategy=str(data.get("strategy") or "plan"),
            sop=str(data.get("sop") or "custom"),
            status=str(data.get("status") or "planning"),
            review_mode=str(data.get("review_mode") or "auto"),
            plan=Plan.from_dict(plan_data, goal=str(data.get("goal") or "")) if plan_data else None,
            roles=dict(data.get("roles") or {}),
            budget=Budget.from_dict(data.get("budget")),
            artifacts=[Artifact.from_dict(item) for item in (data.get("artifacts") or [])],
            events=list(data.get("events") or []),
            notes=[str(item) for item in (data.get("notes") or [])],
            error=str(data.get("error") or ""),
            created_at=str(data.get("created_at") or now_iso()),
            updated_at=str(data.get("updated_at") or now_iso()),
        )
        return state


class RunStore:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def valid_id(run_id: str) -> bool:
        return bool(re.fullmatch(r"[0-9a-zA-Z_-]{6,64}", run_id or ""))

    def path(self, run_id: str) -> Path:
        return self.directory / run_id / "state.json"

    def artifacts_dir(self, run_id: str) -> Path:
        directory = self.directory / run_id / "artifacts"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def save(self, state: RunState) -> None:
        if not self.valid_id(state.id):
            return
        path = self.path(state.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(state.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(path)

    def load(self, run_id: str) -> RunState | None:
        if not self.valid_id(run_id):
            return None
        path = self.path(run_id)
        if not path.exists():
            return None
        try:
            return RunState.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            return None

    def list(self, conversation_id: str | None = None, limit: int = 100) -> list[dict]:
        items: list[dict] = []
        try:
            paths = sorted(self.directory.glob("*/state.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            return items
        for path in paths[:limit]:
            try:
                state = RunState.from_dict(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                continue
            if conversation_id and state.conversation_id != conversation_id:
                continue
            items.append(state.summary())
        return items

    def delete(self, run_id: str) -> bool:
        if not self.valid_id(run_id):
            return False
        directory = self.directory / run_id
        if not directory.exists():
            return False
        import shutil

        shutil.rmtree(directory, ignore_errors=True)
        return True

    def scan_artifacts(self, state: RunState, since_ts: float = 0.0) -> list[Artifact]:
        directory = self.artifacts_dir(state.id)
        found: list[Artifact] = []
        for path in directory.rglob("*"):
            if not path.is_file() or path.name.startswith("."):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if since_ts and stat.st_mtime < since_ts:
                continue
            found.append(
                Artifact(
                    name=path.name,
                    path=str(path),
                    size=stat.st_size,
                    created_at=datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds"),
                )
            )
        return found


# ---------------------------------------------------------------------------
# Roles / SOP templates / prompt library (N22, N23, N31, N33)
# ---------------------------------------------------------------------------

ROLES: dict[str, dict] = {
    "planner": {
        "title": "规划者",
        "description": "把目标拆解为有依赖关系的任务",
        "tools": False,
    },
    "researcher": {
        "title": "调研者",
        "description": "收集事实、读取文件、执行只读命令",
        "tools": True,
    },
    "executor": {
        "title": "执行者",
        "description": "执行命令、写文件、完成具体步骤",
        "tools": True,
    },
    "analyst": {
        "title": "分析者",
        "description": "整理数据、比较方案、给出结论",
        "tools": True,
    },
    "reviewer": {
        "title": "验收者",
        "description": "检查任务结果是否满足要求",
        "tools": False,
    },
    "writer": {
        "title": "撰写者",
        "description": "把结果整理成最终文档",
        "tools": True,
    },
}

ROLE_PROMPTS: dict[str, str] = {
    "planner": (
        "你是团队的计划者。请把用户目标拆成 2-6 个可执行任务，明确任务之间的依赖关系。"
        "每个任务必须能由一个角色独立完成，并给出简短的验收点。"
    ),
    "researcher": (
        "你是团队的调研者。只收集完成任务所需的事实与材料，优先使用只读工具核实，"
        "不要编造文件内容或命令结果。调研完成后用简洁要点汇报，不要输出与任务无关的长文。"
    ),
    "executor": (
        "你是团队的执行者。严格完成当前任务，必要时调用工具；不要重复已经完成的步骤，"
        "不要执行与当前任务无关的破坏性操作。完成后说明实际执行了什么、结果是什么、产物在哪里。"
    ),
    "analyst": (
        "你是团队的分析者。基于已有事实做比较、归纳和判断，明确区分事实与推断，"
        "给出可执行的结论和风险提示。"
    ),
    "reviewer": (
        "你是团队的验收者。对照任务要求和实际结果，判断任务是否完成。"
        "只关注是否满足要求、是否有遗漏或错误，并给出具体的返工建议。"
    ),
    "writer": (
        "你是团队的撰写者。把已完成的工作整理成用户可直接使用的最终文档，"
        "结构清晰、语言简洁，不添加未经验证的事实。"
    ),
}

ROLE_VARIANTS: dict[str, dict[str, str]] = {
    "executor": {
        "standard": ROLE_PROMPTS["executor"],
        "cautious": ROLE_PROMPTS["executor"] + "执行任何写操作前先说明将要修改的文件和影响范围。",
        "fast": "你是团队的执行者。直接完成当前任务，少解释，多行动；完成后用三句话汇报结果。",
    },
    "writer": {
        "standard": ROLE_PROMPTS["writer"],
        "concise": "你是团队的撰写者。只输出最终文档，不要过程说明；结构紧凑，避免重复。",
        "detailed": ROLE_PROMPTS["writer"] + "保留关键数据、依据和操作步骤，便于用户复核。",
    },
}

SOP_TEMPLATES: dict[str, dict] = {
    "custom": {
        "title": "自由规划",
        "description": "由规划者按目标自由拆解任务，适合大多数任务。",
        "stages": [
            {"role": "planner", "title": "拆解任务"},
            {"role": "executor", "title": "执行任务"},
            {"role": "reviewer", "title": "验收结果"},
        ],
        "estimated_tasks": 4,
        "estimated_tokens": 60000,
    },
    "software": {
        "title": "软件交付",
        "description": "需求分析 → 方案设计 → 编码实现 → 测试验收。",
        "stages": [
            {"role": "planner", "title": "需求与任务拆解"},
            {"role": "researcher", "title": "代码库与约束调研"},
            {"role": "executor", "title": "实现与修改文件"},
            {"role": "reviewer", "title": "测试与验收"},
        ],
        "estimated_tasks": 5,
        "estimated_tokens": 90000,
    },
    "research": {
        "title": "研究报告",
        "description": "资料调研 → 事实核对 → 分析归纳 → 成稿。",
        "stages": [
            {"role": "planner", "title": "确定研究问题"},
            {"role": "researcher", "title": "收集与核对资料"},
            {"role": "analyst", "title": "分析归纳"},
            {"role": "writer", "title": "撰写报告"},
            {"role": "reviewer", "title": "事实与结构复核"},
        ],
        "estimated_tasks": 5,
        "estimated_tokens": 80000,
    },
    "writing": {
        "title": "内容创作",
        "description": "需求确认 → 提纲 → 初稿 → 编辑与验收。",
        "stages": [
            {"role": "planner", "title": "确认主题与结构"},
            {"role": "writer", "title": "撰写初稿"},
            {"role": "reviewer", "title": "编辑与验收"},
        ],
        "estimated_tasks": 3,
        "estimated_tokens": 50000,
    },
    "data": {
        "title": "数据分析",
        "description": "数据检查 → 分析 → 结论与可视化建议。",
        "stages": [
            {"role": "planner", "title": "明确分析问题"},
            {"role": "executor", "title": "读取数据与计算"},
            {"role": "analyst", "title": "解释结果"},
            {"role": "reviewer", "title": "校验结论"},
        ],
        "estimated_tasks": 4,
        "estimated_tokens": 70000,
    },
}

PROMPT_LIBRARY: list[dict] = [
    {
        "id": "planner-standard",
        "role": "planner",
        "title": "标准任务拆解",
        "description": "2-6 个任务，带依赖和验收点。",
        "prompt": ROLE_PROMPTS["planner"],
    },
    {
        "id": "researcher-readonly",
        "role": "researcher",
        "title": "只读调研",
        "description": "优先使用只读工具核实事实，不编造。",
        "prompt": ROLE_PROMPTS["researcher"],
    },
    {
        "id": "executor-standard",
        "role": "executor",
        "title": "标准执行",
        "description": "完成当前任务并汇报实际结果。",
        "prompt": ROLE_PROMPTS["executor"],
    },
    {
        "id": "executor-cautious",
        "role": "executor",
        "title": "谨慎执行",
        "description": "写操作前说明文件和影响范围。",
        "prompt": ROLE_VARIANTS["executor"]["cautious"],
    },
    {
        "id": "reviewer-standard",
        "role": "reviewer",
        "title": "结果验收",
        "description": "对照要求检查遗漏和错误。",
        "prompt": ROLE_PROMPTS["reviewer"],
    },
    {
        "id": "writer-concise",
        "role": "writer",
        "title": "精简成稿",
        "description": "只输出最终文档，结构紧凑。",
        "prompt": ROLE_VARIANTS["writer"]["concise"],
    },
]


def role_prompt(role: str, variant: str = "standard") -> str:
    variants = ROLE_VARIANTS.get(role) or {}
    if variant and variant in variants:
        return variants[variant]
    return ROLE_PROMPTS.get(role) or ROLE_PROMPTS["executor"]


def sop_payload() -> list[dict]:
    payload = []
    for sop_id, sop in SOP_TEMPLATES.items():
        payload.append(
            {
                "id": sop_id,
                "title": sop["title"],
                "description": sop["description"],
                "stages": sop["stages"],
                "estimated_tasks": sop["estimated_tasks"],
                "estimated_tokens": sop["estimated_tokens"],
            }
        )
    return payload


def prompts_payload() -> list[dict]:
    return [dict(item) for item in PROMPT_LIBRARY]


# ---------------------------------------------------------------------------
# Structured-output helper used by Agent (N03/N04/N05)
# ---------------------------------------------------------------------------


def call_json_with_repair(
    call: Callable[..., dict],
    system_prompt: str,
    user_prompt: str,
    *,
    max_tokens: int = 2048,
    attempts: int = 3,
    thinking: bool = False,
    schema_hint: str = "",
) -> tuple[dict | None, list[dict], str]:
    """Call the model and parse JSON, feeding parse errors back on retry.

    ``call`` must accept ``(messages, with_tools, max_tokens, system_override,
    thinking)`` and return the normal ``_call_model`` payload.
    """
    records: list[dict] = []
    last_error = ""
    last_text = ""
    for attempt in range(max(1, attempts)):
        prompt = user_prompt
        if schema_hint:
            prompt += "\n\n输出必须是单个 JSON 对象，字段要求：\n" + schema_hint
        if last_error:
            prompt += (
                "\n\n上一次输出无法解析为 JSON，错误：" + last_error
                + "。请只输出一个合法 JSON 对象，不要输出解释、Markdown 围栏或其他文字。"
            )
        try:
            reply = call(
                [{"role": "user", "content": prompt}],
                with_tools=False,
                max_tokens=max_tokens,
                system_override=system_prompt,
                thinking=thinking,
            )
        except Exception as exc:  # budget or endpoint errors are handled by caller
            return None, records, f"模型调用失败：{compact(exc, 200)}"
        records.append(reply.get("record") or {})
        last_text = str(reply.get("text") or "")
        data, error = parse_json_object(last_text)
        if data is not None:
            return data, records, ""
        last_error = error
    return None, records, last_error or "JSON 解析失败"


# ---------------------------------------------------------------------------
# Plan validation / review prompts (used by Agent/TeamRunner)
# ---------------------------------------------------------------------------


PLANNER_SYSTEM_PROMPT = (
    "你是执行型 Agent 团队的规划者。根据用户目标、SOP 模板和可用角色，生成一个可执行的任务计划。"
    "只输出一个 JSON 对象，不要输出 Markdown 围栏或解释。"
    '格式：{"goal": "目标", "tasks": [{"id": "t1", "title": "任务标题", '
    '"instruction": "给执行者的具体指令", "role": "planner|researcher|executor|analyst|reviewer|writer", '
    '"depends_on": ["t0"], "expected_artifacts": ["文件名"]}]}'
)

PLANNER_SCHEMA_HINT = (
    "tasks 为 2-6 个任务；id 唯一；depends_on 只能引用已出现的任务 id；"
    "不要把同一个任务拆成重复步骤；expected_artifacts 可为空数组。"
)

PLAN_REVIEWER_SYSTEM_PROMPT = (
    "你是计划审核者。检查任务计划是否覆盖用户目标、依赖是否合理、是否有多余或重复步骤。"
    "只输出 JSON：{\"ok\": true/false, \"issues\": [\"问题\"], \"tasks\": [修正后的任务数组]}。"
    "如果计划可用，ok 为 true，tasks 返回原任务或空数组。"
)

TASK_REVIEWER_SYSTEM_PROMPT = (
    "你是任务验收者。对照任务要求、实际结果和产物，判断任务是否完成。"
    "只输出 JSON：{\"accepted\": true/false, \"reason\": \"简要说明\", \"next_steps\": \"返工建议\"}。"
    "不要因为结果风格不完美而拒绝；只在缺少关键内容、结果错误或未产生承诺产物时拒绝。"
)
