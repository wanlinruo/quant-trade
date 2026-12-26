"""KPL main-theme resonance + second-level auction microstructure shadow & live bridge."""

from __future__ import annotations

from qsys.research.kpl_auction_shadow.io_guard import (
    PremarketChainError,
    ShadowPathError,
    append_premarket_chain,
    atomic_write_json,
    compute_payload_sha256,
    ensure_safe_dir,
    read_json_safe,
    verify_premarket_chain,
)
from qsys.research.kpl_auction_shadow.rules import (
    AuctionCandidateInput,
    ExitDecision,
    FunnelResult,
    SentimentDecision,
    ThemeScore,
    classify_sentiment,
    evaluate_auction_funnel,
    evaluate_exit_e3,
    is_valid_limit_price,
    rank_top_themes,
)

__all__ = [
    "AuctionCandidateInput",
    "ExitDecision",
    "FunnelResult",
    "PremarketChainError",
    "SentimentDecision",
    "ShadowPathError",
    "ThemeScore",
    "append_premarket_chain",
    "atomic_write_json",
    "classify_sentiment",
    "compute_payload_sha256",
    "ensure_safe_dir",
    "evaluate_auction_funnel",
    "evaluate_exit_e3",
    "is_valid_limit_price",
    "rank_top_themes",
    "read_json_safe",
    "verify_premarket_chain",
]
