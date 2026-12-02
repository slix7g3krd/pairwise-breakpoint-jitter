"""响应式断点布局引擎（纯 Python，无第三方依赖）。

修复六个问题，每个修复对应一个 ``brk_*`` 原语：

1. ``brk_content_width``  —— 断点按**内容区宽度**判断，而非窗口外框宽度；
2. ``brk_scaled_measure`` —— 按系统缩放后的**逻辑（CSS）尺寸**判断；
3. ``brk_frame_throttle`` —— resize 重排按**动画帧节流**，帧内事件只保留最新值；
4. ``brk_anim_converge``  —— 侧栏动画按**目标状态收敛**，中途打断以当前视觉宽度
   为新起点重定向，结束时宽度严格等于目标值，不会半开卡住；
5. ``brk_restore_recalc`` —— 窗口还原 / DPI 变化后**重新测量**，绝不复用缓存布局；
6. ``brk_hysteresis``     —— 进入与离开断点使用不同阈值，构成**滞回区间**，
   宽度在断点附近来回波动时不反复切换。

在六个原语之上另有一条处理管线（load/build/render/validate）与五个质量保证
函数（metrics/audit/fallback/determinism/replay）。

所有公开函数既可接收结构化参数（dict），也可接收一个 int 种子（如测试中的
``1``），种子场景下运行内置演示轨迹并返回完整结果字典。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

# ---------------------------------------------------------------------------
# 常量与默认配置
# ---------------------------------------------------------------------------

#: 一帧预算（毫秒），约等于 60fps 的 16.7ms
FRAME_MS = 16.7

#: 滞回区间宽度（内容区逻辑像素）：进入 medium 需 >= 720，跌回 compact 需 < 672
HYSTERESIS_BAND = 48

#: 侧栏展开宽度 / 收起宽度（逻辑像素）
SIDEBAR_EXPANDED = 240
SIDEBAR_COLLAPSED = 0

#: 侧栏收展动画时长（毫秒）
ANIMATION_MS = 200.0

#: 窗口外框上的固定镀铬占用（滚动条、边框等，逻辑像素）
DEFAULT_CHROME = 15

#: 默认断点表：(名称, 进入该断点的内容区最小宽度)
DEFAULT_TABLE_RAW: List[Dict[str, Any]] = [
    {"name": "compact", "enter": 0},
    {"name": "medium", "enter": 720},
    {"name": "wide", "enter": 1200},
]

#: 各断点下的布局策略：列数与侧栏目标宽度
LAYOUT_POLICY: Dict[str, Dict[str, int]] = {
    "compact": {"columns": 1, "sidebar": SIDEBAR_COLLAPSED, "gutter": 12},
    "medium": {"columns": 2, "sidebar": SIDEBAR_EXPANDED, "gutter": 16},
    "wide": {"columns": 3, "sidebar": SIDEBAR_EXPANDED, "gutter": 24},
}


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------

def _is_seed(value: Any) -> bool:
    """int（含测试传入的 ``1``）视为内置演示种子，bool 不算。"""
    return isinstance(value, int) and not isinstance(value, bool)


def _as_dict(value: Any) -> Dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if _is_seed(value):
        return {}
    raise TypeError(f"期望 dict 或 int 种子，收到 {type(value).__name__}")


def normalize_table(
    raw: Optional[Sequence[Dict[str, Any]]] = None,
    band: int = HYSTERESIS_BAND,
) -> List[Dict[str, int]]:
    """把断点配置规范化为带 ``exit`` 阈值的有序表。

    每个断点的离开阈值 ``exit = max(0, enter - band)``，与进入阈值 ``enter``
    共同构成滞回区间。
    """
    rows = list(DEFAULT_TABLE_RAW if raw is None else raw)
    rows.sort(key=lambda r: r["enter"])

    normalized: List[Dict[str, int]] = []
    seen_names = set()
    prev_enter = -1
    for row in rows:
        name = str(row["name"])
        if name in seen_names:
            raise ValueError(f"断点名称重复: {name}")
        seen_names.add(name)

        enter = int(row["enter"])
        if enter < 0:
            raise ValueError(f"断点 {name} 的进入宽度不能为负: {enter}")
        if enter <= prev_enter:
            raise ValueError(f"断点 {name} 的进入宽度必须严格递增: {enter}")
        prev_enter = enter

        normalized.append(
            {
                "name": name,
                "enter": enter,
                "exit": 0 if enter == 0 else max(0, enter - band),
            }
        )
    if not normalized:
        raise ValueError("断点表不能为空")
    return normalized


def match_direct(content_width: int, table: Sequence[Dict[str, int]]) -> str:
    """无滞回的直接匹配（仅用于对照演示滞回的效果）。"""
    active = table[0]["name"]
    for bp in table:
        if content_width >= bp["enter"]:
            active = bp["name"]
    return active


# ---------------------------------------------------------------------------
# 原语 2：缩放后逻辑尺寸
# ---------------------------------------------------------------------------

def scaled_css_width(physical_width: float, scale: float) -> int:
    """物理像素外框宽度换算为缩放后的逻辑（CSS）宽度。

    系统缩放 150% 时，1200 物理像素只对应 800 逻辑像素
    （``round(1200 / 1.5) == 800``）。断点判断必须使用这个值。
    """
    if scale is None or scale <= 0:
        raise ValueError(f"缩放比例必须为正数，收到 {scale!r}")
    if physical_width < 0:
        raise ValueError(f"物理宽度不能为负: {physical_width}")
    return int(round(physical_width / scale))


def brk_scaled_measure(spec: Any = 1) -> Dict[str, Any]:
    """修复 2：按系统缩放后的逻辑尺寸判断断点。

    输入 spec：``{"physical_width", "scale", "sidebar_width", "chrome", "table"}``。
    返回物理宽度、逻辑宽度、内容区宽度，以及「忽略缩放」的错误判断作为对照。
    """
    cfg = _as_dict(spec)
    table = normalize_table(cfg.get("table"), int(cfg.get("band", HYSTERESIS_BAND)))
    physical = float(cfg.get("physical_width", 1200))
    scale = float(cfg.get("scale", 1.5))
    sidebar = int(cfg.get("sidebar_width", SIDEBAR_EXPANDED))
    chrome = int(cfg.get("chrome", DEFAULT_CHROME))

    css_outer = scaled_css_width(physical, scale)
    content = max(0, css_outer - sidebar - chrome)

    # 旧实现直接拿物理外框宽度当逻辑宽度 —— 在 150% 缩放下会误判为大屏
    naive_content = max(0, int(physical) - sidebar - chrome)

    return {
        "fix": "brk_scaled_measure",
        "measured_from": "scaled-logical-width",
        "physical_width": physical,
        "scale": scale,
        "css_outer_width": css_outer,
        "sidebar_width": sidebar,
        "chrome": chrome,
        "content_width": content,
        "breakpoint": match_direct(content, table),
        "buggy_naive": {
            "content_width": naive_content,
            "breakpoint": match_direct(naive_content, table),
            "reason": "直接使用物理外框宽度，未除以系统缩放比例",
        },
    }


# ---------------------------------------------------------------------------
# 原语 1：内容区宽度
# ---------------------------------------------------------------------------

def available_content_width(
    outer_css_width: float,
    sidebar_width: float = 0,
    chrome: int = DEFAULT_CHROME,
) -> int:
    """内容区宽度 = 外框逻辑宽度 - 侧栏当前宽度 - 滚动条/边框等镀铬。"""
    return max(0, int(round(outer_css_width)) - int(round(sidebar_width)) - int(chrome))


def brk_content_width(spec: Any = 1) -> Dict[str, Any]:
    """修复 1：断点按内容区宽度而非窗口外框宽度判断。

    输入 spec：``{"outer_css_width", "sidebar_width", "chrome", "table", "band"}``。
    """
    cfg = _as_dict(spec)
    table = normalize_table(cfg.get("table"), int(cfg.get("band", HYSTERESIS_BAND)))
    outer = int(cfg.get("outer_css_width", 1000))
    sidebar = int(cfg.get("sidebar_width", SIDEBAR_EXPANDED))
    chrome = int(cfg.get("chrome", DEFAULT_CHROME))

    content = available_content_width(outer, sidebar, chrome)
    return {
        "fix": "brk_content_width",
        "measured_from": "content-area",
        "outer_css_width": outer,
        "sidebar_width": sidebar,
        "chrome": chrome,
        "content_width": content,
        "breakpoint": match_direct(content, table),
        "buggy_outer_only": {
            "content_width": outer,
            "breakpoint": match_direct(outer, table),
            "reason": "按窗口外框宽度判断，未扣除侧栏与镀铬",
        },
    }


# ---------------------------------------------------------------------------
# 原语 6：滞回区间
# ---------------------------------------------------------------------------

class Hysteresis:
    """带滞回区间的断点决策器。

    升级（走向更大断点）看 ``enter`` 阈值；降级看 ``exit`` 阈值，两者相差
    一个 ``band``。宽度在区间内波动时保持当前断点，不产生抖动。
    """

    def __init__(
        self,
        table: Optional[Sequence[Dict[str, int]]] = None,
        band: int = HYSTERESIS_BAND,
    ) -> None:
        self.band = band
        self.table = normalize_table(table, band)
        self._names = [bp["name"] for bp in self.table]

    def decide(self, content_width: int, current: Optional[str] = None) -> str:
        idx = self._names.index(current) if current in self._names else 0

        # 降级：内容宽度跌破当前断点的离开阈值（enter - band）
        while idx > 0 and content_width < self.table[idx]["exit"]:
            idx -= 1
        # 升级：内容宽度达到下一档断点的进入阈值
        while idx + 1 < len(self.table) and content_width >= self.table[idx + 1]["enter"]:
            idx += 1
        return self.table[idx]["name"]


def brk_hysteresis(spec: Any = 1) -> Dict[str, Any]:
    """修复 6：滞回区间消除断点附近的来回抖动。

    输入 spec：``{"widths": [内容区宽度...], "start", "table", "band"}``。
    同时给出无滞回的直接匹配结果作为对照。
    """
    cfg = _as_dict(spec)
    band = int(cfg.get("band", HYSTERESIS_BAND))
    table = normalize_table(cfg.get("table"), band)
    widths = list(cfg.get("widths", [730, 710, 725, 700, 715, 680, 670, 720]))
    current = cfg.get("start", table[0]["name"])

    hyst = Hysteresis(table, band)
    direct = Hysteresis(table, 0)  # band=0 即退化为无滞回的直接匹配

    trace: List[Dict[str, Any]] = []
    flips_hyst = 0
    flips_direct = 0
    prev_h = current
    prev_d = current
    for width in widths:
        nxt_h = hyst.decide(width, prev_h)
        nxt_d = direct.decide(width, prev_d)
        flips_hyst += int(nxt_h != prev_h)
        flips_direct += int(nxt_d != prev_d)
        trace.append(
            {
                "content_width": width,
                "with_hysteresis": nxt_h,
                "without_hysteresis": nxt_d,
            }
        )
        prev_h, prev_d = nxt_h, nxt_d

    return {
        "fix": "brk_hysteresis",
        "band": band,
        "table": table,
        "trace": trace,
        "breakpoint_flips": flips_hyst,
        "buggy_flips_without_band": flips_direct,
        "stable": flips_hyst <= flips_direct,
    }


# ---------------------------------------------------------------------------
# 原语 3：帧节流
# ---------------------------------------------------------------------------

class FrameThrottle:
    """rAF 风格的帧节流器。

    事件到达后先挂起为当前帧的待发 payload；只有当**下一个事件**越过帧
    边界、或调用 :meth:`finish` 时才交付一帧。因此同一帧内无论到达多少个
    resize 事件都只产出一次重排，避免拖动窗口边缘时每像素重排。
    """

    def __init__(self, frame_ms: float = FRAME_MS) -> None:
        if frame_ms <= 0:
            raise ValueError("帧长必须为正数")
        self.frame_ms = float(frame_ms)
        self.raw_events = 0
        self.coalesced = 0
        self.frames: List[Dict[str, Any]] = []
        self._pending: Optional[Any] = None
        self._pending_count = 0  # 当前帧内累积、尚未交付的原始事件数
        self._frame_start: Optional[float] = None  # 当前待发帧的起点时间

    def push(self, t: float, payload: Any) -> Optional[Dict[str, Any]]:
        """推入带时间戳的事件；若它越过了上一帧边界，则先交付上一帧。"""
        self.raw_events += 1

        # 新事件越过待发帧的边界：先把上一帧结算交付，再开启新帧
        if self._frame_start is not None and t - self._frame_start >= self.frame_ms:
            flushed = self._flush()
            self._open_frame(t)
            self._store(payload)
            return flushed

        if self._frame_start is None:
            self._open_frame(t)
        self._store(payload)
        return None

    def _open_frame(self, t: float) -> None:
        self._frame_start = float(t)

    def _store(self, payload: Any) -> None:
        self._pending = payload
        self._pending_count += 1

    def _flush(self) -> Dict[str, Any]:
        # 一帧交付 N 个原始事件中的最后一个，其余 N-1 个被合并
        self.coalesced += max(0, self._pending_count - 1)
        frame = {"t": self._frame_start, "payload": self._pending}
        self.frames.append(frame)
        self._pending = None
        self._pending_count = 0
        return frame

    def finish(self, t: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """轨迹结束时强制吐出残留的最后一帧。"""
        if self._pending is None:
            return None
        if t is None:
            t = (self._frame_start or 0.0) + self.frame_ms
        frame = self._flush()
        self._frame_start = None
        frame["t"] = t  # 实际交付时刻
        return frame


def brk_frame_throttle(spec: Any = 1) -> Dict[str, Any]:
    """修复 3：重排按动画帧节流，帧内每像素事件合并为一次。

    输入 spec：``{"events": [{"t", "width"}...], "frame_ms"}``。
    """
    cfg = _as_dict(spec)
    frame_ms = float(cfg.get("frame_ms", FRAME_MS))
    events = cfg.get("events")
    if events is None:
        # 内置场景：60ms 内宽度逐像素从 1200 拖到 700（每毫秒一个事件）
        events = [{"t": float(t), "width": 1200 - t * 10} for t in range(0, 61, 2)]

    throttle = FrameThrottle(frame_ms)
    for event in events:
        throttle.push(float(event["t"]), event)
    throttle.finish()

    return {
        "fix": "brk_frame_throttle",
        "frame_ms": frame_ms,
        "raw_events": throttle.raw_events,
        "relayout_frames": len(throttle.frames),
        "coalesced_events": throttle.coalesced,
        "frames": throttle.frames,
        "effective": len(throttle.frames) <= throttle.raw_events,
    }


# ---------------------------------------------------------------------------
# 原语 4：动画状态收敛
# ---------------------------------------------------------------------------

class SidebarAnimation:
    """侧栏宽度动画状态机。

    关键不变量：

    * ``retarget`` 先把当前视觉宽度冻结为新起点，因此动画进行中再次拖动
      不会从旧起点回弹，也不会与最终状态脱节；
    * 动画进度到 1 时宽度**严格等于**目标值（精确吸附，不保留浮点残差），
      所以不可能停在半开状态。
    """

    def __init__(self, duration_ms: float = ANIMATION_MS, width: float = 0.0, t: float = 0.0) -> None:
        self.duration_ms = duration_ms
        self.width = float(width)
        self.target = float(width)
        self.start_width = float(width)
        self.start_t = float(t)
        self.retargets = 0

    def _sample_into(self, t: float) -> None:
        if self.width == self.target:
            return
        progress = min(1.0, max(0.0, (t - self.start_t) / self.duration_ms))
        if progress >= 1.0:
            self.width = float(self.target)  # 终态精确吸附
        else:
            self.width = self.start_width + (self.target - self.start_width) * progress

    def retarget(self, t: float, target: float) -> None:
        """动画进行中改变目标：以当前视觉宽度为新起点重定向。"""
        self._sample_into(t)
        if target == self.target and self.width == self.target:
            return
        self.start_t = float(t)
        self.start_width = self.width
        self.target = float(target)
        self.retargets += 1

    def sample(self, t: float) -> float:
        self._sample_into(t)
        return self.width

    @property
    def settled(self) -> bool:
        return self.width == self.target


def brk_anim_converge(spec: Any = 1) -> Dict[str, Any]:
    """修复 4：侧栏动画按目标状态收敛，中途打断也不半开。

    输入 spec：``{"script": [{"t", "action": "open"|"close"}...], "sample_step"}``。
    内置场景在一次展开动画进行中两次改变目标，验证终态严格等于最后目标。
    """
    cfg = _as_dict(spec)
    duration = float(cfg.get("duration_ms", ANIMATION_MS))
    script = cfg.get("script")
    if script is None:
        # t=0 展开 → t=80 动画进行中改为收起 → t=120 再次改为展开
        script = [
            {"t": 0.0, "action": "open"},
            {"t": 80.0, "action": "close"},
            {"t": 120.0, "action": "open"},
        ]
    step = float(cfg.get("sample_step", 20.0))
    end_t = float(cfg.get("end_t", max(s["t"] for s in script) + duration))

    anim = SidebarAnimation(duration_ms=duration)
    cursor = 0
    trace: List[Dict[str, Any]] = []
    t = 0.0
    while t <= end_t + 1e-9:
        while cursor < len(script) and script[cursor]["t"] <= t + 1e-9:
            target = SIDEBAR_EXPANDED if script[cursor]["action"] == "open" else SIDEBAR_COLLAPSED
            anim.retarget(t, target)
            cursor += 1
        anim.sample(t)
        trace.append({"t": round(t, 3), "width": round(anim.width, 4), "target": anim.target})
        t += step

    final_target = SIDEBAR_EXPANDED if script[-1]["action"] == "open" else SIDEBAR_COLLAPSED
    converged = anim.settled and anim.width == float(final_target)
    return {
        "fix": "brk_anim_converge",
        "duration_ms": duration,
        "interruptions": anim.retargets,
        "final_width": anim.width,
        "target_width": float(final_target),
        "settled": anim.settled,
        "converged": converged,
        "trace": trace,
    }


# ---------------------------------------------------------------------------
# 原语 5：还原后重新测量
# ---------------------------------------------------------------------------

def brk_restore_recalc(spec: Any = 1) -> Dict[str, Any]:
    """修复 5：窗口还原（及 DPI/缩放变化）后按当前尺寸重新计算。

    输入 spec：``{"maximized": {...}, "restored": {...}, "table", "band"}``，
    每个阶段含 ``physical_width`` / ``scale`` / ``sidebar_width`` / ``chrome``。

    引擎不缓存布局：每个窗口事件都重新测量。返回值同时给出「沿用最大化
    缓存」的旧实现会得到的错误布局作为对照。
    """
    cfg = _as_dict(spec)
    band = int(cfg.get("band", HYSTERESIS_BAND))
    table = normalize_table(cfg.get("table"), band)
    maximized = cfg.get(
        "maximized",
        {"physical_width": 1920, "scale": 1.0, "sidebar_width": 0, "chrome": DEFAULT_CHROME},
    )
    restored = cfg.get(
        "restored",
        {"physical_width": 1200, "scale": 1.5, "sidebar_width": SIDEBAR_EXPANDED,
         "chrome": DEFAULT_CHROME},
    )

    def measure(stage: Dict[str, Any]) -> Dict[str, Any]:
        css_outer = scaled_css_width(stage["physical_width"], stage["scale"])
        content = available_content_width(
            css_outer, stage.get("sidebar_width", 0), stage.get("chrome", DEFAULT_CHROME)
        )
        return {
            "physical_width": stage["physical_width"],
            "scale": stage["scale"],
            "css_outer_width": css_outer,
            "sidebar_width": stage.get("sidebar_width", 0),
            "content_width": content,
            "breakpoint": match_direct(content, table),
        }

    before = measure(maximized)
    after = measure(restored)  # 关键：重新测量，不读 before 的缓存
    recalculated = (
        after["css_outer_width"] != before["css_outer_width"]
        or after["breakpoint"] != before["breakpoint"]
    )

    # 旧实现还原后沿用最大化时的测量结果 —— 布局与实际尺寸脱节
    cached = dict(before)
    cached["reason"] = "还原后未重新测量，沿用最大化阶段的缓存布局"

    return {
        "fix": "brk_restore_recalc",
        "recalculated": recalculated,
        "maximized": before,
        "restored": after,
        "buggy_cached_layout": cached,
        "table": table,
    }


# ---------------------------------------------------------------------------
# 组装引擎：把六个原语串成一次完整的布局决策
# ---------------------------------------------------------------------------

class ResponsiveEngine:
    """组合测量 / 内容宽度 / 滞回 / 帧节流 / 动画的响应式布局引擎。"""

    def __init__(
        self,
        table: Optional[Sequence[Dict[str, Any]]] = None,
        band: int = HYSTERESIS_BAND,
        frame_ms: float = FRAME_MS,
        chrome: int = DEFAULT_CHROME,
    ) -> None:
        self.band = band
        self.table = normalize_table(table, band)
        self.chrome = chrome
        self.hysteresis = Hysteresis(self.table, band)
        self.throttle = FrameThrottle(frame_ms)
        self.sidebar = SidebarAnimation()
        self.current_bp = self.table[0]["name"]
        self.last_measurement: Optional[Dict[str, Any]] = None

    # 每个窗口事件都调用 measure —— 还原 / DPI 变化天然被重算（修复 5）
    def measure(self, physical_width: float, scale: float) -> Dict[str, Any]:
        css_outer = scaled_css_width(physical_width, scale)
        self.last_measurement = {
            "physical_width": physical_width,
            "scale": scale,
            "css_outer_width": css_outer,
        }
        return self.last_measurement

    def apply_frame(self, t: float, measurement: Dict[str, Any]) -> Dict[str, Any]:
        """对一帧（已节流）的测量值应用内容区宽度 + 滞回决策 + 动画目标。"""
        self.sidebar.sample(t)
        content = available_content_width(
            measurement["css_outer_width"], self.sidebar.width, self.chrome
        )
        next_bp = self.hysteresis.decide(content, self.current_bp)
        policy = LAYOUT_POLICY[next_bp]

        sidebar_target = policy["sidebar"]
        if sidebar_target != self.sidebar.target:
            self.sidebar.retarget(t, sidebar_target)  # 修复 4：重定向收敛

        state = {
            "t": t,
            "physical_width": measurement["physical_width"],
            "scale": measurement["scale"],
            "css_outer_width": measurement["css_outer_width"],
            "content_width": content,
            "breakpoint": next_bp,
            "columns": policy["columns"],
            "gutter": policy["gutter"],
            "sidebar_target": sidebar_target,
            "sidebar_width": self.sidebar.width,
        }
        self.current_bp = next_bp
        return state

    def step(
        self,
        t: float,
        physical_width: float,
        scale: float,
    ) -> Optional[Dict[str, Any]]:
        """推入一个窗口事件；仅在帧边界产出布局状态（修复 3）。"""
        measurement = self.measure(physical_width, scale)  # 修复 2、5
        frame = self.throttle.push(t, measurement)
        if frame is None:
            return None
        return self.apply_frame(frame["t"], frame["payload"])

    def finish(self) -> Optional[Dict[str, Any]]:
        frame = self.throttle.finish()
        if frame is None:
            return None
        return self.apply_frame(frame["t"], frame["payload"])


# ---------------------------------------------------------------------------
# 管线 1：load —— 加载并规范化断点配置
# ---------------------------------------------------------------------------

def load_breakpoints(config: Any = 1) -> Dict[str, Any]:
    """加载断点配置，补全滞回离开阈值并做结构校验。

    输入 config：``{"table": [...], "band", "frame_ms", "chrome",
    "scale_aware", "measure"}``。非法配置抛出 ValueError，由
    :func:`fallback_breakpoints` 兜底。
    """
    cfg = _as_dict(config)
    band = int(cfg.get("band", HYSTERESIS_BAND))
    if band < 0:
        raise ValueError(f"滞回区间不能为负: {band}")
    table = normalize_table(cfg.get("table"), band)

    issues: List[str] = []
    if band == 0:
        issues.append("滞回区间为 0，断点附近会抖动")
    for bp in table:
        if bp["name"] not in LAYOUT_POLICY:
            issues.append(f"断点 {bp['name']} 缺少布局策略 LAYOUT_POLICY")

    return {
        "ok": not issues,
        "issues": issues,
        "source": "config" if config is not None and not _is_seed(config) else "default",
        "band": band,
        "frame_ms": float(cfg.get("frame_ms", FRAME_MS)),
        "chrome": int(cfg.get("chrome", DEFAULT_CHROME)),
        "scale_aware": bool(cfg.get("scale_aware", True)),
        "measure": str(cfg.get("measure", "content")),
        "table": table,
    }


# ---------------------------------------------------------------------------
# 管线 2：build —— 测量 + 内容宽度 + 滞回，产出布局决策
# ---------------------------------------------------------------------------

def build_breakpoints(spec: Any = 1) -> Dict[str, Any]:
    """根据一次窗口测量构建布局决策（不含渲染细节）。

    输入 spec：``{"physical_width", "scale", "current_sidebar_width",
    "current_breakpoint", "table", "band", "chrome"}``。
    """
    cfg = _as_dict(spec)
    band = int(cfg.get("band", HYSTERESIS_BAND))
    table = normalize_table(cfg.get("table"), band)
    physical = float(cfg.get("physical_width", 1920))
    scale = float(cfg.get("scale", 1.0))
    sidebar_now = int(cfg.get("current_sidebar_width", SIDEBAR_COLLAPSED))
    chrome = int(cfg.get("chrome", DEFAULT_CHROME))
    current_bp = cfg.get("current_breakpoint", table[0]["name"])

    css_outer = scaled_css_width(physical, scale)                       # 修复 2
    content = available_content_width(css_outer, sidebar_now, chrome)   # 修复 1
    bp = Hysteresis(table, band).decide(content, current_bp)            # 修复 6
    policy = LAYOUT_POLICY[bp]

    return {
        "breakpoint": bp,
        "measurement": {
            "physical_width": physical,
            "scale": scale,
            "css_outer_width": css_outer,
        },
        "content_width": content,
        "columns": policy["columns"],
        "gutter": policy["gutter"],
        "sidebar": {
            "current_width": sidebar_now,
            "target_width": policy["sidebar"],
            "open": policy["sidebar"] > 0,
        },
        "table": table,
        "band": band,
    }


# ---------------------------------------------------------------------------
# 管线 3：render —— 把布局决策变成确定性的渲染计划
# ---------------------------------------------------------------------------

def render_breakpoints(layout: Any = 1) -> Dict[str, Any]:
    """把布局决策渲染为纯数据的渲染计划（无副作用、确定性）。"""
    if _is_seed(layout) or layout is None:
        layout = build_breakpoints(1)
    if not isinstance(layout, dict) or "breakpoint" not in layout:
        raise TypeError("render_breakpoints 需要 build_breakpoints 的输出")

    bp = layout["breakpoint"]
    sidebar = layout["sidebar"]
    target = sidebar["target_width"]
    changed = sidebar["current_width"] != target

    plan = {
        "classes": [f"bp-{bp}"] + (["sidebar-open"] if target > 0 else ["sidebar-collapsed"]),
        "grid": {
            "columns": layout["columns"],
            "gutter": layout["gutter"],
            "content_width": layout["content_width"],
        },
        "sidebar": {
            "width": target,
            "animation": (
                {
                    "property": "width",
                    "duration_ms": ANIMATION_MS,
                    "easing": "ease-out",
                    "from": sidebar["current_width"],
                    "to": target,
                }
                if changed
                else None
            ),
        },
        "content": {"width": layout["content_width"]},
    }
    plan["signature"] = json.dumps(plan, sort_keys=True, ensure_ascii=False)
    return plan


# ---------------------------------------------------------------------------
# 管线 4：validate —— 配置与布局校验
# ---------------------------------------------------------------------------

def validate_breakpoints(spec: Any = 1) -> Dict[str, Any]:
    """校验断点表与布局决策的合法性，返回问题清单（空清单即通过）。"""
    cfg = _as_dict(spec)
    issues: List[Dict[str, str]] = []
    band = int(cfg.get("band", HYSTERESIS_BAND))
    raw_table = cfg.get("table", DEFAULT_TABLE_RAW)

    if band < 0:
        issues.append({"rule": "band", "severity": "critical",
                       "message": f"滞回区间为负: {band}"})

    try:
        table = normalize_table(raw_table, max(band, 0))
    except ValueError as exc:
        issues.append({"rule": "table", "severity": "critical", "message": str(exc)})
        return {"ok": False, "issues": issues, "table": []}

    for bp in table:
        if bp["enter"] > 0 and bp["exit"] >= bp["enter"]:
            issues.append({"rule": "exit-threshold", "severity": "critical",
                           "message": f"断点 {bp['name']} 的离开阈值必须小于进入阈值"})
        if bp["name"] not in LAYOUT_POLICY:
            issues.append({"rule": "policy", "severity": "major",
                           "message": f"断点 {bp['name']} 缺少布局策略"})

    content_width = cfg.get("content_width")
    if content_width is not None and int(content_width) < 0:
        issues.append({"rule": "content-width", "severity": "critical",
                       "message": "内容区宽度为负"})

    frame_ms = cfg.get("frame_ms", FRAME_MS)
    if frame_ms is not None and float(frame_ms) <= 0:
        issues.append({"rule": "frame-throttle", "severity": "major",
                       "message": "帧节流时长必须为正，否则每像素都触发重排"})

    return {
        "ok": not issues,
        "issues": issues,
        "table": table,
    }


# ---------------------------------------------------------------------------
# 质量 1：metrics —— 事件轨迹指标
# ---------------------------------------------------------------------------

def _default_event_log() -> List[Dict[str, float]]:
    """内置事件轨迹：最大化 → 逐像素拖动 → 150% 缩放下还原窗口。"""
    events: List[Dict[str, float]] = [
        {"t": 0.0, "physical_width": 1920, "scale": 1.0},
    ]
    width = 1900
    t = 10.0
    while width >= 900:
        events.append({"t": t, "physical_width": width, "scale": 1.0})
        width -= 50
        t += 2.0
    # 还原窗口 + 系统缩放调到 150%
    events.append({"t": t + 10.0, "physical_width": 1200, "scale": 1.5})
    events.append({"t": t + 30.0, "physical_width": 1100, "scale": 1.5})
    return events


def replay_breakpoints(events: Any = 1) -> Dict[str, Any]:
    """把一条窗口事件日志通过完整引擎回放，返回每帧的布局状态。"""
    if _is_seed(events) or events is None:
        events = _default_event_log()
    if not isinstance(events, (list, tuple)):
        raise TypeError("replay_breakpoints 需要事件列表")

    engine = ResponsiveEngine()
    frames: List[Dict[str, Any]] = []
    for event in events:
        state = engine.step(
            float(event["t"]), float(event["physical_width"]), float(event["scale"])
        )
        if state is not None:
            frames.append(state)
    tail = engine.finish()
    if tail is not None:
        frames.append(tail)

    return {
        "raw_events": len(events),
        "frames": frames,
        "final": frames[-1] if frames else None,
        "coalesced": engine.throttle.coalesced,
        "animation_retargets": engine.sidebar.retargets,
    }


def metrics_breakpoints(spec: Any = 1) -> Dict[str, Any]:
    """统计一次回放的抖动 / 重排 / 合并指标。"""
    cfg = _as_dict(spec)
    replay = replay_breakpoints(cfg.get("events"))
    frames = replay["frames"]

    bp_changes = 0
    oscillations = 0
    prev_bp: Optional[str] = None
    bp_history: List[str] = []
    for frame in frames:
        bp = frame["breakpoint"]
        if prev_bp is not None and bp != prev_bp:
            bp_changes += 1
            # 切回两帧之内出现过的断点记为一次振荡（A→B→A 型抖动）
            if bp in bp_history[:-1]:
                oscillations += 1
        bp_history.append(bp)
        prev_bp = bp

    return {
        "raw_events": replay["raw_events"],
        "relayout_frames": len(frames),
        "coalesced_events": replay["coalesced"],
        "breakpoint_changes": bp_changes,
        "oscillations": oscillations,
        "animation_retargets": replay["animation_retargets"],
        "final_breakpoint": replay["final"]["breakpoint"] if replay["final"] else None,
        "frames": frames,
    }


# ---------------------------------------------------------------------------
# 质量 2：audit —— 静态规则审计
# ---------------------------------------------------------------------------

def audit_breakpoints(config: Any = 1) -> Dict[str, Any]:
    """按规则审计断点配置，列出会导致六类缺陷的配置问题。"""
    cfg = _as_dict(config)
    findings: List[Dict[str, str]] = []

    def add(rule: str, severity: str, message: str, fix: str) -> None:
        findings.append({"rule": rule, "severity": severity,
                         "message": message, "fix": fix})

    if str(cfg.get("measure", "content")) != "content":
        add("measure-source", "critical",
            "断点按窗口外框宽度判断，侧栏/滚动条占用未扣除",
            "改用 available_content_width 按内容区宽度判断")

    if not bool(cfg.get("scale_aware", True)):
        add("scale-aware", "critical",
            "忽略系统缩放，150% 缩放下物理宽度被误当作逻辑宽度",
            "用 scaled_css_width(physical, scale) 换算后再判断")

    band = int(cfg.get("band", HYSTERESIS_BAND))
    if band <= 0:
        add("hysteresis", "critical",
            "滞回区间为 0，宽度在断点附近波动时侧栏反复展开收起",
            "进入阈值与离开阈值之间保留至少 24px 的滞回区间")

    frame_ms = float(cfg.get("frame_ms", FRAME_MS))
    if frame_ms <= 0:
        add("frame-throttle", "major",
            "未做帧节流，拖动窗口边缘时每像素都触发重排",
            "用 FrameThrottle 把帧内事件合并为一次重排")

    if not bool(cfg.get("animation_convergent", True)):
        add("animation-convergence", "major",
            "侧栏动画中断后不重定向，可能停在半开状态",
            "retarget 时以当前视觉宽度为新起点，终态精确吸附目标值")

    if not bool(cfg.get("remeasure_on_restore", True)):
        add("restore-recalc", "major",
            "窗口还原后复用缓存布局，断点与实际尺寸脱节",
            "每个窗口事件都重新测量，不沿用上一阶段的布局缓存")

    table = cfg.get("table", DEFAULT_TABLE_RAW)
    try:
        normalized = normalize_table(table, max(band, 0))
        gaps = [
            normalized[i + 1]["enter"] - normalized[i]["enter"]
            for i in range(len(normalized) - 1)
        ]
        if gaps and max(gaps) > 1200:
            add("table-gap", "minor",
                f"断点间距过大: {gaps}，中间宽度缺少适配",
                "在大间距之间补充中间断点")
    except ValueError as exc:
        add("table", "critical", str(exc), "修正断点名称与进入宽度")

    severities = {"critical": 0, "major": 0, "minor": 0}
    for finding in findings:
        severities[finding["severity"]] += 1

    return {
        "ok": severities["critical"] == 0,
        "findings": findings,
        "counts": severities,
    }


# ---------------------------------------------------------------------------
# 质量 3：fallback —— 配置失效时的安全兜底布局
# ---------------------------------------------------------------------------

def fallback_breakpoints(reason: Any = 1) -> Dict[str, Any]:
    """配置缺失/非法时返回确定性的安全降级布局（compact、侧栏收起、单列）。"""
    if reason is None or _is_seed(reason):
        reason_text = "内置种子场景：使用安全默认布局"
    else:
        reason_text = str(reason)

    table = normalize_table(DEFAULT_TABLE_RAW, HYSTERESIS_BAND)
    return {
        "degraded": True,
        "reason": reason_text,
        "breakpoint": "compact",
        "columns": LAYOUT_POLICY["compact"]["columns"],
        "gutter": LAYOUT_POLICY["compact"]["gutter"],
        "sidebar": {
            "target_width": SIDEBAR_COLLAPSED,
            "open": False,
        },
        "content_width": 0,
        "table": table,
    }


# ---------------------------------------------------------------------------
# 质量 4：determinism —— 同输入同输出
# ---------------------------------------------------------------------------

def determinism_breakpoints(spec: Any = 1) -> Dict[str, Any]:
    """同一条事件日志回放多次，验证布局结果逐字节一致。"""
    cfg = _as_dict(spec)
    runs = int(cfg.get("runs", 3))
    events = cfg.get("events", _default_event_log())

    signatures: List[str] = []
    for _ in range(max(1, runs)):
        replay = replay_breakpoints(events)
        signatures.append(json.dumps(replay["frames"], sort_keys=True, ensure_ascii=False))

    identical = len(set(signatures)) == 1
    return {
        "ok": identical,
        "runs": len(signatures),
        "identical": identical,
        "signatures": signatures,
    }
