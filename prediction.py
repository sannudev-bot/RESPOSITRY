"""Zero-lag quantitative time-series & micro-tick prediction engine (Testing & Analysis only)."""
from collections import deque
from datetime import datetime
import math
import threading
import time

import config
import db

_tick_lock = threading.RLock()
_ticks: deque[tuple[float, float, float]] = deque(maxlen=400)


def record_tick(ts: float, bid: float, ask: float) -> None:
    """Append a live quote sample into the rolling micro-tick buffer."""
    if bid <= 0:
        return
    with _tick_lock:
        if _ticks and abs(_ticks[-1][0] - ts) < 0.2 and _ticks[-1][1] == bid and _ticks[-1][2] == ask:
            return
        _ticks.append((float(ts), float(bid), float(ask)))


def get_tick_micro_stats(now_ts: float | None = None) -> dict:
    """Compute tick velocity (pts/sec), acceleration, and up/down imbalance over 15s & 60s."""
    now = float(now_ts if now_ts is not None else time.time())
    with _tick_lock:
        pts_all = list(_ticks)

    def _window(sec: float) -> list[tuple[float, float, float]]:
        cutoff = now - sec
        return [p for p in pts_all if p[0] >= cutoff]

    w15 = _window(15.0)
    w60 = _window(60.0)

    def _stats(w: list[tuple[float, float, float]]) -> tuple[float, int, int, float]:
        if len(w) < 2:
            return 0.0, 0, 0, 50.0
        span = max(1.0, w[-1][0] - w[0][0])
        vel = (w[-1][1] - w[0][1]) / span
        ups = sum(1 for i in range(1, len(w)) if w[i][1] > w[i - 1][1])
        dns = sum(1 for i in range(1, len(w)) if w[i][1] < w[i - 1][1])
        moves = ups + dns
        up_ratio = (ups / moves) * 100.0 if moves > 0 else 50.0
        return vel, ups, dns, up_ratio

    v15, u15, d15, ur15 = _stats(w15)
    v60, u60, d60, ur60 = _stats(w60)
    return {
        "ticks_60s": len(w60),
        "ticks_15s": len(w15),
        "vel_15s": round(v15, 4),
        "vel_60s": round(v60, 4),
        "accel": round(v15 - v60, 4),
        "up_15s": u15,
        "down_15s": d15,
        "up_ratio_15s": round(ur15, 1),
        "up_60s": u60,
        "down_60s": d60,
        "up_ratio_60s": round(ur60, 1),
    }


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _solve_linear(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Solve Ax = b via Gaussian elimination with partial pivoting."""
    n = len(b)
    mat = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(mat[r][col]))
        if abs(mat[piv][col]) < 1e-12:
            return None
        mat[col], mat[piv] = mat[piv], mat[col]
        div = mat[col][col]
        for j in range(col, n + 1):
            mat[col][j] /= div
        for r in range(n):
            if r == col:
                continue
            factor = mat[r][col]
            if factor != 0.0:
                for j in range(col, n + 1):
                    mat[r][j] -= factor * mat[col][j]
    return [mat[i][n] for i in range(n)]


def _ar3_ols_forecast(log_rets: list[float]) -> tuple[float, float, float]:
    """Fit AR(3) with Ridge stabilization; return (next_ret, r2, residual_std)."""
    if len(log_rets) < 20:
        return 0.0, 0.0, 1e-4
    ys = log_rets[-120:]
    rows, target = [], []
    for i in range(3, len(ys)):
        rows.append([1.0, ys[i - 1], ys[i - 2], ys[i - 3]])
        target.append(ys[i])
    k = 4
    xtx = [[0.0] * k for _ in range(k)]
    xty = [0.0] * k
    for x, y in zip(rows, target):
        for i in range(k):
            xty[i] += x[i] * y
            for j in range(k):
                xtx[i][j] += x[i] * x[j]
    for i in range(k):
        xtx[i][i] += 1e-6  # Ridge regularization prevents singular flat-bar matrices
    beta = _solve_linear(xtx, xty)
    if not beta:
        return 0.0, 0.0, 1e-4

    mean_y = sum(target) / len(target)
    preds = [sum(beta[j] * x[j] for j in range(k)) for x in rows]
    ss_res = sum((y - p) ** 2 for y, p in zip(target, preds))
    ss_tot = sum((y - mean_y) ** 2 for y in target)
    r2 = max(0.0, 1.0 - (ss_res / ss_tot)) if ss_tot > 1e-16 else 0.0
    res_std = math.sqrt(ss_res / max(1, len(target) - k))
    next_ret = beta[0] + beta[1] * ys[-1] + beta[2] * ys[-2] + beta[3] * ys[-3]
    # Bound extreme extrapolation to +/- 3 residual stds
    cap = max(3.0 * res_std, 1e-4)
    next_ret = max(-cap, min(cap, next_ret))
    return next_ret, r2, max(res_std, 1e-6)


def _damped_holt_slope(prices: list[float], alpha: float = 0.35, beta: float = 0.15, phi: float = 0.85) -> float:
    """Estimate damped Holt-Winters 1-bar drift in price units."""
    if len(prices) < 5:
        return 0.0
    level = prices[0]
    trend = prices[1] - prices[0]
    for p in prices[1:]:
        prev_l = level
        level = alpha * p + (1.0 - alpha) * (prev_l + phi * trend)
        trend = beta * (level - prev_l) + (1.0 - beta) * (phi * trend)
    return phi * trend


def _wls_trend_tstat(prices: list[float], window: int = 20) -> tuple[float, float]:
    """Compute weighted linear slope (pts/bar) and Student-t statistic over recent bars."""
    ys = prices[-window:]
    n = len(ys)
    if n < 6:
        return 0.0, 0.0
    ws = [i + 1.0 for i in range(n)]
    w_sum = sum(ws)
    x_bar = sum(ws[i] * i for i in range(n)) / w_sum
    y_bar = sum(ws[i] * ys[i] for i in range(n)) / w_sum
    sxx = sum(ws[i] * ((i - x_bar) ** 2) for i in range(n))
    if sxx <= 1e-12:
        return 0.0, 0.0
    sxy = sum(ws[i] * (i - x_bar) * (ys[i] - y_bar) for i in range(n))
    slope = sxy / sxx
    intercept = y_bar - slope * x_bar
    rss = sum(ws[i] * ((ys[i] - (intercept + slope * i)) ** 2) for i in range(n))
    se_slope = math.sqrt((rss / max(1, n - 2)) / sxx)
    t_stat = slope / se_slope if se_slope > 1e-12 else 0.0
    return slope, t_stat


def _ewma_vol(log_rets: list[float], lam: float = 0.94) -> float:
    """RiskMetrics EWMA per-bar return standard deviation."""
    if len(log_rets) < 3:
        return 1e-4
    var = sum(r * r for r in log_rets[: min(10, len(log_rets))]) / min(10, len(log_rets))
    for r in log_rets:
        var = lam * var + (1.0 - lam) * (r * r)
    return max(math.sqrt(var), 1e-6)


def _ou_zscore(prices: list[float], window: int = 20) -> tuple[float, float]:
    """Ornstein-Uhlenbeck equilibrium Z-score & 1-bar pullback estimate."""
    ys = prices[-window:]
    if len(ys) < 6:
        return 0.0, 0.0
    mu = sum(ys) / len(ys)
    var = sum((p - mu) ** 2 for p in ys) / max(1, len(ys) - 1)
    sd = math.sqrt(var)
    if sd <= 1e-9:
        return 0.0, 0.0
    z = (ys[-1] - mu) / sd
    # Mild reversion only when stretched beyond 1.2 sigma
    pullback = -0.18 * (ys[-1] - mu) if abs(z) > 1.2 else 0.0
    return z, pullback


def _variance_ratio(log_rets: list[float], q: int = 4) -> float:
    """Lo-MacKinlay Variance Ratio VR(q) on log-returns (>1 trending, <1 mean-reverting)."""
    if len(log_rets) < q * 6:
        return 1.0
    rs = log_rets[-100:]
    m1 = sum(rs) / len(rs)
    v1 = sum((r - m1) ** 2 for r in rs) / max(1, len(rs) - 1)
    if v1 <= 1e-16:
        return 1.0
    q_rets = [sum(rs[i : i + q]) for i in range(len(rs) - q + 1)]
    mq = sum(q_rets) / len(q_rets)
    vq = sum((r - mq) ** 2 for r in q_rets) / max(1, len(q_rets) - 1)
    return max(0.2, min(3.0, vq / (q * v1)))


def evaluate_prediction(candles: list[dict], bid: float = 0.0, tf: str = "M5") -> dict:
    """Run deep quantitative forecast on candles + live tick stream and update accuracy log."""
    tf_up = (tf or "M5").upper()
    tf_minutes = config.TIMEFRAMES.get(tf_up, ({"5"}, 5))[1]
    now = time.time()
    tick_stats = get_tick_micro_stats(now)

    if len(candles) < 25:
        acc_stats = db.get_prediction_stats()
        return {
            "ready": False,
            "tf": tf_up,
            "summary": f"Waiting for 25+ {tf_up} bars ({len(candles)})",
            "tick": tick_stats,
            "accuracy": acc_stats,
        }

    closes = [float(c["c"]) for c in candles]
    live_px = float(bid) if bid and bid > 0 else closes[-1]
    series = closes[:-1] + [live_px]
    log_rets = [
        math.log(series[i] / series[i - 1])
        for i in range(1, len(series))
        if series[i] > 0 and series[i - 1] > 0
    ]

    ar_ret, r2, _ = _ar3_ols_forecast(log_rets)
    holt_pts = _damped_holt_slope(series)
    wls_pts, t_stat = _wls_trend_tstat(series, 20)
    sigma_bar = _ewma_vol(log_rets)
    sigma_pts = max(live_px * sigma_bar, 0.05)
    z_score, ou_pull_pts = _ou_zscore(series, 20)
    vr = _variance_ratio(log_rets, 4)

    # Combine econometric 1-bar drifts (regime-aware: don't let OU fight a statistically significant VR trend)
    ar_pts = live_px * ar_ret
    ou_weight = 0.02 if (vr > 1.12 and abs(t_stat) >= 1.8) else 0.15
    wls_weight = 0.35 if (vr > 1.12 and abs(t_stat) >= 1.8) else 0.25
    ar_weight = 0.33 if (vr > 1.12 and abs(t_stat) >= 1.8) else 0.30
    holt_weight = 1.0 - (ar_weight + wls_weight + ou_weight)
    base_bar_drift = ar_weight * ar_pts + holt_weight * holt_pts + wls_weight * wls_pts + ou_weight * ou_pull_pts

    # Scale per-bar drift & volatility to exact 1m (60s) and 5m (300s) test horizons
    def _build_horizon(horizon_sec: int) -> dict:
        bar_sec = max(60.0, tf_minutes * 60.0)
        frac_bars = horizon_sec / bar_sec
        scale_vol = sigma_pts * math.sqrt(frac_bars)

        # Blend live micro-tick impulse smoothly without letting 15s noise overwhelm trend models
        tick_weight = 0.30 if horizon_sec <= 60 else 0.12
        raw_tick_proj = tick_stats["vel_15s"] * min(float(horizon_sec), 20.0) * tick_weight
        tick_cap = 0.55 * scale_vol
        tick_proj = max(-tick_cap, min(tick_cap, raw_tick_proj))
        pred_pts = base_bar_drift * frac_bars + tick_proj
        pred_pts = max(-2.5 * scale_vol, min(2.5 * scale_vol, pred_pts))

        pred_pct = (pred_pts / live_px) * 100.0 if live_px > 0 else 0.0
        z_sig = pred_pts / max(scale_vol, 0.05)
        prob_up = max(5.0, min(95.0, _norm_cdf(z_sig) * 100.0))
        prob_down = 100.0 - prob_up

        direction = "UP" if prob_up >= 52.0 else ("DOWN" if prob_down >= 52.0 else "FLAT")
        band = 1.96 * scale_vol
        return {
            "horizon_sec": horizon_sec,
            "dir": direction,
            "pred_pts": round(pred_pts, 2),
            "pred_pct": round(pred_pct, 4),
            "prob_up": round(prob_up, 1),
            "prob_down": round(prob_down, 1),
            "low_px": round(live_px + pred_pts - band, 1),
            "high_px": round(live_px + pred_pts + band, 1),
            "sigma_pts": round(scale_vol, 2),
        }

    h60 = _build_horizon(60)
    h300 = _build_horizon(300)

    if sigma_bar > 0.0025:
        regime = "HIGH_VOLATILITY"
    elif vr > 1.12 and t_stat >= 1.4:
        regime = "TRENDING_UP"
    elif vr > 1.12 and t_stat <= -1.4:
        regime = "TRENDING_DOWN"
    elif vr < 0.88 and abs(z_score) >= 1.2:
        regime = "MEAN_REVERTING"
    else:
        regime = "RANDOM_WALK"

    # Log & resolve live accuracy checkpoints only while feed is actively ticking
    feed_active = (now - float(candles[-1]["t"])) <= max(900.0, tf_minutes * 120.0) or tick_stats["ticks_60s"] >= 2
    if bid and bid > 0 and feed_active:
        db.resolve_due_predictions(live_px, now_ts=now)
        for hz in (h60, h300):
            hz_dir = hz["dir"] if hz["dir"] in ("UP", "DOWN") else ("UP" if hz["prob_up"] >= 50.0 else "DOWN")
            db.maybe_log_prediction(
                horizon_sec=hz["horizon_sec"],
                tf=tf_up,
                entry_px=live_px,
                pred_dir=hz_dir,
                pred_pct=hz["pred_pct"],
                pred_pts=hz["pred_pts"],
                prob_up=hz["prob_up"],
                regime=regime,
                now_ts=now,
            )

    acc_stats = db.get_prediction_stats()
    return {
        "ready": True,
        "tf": tf_up,
        "live_px": round(live_px, 1),
        "regime": regime,
        "metrics": {
            "ar3_r2": round(r2, 3),
            "t_stat": round(t_stat, 2),
            "z_score": round(z_score, 2),
            "variance_ratio": round(vr, 2),
            "ewma_vol_pct": round(sigma_bar * 100.0, 4),
            "ewma_vol_pts": round(sigma_pts, 2),
        },
        "h60": h60,
        "h300": h300,
        "tick": tick_stats,
        "accuracy": acc_stats,
        "updated_ist": datetime.now(config.IST).strftime("%H:%M:%S IST"),
    }
