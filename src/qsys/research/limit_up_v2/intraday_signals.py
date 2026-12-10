"""Shared strictly causal intraday trigger state machine for Limit-Up v2 Stage 2 (#817).

Both offline 1-minute historical backtesting (``intraday_backtest.py``) and
read-only ``board.sqlite3`` 15-second-to-1-minute replay / future live shadow
(``board_replay.py``) MUST adapt their data into ``IntradaySignalEvent`` and
invoke ``step_intraday_signal_state()``. No dual-implementation fork is allowed.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from typing import Literal

from qsys.research.limit_up_v2.outcomes import SEALED_TOLERANCE, _to_cents


SignalMode = Literal[
    "continuation_broken_reseal",
    "continuation_weak_to_strong",
    "first_board_resonance_ignition",
]
VALID_SIGNAL_MODES: tuple[SignalMode, ...] = (
    "continuation_broken_reseal",
    "continuation_weak_to_strong",
    "first_board_resonance_ignition",
)

MORNING_START_VISIBLE = time(9, 31)
MORNING_LAST_DECISION = time(11, 29)
AFTERNOON_FIRST_DECISION = time(13, 1)
AFTERNOON_LAST_DECISION = time(14, 56)


def in_half_open_limit_frac(
    price: float,
    pre_close: float,
    limit_pct: float,
    min_frac: float,
    max_frac: float,
) -> bool:
    """Exact Decimal half-open range ``min_frac <= (price/pre_close - 1)/limit_pct < max_frac``."""
    if not (
        math.isfinite(price)
        and math.isfinite(pre_close)
        and math.isfinite(limit_pct)
        and math.isfinite(min_frac)
        and math.isfinite(max_frac)
    ):
        return False
    d_pre = Decimal(str(pre_close))
    d_lim = Decimal(str(limit_pct))
    if d_pre <= 0 or d_lim <= 0:
        return False
    frac = (Decimal(str(price)) - d_pre) / (d_pre * d_lim)
    return Decimal(str(min_frac)) <= frac < Decimal(str(max_frac))


def is_valid_decision_time(
    t: time,
    *,
    earliest: time,
    latest: time,
) -> bool:
    """Check whether ``t`` is inside continuous trading decision windows (never lunch 11:30)."""
    if t < earliest or t > latest:
        return False
    if MORNING_LAST_DECISION < t < AFTERNOON_FIRST_DECISION:
        return False
    if t > AFTERNOON_LAST_DECISION:
        return False
    return True


@dataclass(frozen=True)
class IntradaySignalConfig:
    """Frozen parameters for the shared intraday signal state machine."""

    mode: SignalMode = "continuation_broken_reseal"

    # Shared decision window bounds (always excludes lunch 11:30..13:00)
    earliest_decision: time = time(9, 32)
    latest_decision: time = time(14, 30)

    # Track A1: continuation_broken_reseal
    divergence_min_drop: float = 0.01         # >= 1.0% drop below limit_up (relative to pre_close)
    reseal_min_cum_turnover_ratio: float = 0.50
    reseal_min_limit_frac: float = 0.80       # +8.0% on 10% mainboard, +16.0% on 20% GEM
    reseal_max_limit_frac: float = 0.995      # below full lock so next bar can fill
    reseal_min_vol_ratio: float = 2.0

    # Track A2: continuation_weak_to_strong
    w2s_gap_min: float = -0.02                # absolute open gap floor
    w2s_gap_max_limit_frac: float = 0.85      # non-limit open upper bound
    w2s_min_limit_frac: float = 0.70          # intraday surge confirmation floor
    w2s_max_limit_frac: float = 0.95          # below full lock
    w2s_min_vol_ratio: float = 2.5
    w2s_latest_decision: time = time(10, 30)

    # Track B: first_board_resonance_ignition (Mainboard 10% hard funnel + L2 resonance)
    fb_min_sector_sealed: int = 1
    fb_min_limit_frac: float = 0.55           # +5.5% on 10% mainboard
    fb_max_limit_frac: float = 0.90           # +9.0% on 10% mainboard
    fb_min_vol_ratio: float = 3.0
    fb_latest_decision: time = time(10, 30)

    # Optional market / sector confirmation gates (0 / None = disabled)
    min_sector_sealed: int = 0
    min_market_seal_rate: float | None = None

    # Execution protection buffer above signal bar close
    protect_buffer: float = 0.02

    def __post_init__(self) -> None:
        if self.mode not in VALID_SIGNAL_MODES:
            raise ValueError(f"unsupported signal mode: {self.mode!r}")
        for name, val in (
            ("divergence_min_drop", self.divergence_min_drop),
            ("reseal_min_cum_turnover_ratio", self.reseal_min_cum_turnover_ratio),
            ("reseal_min_limit_frac", self.reseal_min_limit_frac),
            ("reseal_max_limit_frac", self.reseal_max_limit_frac),
            ("reseal_min_vol_ratio", self.reseal_min_vol_ratio),
            ("w2s_gap_min", self.w2s_gap_min),
            ("w2s_gap_max_limit_frac", self.w2s_gap_max_limit_frac),
            ("w2s_min_limit_frac", self.w2s_min_limit_frac),
            ("w2s_max_limit_frac", self.w2s_max_limit_frac),
            ("w2s_min_vol_ratio", self.w2s_min_vol_ratio),
            ("fb_min_limit_frac", self.fb_min_limit_frac),
            ("fb_max_limit_frac", self.fb_max_limit_frac),
            ("fb_min_vol_ratio", self.fb_min_vol_ratio),
            ("protect_buffer", self.protect_buffer),
        ):
            if not math.isfinite(val):
                raise ValueError(f"{name} must be finite (got {val!r})")
        if self.divergence_min_drop <= 0 or self.divergence_min_drop >= 0.20:
            raise ValueError("divergence_min_drop must be in (0, 0.20)")
        if self.reseal_min_cum_turnover_ratio < 0:
            raise ValueError("reseal_min_cum_turnover_ratio must be >= 0")
        if not (0.0 < self.reseal_min_limit_frac < self.reseal_max_limit_frac <= 1.0):
            raise ValueError("invalid reseal limit_frac bounds")
        if not (0.0 < self.w2s_gap_max_limit_frac <= 1.0):
            raise ValueError("w2s_gap_max_limit_frac must be in (0, 1]")
        if not (0.0 < self.w2s_min_limit_frac < self.w2s_max_limit_frac <= 1.0):
            raise ValueError("invalid w2s limit_frac bounds")
        if not (0.0 < self.fb_min_limit_frac < self.fb_max_limit_frac <= 1.0):
            raise ValueError("invalid fb limit_frac bounds")
        if self.min_sector_sealed < 0 or self.fb_min_sector_sealed < 0:
            raise ValueError("sector sealed thresholds must be >= 0")
        if self.min_market_seal_rate is not None and not (
            math.isfinite(self.min_market_seal_rate) and 0.0 <= self.min_market_seal_rate <= 1.0
        ):
            raise ValueError("min_market_seal_rate must be in [0, 1]")
        if self.protect_buffer < 0 or self.protect_buffer > 0.10:
            raise ValueError("protect_buffer must be in [0, 0.10]")
        if self.earliest_decision < MORNING_START_VISIBLE:
            raise ValueError("earliest_decision must be >= 09:31")
        if self.earliest_decision > self.latest_decision:
            raise ValueError("earliest_decision must be <= latest_decision")


@dataclass(frozen=True)
class IntradaySignalEvent:
    """Canonical 1-minute causal market event shared by offline 1m and board 15s->1m adapters."""

    symbol: str
    ts: datetime
    visible_at: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    bar_amount: float
    cum_amount: float
    day_open: float
    pre_close: float
    limit_up: float
    limit_pct: float
    ref_daily_amount: float
    sector_sealed_count: int = 0
    market_sealed_count: int = 0
    market_seal_rate: float | None = None


@dataclass(frozen=True)
class IntradaySignalState:
    """Pure immutable state carried across sequential 1-minute bars for one symbol-day."""

    bar_index: int = 0
    seen_limit_touch: bool = False
    first_touch_bar_index: int | None = None
    seen_divergence: bool = False
    divergence_bar_index: int | None = None
    triggered: bool = False
    last_visible_at: datetime | None = None


@dataclass(frozen=True)
class IntradayTriggerDecision:
    """Causal trigger output emitted at ``decision_at = event.visible_at``."""

    symbol: str
    mode: SignalMode
    decision_at: datetime
    signal_bar_ts: datetime
    signal_close: float
    protect_price: float
    bar_vol_ratio: float
    cum_turnover_ratio: float
    sector_sealed_count: int
    market_seal_rate: float | None
    reason: str


def _event_is_valid(event: IntradaySignalEvent) -> bool:
    if event.visible_at < event.ts:
        raise ValueError(
            f"non-causal intraday event for {event.symbol}: visible_at {event.visible_at} < ts {event.ts}"
        )
    for val in (
        event.open,
        event.high,
        event.low,
        event.close,
        event.volume,
        event.bar_amount,
        event.cum_amount,
        event.day_open,
        event.pre_close,
        event.limit_up,
        event.limit_pct,
        event.ref_daily_amount,
    ):
        if not math.isfinite(val):
            return False
    if (
        event.open <= 0
        or event.high <= 0
        or event.low <= 0
        or event.close <= 0
        or event.day_open <= 0
        or event.pre_close <= 0
        or event.limit_up <= 0
        or event.limit_pct <= 0
        or event.volume < 0
        or event.bar_amount < 0
        or event.cum_amount < 0
        or event.ref_daily_amount < 0
    ):
        return False
    return True


def _passes_context_gates(
    event: IntradaySignalEvent,
    *,
    min_sector_sealed: int,
    min_market_seal_rate: float | None,
) -> bool:
    if event.sector_sealed_count < min_sector_sealed:
        return False
    if min_market_seal_rate is not None:
        if event.market_seal_rate is None or not math.isfinite(event.market_seal_rate):
            return False
        if event.market_seal_rate < min_market_seal_rate:
            return False
    return True


def step_intraday_signal_state(
    state: IntradaySignalState,
    event: IntradaySignalEvent,
    config: IntradaySignalConfig,
) -> tuple[IntradaySignalState, IntradayTriggerDecision | None]:
    """Advance ``state`` by one causal 1-minute event and emit at most one trigger per day."""
    if not _event_is_valid(event):
        return state, None
    if state.triggered:
        return state, None
    vis_time = event.visible_at.time()
    # Reject pre-open, lunch break (11:30 < t <= 13:00), and post-close bars BEFORE state advancement.
    if (
        vis_time < MORNING_START_VISIBLE
        or (time(11, 30) < vis_time < AFTERNOON_FIRST_DECISION)
        or vis_time > time(15, 0)
    ):
        return state, None
    # Enforce strict monotonic same-day progression (reject duplicate/out-of-order/cross-day bars).
    if state.last_visible_at is not None and (
        event.visible_at <= state.last_visible_at
        or event.visible_at.date() != state.last_visible_at.date()
    ):
        return state, None

    bar_idx = state.bar_index + 1
    seen_touch = state.seen_limit_touch
    first_touch_idx = state.first_touch_bar_index
    seen_div = state.seen_divergence
    div_idx = state.divergence_bar_index

    div_threshold = event.limit_up - config.divergence_min_drop * event.pre_close
    touched_now = event.high >= event.limit_up - SEALED_TOLERANCE

    # Strict cross-bar state advancement (Audit High-2):
    # On the first bar that touches limit_up, NEVER use ``low`` to confirm divergence because
    # a straight-line rally from open to limit_up has low << limit_up before the touch.
    # Only ``close <= div_threshold`` is strictly after ``high`` within that bar.
    if not seen_touch:
        if touched_now:
            seen_touch = True
            first_touch_idx = bar_idx
            if event.close <= div_threshold:
                seen_div = True
                div_idx = bar_idx
    elif not seen_div:
        if event.low <= div_threshold or event.close <= div_threshold:
            seen_div = True
            div_idx = bar_idx

    avg_min_amt = event.ref_daily_amount / 240.0 if event.ref_daily_amount > 0 else 0.0
    bar_vol_ratio = (event.bar_amount / avg_min_amt) if avg_min_amt > 0 else 0.0
    cum_turnover_ratio = (
        (event.cum_amount / event.ref_daily_amount) if event.ref_daily_amount > 0 else 0.0
    )

    next_state = IntradaySignalState(
        bar_index=bar_idx,
        seen_limit_touch=seen_touch,
        first_touch_bar_index=first_touch_idx,
        seen_divergence=seen_div,
        divergence_bar_index=div_idx,
        triggered=False,
        last_visible_at=event.visible_at,
    )

    if config.mode == "continuation_broken_reseal":
        if not is_valid_decision_time(
            vis_time, earliest=config.earliest_decision, latest=config.latest_decision
        ):
            return next_state, None
        # Must trigger strictly on a subsequent bar after divergence confirmation.
        if not seen_div or div_idx is None or bar_idx <= div_idx:
            return next_state, None
        if cum_turnover_ratio < config.reseal_min_cum_turnover_ratio:
            return next_state, None
        if bar_vol_ratio < config.reseal_min_vol_ratio:
            return next_state, None
        if not in_half_open_limit_frac(
            event.close,
            event.pre_close,
            event.limit_pct,
            config.reseal_min_limit_frac,
            config.reseal_max_limit_frac,
        ):
            return next_state, None
        if not _passes_context_gates(
            event,
            min_sector_sealed=config.min_sector_sealed,
            min_market_seal_rate=config.min_market_seal_rate,
        ):
            return next_state, None
        protect = min(
            _to_cents(event.close * (1.0 + config.protect_buffer)),
            _to_cents(event.limit_up),
        )
        return (
            IntradaySignalState(
                bar_index=bar_idx,
                seen_limit_touch=seen_touch,
                first_touch_bar_index=first_touch_idx,
                seen_divergence=seen_div,
                divergence_bar_index=div_idx,
                triggered=True,
            ),
            IntradayTriggerDecision(
                symbol=event.symbol,
                mode=config.mode,
                decision_at=event.visible_at,
                signal_bar_ts=event.ts,
                signal_close=event.close,
                protect_price=protect,
                bar_vol_ratio=round(bar_vol_ratio, 4),
                cum_turnover_ratio=round(cum_turnover_ratio, 4),
                sector_sealed_count=event.sector_sealed_count,
                market_seal_rate=event.market_seal_rate,
                reason="broken_board_reseal_triggered",
            ),
        )

    if config.mode == "continuation_weak_to_strong":
        latest = min(config.latest_decision, config.w2s_latest_decision)
        if not is_valid_decision_time(vis_time, earliest=config.earliest_decision, latest=latest):
            return next_state, None
        d_open_gap = (Decimal(str(event.day_open)) - Decimal(str(event.pre_close))) / Decimal(
            str(event.pre_close)
        )
        if d_open_gap < Decimal(str(config.w2s_gap_min)):
            return next_state, None
        if not in_half_open_limit_frac(
            event.day_open,
            event.pre_close,
            event.limit_pct,
            -1.0,
            config.w2s_gap_max_limit_frac,
        ):
            return next_state, None
        if event.close <= event.open:
            return next_state, None
        if bar_vol_ratio < config.w2s_min_vol_ratio:
            return next_state, None
        if not in_half_open_limit_frac(
            event.close,
            event.pre_close,
            event.limit_pct,
            config.w2s_min_limit_frac,
            config.w2s_max_limit_frac,
        ):
            return next_state, None
        if not _passes_context_gates(
            event,
            min_sector_sealed=config.min_sector_sealed,
            min_market_seal_rate=config.min_market_seal_rate,
        ):
            return next_state, None
        protect = min(
            _to_cents(event.close * (1.0 + config.protect_buffer)),
            _to_cents(event.limit_up),
        )
        return (
            IntradaySignalState(
                bar_index=bar_idx,
                seen_limit_touch=seen_touch,
                first_touch_bar_index=first_touch_idx,
                seen_divergence=seen_div,
                divergence_bar_index=div_idx,
                triggered=True,
            ),
            IntradayTriggerDecision(
                symbol=event.symbol,
                mode=config.mode,
                decision_at=event.visible_at,
                signal_bar_ts=event.ts,
                signal_close=event.close,
                protect_price=protect,
                bar_vol_ratio=round(bar_vol_ratio, 4),
                cum_turnover_ratio=round(cum_turnover_ratio, 4),
                sector_sealed_count=event.sector_sealed_count,
                market_seal_rate=event.market_seal_rate,
                reason="weak_to_strong_reclaim_triggered",
            ),
        )

    # Track B: first_board_resonance_ignition
    latest = min(config.latest_decision, config.fb_latest_decision)
    if not is_valid_decision_time(vis_time, earliest=config.earliest_decision, latest=latest):
        return next_state, None
    req_sector = max(config.fb_min_sector_sealed, config.min_sector_sealed)
    if not _passes_context_gates(
        event,
        min_sector_sealed=req_sector,
        min_market_seal_rate=config.min_market_seal_rate,
    ):
        return next_state, None
    if event.close <= event.open:
        return next_state, None
    if bar_vol_ratio < config.fb_min_vol_ratio:
        return next_state, None
    if not in_half_open_limit_frac(
        event.close,
        event.pre_close,
        event.limit_pct,
        config.fb_min_limit_frac,
        config.fb_max_limit_frac,
    ):
        return next_state, None
    protect = min(
        _to_cents(event.close * (1.0 + config.protect_buffer)),
        _to_cents(event.limit_up),
    )
    return (
        IntradaySignalState(
            bar_index=bar_idx,
            seen_limit_touch=seen_touch,
            first_touch_bar_index=first_touch_idx,
            seen_divergence=seen_div,
            divergence_bar_index=div_idx,
            triggered=True,
        ),
        IntradayTriggerDecision(
            symbol=event.symbol,
            mode=config.mode,
            decision_at=event.visible_at,
            signal_bar_ts=event.ts,
            signal_close=event.close,
            protect_price=protect,
            bar_vol_ratio=round(bar_vol_ratio, 4),
            cum_turnover_ratio=round(cum_turnover_ratio, 4),
            sector_sealed_count=event.sector_sealed_count,
            market_seal_rate=event.market_seal_rate,
            reason="first_board_resonance_ignition_triggered",
        ),
    )
