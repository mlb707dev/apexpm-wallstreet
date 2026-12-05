"""Risk profiles: named multipliers the owner can switch at runtime.

Stored in the journal's state table (key 'risk_profile') and journaled as a
governance event. The loop applies them on every scan. Hard ceilings in config
still apply: a profile can only scale within them, never above them.
"""
from __future__ import annotations

from typing import Dict

PROFILES: Dict[str, Dict[str, float]] = {
    # risk_mult: risk per trade; trades_mult: max trades/day; kelly_mult: kelly fraction;
    # confluence_step: extra size per confluence point above 1 (capped by confluence_max)
    "conservative": {"risk_mult": 0.5, "trades_mult": 0.5, "kelly_mult": 0.5, "confluence_step": 0.0, "confluence_max": 1.0,
                     "blurb": "Half size, half the trades, no confluence boost. Tighten here in one tap."},
    "standard":     {"risk_mult": 1.0, "trades_mult": 1.0, "kelly_mult": 1.0, "confluence_step": 0.25, "confluence_max": 1.5,
                     "blurb": "The configured defaults. Stacked signals earn up to 1.5x size."},
    "growth":       {"risk_mult": 1.5, "trades_mult": 2.0, "kelly_mult": 1.25, "confluence_step": 0.5, "confluence_max": 2.0,
                     "blurb": "Loose: more size, more trades, stacked signals earn up to 2x. For fast growth; the hard ceilings still apply."},
    # Aggressive: a small-account profile. Risk per trade is an absolute share of equity (risk_abs) instead of a
    # multiplier; in-trade stops still cap the loss per trade. Example values: tune them for your own account.
    "aggressive":   {"risk_mult": 1.0, "risk_abs": 0.10, "trades_mult": 1.0, "kelly_mult": 1.0, "confluence_step": 0.0, "confluence_max": 1.0,
                     "blurb": "A fixed share of equity per qualifying trade, for small accounts. The hard backstop and the in-trade stops remain."},
}
DEFAULT = "auto"       # choose by equity band
CEILINGS = {"risk_mult": 2.0, "trades_mult": 2.5, "kelly_mult": 1.5, "risk_abs": 0.25}
# Equity bands for the automatic profile (upper bound exclusive). Safeguards tighten as the account grows.
# The thresholds and rules below are illustrative defaults for the framework, not a recommendation.
BANDS = [(25000.0, "growth"), (float("inf"), "standard")]
# Per-band overrides applied on top of the profile:
#   daily_loss_pct               daily loss cap, fraction of session-start equity (0 = off)
#   max_positions, max_trades_per_day   caps, never quotas: the bot only takes what qualifies
#   risk_abs                     max share of equity in one trade (in-trade stops still cap the loss)
#   kill_dd_pct                  intraday halt on total-equity drawdown from the session start; KILL_DD_HARD_PCT
#                                in config is the backstop that never turns off
#   profit_protect_trigger_pct   day gain (share of session-start equity) that switches on profit protection
#                                (smaller size, a conviction floor, a halt if the day gives back to the floor)
BAND_RULES = [
    (25000.0,       {"daily_loss_pct": 0.10, "max_positions": 5, "max_trades_per_day": 10, "risk_abs": 0.10, "kill_dd_pct": 0.10, "profit_protect_trigger_pct": 0.05}),
    (float("inf"),  {"daily_loss_pct": 0.05, "max_positions": 3, "max_trades_per_day": 10, "risk_abs": 0.05, "kill_dd_pct": 0.05, "profit_protect_trigger_pct": 0.02}),
]
# Trades per day is a cap, never a quota: the bot never forces a trade to fill it. A position is one
# symbol/contract; adding to it still counts as one. The exception is a one-tap
# switch on the dashboard that lifts the cap to MAX_POSITIONS_HARD for the day.
MAX_POSITIONS_HARD = 5


def positions_exception(journal) -> bool:
    """True when the owner lifted the cap to the hard ceiling for today (ET date stored with it)."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    v = journal.get_state("positions_exception", "") or ""
    return v == datetime.now(ZoneInfo("America/New_York")).date().isoformat()


def set_positions_exception(journal, on: bool, note: str = "") -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    journal.set_state("positions_exception", datetime.now(ZoneInfo("America/New_York")).date().isoformat() if on else "")
    with journal.tx() as c:
        c.execute("INSERT INTO strategy_events (ts, name, event, detail) VALUES (datetime('now'), 'portfolio', ?, ?)",
                  ("positions_exception_on" if on else "positions_exception_off", note))


def band_rules(equity: float) -> dict:
    for upper, rules in BAND_RULES:
        if equity < upper:
            return rules
    return BAND_RULES[-1][1]


def band_profile(equity: float) -> str:
    for upper, name in BANDS:
        if equity < upper:
            return name
    return "standard"


def entries_paused(journal) -> bool:
    return (journal.get_state("entries_paused", "0") or "0") == "1"


def set_entries_paused(journal, paused: bool, note: str = "") -> None:
    journal.set_state("entries_paused", "1" if paused else "0")
    with journal.tx() as c:
        c.execute("INSERT INTO strategy_events (ts, name, event, detail) VALUES (datetime('now'), 'portfolio', ?, ?)",
                  ("entries_paused" if paused else "entries_resumed", note))


def get_profile(journal, equity: float = None) -> str:
    """Manual override if set; otherwise the equity band ('auto')."""
    name = journal.get_state("risk_profile", DEFAULT) or DEFAULT
    if name in PROFILES:
        return name
    return band_profile(equity if equity is not None else 0.0)


def set_profile(journal, name: str, note: str = "") -> str:
    if name not in PROFILES and name != "auto":
        raise ValueError(f"unknown profile {name}")
    journal.set_state("risk_profile", name)
    with journal.tx() as c:
        c.execute("INSERT INTO strategy_events (ts, name, event, detail) VALUES (datetime('now'), 'portfolio', ?, ?)",
                  (f"risk_profile:{name}", note))
    return name


class EffectiveConfig:
    """cfg view with the active profile's multipliers applied within ceilings."""

    def __init__(self, cfg, profile: str, event_size_mult: float = 1.0, equity: float = None,
                 positions_exception_on: bool = False):
        self._cfg = cfg
        p = PROFILES.get(profile, PROFILES["standard"])
        rules = band_rules(equity) if equity is not None else None
        if rules and rules.get("risk_abs"):          # equity band sets an absolute share (small-account phase)
            self.max_pos_pct = min(rules["risk_abs"] * event_size_mult, CEILINGS["risk_abs"])
        elif p.get("risk_abs"):                       # aggressive profile chosen by hand, band unknown
            self.max_pos_pct = min(p["risk_abs"] * event_size_mult, CEILINGS["risk_abs"])
        else:
            self.max_pos_pct = min(cfg.max_pos_pct * p["risk_mult"] * event_size_mult, cfg.max_pos_pct * CEILINGS["risk_mult"], 0.2)
        self.max_trades_per_day = max(1, int(round(cfg.max_trades_per_day * p["trades_mult"])))
        self.kelly_fraction = min(cfg.kelly_fraction * p["kelly_mult"], 1.0)
        self.profile = profile
        self.event_size_mult = event_size_mult
        self._p = p
        self.max_positions = cfg.max_positions
        self.max_daily_loss_pct = cfg.max_daily_loss_pct
        self.kill_dd_pct = cfg.kill_dd_pct
        self.profit_protect_trigger_pct = cfg.profit_protect_trigger_pct
        if rules:
            self.max_positions = rules["max_positions"]
            self.max_trades_per_day = rules["max_trades_per_day"]
            self.max_daily_loss_pct = rules["daily_loss_pct"]
            self.kill_dd_pct = rules.get("kill_dd_pct", cfg.kill_dd_pct)
            self.profit_protect_trigger_pct = rules.get("profit_protect_trigger_pct", cfg.profit_protect_trigger_pct)
        # the hard backstop never turns off: a band with kill 0 still halts at KILL_DD_HARD_PCT
        if self.kill_dd_pct <= 0 or self.kill_dd_pct > cfg.kill_dd_hard_pct:
            self.kill_dd_pct = cfg.kill_dd_hard_pct
        if positions_exception_on:
            self.max_positions = max(self.max_positions, MAX_POSITIONS_HARD)

    def confluence_mult(self, score: int) -> float:
        """Size multiplier for a signal's confluence score (1 = base)."""
        return min(1.0 + self._p["confluence_step"] * max(0, int(score) - 1), self._p["confluence_max"])

    def __getattr__(self, k):
        return getattr(self._cfg, k)
