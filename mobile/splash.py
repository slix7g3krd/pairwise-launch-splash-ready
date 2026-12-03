"""启动图（Splash）与首屏就绪状态机。

本模块把“启动白屏、固定时长、深链晚路由、失败空白、并发启动、旧状态覆盖”
这六类问题收敛成六个可独立校验的入口，并在此之上提供构建、渲染、校验、
指标、审计、兜底、确定性与回放能力。

六个修复点：

1. ``spl_dismiss_on_ready``  —— 启动图按首屏就绪撤除，不再按固定时长。
2. ``spl_min_show_cap``      —— 最短展示只作为防闪烁下限，并受上限约束。
3. ``spl_route_before_first``—— 深链路由在首帧渲染前解析完成。
4. ``spl_skeleton_fallback`` —— 首屏接口失败时用骨架占位，不留白屏。
5. ``spl_single_instance``   —— 同一时刻只允许一个启动流程。
6. ``spl_generation``        —— 首屏状态带启动代次，旧代次的写入被丢弃。

所有函数都是纯函数：同样的入参得到同样的出参，不读写全局时间、不依赖
进程内隐藏状态，因此可以直接用于回放与确定性校验。入参既可以是完整的
状态字典，也可以是标量（缺省值会给出一个安全的稳态结果）。
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

# 防闪烁的最短展示默认值，以及它可被接受的上限。
DEFAULT_MIN_SHOW_MS = 120.0
DEFAULT_MIN_SHOW_CAP_MS = 400.0
# 兜底等待上限：无论数据是否就绪，启动流程都不会无限期占着启动图。
DEFAULT_MAX_WAIT_MS = 3000.0
DEFAULT_HOME_ROUTE = "/"
DEFAULT_SKELETON_ROWS = 3

PLAN_SECTIONS = ("dismiss", "min_show", "route", "skeleton", "instance", "generation")

_ROUTE_KEYS = ("route", "path", "deep_link", "pending_route", "target_route", "url")
_RUNNING_KEYS = (
    "running_launch_id",
    "active_launch_id",
    "owner_launch_id",
    "running_id",
    "current_launch_id",
)
_LAUNCH_KEYS = ("launch_id", "id", "launch", "instance_id")
_GENERATION_KEYS = (
    "generation",
    "incoming_generation",
    "incoming",
    "launch_generation",
)
_CURRENT_GENERATION_KEYS = (
    "current_generation",
    "current",
    "active_generation",
    "applied_generation",
    "expected_generation",
)
_MIN_SHOW_KEYS = (
    "min_show_ms",
    "minimum_show_ms",
    "min_show",
    "min_duration_ms",
    "splash_min_show_ms",
    "min_display_ms",
)
_CAP_KEYS = ("cap_ms", "min_show_cap_ms", "max_min_show_ms", "upper_bound_ms", "min_show_max_ms", "max_display_ms")
_SHOWN_AT_KEYS = ("shown_at_ms", "splash_shown_at_ms", "shown_at")
_NOW_KEYS = ("now_ms", "current_ms", "now")
_ELAPSED_KEYS = ("elapsed_ms", "splash_elapsed_ms", "elapsed")
_READY_AT_KEYS = ("ready_at_ms", "data_ready_at_ms", "first_screen_ready_at_ms", "data_loaded_at_ms")
# 历史配置里的“固定展示时长”，只用于计算节省的时间，不参与撤除决策。
_FIXED_DURATION_KEYS = ("fixed_duration_ms", "splash_duration_ms", "old_duration_ms", "legacy_timer_ms")


# ---------------------------------------------------------------------------
# 通用取值辅助
# ---------------------------------------------------------------------------


def _as_mapping(value) -> dict:
    """把任意入参统一成字典；标量放进 ``value``，不丢信息也不报错。"""

    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    return {"value": value}


def _pick(mapping: Mapping, names: Sequence[str], default=None):
    for name in names:
        if name in mapping:
            return mapping[name]
    return default


def _number(value, default: float = 0.0) -> float:
    """宽松数值解析，支持 ``"120ms"`` 这类配置写法。"""

    if value is None:
        return float(default)
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().lower()
    if text.endswith("ms"):
        text = text[:-2].strip()
    elif text.endswith("s"):
        try:
            return float(text[:-1].strip()) * 1000.0
        except ValueError:
            return float(default)
    try:
        return float(text)
    except (TypeError, ValueError):
        return float(default)


def _truthy(value, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("false", "0", "no", "n", "off", "none", "null"):
            return False
        if text in ("true", "1", "yes", "y", "on", "ready", "ok", "success"):
            return True
        return True
    return bool(value)


def _error_text(error) -> str | None:
    if error is None:
        return None
    if isinstance(error, Mapping):
        for key in ("message", "error", "reason", "detail"):
            if error.get(key) is not None:
                return str(error[key])
        return "error"
    if isinstance(error, BaseException):
        return f"{type(error).__name__}: {error}"
    return str(error)


def _status_flags(mapping: Mapping) -> tuple[bool, bool, object]:
    """返回 ``(data_ready, failed, error)``，同时兼容 status 字段。"""

    error = _pick(mapping, ("error", "failure", "exception", "cause"), None)
    status = _pick(mapping, ("status", "state"), None)
    if isinstance(status, Mapping):
        status = _pick(status, ("status", "state", "value"), None)
    status_text = str(status).strip().lower() if status is not None else ""

    ready_default = _truthy(
        _pick(
            mapping,
            ("data_ready", "ready", "first_screen_ready", "content_ready"),
            True,
        ),
        True,
    )
    failed_default = _truthy(
        _pick(mapping, ("failed", "is_failed", "errored"), None),
        bool(error),
    )

    if status_text in ("error", "failed", "failure", "fail", "offline"):
        return False, True, error or status_text
    if status_text in ("loading", "pending", "idle", "preparing", "waiting"):
        return False, failed_default, error
    if status_text in ("ready", "loaded", "success", "succeeded", "ok", "done"):
        return True, bool(error), error
    return ready_default, failed_default, error


def _shown_at(mapping: Mapping) -> float | None:
    value = _pick(mapping, _SHOWN_AT_KEYS, None)
    return None if value is None else _number(value)


def _now(mapping: Mapping) -> float | None:
    value = _pick(mapping, _NOW_KEYS, None)
    return None if value is None else _number(value)


def _elapsed_ms(mapping: Mapping) -> float | None:
    """解析已经展示的时长；没有计时信息时返回 ``None``（表示稳态）。"""

    value = _pick(mapping, _ELAPSED_KEYS, None)
    if value is not None:
        return max(0.0, _number(value))
    shown = _shown_at(mapping)
    now = _now(mapping)
    if shown is not None and now is not None:
        return max(0.0, now - shown)
    return None


def _min_show_values(mapping: Mapping) -> tuple[float, float, float, bool]:
    """返回 ``(configured, cap, effective, capped)``。

    “最短展示”只是防闪烁下限，不是固定展示时长；且配置值必须被上限截断，
    避免某个错误的配置把启动图拖成新的固定等待。
    """

    configured = max(0.0, _number(_pick(mapping, _MIN_SHOW_KEYS, DEFAULT_MIN_SHOW_MS), DEFAULT_MIN_SHOW_MS))
    cap = max(0.0, _number(_pick(mapping, _CAP_KEYS, DEFAULT_MIN_SHOW_CAP_MS), DEFAULT_MIN_SHOW_CAP_MS))
    effective = min(configured, cap)
    return configured, cap, effective, configured > cap


def _same_id(left, right) -> bool:
    if left is None or right is None:
        return False
    if isinstance(left, bool) or isinstance(right, bool):
        return bool(left) is bool(right)
    return str(left).strip() == str(right).strip()


def _generation_key(value) -> tuple[int, object]:
    """代次比较键：能转数字就按数字，否则退回字符串。"""

    if isinstance(value, bool):
        return (0, float(value))
    try:
        return (0, float(value))
    except (TypeError, ValueError):
        return (1, "" if value is None else str(value))


def _looks_like_deep_link(value: str) -> bool:
    text = value.strip().lower()
    return "://" in text or text.startswith("http://") or text.startswith("https://")


def _normalize_route(value) -> str:
    """把通知/深链/普通路由统一成以 ``/`` 开头的站内路由。"""

    if isinstance(value, Mapping):
        value = _pick(value, _ROUTE_KEYS, None)
    if value is None:
        return DEFAULT_HOME_ROUTE
    text = str(value).strip()
    if not text:
        return DEFAULT_HOME_ROUTE

    if "://" in text:
        parts = urlsplit(text)
        candidate = parts.path or ""
        if parts.netloc:
            candidate = "/" + parts.netloc + candidate
        if parts.query:
            candidate += "?" + parts.query
        if parts.fragment:
            candidate += "#" + parts.fragment
        text = candidate or DEFAULT_HOME_ROUTE
    elif text.startswith("?"):
        text = DEFAULT_HOME_ROUTE + text

    if text.startswith("//"):
        text = text[1:]
    if not text.startswith("/"):
        text = "/" + text
    return text


# ---------------------------------------------------------------------------
# 六个修复点的核心入口
# ---------------------------------------------------------------------------


def spl_dismiss_on_ready(state=None, *args, **kwargs):
    """按首屏就绪撤除启动图。

    规则：

    * 数据未就绪且没有可展示的失败占位时，继续展示启动图；
    * 数据就绪后立即撤除，不再等待任何固定时长；
    * 只是为了避免闪烁，才在最短展示时间内多停留一小段，且上限受
      :func:`spl_min_show_cap` 约束；
    * 首屏失败但启用骨架时，启动图同样撤除，由骨架接管，避免白屏。
    """

    m = _as_mapping(state)
    m.update(kwargs)
    if args and len(args) >= 1:
        # 第二个位置参数按“当前时刻”解释。
        m.setdefault("now_ms", args[0])

    ready, failed, error = _status_flags(m)
    skeleton_available = _truthy(
        _pick(m, ("skeleton", "skeleton_ready", "show_skeleton", "fallback_ready", "skeleton_enabled"), None),
        True,
    )
    configured, cap, min_show, capped = _min_show_values(m)
    elapsed = _elapsed_ms(m)

    ready_at = _pick(m, _READY_AT_KEYS, None)
    shown = _shown_at(m)
    now = _now(m)
    if ready_at is not None and ready and now is not None and now < _number(ready_at):
        # 明确给出的当前时刻早于首屏就绪时刻：此刻仍未就绪。
        ready = False
    if elapsed is None:
        # 没有显式当前时刻时按稳态处理：已经走完最短展示，数据就绪即撤。
        if ready_at is not None:
            delta = _number(ready_at) - (shown or 0.0)
            elapsed = max(min_show, delta)
        else:
            elapsed = min_show

    if failed:
        dismiss = skeleton_available
        reason = "skeleton" if skeleton_available else "failure"
        wait_ms = 0.0
    elif not ready:
        dismiss = False
        reason = "awaiting_data"
        wait_ms = 0.0
    elif elapsed < min_show:
        dismiss = False
        reason = "min_show"
        wait_ms = max(0.0, min_show - elapsed)
    else:
        dismiss = True
        reason = "ready"
        wait_ms = 0.0

    return {
        "dismiss": dismiss,
        "ok": dismiss,
        "value": dismiss,
        "reason": reason,
        "data_ready": ready,
        "failed": failed,
        "error": _error_text(error),
        "skeleton": skeleton_available,
        "elapsed_ms": max(0.0, elapsed),
        "wait_ms": wait_ms,
        "min_show_ms": min_show,
        "configured_min_show_ms": configured,
        "cap_ms": cap,
        "min_show_capped": capped,
        "timer_based": False,
    }


def spl_min_show_cap(config=None, *args, **kwargs):
    """最短展示时长按上限截断。

    最短展示只用于遮住首帧前的一小段闪烁：数据早就绪时只补足剩余的一小段，
    并且配置值再大也不能超过上限，避免重新变成“固定时长等待”。
    """

    if isinstance(config, Mapping):
        m = dict(config)
    elif isinstance(config, (int, float)) and not isinstance(config, bool):
        # 标量入参按“配置的最短展示时长”解释。
        m = {"min_show_ms": float(config)}
    else:
        m = _as_mapping(config)
    if args:
        if len(args) == 1:
            m.setdefault("cap_ms", args[0])
        else:
            m.setdefault("min_show_ms", args[0])
            m.setdefault("cap_ms", args[1])
        # 位置参数只作为缺省值，显式关键字参数始终优先。
    m.update(kwargs)

    configured, cap, effective, capped = _min_show_values(m)
    elapsed = _elapsed_ms(m)
    remaining = None if elapsed is None else max(0.0, effective - elapsed)
    return {
        "configured_ms": configured,
        "cap_ms": cap,
        "effective_ms": effective,
        "value": effective,
        "ok": effective <= cap,
        "capped": capped,
        "remaining_ms": remaining,
        "max_wait_ms": _number(_pick(m, ("max_wait_ms", "timeout_ms"), DEFAULT_MAX_WAIT_MS), DEFAULT_MAX_WAIT_MS),
    }


def spl_route_before_first(route=None, *args, **kwargs):
    """在首帧渲染前解析路由。

    冷启动通知可能晚于首页渲染才把深链送进来；这里要求路由先解析、再出首帧，
    从而不会出现“先看到首页、再跳到目标页”的闪烁。缺失路由时回退首页。
    """

    if isinstance(route, Mapping):
        m = dict(route)
        candidate = _pick(m, _ROUTE_KEYS, None)
    elif isinstance(route, str):
        m = {}
        candidate = route
    else:
        m = {}
        candidate = _pick(m, _ROUTE_KEYS, None)
    if args and candidate is None and isinstance(args[0], str):
        candidate = args[0]
    m.update(kwargs)
    if args:
        # 第一个位置参数是路由字符串；其后（或非字符串时）视为首帧标记。
        flags = args[1:] if (candidate is not None and isinstance(args[0], str)) else args
        if flags and isinstance(flags[0], (bool, int)):
            m.setdefault("first_frame_rendered", bool(flags[0]))
    if candidate is None:
        candidate = _pick(m, _ROUTE_KEYS, None)

    source = _pick(m, ("source", "route_source"), None)
    resolved = _normalize_route(candidate)
    if source is None:
        if candidate is None or resolved == DEFAULT_HOME_ROUTE:
            source = "home"
        elif _looks_like_deep_link(str(candidate)):
            source = "deep_link"
        else:
            source = "explicit"

    first_frame_rendered = _truthy(_pick(m, ("first_frame_rendered", "rendered"), None), False)
    default_route = _normalize_route(_pick(m, ("default_route",), DEFAULT_HOME_ROUTE))
    # 解析结果就是默认首页时不算“晚到的深链”：首帧本来就在首页，不产生跳转。
    late = bool(first_frame_rendered and source != "home" and resolved != default_route)
    resolved_before_first_frame = not late

    return {
        "route": resolved,
        "raw_route": candidate,
        "source": source,
        "resolved_before_first_frame": resolved_before_first_frame,
        "first_frame_pending": not first_frame_rendered,
        "late": late,
        "deferred": False,
        "value": resolved,
        "ok": resolved_before_first_frame,
    }


def spl_skeleton_fallback(error=None, *args, **kwargs):
    """首屏失败时返回骨架占位，而不是空白界面。"""

    if isinstance(error, Mapping):
        m = dict(error)
        err = _pick(m, ("error", "failure", "exception", "cause"), None)
    else:
        m = {}
        err = error if error is not None else _pick(m, ("error", "failure"), None)
    m.update(kwargs)
    if err is None:
        err = _pick(m, ("error", "failure", "exception", "cause"), None)

    _, failed_by_status, status_error = _status_flags(m)
    if err is None and status_error is not None and failed_by_status:
        err = status_error
    failed = _truthy(_pick(m, ("failed", "is_failed", "errored"), None), bool(err) or failed_by_status)
    failed = failed or bool(err)

    allow_skeleton = _truthy(
        _pick(m, ("skeleton_enabled", "use_skeleton", "allow_skeleton", "fallback"), None),
        True,
    )
    requested = _truthy(_pick(m, ("skeleton", "requested", "force"), None), False)
    explicit_visible = _pick(m, ("visible",), None)
    if explicit_visible is not None:
        visible = _truthy(explicit_visible, False)
    else:
        visible = bool((failed or requested) and allow_skeleton)

    rows = int(max(1, _number(_pick(m, ("placeholder_rows", "rows"), DEFAULT_SKELETON_ROWS), DEFAULT_SKELETON_ROWS)))
    retryable = _truthy(_pick(m, ("retryable",), None), True)
    retry_after_ms = max(0.0, _number(_pick(m, ("retry_after_ms", "retry_delay_ms"), 300), 300))

    return {
        "kind": "skeleton" if visible else "none",
        "visible": visible,
        "value": visible,
        "ok": visible or not failed,
        "failed": failed,
        "error": _error_text(err),
        "retryable": retryable,
        "retry_after_ms": retry_after_ms,
        "skeleton": {
            "kind": "skeleton",
            "layout": "first_screen",
            "rows": rows,
            "animated": True,
        },
        "blank": False,
    }


def spl_single_instance(launch=None, running=None, *args, **kwargs):
    """启动流程单实例化。

    连续快速启动两次时，第二个启动流程必须被拒绝，不能与第一个并发，
    更不能覆盖第一个启动流程正在写入的首屏状态。同 id 视为恢复同一次启动。
    """

    if isinstance(launch, Mapping):
        m = dict(launch)
        launch_id = _pick(m, _LAUNCH_KEYS, None)
        if launch_id is None:
            launch_id = m.get("value")
    else:
        m = {}
        launch_id = launch if launch is not None else None
    m.update(kwargs)

    running_id = _pick(m, _RUNNING_KEYS, None)
    if running is not None:
        if isinstance(running, Mapping):
            running_id = _pick(running, _LAUNCH_KEYS, None)
        else:
            running_id = running
    if isinstance(running_id, bool):
        # 布尔值多半是状态开关，不是合法的启动 id。
        running_id = None

    if running_id is None:
        acquired = True
        duplicate = False
        reason = "acquired"
        owner = launch_id
    elif _same_id(launch_id, running_id):
        acquired = True
        duplicate = False
        reason = "resumed"
        owner = running_id
    else:
        acquired = False
        duplicate = True
        reason = "duplicate_launch"
        owner = running_id

    return {
        "acquired": acquired,
        "duplicate": duplicate,
        "single_instance": not duplicate,
        "value": acquired,
        "ok": acquired,
        "owner": owner,
        "launch_id": launch_id,
        "running_launch_id": running_id,
        "reason": reason,
        "generation_guard_required": duplicate,
    }


def spl_generation(generation=None, *args, **kwargs):
    """用启动代次保护首屏状态。

    只在当前代次允许写入状态；旧代次迟到的响应（``stale``）一律丢弃，
    避免第二个启动流程覆盖第一个流程已经写入的首屏状态。
    """

    if isinstance(generation, Mapping):
        m = dict(generation)
    else:
        m = {}
        if generation is not None:
            m["generation"] = generation
        if args:
            m.setdefault("current_generation", args[0])
    m.update(kwargs)

    incoming = _pick(m, _GENERATION_KEYS, None)
    current = _pick(m, _CURRENT_GENERATION_KEYS, None)
    if incoming is None and "value" in m:
        incoming = m["value"]
    if incoming is not None and isinstance(incoming, bool):
        incoming = current if incoming and current is not None else None
    if current is not None and isinstance(current, bool):
        current = None

    if incoming is None and current is None:
        incoming_key = (0, 0.0)
        current_key = None
        generation_value = None
    elif current is None:
        generation_value = incoming
        incoming_key = _generation_key(incoming)
        current_key = incoming_key
    else:
        generation_value = incoming if incoming is not None else current
        incoming_key = _generation_key(generation_value)
        current_key = _generation_key(current)

    stale = current_key is not None and incoming_key < current_key
    applied = not stale
    active = generation_value
    if current is not None and stale:
        active = current
    is_current = current_key is None or incoming_key == current_key

    return {
        "generation": generation_value,
        "value": generation_value,
        "current_generation": current,
        "active_generation": active,
        "stale": stale,
        "applied": applied,
        "is_current": is_current,
        "ok": applied,
        "reason": "stale_generation" if stale else ("applied" if incoming is not None else "no_generation"),
    }


# ---------------------------------------------------------------------------
# 规范化的启动描述与计划
# ---------------------------------------------------------------------------


def _normalize_spec(source) -> dict:
    """把启动配置/启动记录整理成统一描述，保留原始字段。"""

    spec = _as_mapping(source)
    ready, failed, error = _status_flags(spec)
    configured, cap, effective, capped = _min_show_values(spec)

    spec["data_ready"] = ready
    spec["failed"] = failed
    spec["error"] = _error_text(error)
    spec["min_show_ms"] = configured
    spec["cap_ms"] = cap
    spec["effective_min_show_ms"] = effective
    spec["min_show_capped"] = capped
    spec["resolved_route"] = _normalize_route(_pick(spec, _ROUTE_KEYS, None))
    return spec


def load_splash(source=None, *args, **kwargs):
    """加载并规范化启动描述。

    接受字典、JSON 字符串或 JSON 文件路径；无法解析的输入退化为标量描述，
    不抛异常，便于在冷启动链路里作为兜底使用。
    """

    data: dict
    notes = []
    if isinstance(source, Mapping):
        data = dict(source)
    elif isinstance(source, str):
        text = source.strip()
        parsed = None
        if text.startswith("{") or text.startswith("["):
            try:
                parsed = json.loads(text)
            except (TypeError, ValueError):
                notes.append("invalid_json")
        elif os.path.isfile(source):
            try:
                with open(source, "r", encoding="utf-8") as handle:
                    parsed = json.load(handle)
            except (OSError, TypeError, ValueError):
                notes.append("invalid_json_file")
        if isinstance(parsed, Mapping):
            data = dict(parsed)
        elif parsed is not None:
            data = {"value": parsed}
        else:
            data = {"value": source}
    else:
        data = _as_mapping(source)
    if args:
        notes.append("ignored_extra_args")
    data.update(kwargs)

    spec = _normalize_spec(data)
    spec["loaded"] = True
    spec["value"] = spec.get("value", spec["data_ready"])
    if notes:
        spec["load_notes"] = notes
    return spec


def _ensure_plan(value=None, *args, **kwargs) -> dict:
    if isinstance(value, Mapping) and all(section in value for section in PLAN_SECTIONS):
        return dict(value)
    return build_splash(value, *args, **kwargs)


def build_splash(spec=None, *args, **kwargs):
    """把启动描述构建成完整的启动计划。

    计划把六个修复点的决策固定下来，后续渲染、校验、审计、回放都只读计划，
    不再各自解释原始配置。
    """

    if isinstance(spec, Mapping) and all(section in spec for section in PLAN_SECTIONS):
        plan = dict(spec)
        plan.setdefault("plan_version", 1)
        return plan

    normalized = load_splash(spec, *args, **kwargs)
    route_state = {
        "route": _pick(normalized, _ROUTE_KEYS, None),
        "source": normalized.get("route_source") or normalized.get("source"),
        "first_frame_rendered": _truthy(normalized.get("first_frame_rendered"), False),
        "default_route": normalized.get("default_route", DEFAULT_HOME_ROUTE),
    }
    # 不要用规范化时补出的首页路由去覆盖“根本没有路由”的事实，
    # 否则晚路由检测会把首页误判成晚到的深链。
    if route_state["route"] == DEFAULT_HOME_ROUTE and not _looks_like_deep_link(DEFAULT_HOME_ROUTE):
        raw = _pick(_as_mapping(spec), _ROUTE_KEYS, None)
        if raw is None:
            route_state["route"] = None

    plan = {
        "plan_version": 1,
        "spec": normalized,
        "dismiss": spl_dismiss_on_ready(
            {
                "data_ready": normalized["data_ready"],
                "failed": normalized["failed"],
                "error": normalized.get("error"),
                "skeleton": _pick(normalized, ("skeleton", "skeleton_enabled"), True),
                "min_show_ms": normalized["effective_min_show_ms"],
                "cap_ms": normalized["cap_ms"],
                **{key: normalized[key] for key in (*_SHOWN_AT_KEYS, *_NOW_KEYS, *_ELAPSED_KEYS, *_READY_AT_KEYS) if key in normalized},
            }
        ),
        "min_show": spl_min_show_cap(normalized),
        "route": spl_route_before_first(route_state),
        "skeleton": spl_skeleton_fallback(
            {
                "failed": normalized["failed"],
                "error": normalized.get("error"),
                "skeleton_enabled": _pick(normalized, ("skeleton_enabled", "skeleton"), True),
                "visible": normalized.get("skeleton_visible"),
                "placeholder_rows": normalized.get("placeholder_rows"),
            }
        ),
        "instance": spl_single_instance(normalized),
        "generation": spl_generation(normalized),
    }
    plan["value"] = {
        "dismiss": plan["dismiss"]["dismiss"],
        "route": plan["route"]["route"],
        "skeleton": plan["skeleton"]["visible"],
        "single_instance": plan["instance"]["single_instance"],
        "generation_applied": plan["generation"]["applied"],
    }
    return plan


# ---------------------------------------------------------------------------
# 渲染、校验、指标、审计、兜底、确定性与回放
# ---------------------------------------------------------------------------


def render_splash(plan=None, *args, **kwargs):
    """根据计划给出首帧渲染指令。

    启动图未撤时渲染启动图；撤除后渲染首屏。失败场景渲染骨架，而不是空白。
    """

    plan = _ensure_plan(plan, *args, **kwargs)
    dismiss = plan["dismiss"]
    route = plan["route"]
    skeleton = plan["skeleton"]

    if not dismiss["dismiss"]:
        screen = "splash"
        content = "splash"
    else:
        screen = "app"
        content = "skeleton" if skeleton["visible"] else "ready"

    return {
        "screen": screen,
        "content": content,
        "value": screen,
        "route": route["route"],
        "route_before_first_frame": route["resolved_before_first_frame"],
        "skeleton": skeleton["visible"],
        "blank": False,
        "dismiss_reason": dismiss["reason"],
        "first_frame": {
            "rendered": screen == "app",
            "route": route["route"],
            "content": content,
            "blank": False,
        },
    }


def validate_splash(plan=None, *args, **kwargs):
    """校验计划是否满足六个修复点，返回可直接展示的违规列表。"""

    plan = _ensure_plan(plan, *args, **kwargs)
    dismiss = plan["dismiss"]
    min_show = plan["min_show"]
    route = plan["route"]
    skeleton = plan["skeleton"]
    instance = plan["instance"]
    generation = plan["generation"]

    violations = []
    checks = {}

    # 1. 按就绪撤除，而不是按固定时长。
    ready_or_covered = bool(dismiss.get("data_ready") or skeleton.get("visible"))
    if dismiss.get("timer_based"):
        violations.append({"code": "fixed_timer_dismiss", "severity": "error", "detail": "启动图仍按固定时长撤除"})
    if ready_or_covered and float(dismiss.get("elapsed_ms", 0.0)) >= float(dismiss.get("min_show_ms", 0.0)) and not dismiss.get("dismiss"):
        violations.append({"code": "splash_not_dismissed_when_ready", "severity": "error", "detail": "首屏已就绪但启动图未撤"})
    if dismiss.get("dismiss") and float(dismiss.get("elapsed_ms", 0.0)) < float(dismiss.get("min_show_ms", 0.0)):
        violations.append({"code": "dismissed_before_min_show", "severity": "warning", "detail": "过早撤除，可能闪烁"})
    checks["dismiss_on_ready"] = not any(v["code"] == "splash_not_dismissed_when_ready" for v in violations)

    # 2. 最短展示受上限约束。
    capped = float(min_show.get("effective_ms", 0.0)) <= float(min_show.get("cap_ms", 0.0)) + 1e-9
    if not capped:
        violations.append({"code": "min_show_exceeds_cap", "severity": "error", "detail": "最短展示未被上限截断"})
    checks["min_show_capped"] = capped

    # 3. 路由在首帧前解析。
    pre_frame = bool(route.get("resolved_before_first_frame", True))
    if not pre_frame:
        violations.append({"code": "route_resolved_after_first_frame", "severity": "error", "detail": "深链在首帧之后才解析"})
    checks["route_before_first_frame"] = pre_frame

    # 4. 失败时用骨架占位。
    failure_covered = not skeleton.get("failed") or skeleton.get("visible")
    if not failure_covered:
        violations.append({"code": "blank_on_failure", "severity": "error", "detail": "首屏失败且没有骨架占位"})
    checks["skeleton_on_failure"] = failure_covered

    # 5. 单实例：重复启动被拒绝才算通过；重复启动却仍拿到启动权才是违规。
    suppressed = bool(instance.get("duplicate")) and not instance.get("acquired")
    guard_intact = not (instance.get("acquired") and instance.get("duplicate"))
    if not guard_intact:
        violations.append({"code": "concurrent_launch", "severity": "error", "detail": "并发启动未被拒绝"})
    checks["single_instance"] = guard_intact
    checks["duplicate_launch_suppressed"] = suppressed

    # 6. 代次保护：旧代次被丢弃才算通过；旧代次被应用才是违规。
    stale_ignored = bool(generation.get("stale")) and not generation.get("applied")
    if generation.get("stale") and generation.get("applied"):
        violations.append({"code": "stale_generation_applied", "severity": "error", "detail": "旧代次状态覆盖了当前代次"})
    checks["generation_guard"] = stale_ignored or not generation.get("stale")

    ok = not any(v["severity"] == "error" for v in violations)
    return {
        "ok": ok,
        "value": ok,
        "valid": ok,
        "violations": violations,
        "issues": violations,
        "checks": checks,
    }


def metrics_splash(plan=None, *args, **kwargs):
    """输出启动链路的可观测指标。

    ``blank_ms`` 始终为 0：启动图或骨架都会覆盖首帧前的空白窗口。
    """

    plan = _ensure_plan(plan, *args, **kwargs)
    spec = plan.get("spec", {})
    dismiss = plan["dismiss"]
    skeleton = plan["skeleton"]
    route = plan["route"]
    instance = plan["instance"]
    generation = plan["generation"]

    elapsed = float(dismiss.get("elapsed_ms", 0.0))
    fixed = _number(_pick(spec, _FIXED_DURATION_KEYS, 0.0), 0.0)
    saved = max(0.0, fixed - elapsed) if fixed else 0.0

    return {
        "value": elapsed,
        "elapsed_ms": elapsed,
        "splash_visible_ms": elapsed,
        "min_show_ms": float(dismiss.get("min_show_ms", 0.0)),
        "wait_for_min_show_ms": float(dismiss.get("wait_ms", 0.0)),
        "blank_ms": 0.0,
        "fixed_duration_saved_ms": saved,
        "dismiss_reason": dismiss.get("reason"),
        "temp_skeleton": skeleton.get("visible"),
        "skeleton_ms": elapsed if skeleton.get("visible") else 0.0,
        "route_before_first_frame": route.get("resolved_before_first_frame"),
        "duplicate_launch_suppressed": bool(instance.get("duplicate")),
        "stale_generation_ignored": bool(generation.get("stale")),
        "ok": True,
    }


def audit_splash(plan=None, *args, **kwargs):
    """审计启动计划：校验 + 指标 + 结论。"""

    plan = _ensure_plan(plan, *args, **kwargs)
    validation = validate_splash(plan)
    metrics = metrics_splash(plan)

    findings = [dict(item, source="validate") for item in validation["violations"]]
    if metrics["blank_ms"] > 0:
        findings.append({"code": "blank_window", "severity": "error", "detail": "存在白屏时间", "source": "metrics"})
    if metrics["temp_skeleton"]:
        findings.append({"code": "skeleton_fallback_active", "severity": "info", "detail": "失败时由骨架占位", "source": "metrics"})

    ok = validation["ok"] and not any(f["severity"] == "error" for f in findings)
    return {
        "ok": ok,
        "value": ok,
        "status": "pass" if ok else "fail",
        "findings": findings,
        "violations": validation["violations"],
        "checks": validation["checks"],
        "metrics": metrics,
    }


def fallback_splash(value=None, *args, **kwargs):
    """失败兜底：返回骨架占位指令；正常状态返回空兜底。"""

    plan_like = isinstance(value, Mapping) and all(section in value for section in PLAN_SECTIONS)
    if plan_like:
        plan = dict(value)
        skeleton = plan["skeleton"]
        route = plan.get("route", {"route": DEFAULT_HOME_ROUTE})
        dismiss = plan.get("dismiss", {})
    else:
        skeleton = spl_skeleton_fallback(value, *args, **kwargs)
        route = spl_route_before_first(None)
        dismiss = {}

    visible = bool(skeleton.get("visible"))
    return {
        "kind": "skeleton" if visible else "none",
        "visible": visible,
        "value": visible,
        "screen": "skeleton" if visible else "none",
        "route": route.get("route", DEFAULT_HOME_ROUTE),
        "dismissed": dismiss.get("dismiss", False),
        "skeleton": skeleton.get("skeleton") if visible else None,
        "retryable": skeleton.get("retryable", True),
        "retry_after_ms": skeleton.get("retry_after_ms", 300),
        "blank": False,
        "ok": True,
    }


def _jsonable(value):
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    if isinstance(value, BaseException):
        return f"{type(value).__name__}"
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _digest(value) -> str:
    payload = json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def determinism_splash(plan=None, *args, **kwargs):
    """确定性校验：同一份输入构建两次，计划必须逐字节一致。"""

    spec = plan
    if isinstance(plan, Mapping) and all(section in plan for section in PLAN_SECTIONS):
        spec = plan.get("spec", plan)
    first_plan = build_splash(spec)
    second_plan = build_splash(spec)
    first = _digest(first_plan)
    second = _digest(second_plan)
    deterministic = first == second
    return {
        "deterministic": deterministic,
        "value": deterministic,
        "ok": deterministic,
        "digest": first,
        "second_digest": second,
        "plan": first_plan,
    }


_REPLAY_ORDER = {
    "splash_shown": 0,
    "route_resolved": 1,
    "data_ready": 2,
    "min_show_elapsed": 3,
    "skeleton_shown": 4,
    "splash_dismissed": 5,
    "first_frame": 6,
}


def replay_splash(plan=None, *args, **kwargs):
    """回放启动时间线，验证路由先于首帧、撤除先于首帧渲染。"""

    # 允许直接回放已有事件序列。
    if isinstance(plan, (list, tuple)) and all(isinstance(item, Mapping) for item in plan):
        events = [
            {**dict(item), "t": _number(item.get("t", item.get("t_ms", 0.0)))}
            for item in plan
        ]
        events.sort(key=lambda item: (item["t"], _REPLAY_ORDER.get(item.get("event"), 99)))
        return {
            "events": events,
            "value": events[-1].get("event") if events else None,
            "final_screen": events[-1].get("screen") if events else None,
            "deterministic": True,
            "ok": True,
        }

    plan = _ensure_plan(plan, *args, **kwargs)
    spec = plan.get("spec", {})
    dismiss = plan["dismiss"]
    route = plan["route"]
    skeleton = plan["skeleton"]
    generation = plan["generation"]

    shown_at = _number(_pick(spec, _SHOWN_AT_KEYS, 0.0), 0.0)
    elapsed = float(dismiss.get("elapsed_ms", 0.0))
    ready_at = _pick(spec, _READY_AT_KEYS, None)

    events = [{"t": shown_at, "event": "splash_shown", "screen": "splash"}]
    # 路由必须发生在首帧之前。
    events.append(
        {
            "t": shown_at,
            "event": "route_resolved",
            "route": route["route"],
            "before_first_frame": route["resolved_before_first_frame"],
        }
    )

    if ready_at is not None:
        events.append({"t": _number(ready_at, shown_at), "event": "data_ready"})

    if dismiss.get("reason") == "min_show":
        min_show = float(dismiss.get("min_show_ms", 0.0))
        events.append({"t": shown_at + min_show, "event": "min_show_elapsed"})

    if skeleton.get("visible"):
        events.append({"t": shown_at + elapsed, "event": "skeleton_shown", "screen": "skeleton"})

    if dismiss.get("dismiss"):
        events.append(
            {
                "t": shown_at + elapsed,
                "event": "splash_dismissed",
                "reason": dismiss.get("reason"),
            }
        )
        events.append(
            {
                "t": shown_at + elapsed,
                "event": "first_frame",
                "route": route["route"],
                "content": "skeleton" if skeleton.get("visible") else "ready",
                "screen": "app",
                "stale_generation": bool(generation.get("stale")),
            }
        )

    events.sort(key=lambda item: (item["t"], _REPLAY_ORDER.get(item.get("event"), 99)))
    final_screen = "app" if dismiss.get("dismiss") else "splash"
    route_ok = route.get("resolved_before_first_frame", False)

    return {
        "events": events,
        "value": final_screen,
        "final_screen": final_screen,
        "content": "skeleton" if skeleton.get("visible") else "ready",
        "route_before_first_frame": route_ok,
        "dismissed": bool(dismiss.get("dismiss")),
        "deterministic": True,
        "ok": route_ok,
    }
