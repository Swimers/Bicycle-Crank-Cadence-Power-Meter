"""Command-line interface for headless BCCPM strain recording and offline calibration."""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
from pathlib import Path
import time
from typing import List

from ble_client import StrainBleClient
from calibration import (
    CalibrationPoint,
    CalibrationSetup,
    ThermalPoint,
    export_c_header,
    export_result_json,
    fit_calibration,
    fit_thermal_drift,
    summarize_samples,
)
from protocol import (
    DFU_SERVICE_UUID,
    GAIN_TO_CODE,
    SPS_TO_DR_CODE,
    STRAIN_SERVICE_UUID,
    StrainPacket,
    StrainStatus,
    cmd_measure_offset,
    cmd_measure_temp,
    cmd_set_preset,
    code_to_mv_per_v,
    code_to_uv,
)


async def _cmd_scan(args):
    client = StrainBleClient(lambda *_: None)
    print(f"Scanning for BLE devices ({args.seconds:.1f}s)...")
    found = await client.scan(seconds=args.seconds)
    for dev, adv in found:
        uuids = {u.lower() for u in adv.service_uuids}
        name = adv.local_name or dev.name or "<unnamed>"
        is_bccpm = (
            STRAIN_SERVICE_UUID in uuids
            or DFU_SERVICE_UUID in uuids
            or "bccpm" in name.lower()
        )
        tag = "[BCCPM] " if is_bccpm else "        "
        print(f"{tag}{dev.address}  RSSI={adv.rssi:4d} dBm  {name}")


async def _cmd_info(args):
    client = StrainBleClient(lambda *_: None)
    await client.connect(args.address)
    try:
        if args.temp:
            await client.send_command(cmd_measure_temp())
            await asyncio.sleep(0.35)
        if args.offset:
            await client.send_command(cmd_measure_offset(args.offset))
            await asyncio.sleep(0.6)
        status: StrainStatus = await client.read_status()
        print(f"State:        {status.state_name}")
        print(f"Registers:    {status.regs_hex}")
        print(f"MUX:          {status.mux_name}")
        print(f"Gain / SPS:   {status.gain}x / {status.nominal_sps:.0f} SPS")
        print(f"VREF:         {status.vref_name}")
        print(f"Last Error:   {status.last_err}")
        print(f"Die Temp:     {status.temp_c:.2f} C" if status.temp_c is not None else "Die Temp:     N/A")
        print(
            f"Short Offset: {status.short_offset_code} counts"
            if status.short_offset_code is not None
            else "Short Offset: N/A"
        )
        print(f"Samples/Drop: {status.sample_count} / {status.drop_count}")
    finally:
        await client.disconnect()


async def _cmd_record(args):
    rows = []
    codes: List[int] = []
    last_gain = args.gain
    last_sps = float(args.sps)
    last_vref_code = {"internal": 0, "refp0": 1, "avdd": 3}[args.vref]
    t0 = time.monotonic()

    def emit(event, payload):
        nonlocal last_gain, last_sps, last_vref_code
        if event == "data":
            pkt: StrainPacket = payload
            last_gain = pkt.gain
            last_sps = pkt.nominal_sps
            last_vref_code = pkt.vref_code
            vref_v = 2.048 if pkt.vref_code == 0 else args.vexc
            dt_us = 1e6 / pkt.nominal_sps
            host_t = time.monotonic() - t0
            for idx, raw in enumerate(pkt.samples):
                codes.append(raw)
                rows.append(
                    (
                        f"{host_t:.4f}",
                        pkt.seq,
                        int(pkt.ts_us + idx * dt_us),
                        raw,
                        f"{code_to_mv_per_v(raw, pkt.gain):.6f}",
                        f"{code_to_uv(raw, pkt.gain, vref_v):.3f}",
                        pkt.gain,
                        int(pkt.nominal_sps),
                        pkt.vref_code,
                        pkt.flags,
                    )
                )

    client = StrainBleClient(emit)
    print(f"Connecting to {args.address}...")
    await client.connect(args.address)
    try:
        gain_code = GAIN_TO_CODE[args.gain]
        dr_code = SPS_TO_DR_CODE[args.sps]
        await client.send_command(
            cmd_set_preset(
                gain_code,
                dr_code,
                short_mode=args.short,
                vref_mode=args.vref,
                filter_50_60=args.filter_50_60,
                swap_polarity=args.swap_polarity,
            )
        )
        await asyncio.sleep(0.3)
        rows.clear()
        codes.clear()
        t0 = time.monotonic()
        print(f"Recording for {args.duration:.1f}s (Gain={args.gain}x, SPS={args.sps}, VREF={args.vref})...")
        await asyncio.sleep(args.duration)
    finally:
        await client.disconnect()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "host_s",
                "seq",
                "device_ts_us",
                "raw_code",
                "ratio_mv_v",
                "voltage_uv",
                "gain",
                "sps",
                "vref_code",
                "flags",
            ]
        )
        writer.writerows(rows)

    if codes:
        stats = summarize_samples(codes, gain=last_gain, sps=last_sps, vref_code=last_vref_code, vref_v=args.vexc)
        print(f"Saved {len(codes)} samples to {out_path}")
        print(
            f"Mean={stats['trimmed_mean_code']:.1f} counts ({stats['ratio_mv_v']:.5f} mV/V), "
            f"RMS={stats['rms_uv']:.3f} uV, P2P={stats['p2p_uv']:.3f} uV, FS={stats['fs_percent']:+.2f}%"
        )
    else:
        print("Warning: no samples received.")


def _cmd_analyze(args):
    src = Path(args.input)
    doc = json.loads(src.read_text(encoding="utf-8"))
    setup = CalibrationSetup(**doc["setup"])
    points = [CalibrationPoint(**p) for p in doc["points"]]
    result = fit_calibration(
        points,
        setup,
        use_weighted=args.weighted,
        zero_anchored=args.zero_anchored,
    )
    thermal_pts = [ThermalPoint(**tp) for tp in (doc.get("thermal_points") or [])]
    thermal_res = (
        fit_thermal_drift(thermal_pts, slope_nm_per_mv_v=result.slope_nm_per_mv_v)
        if len(thermal_pts) >= 2
        else None
    )

    print(f"Method:        {result.method} (N={result.point_count})")
    print(f"Slope:         {result.slope_nm_per_mv_v:.6f} N*m/(mV/V)")
    print(f"Zero Offset:   {result.zero_ratio_mv_v:.6f} mV/V ({result.zero_offset_pct_fs:+.2f}% FS @ {result.ref_gain}x)")
    print(f"Counts/N*m:    {result.counts_per_nm:.2f} (@ {result.ref_gain}x)")
    print(f"R^2 / RMSE:    {result.r_squared:.6f} / {result.rmse_nm:.4f} N*m")
    print(f"Nonlinearity:  {result.nonlinearity_pct_fs:.3f}% FS")
    if result.hysteresis_pct_fs is not None:
        print(f"Hysteresis:    {result.hysteresis_pct_fs:.3f}% FS")
    if result.repeatability_pct_fs is not None:
        print(f"Repeatability: {result.repeatability_pct_fs:.3f}% FS")
    if result.zero_return_pct_fs is not None:
        print(f"Zero Return:   {result.zero_return_pct_fs:.3f}% FS")
    if result.torque_noise_rms_nm is not None:
        print(
            f"Noise Floor:   {result.torque_noise_rms_nm:.4f} N*m RMS "
            f"({result.power_noise_90rpm_1x_w:.2f} W @ 90rpm 1x, {result.power_noise_90rpm_2x_w:.2f} W 2x)"
        )
    print(f"Recommended Gain: {result.recommended_gain}x")
    print(f"Overall Pass:  {'PASS' if result.passed else 'CHECK WARNINGS'}")
    for warn in result.warnings:
        print(f"  [!] {warn}")

    if args.out_json:
        Path(args.out_json).write_text(
            export_result_json(result, points, setup, thermal_res, thermal_pts),
            encoding="utf-8",
        )
        print(f"Wrote JSON report: {args.out_json}")
    if args.out_header:
        Path(args.out_header).write_text(
            export_c_header(result, setup, thermal_res),
            encoding="utf-8",
        )
        print(f"Wrote C header: {args.out_header}")


def main():
    parser = argparse.ArgumentParser(description="BCCPM Strain Calibration CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="Scan for BLE BCCPM Strain devices")
    p_scan.add_argument("--seconds", type=float, default=5.0)

    p_info = sub.add_parser("info", help="Read ADS1220 status, temperature, and short offset")
    p_info.add_argument("--address", required=True)
    p_info.add_argument("--temp", action="store_true", help="Trigger internal die temperature reading")
    p_info.add_argument("--offset", type=int, default=0, help="Trigger internal short offset avg (1..64)")

    p_rec = sub.add_parser("record", help="Record live strain stream to CSV")
    p_rec.add_argument("--address", required=True)
    p_rec.add_argument("--duration", type=float, default=10.0)
    p_rec.add_argument("--out", default="bccpm_strain_capture.csv")
    p_rec.add_argument("--gain", type=int, choices=sorted(GAIN_TO_CODE), default=64)
    p_rec.add_argument("--sps", type=int, choices=sorted(SPS_TO_DR_CODE), default=90)
    p_rec.add_argument("--vexc", type=float, default=3.0)
    p_rec.add_argument("--vref", choices=("refp0", "avdd", "internal"), default="refp0")
    p_rec.add_argument("--short", action="store_true", help="Use internal shorted input MUX=0xE")
    p_rec.add_argument("--filter-50-60", action="store_true", help="Enable 50/60 Hz filter (20 SPS only)")
    p_rec.add_argument("--swap-polarity", action="store_true", help="Use AIN1-AIN0 polarity")

    p_ana = sub.add_parser("analyze", help="Re-run calibration regression on saved JSON points")
    p_ana.add_argument("--input", required=True)
    p_ana.add_argument("--weighted", action="store_true")
    p_ana.add_argument("--zero-anchored", action="store_true")
    p_ana.add_argument("--out-json", default="")
    p_ana.add_argument("--out-header", default="")

    args = parser.parse_args()
    if args.cmd == "scan":
        asyncio.run(_cmd_scan(args))
    elif args.cmd == "info":
        asyncio.run(_cmd_info(args))
    elif args.cmd == "record":
        asyncio.run(_cmd_record(args))
    elif args.cmd == "analyze":
        _cmd_analyze(args)


if __name__ == "__main__":
    main()
