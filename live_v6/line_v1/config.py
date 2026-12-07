"""LINE settings and policy copies. No implicit positive-risk trading profile."""
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation

SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "ADAUSDT")
SOURCE = "contract-klines:v1:8720aed35d7a1a28:3c1b2ff21a9fd802"
ZERO = Decimal(0)


@dataclass(frozen=True)
class Policy:
    risk: Decimal = ZERO
    entry: str = ""
    exit: str = ""
    score: int = 0
    reward: Decimal = ZERO
    margin: Decimal = ZERO
    cap: Decimal = ZERO
    age_ms: int = 0
    ack_ms: int = 0

    def record(self):
        return {k: str(v) if isinstance(v, Decimal) else v for k, v in asdict(self).items()}

    @classmethod
    def read(cls, env, *, simulated=False, mainnet=False):
        def get(key):
            return env.get("LIVE_V6_LINE_" + key, "")
        def number(key, default=None):
            try:
                value = Decimal(get(key) or default or "")
            except (ValueError, InvalidOperation) as exc:
                raise ValueError(f"invalid LINE {key}") from exc
            if not value.is_finite() or value < 0:
                raise ValueError(f"invalid LINE {key}")
            return value
        def positive_int(key):
            raw = get(key)
            if not raw.isascii() or not raw.isdigit() or int(raw) == 0:
                raise ValueError(f"invalid LINE {key}")
            return int(raw)
        risk = number("RISK_PCT", "0")
        if not risk:
            return cls()
        entry, exit_mode = get("ENTRY_MODE"), get("EXIT_MODE")
        score = positive_int("SCORE_MIN")
        reward, margin = number("R_MIN"), number("SL_ATR_MULT")
        cap = number("MAX_OPEN_RISK_PCT")
        if (entry not in ("L", "T") or exit_mode not in ("E1", "E2") or score not in (4, 8)
                or reward not in (Decimal("1.5"), 2) or margin not in (Decimal(".25"), Decimal(".5"))
                or cap < risk):
            raise ValueError("invalid LINE profile")
        if exit_mode == "E2" and not simulated:
            raise ValueError("LINE E2 requires verified atomic partial-TP amendment")
        policy = cls(risk, entry, exit_mode, score, reward, margin, cap,
                     positive_int("MAX_TICK_AGE_MS") if entry == "T" else 0, positive_int("PROTECT_ACK_MS"))
        if mainnet and policy not in APPROVED_MAINNET_PROFILES:
            raise ValueError("unapproved LINE mainnet profile")
        return policy


# An operator-reviewed release can register its complete policy, including measured timing limits.
APPROVED_MAINNET_PROFILES: tuple[Policy, ...] = ()


def configure(engine, env):
    from ..exchange import MAINNET_URL
    saved = engine.st.get("line_v1") or {}
    outstanding = isinstance(saved, dict) and bool(saved.get("trades"))
    config_error = None
    try:
        policy = Policy.read(env, mainnet=getattr(engine.ex, "base_url", None) == MAINNET_URL)
    except ValueError as error:
        if not outstanding and not (engine.st["pos"] or engine.st["intents"]):
            raise
        config_error = str(error)
        policy = Policy()
    if not engine.bundle:
        policy = Policy()
    if not policy.risk and not outstanding:
        return None
    from .runtime import LineRuntime
    line = LineRuntime(engine, policy)
    line.config_error = config_error
    if policy.entry == "T" and not line.frozen and not line.protection_only:
        engine.strategy.wants_trades = True
    inner = getattr(engine.ex, "inner", engine.ex)
    if hasattr(inner, "on_rate_limit"):
        from .dispatch import RateNotice
        inner.on_rate_limit = lambda status, seconds: line.io.queue.put(RateNotice(status, seconds))
    return line
