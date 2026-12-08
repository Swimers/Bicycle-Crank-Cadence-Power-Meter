"""Strain-gauge crank power meter calibration algorithms and exporters.

Pure Python standard library implementation (no numpy/scipy required).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import math
import statistics
import struct
import zlib
from typing import Dict, List, Optional, Sequence, Tuple

from protocol import (
    FULL_SCALE_CODE,
    code_to_fs_percent,
    code_to_mv_per_v,
    code_to_uv,
)

# Engineering acceptance targets (from BCCPM_V1.3.2 hardware/calibration spec)
TARGET_NONLINEARITY_PCT = 1.0
TARGET_HYSTERESIS_PCT = 1.0
TARGET_ZERO_RETURN_PCT = 1.0
TARGET_R_SQUARED = 0.999


@dataclass
class CalibrationSetup:
    crank_length_mm: float = 172.5
    gravity_m_s2: float = 9.80665
    crank_angle_deg: float = 0.0
    rated_torque_nm: float = 100.0
    vexc_nominal_v: float = 3.0
    bridge_type: str = "half"  # "half" (V1.3.2 2 active + R4/R16) or "full" (4 active)
    gauge_factor: float = 2.0
    crank_id: str = "BCCPM-001"
    notes: str = ""


@dataclass
class CalibrationPoint:
    point_id: int
    mass_kg: float
    direction: str  # "zero", "load", "unload", "reverse", "crosstalk"
    cycle: int
    gain: int
    sps: float
    vref_code: int
    sample_count: int
    mean_code: float
    trimmed_mean_code: float
    median_code: float
    std_code: float
    p2p_code: float
    ratio_mv_v: float
    std_mv_v: float
    torque_nm: float
    temp_c: Optional[float] = None
    drift_code: float = 0.0
    timestamp_iso: str = field(
        default_factory=lambda: datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    )


@dataclass
class ThermalPoint:
    temp_c: float
    zero_ratio_mv_v: float
    zero_code: float
    gain: int
    std_mv_v: float
    sample_count: int
    timestamp_iso: str = field(
        default_factory=lambda: datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    )


@dataclass
class ThermalFitResult:
    ref_temp_c: float
    r0_at_ref_mv_v: float
    alpha_mv_v_per_c: float
    alpha_nm_per_c: Optional[float]
    r_squared: float
    point_count: int


@dataclass
class PointResidual:
    point_id: int
    mass_kg: float
    direction: str
    cycle: int
    torque_actual_nm: float
    torque_pred_nm: float
    residual_nm: float
    residual_pct_fs: float
    ratio_mv_v: float


@dataclass
class CalibrationResult:
    # Primary ratiometric model: torque_nm = slope_nm_per_mv_v * (ratio_mv_v - zero_ratio_mv_v)
    slope_nm_per_mv_v: float
    zero_ratio_mv_v: float
    polarity: int  # +1 or -1
    # Convenience counts-domain parameters at reference gain
    ref_gain: int
    zero_code_at_ref_gain: float
    slope_nm_per_code: float
    counts_per_nm: float
    # Goodness of fit & metrology metrics
    r_squared: float
    rmse_nm: float
    nonlinearity_pct_fs: float
    hysteresis_pct_fs: Optional[float]
    repeatability_pct_fs: Optional[float]
    zero_return_pct_fs: Optional[float]
    crosstalk_max_pct: Optional[float]
    # Noise & resolution metrics
    zero_noise_rms_mv_v: Optional[float]
    zero_noise_rms_uv: Optional[float]
    torque_noise_rms_nm: Optional[float]
    power_noise_90rpm_1x_w: Optional[float]
    power_noise_90rpm_2x_w: Optional[float]
    # Mechanical & PGA headroom diagnostics
    microstrain_per_nm: float
    full_scale_torque_pos_nm: float
    full_scale_torque_neg_nm: float
    zero_offset_pct_fs: float
    recommended_gain: int
    # Acceptance check
    passed: bool
    checks: Dict[str, bool]
    warnings: List[str]
    residuals: List[PointResidual]
    method: str
    point_count: int


def compute_torque_nm(
    mass_kg: float,
    crank_length_mm: float,
    gravity_m_s2: float = 9.80665,
    crank_angle_deg: float = 0.0,
) -> float:
    """Compute static bending torque tau = m * g * L * cos(theta) in N*m."""
    lever_m = crank_length_mm / 1000.0
    return float(mass_kg) * float(gravity_m_s2) * lever_m * math.cos(math.radians(crank_angle_deg))


def trimmed_mean(values: Sequence[float], trim_fraction: float = 0.10) -> float:
    """Compute two-sided trimmed mean to reject isolated vibration spikes."""
    n = len(values)
    if n == 0:
        raise ValueError("Cannot compute trimmed mean of empty sequence")
    ordered = sorted(float(v) for v in values)
    k = int(n * trim_fraction)
    if k * 2 >= n:
        k = 0
    core = ordered[k : n - k]
    return sum(core) / len(core)


def summarize_samples(
    codes: Sequence[int],
    gain: int,
    sps: float,
    vref_code: int = 1,
    vref_v: float = 3.0,
    trim_fraction: float = 0.10,
) -> Dict[str, float]:
    """Compute robust statistics for a steady-state window of raw ADS1220 codes."""
    if not codes:
        raise ValueError("Sample window is empty")
    n = len(codes)
    mean_c = sum(codes) / n
    tmean_c = trimmed_mean(codes, trim_fraction=trim_fraction)
    med_c = float(statistics.median(codes))
    std_c = statistics.stdev(codes) if n >= 2 else 0.0
    min_c = float(min(codes))
    max_c = float(max(codes))
    p2p_c = max_c - min_c
    half = n // 2
    if half >= 1:
        drift_c = (sum(codes[half:]) / (n - half)) - (sum(codes[:half]) / half)
    else:
        drift_c = 0.0

    eff_vref = 2.048 if vref_code == 0 else vref_v
    return {
        "count": float(n),
        "mean_code": mean_c,
        "trimmed_mean_code": tmean_c,
        "median_code": med_c,
        "std_code": std_c,
        "min_code": min_c,
        "max_code": max_c,
        "p2p_code": p2p_c,
        "drift_code": drift_c,
        "ratio_mv_v": code_to_mv_per_v(tmean_c, gain),
        "std_mv_v": code_to_mv_per_v(std_c, gain),
        "rms_uv": code_to_uv(std_c, gain, eff_vref),
        "p2p_uv": code_to_uv(p2p_c, gain, eff_vref),
        "fs_percent": code_to_fs_percent(tmean_c),
        "sps": float(sps),
    }


def make_calibration_point(
    point_id: int,
    mass_kg: float,
    direction: str,
    cycle: int,
    codes: Sequence[int],
    gain: int,
    sps: float,
    setup: CalibrationSetup,
    vref_code: int = 1,
    temp_c: Optional[float] = None,
) -> CalibrationPoint:
    """Create a CalibrationPoint from a raw ADC capture window and test setup."""
    stats = summarize_samples(
        codes, gain=gain, sps=sps, vref_code=vref_code, vref_v=setup.vexc_nominal_v
    )
    signed_mass = -abs(mass_kg) if direction == "reverse" else mass_kg
    torque_nm = compute_torque_nm(
        signed_mass,
        setup.crank_length_mm,
        setup.gravity_m_s2,
        setup.crank_angle_deg,
    )
    return CalibrationPoint(
        point_id=point_id,
        mass_kg=float(signed_mass),
        direction=direction,
        cycle=int(cycle),
        gain=int(gain),
        sps=float(sps),
        vref_code=int(vref_code),
        sample_count=len(codes),
        mean_code=stats["mean_code"],
        trimmed_mean_code=stats["trimmed_mean_code"],
        median_code=stats["median_code"],
        std_code=stats["std_code"],
        p2p_code=stats["p2p_code"],
        ratio_mv_v=stats["ratio_mv_v"],
        std_mv_v=stats["std_mv_v"],
        torque_nm=torque_nm,
        temp_c=temp_c,
        drift_code=stats["drift_code"],
    )


def _linear_fit(
    xs: Sequence[float], ys: Sequence[float], weights: Optional[Sequence[float]] = None
) -> Tuple[float, float]:
    """Fit y = a * x + b via OLS or WLS; returns (a, b)."""
    n = len(xs)
    if n < 2:
        raise ValueError("At least 2 points are required for linear regression")
    ws = [1.0] * n if weights is None else list(weights)
    w_sum = sum(ws)
    x_bar = sum(w * x for w, x in zip(ws, xs)) / w_sum
    y_bar = sum(w * y for w, y in zip(ws, ys)) / w_sum
    sxx = sum(w * (x - x_bar) ** 2 for w, x in zip(ws, xs))
    if sxx <= 1e-24:
        raise ValueError("Bridge ratio has zero variance across calibration points")
    sxy = sum(w * (x - x_bar) * (y - y_bar) for w, x, y in zip(ws, xs, ys))
    a = sxy / sxx
    b = y_bar - a * x_bar
    return a, b


def _recommend_gain(zero_ratio_mv_v: float, slope_nm_per_mv_v: float, rated_torque_nm: float) -> int:
    """Pick the highest ADS1220 PGA gain keeping |r0| + |dr_rated| <= 80% of full scale."""
    max_dr_mv_v = abs(rated_torque_nm / slope_nm_per_mv_v)
    peak_mv_v = abs(zero_ratio_mv_v) + max_dr_mv_v
    for g in (128, 64, 32, 16, 8, 4, 2, 1):
        if peak_mv_v <= 800.0 / g:
            return g
    return 1


def fit_calibration(
    points: Sequence[CalibrationPoint],
    setup: CalibrationSetup,
    *,
    use_weighted: bool = False,
    zero_anchored: bool = False,
) -> CalibrationResult:
    """Run full static torque calibration regression and metrology evaluation."""
    primary = [p for p in points if p.direction != "crosstalk"]
    crosstalk_pts = [p for p in points if p.direction == "crosstalk"]

    if len(primary) < 2:
        raise ValueError("至少需要 2 个有效加载/零点标定点才能进行线性回归。")

    distinct_torques = {round(p.torque_nm, 4) for p in primary}
    if len(distinct_torques) < 2:
        raise ValueError("标定点扭矩值全部相同，请至少采集零点和一个非零负载点。")

    xs = [p.ratio_mv_v for p in primary]
    ys = [p.torque_nm for p in primary]
    zero_pts = [p for p in primary if abs(p.torque_nm) < 1e-6 or p.direction == "zero"]

    if zero_anchored and zero_pts:
        r0 = sum(p.ratio_mv_v for p in zero_pts) / len(zero_pts)
        num = sum((p.ratio_mv_v - r0) * p.torque_nm for p in primary)
        den = sum((p.ratio_mv_v - r0) ** 2 for p in primary)
        if den <= 1e-24:
            raise ValueError("无法求解零点锚定斜率：信号无变化。")
        slope = num / den
        method = "Zero-Anchored OLS"
    else:
        weights = None
        method = "OLS"
        if use_weighted:
            weights = [1.0 / max(p.std_mv_v, 1e-6) ** 2 for p in primary]
            method = "WLS"
        slope, intercept = _linear_fit(xs, ys, weights=weights)
        if abs(slope) <= 1e-18:
            raise ValueError("拟合斜率为零，请检查应变片连接或加载数据。")
        r0 = -intercept / slope

    polarity = 1 if slope >= 0 else -1
    ref_gain = primary[-1].gain
    zero_code_ref = r0 * FULL_SCALE_CODE * ref_gain / 1000.0
    slope_nm_per_code = slope * 1000.0 / (FULL_SCALE_CODE * ref_gain)
    counts_per_nm = 1.0 / slope_nm_per_code

    cal_span_nm = max(abs(max(ys) - min(ys)), max(abs(y) for y in ys), 1e-6)
    ratio_span_mv_v = max(abs(max(xs) - min(xs)), 1e-12)

    y_mean = sum(ys) / len(ys)
    ss_tot = sum((y - y_mean) ** 2 for y in ys)
    ss_res = 0.0
    residuals: List[PointResidual] = []
    max_abs_res_pct = 0.0

    for p in primary:
        pred = slope * (p.ratio_mv_v - r0)
        res = pred - p.torque_nm
        res_pct = 100.0 * abs(res) / cal_span_nm
        max_abs_res_pct = max(max_abs_res_pct, res_pct)
        ss_res += res ** 2
        residuals.append(
            PointResidual(
                point_id=p.point_id,
                mass_kg=p.mass_kg,
                direction=p.direction,
                cycle=p.cycle,
                torque_actual_nm=p.torque_nm,
                torque_pred_nm=pred,
                residual_nm=res,
                residual_pct_fs=res_pct,
                ratio_mv_v=p.ratio_mv_v,
            )
        )

    r_squared = 1.0 - (ss_res / ss_tot) if ss_tot > 0 else 1.0
    rmse_nm = math.sqrt(ss_res / len(primary))

    # Hysteresis: compare loading vs unloading at matching mass
    by_mass_dir: Dict[Tuple[float, str], List[float]] = {}
    for p in primary:
        key = (round(p.mass_kg, 3), p.direction)
        by_mass_dir.setdefault(key, []).append(p.ratio_mv_v)

    hyst_diffs: List[float] = []
    masses = sorted({round(p.mass_kg, 3) for p in primary})
    for m in masses:
        load_vals = by_mass_dir.get((m, "load"))
        unload_vals = by_mass_dir.get((m, "unload"))
        if load_vals and unload_vals:
            diff = abs(sum(unload_vals) / len(unload_vals) - sum(load_vals) / len(load_vals))
            hyst_diffs.append(100.0 * diff / ratio_span_mv_v)
    hysteresis_pct = max(hyst_diffs) if hyst_diffs else None

    # Repeatability across multiple cycles
    rep_diffs: List[float] = []
    for (_m, _direction), vals in by_mass_dir.items():
        if len(vals) >= 2:
            rep_diffs.append(100.0 * (max(vals) - min(vals)) / ratio_span_mv_v)
    repeatability_pct = max(rep_diffs) if rep_diffs else None

    # Zero-return error
    zero_return_pct: Optional[float] = None
    if len(zero_pts) >= 2:
        z_diff = abs(zero_pts[-1].ratio_mv_v - zero_pts[0].ratio_mv_v)
        zero_return_pct = 100.0 * z_diff / ratio_span_mv_v

    # Crosstalk evaluation
    crosstalk_max_pct: Optional[float] = None
    if crosstalk_pts:
        xt_ratios = []
        for p in crosstalk_pts:
            if abs(p.torque_nm) > 1e-6:
                apparent_torque = abs(slope * (p.ratio_mv_v - r0))
                xt_ratios.append(100.0 * apparent_torque / abs(p.torque_nm))
        if xt_ratios:
            crosstalk_max_pct = max(xt_ratios)

    # Zero-load noise floor -> torque & 90 RPM power noise floor
    zero_noise_mv_v: Optional[float] = None
    zero_noise_uv: Optional[float] = None
    torque_noise_nm: Optional[float] = None
    power_noise_1x: Optional[float] = None
    power_noise_2x: Optional[float] = None
    noise_source = zero_pts if zero_pts else primary
    valid_stds = [p.std_mv_v for p in noise_source if p.std_mv_v > 0]
    if valid_stds:
        zero_noise_mv_v = sum(valid_stds) / len(valid_stds)
        zero_noise_uv = zero_noise_mv_v * setup.vexc_nominal_v * 1000.0
        torque_noise_nm = abs(slope) * zero_noise_mv_v
        omega_90 = 2.0 * math.pi * 90.0 / 60.0
        power_noise_1x = torque_noise_nm * omega_90
        power_noise_2x = 2.0 * power_noise_1x

    # Microstrain sensitivity: half bridge r = GF*eps/2; full bridge r = GF*eps
    bridge_factor = 1.0 if setup.bridge_type.lower() == "full" else 2.0
    microstrain_per_nm = (bridge_factor / max(setup.gauge_factor, 0.1)) * (1000.0 / abs(slope))

    # Headroom before ADS1220 saturation at ref_gain (+/- 1000 / ref_gain mV/V)
    fs_mv_v = 1000.0 / ref_gain
    t_at_pos_rail = slope * (fs_mv_v - r0)
    t_at_neg_rail = slope * (-fs_mv_v - r0)
    fs_torque_pos = max(t_at_pos_rail, t_at_neg_rail)
    fs_torque_neg = min(t_at_pos_rail, t_at_neg_rail)
    zero_offset_pct_fs = 100.0 * r0 / fs_mv_v
    rec_gain = _recommend_gain(r0, slope, setup.rated_torque_nm)

    checks: Dict[str, bool] = {
        "r_squared": r_squared >= TARGET_R_SQUARED,
        "nonlinearity": max_abs_res_pct <= TARGET_NONLINEARITY_PCT,
    }
    warnings: List[str] = []

    if hysteresis_pct is not None:
        checks["hysteresis"] = hysteresis_pct <= TARGET_HYSTERESIS_PCT
        if not checks["hysteresis"]:
            warnings.append(
                f"迟滞误差 {hysteresis_pct:.2f}%FS 超过 {TARGET_HYSTERESIS_PCT:.1f}%FS 目标，请检查贴片胶层固化、夹具滑动或预加载。"
            )
    else:
        warnings.append("尚未采集卸载(unload)数据点，无法评估迟滞误差。建议做完整加/卸载循环。")

    if zero_return_pct is not None:
        checks["zero_return"] = zero_return_pct <= TARGET_ZERO_RETURN_PCT
        if not checks["zero_return"]:
            warnings.append(
                f"零回差 {zero_return_pct:.2f}%FS 超过 {TARGET_ZERO_RETURN_PCT:.1f}%FS 目标，可能存在蠕变或温漂。"
            )
    else:
        warnings.append("零点数据不足 2 组（加载前/卸载后），无法评估零回差。")

    if abs(zero_offset_pct_fs) > 40.0:
        warnings.append(
            f"初始电桥零偏占满量程 {zero_offset_pct_fs:+.1f}%（Gain={ref_gain}），建议检查桥臂阻值匹配或降低 PGA 增益至 {rec_gain}x。"
        )
    if fs_torque_pos < setup.rated_torque_nm * 1.1:
        warnings.append(
            f"当前 Gain={ref_gain} 正向饱和扭矩仅 {fs_torque_pos:.1f} N·m，低于额定 {setup.rated_torque_nm:.0f} N·m 余量，建议切换 Gain={rec_gain}x。"
        )
    if not checks["nonlinearity"]:
        warnings.append(
            f"非线性误差 {max_abs_res_pct:.2f}%FS 超过 {TARGET_NONLINEARITY_PCT:.1f}%FS 目标。"
        )
    if not checks["r_squared"]:
        warnings.append(f"决定系数 R²={r_squared:.6f} 低于 {TARGET_R_SQUARED}。")

    passed = all(checks.values())

    return CalibrationResult(
        slope_nm_per_mv_v=slope,
        zero_ratio_mv_v=r0,
        polarity=polarity,
        ref_gain=ref_gain,
        zero_code_at_ref_gain=zero_code_ref,
        slope_nm_per_code=slope_nm_per_code,
        counts_per_nm=counts_per_nm,
        r_squared=r_squared,
        rmse_nm=rmse_nm,
        nonlinearity_pct_fs=max_abs_res_pct,
        hysteresis_pct_fs=hysteresis_pct,
        repeatability_pct_fs=repeatability_pct,
        zero_return_pct_fs=zero_return_pct,
        crosstalk_max_pct=crosstalk_max_pct,
        zero_noise_rms_mv_v=zero_noise_mv_v,
        zero_noise_rms_uv=zero_noise_uv,
        torque_noise_rms_nm=torque_noise_nm,
        power_noise_90rpm_1x_w=power_noise_1x,
        power_noise_90rpm_2x_w=power_noise_2x,
        microstrain_per_nm=microstrain_per_nm,
        full_scale_torque_pos_nm=fs_torque_pos,
        full_scale_torque_neg_nm=fs_torque_neg,
        zero_offset_pct_fs=zero_offset_pct_fs,
        recommended_gain=rec_gain,
        passed=passed,
        checks=checks,
        warnings=warnings,
        residuals=residuals,
        method=method,
        point_count=len(primary),
    )


def fit_thermal_drift(
    thermal_points: Sequence[ThermalPoint],
    slope_nm_per_mv_v: Optional[float] = None,
    ref_temp_c: float = 25.0,
) -> ThermalFitResult:
    """Fit linear zero-offset thermal drift r0(T) = r0_ref + alpha * (T - T_ref)."""
    if len(thermal_points) < 2:
        raise ValueError("至少需要 2 个不同温度的无载零点数据才能拟合温漂。")
    temps = [p.temp_c for p in thermal_points]
    if max(temps) - min(temps) < 0.5:
        raise ValueError("温度跨度太小（< 0.5 °C），无法可靠拟合温漂斜率。")

    xs = [t - ref_temp_c for t in temps]
    ys = [p.zero_ratio_mv_v for p in thermal_points]
    alpha, r0_ref = _linear_fit(xs, ys)

    y_mean = sum(ys) / len(ys)
    ss_tot = sum((y - y_mean) ** 2 for y in ys)
    ss_res = sum((alpha * x + r0_ref - y) ** 2 for x, y in zip(xs, ys))
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 0 else 1.0

    alpha_nm = (slope_nm_per_mv_v * alpha) if slope_nm_per_mv_v is not None else None
    return ThermalFitResult(
        ref_temp_c=ref_temp_c,
        r0_at_ref_mv_v=r0_ref,
        alpha_mv_v_per_c=alpha,
        alpha_nm_per_c=alpha_nm,
        r_squared=r2,
        point_count=len(thermal_points),
    )


def export_result_json(
    result: CalibrationResult,
    points: Sequence[CalibrationPoint],
    setup: CalibrationSetup,
    thermal_result: Optional[ThermalFitResult] = None,
    thermal_points: Optional[Sequence[ThermalPoint]] = None,
) -> str:
    """Serialize full calibration report, raw points, and setup to JSON."""
    payload = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "setup": asdict(setup),
        "result": asdict(result),
        "points": [asdict(p) for p in points],
        "thermal_fit": asdict(thermal_result) if thermal_result else None,
        "thermal_points": [asdict(tp) for tp in (thermal_points or [])],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)


def export_c_header(
    result: CalibrationResult,
    setup: CalibrationSetup,
    thermal_result: Optional[ThermalFitResult] = None,
) -> str:
    """Generate a C header snippet with calibrated parameters and IEEE CRC32."""
    alpha_mv_v = thermal_result.alpha_mv_v_per_c if thermal_result else 0.0
    ref_temp = thermal_result.ref_temp_c if thermal_result else 25.0
    packed = struct.pack(
        "<fffffI",
        float(result.slope_nm_per_mv_v),
        float(result.zero_ratio_mv_v),
        float(alpha_mv_v),
        float(ref_temp),
        float(setup.crank_length_mm),
        int(result.ref_gain),
    )
    crc32 = zlib.crc32(packed) & 0xFFFFFFFF
    ts = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

    lines = [
        "/* Auto-generated by BCCPM Strain Calibration Tool */",
        f"/* Crank ID: {setup.crank_id} | Generated: {ts} */",
        f"/* Fit: {result.method}, N={result.point_count}, R^2={result.r_squared:.6f}, "
        f"Non-linearity={result.nonlinearity_pct_fs:.3f}%FS */",
        "",
        "#ifndef BCCPM_STRAIN_CAL_PARAMS_H_",
        "#define BCCPM_STRAIN_CAL_PARAMS_H_",
        "",
        "#include <stdint.h>",
        "",
        f"#define STRAIN_CAL_CRANK_LENGTH_MM     ({setup.crank_length_mm:.3f}f)",
        f"#define STRAIN_CAL_REF_GAIN            ({result.ref_gain}u)",
        f"#define STRAIN_CAL_POLARITY            ({result.polarity})",
        "",
        "/* Primary ratiometric model (gain- and Vexc-independent):",
        " *   ratio_mv_v = 1000.0f * (float)raw_code / (8388608.0f * (float)gain);",
        " *   r0_comp    = STRAIN_CAL_ZERO_RATIO_MV_V + STRAIN_CAL_TEMP_ALPHA_MV_V_C * (temp_c - STRAIN_CAL_TEMP_REF_C);",
        " *   torque_nm  = STRAIN_CAL_SLOPE_NM_PER_MV_V * (ratio_mv_v - r0_comp);",
        " */",
        f"#define STRAIN_CAL_SLOPE_NM_PER_MV_V   ({result.slope_nm_per_mv_v:.9e}f)",
        f"#define STRAIN_CAL_ZERO_RATIO_MV_V     ({result.zero_ratio_mv_v:.9e}f)",
        f"#define STRAIN_CAL_TEMP_REF_C          ({ref_temp:.2f}f)",
        f"#define STRAIN_CAL_TEMP_ALPHA_MV_V_C   ({alpha_mv_v:.9e}f)",
        "",
        f"/* Convenience counts-domain constants at STRAIN_CAL_REF_GAIN ({result.ref_gain}x): */",
        f"#define STRAIN_CAL_ZERO_CODE_REF       ({int(round(result.zero_code_at_ref_gain))}L)",
        f"#define STRAIN_CAL_SLOPE_NM_PER_CODE   ({result.slope_nm_per_code:.9e}f)",
        f"#define STRAIN_CAL_COUNTS_PER_NM       ({result.counts_per_nm:.6f}f)",
        f"#define STRAIN_CAL_CRC32               (0x{crc32:08X}u)",
        "",
        "#endif /* BCCPM_STRAIN_CAL_PARAMS_H_ */",
        "",
    ]
    return "\n".join(lines)
