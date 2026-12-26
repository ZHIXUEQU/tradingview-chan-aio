# -*- coding: utf-8 -*-
"""事件与信号数据结构：三时间戳（锚点 / 候选 / 确认）+ 失效。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional


@dataclass
class StructureEvent:
    """逐根重放中 diff 出的结构事件（笔 / 买卖点 / 中枢）。"""

    code: str
    timeframe: str
    kind: str                 # bi / bsp / zs
    key: str                  # 稳定键：bi=方向|起点时间；bsp=买卖|笔方向|笔起点时间
    direction: str            # up/down（bsp 为 buy/sell 方向的笔方向）
    anchor_idx: Optional[int] = None      # 锚点（笔起点）原始 K 线索引
    anchor_time: str = ""
    anchor_price: Optional[float] = None
    end_idx: Optional[int] = None
    end_time: str = ""
    end_price: Optional[float] = None
    candidate_idx: Optional[int] = None   # 首次出现（预警）的重放根索引
    candidate_time: str = ""
    confirm_idx: Optional[int] = None     # is_sure 翻真（分型定型）的重放根索引
    confirm_time: str = ""
    confirm_end_idx: Optional[int] = None  # 确认时终点分型所在根（锚点极值根）
    invalid_idx: Optional[int] = None     # 确认前消失 / 被改写的根索引
    invalid_time: str = ""
    state: str = "candidate"              # candidate/confirmed/invalidated
    is_sure: bool = False
    sure_history: str = ""                # 如 "12:0,15:1" 根索引:is_sure
    revisions: int = 0                    # 未确认期端点被改写次数
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def confirm_delay_bars(self) -> Optional[int]:
        """确认延迟 = 分型定型根 - 分型极值根（信号可知时已滞后几根）。

        不是候选→确认：那是整笔形成时长，另见 formation_bars。
        """
        if self.confirm_idx is None or self.confirm_end_idx is None:
            return None
        return self.confirm_idx - self.confirm_end_idx

    @property
    def formation_bars(self) -> Optional[int]:
        if self.candidate_idx is None or self.confirm_idx is None:
            return None
        return self.confirm_idx - self.candidate_idx

    def to_row(self) -> dict[str, Any]:
        row = asdict(self)
        row["confirm_delay_bars"] = self.confirm_delay_bars
        row["formation_bars"] = self.formation_bars
        extra = row.pop("extra") or {}
        for k, v in extra.items():
            row.setdefault(k, v)
        return row


@dataclass
class Signal:
    """策略层信号：确认根收盘后产生，次日开盘执行（broker 负责）。"""

    code: str
    timeframe: str
    group: str                # A/B/C/D/E
    action: str               # buy / sell
    confirm_idx: int          # 信号确认根索引（当根收盘后可知）
    confirm_time: str
    anchor_idx: Optional[int] = None
    anchor_time: str = ""
    anchor_price: Optional[float] = None
    structure_stop: Optional[float] = None
    reason: str = ""
    event_key: str = ""
    confirm_delay_bars: Optional[int] = None
    env_grade: str = ""
    quality_grade: str = ""
    quality_reason: str = ""

    def to_row(self) -> dict[str, Any]:
        return asdict(self)
