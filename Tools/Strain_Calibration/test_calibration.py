"""Unit tests for BCCPM Strain Calibration GATT protocol and math engine."""
from __future__ import annotations

import json
import struct
import unittest

from calibration import (
    CalibrationSetup,
    ThermalPoint,
    compute_torque_nm,
    export_c_header,
    export_result_json,
    fit_calibration,
    fit_thermal_drift,
    make_calibration_point,
    summarize_samples,
    trimmed_mean,
)
from protocol import (
    FLAG_SATURATED,
    FLAG_SHORT_MODE,
    FULL_SCALE_CODE,
    PRESET_VREF_AVDD,
    RAW_MAX,
    RAW_MIN,
    STATE_STREAMING,
    cmd_measure_offset,
    cmd_set_config,
    cmd_set_preset,
    code_to_mv_per_v,
    code_to_uv,
    decode_s24_le,
    encode_s24_le,
    parse_data_packet,
    parse_status_packet,
)


class ProtocolTests(unittest.TestCase):
    def test_s24_roundtrip_and_boundaries(self):
        vectors = [0, 1, -1, 123456, -654321, RAW_MAX, RAW_MIN]
        for v in vectors:
            encoded = encode_s24_le(v)
            self.assertEqual(len(encoded), 3)
            self.assertEqual(decode_s24_le(*encoded), v)

        self.assertEqual(decode_s24_le(0x00, 0x00, 0x00), 0)
        self.assertEqual(decode_s24_le(0xFF, 0xFF, 0x7F), RAW_MAX)
        self.assertEqual(decode_s24_le(0x00, 0x00, 0x80), RAW_MIN)
        self.assertEqual(decode_s24_le(0xFF, 0xFF, 0xFF), -1)

    def test_parse_data_packet_bccpm_default(self):
        samples = [1000, -2500, RAW_MAX, RAW_MIN]
        seq = 42
        ts_us = 12345678
        flags_byte = (len(samples) << 4) | FLAG_SATURATED | FLAG_SHORT_MODE
        # vref=1 (REFP0/REFN0), dr=2 (90 SPS), gain=6 (64x)
        cfg_tag = (1 << 6) | (2 << 3) | 6
        payload = struct.pack("<HIBB", seq, ts_us, flags_byte, cfg_tag) + b"".join(
            encode_s24_le(s) for s in samples
        )
        self.assertEqual(len(payload), 20)

        pkt = parse_data_packet(payload)
        self.assertEqual(pkt.seq, 42)
        self.assertEqual(pkt.ts_us, 12345678)
        self.assertEqual(pkt.samples, samples)
        self.assertEqual(pkt.gain, 64)
        self.assertEqual(pkt.nominal_sps, 90.0)
        self.assertEqual(pkt.vref_code, 1)
        self.assertTrue(pkt.saturated)
        self.assertTrue(pkt.short_mode)
        self.assertFalse(pkt.adc_error)

    def test_parse_status_packet_bccpm_default(self):
        regs = bytes((0x0C, 0x44, 0x40, 0x00))
        payload = (
            bytes((1, STATE_STREAMING))
            + regs
            + struct.pack("<hhiIH", 0, 2635, -142, 9000, 3)
        )
        self.assertEqual(len(payload), 20)
        st = parse_status_packet(payload)
        self.assertEqual(st.proto_ver, 1)
        self.assertEqual(st.state, STATE_STREAMING)
        self.assertEqual(st.regs_hex, "0C 44 40 00")
        self.assertEqual(st.gain, 64)
        self.assertEqual(st.nominal_sps, 90.0)
        self.assertEqual(st.vref_code, 1)
        self.assertAlmostEqual(st.temp_c, 26.35, places=2)
        self.assertEqual(st.short_offset_code, -142)
        self.assertEqual(st.sample_count, 9000)
        self.assertEqual(st.drop_count, 3)

    def test_command_builders_and_validation(self):
        self.assertEqual(cmd_set_preset(6, 2), bytes((0x04, 6, 2, 0)))
        self.assertEqual(cmd_set_preset(6, 2, vref_mode="avdd"), bytes((0x04, 6, 2, PRESET_VREF_AVDD)))
        self.assertEqual(
            cmd_set_preset(7, 0, short_mode=True, filter_50_60=True),
            bytes((0x04, 7, 0, 0x05)),
        )
        with self.assertRaises(ValueError):
            cmd_set_preset(6, 2, filter_50_60=True)
        with self.assertRaises(ValueError):
            cmd_set_preset(6, 2, vref_mode="invalid")
        with self.assertRaises(ValueError):
            cmd_set_config(b"\x01\x02\x03")
        with self.assertRaises(ValueError):
            cmd_measure_offset(0)


class CalibrationMathTests(unittest.TestCase):
    def _synth_codes(self, ratio_mv_v: float, gain: int, n: int = 100, noise_counts: int = 15):
        base = ratio_mv_v * FULL_SCALE_CODE * gain / 1000.0
        return [int(round(base + ((i % 5) - 2) * noise_counts / 2.0)) for i in range(n)]

    def test_trimmed_mean_rejects_outliers(self):
        data = [100] * 18 + [99999, -99999]
        self.assertAlmostEqual(trimmed_mean(data, 0.10), 100.0, places=6)

    def test_full_load_unload_cycle_and_exports(self):
        setup = CalibrationSetup(
            crank_length_mm=172.5,
            gravity_m_s2=9.80665,
            rated_torque_nm=100.0,
            vexc_nominal_v=3.0,
            bridge_type="half",
            gauge_factor=2.0,
            crank_id="BCCPM-TEST",
        )
        # Matches real board observation (~+2.4 mV / 3.0 V = +0.80 mV/V zero offset)
        true_r0 = 0.80
        true_slope = 80.0  # N*m per (mV/V)
        gain = 64
        sps = 90.0

        schedule = [
            (0.0, "zero", 1, 0.0),
            (5.0, "load", 1, 0.0),
            (10.0, "load", 1, 0.0008),
            (15.0, "load", 1, 0.0010),
            (20.0, "load", 1, 0.0),
            (15.0, "unload", 1, -0.0012),
            (10.0, "unload", 1, -0.0010),
            (5.0, "unload", 1, -0.0005),
            (0.0, "zero", 1, 0.0004),
        ]
        points = []
        for idx, (mass, direction, cycle, err_mv_v) in enumerate(schedule, start=1):
            tau = compute_torque_nm(mass, setup.crank_length_mm, setup.gravity_m_s2)
            r = true_r0 + tau / true_slope + err_mv_v
            codes = self._synth_codes(r, gain=gain)
            points.append(
                make_calibration_point(
                    point_id=idx,
                    mass_kg=mass,
                    direction=direction,
                    cycle=cycle,
                    codes=codes,
                    gain=gain,
                    sps=sps,
                    setup=setup,
                    vref_code=1,
                    temp_c=25.0,
                )
            )

        res = fit_calibration(points, setup)
        self.assertAlmostEqual(res.slope_nm_per_mv_v, true_slope, delta=0.5)
        self.assertAlmostEqual(res.zero_ratio_mv_v, true_r0, delta=0.005)
        self.assertEqual(res.polarity, 1)
        self.assertGreater(res.r_squared, 0.9999)
        self.assertLess(res.nonlinearity_pct_fs, 0.5)
        self.assertIsNotNone(res.hysteresis_pct_fs)
        self.assertLess(res.hysteresis_pct_fs, 1.0)
        self.assertIsNotNone(res.zero_return_pct_fs)
        self.assertLess(res.zero_return_pct_fs, 0.5)
        self.assertTrue(res.passed)
        self.assertEqual(res.recommended_gain, 128)

        t_pts = [
            ThermalPoint(10.0, 0.770, 413000, 64, 0.0001, 100),
            ThermalPoint(25.0, 0.800, 429000, 64, 0.0001, 100),
            ThermalPoint(40.0, 0.830, 445000, 64, 0.0001, 100),
        ]
        t_res = fit_thermal_drift(t_pts, slope_nm_per_mv_v=res.slope_nm_per_mv_v)
        self.assertAlmostEqual(t_res.alpha_mv_v_per_c, 0.002, places=6)
        self.assertAlmostEqual(t_res.r0_at_ref_mv_v, 0.800, places=6)
        self.assertAlmostEqual(t_res.r_squared, 1.0, places=6)

        raw_json = export_result_json(res, points, setup, t_res, t_pts)
        parsed = json.loads(raw_json)
        self.assertEqual(parsed["setup"]["crank_id"], "BCCPM-TEST")
        self.assertEqual(len(parsed["points"]), len(points))

        header = export_c_header(res, setup, t_res)
        self.assertIn("STRAIN_CAL_SLOPE_NM_PER_MV_V", header)
        self.assertIn("STRAIN_CAL_ZERO_RATIO_MV_V", header)
        self.assertIn("STRAIN_CAL_CRC32", header)

    def test_negative_polarity_and_crosstalk(self):
        setup = CalibrationSetup(crank_length_mm=170.0)
        gain = 64
        true_slope = -120.0
        true_r0 = -0.30
        pts = []
        for idx, (m, d) in enumerate([(0.0, "zero"), (10.0, "load"), (20.0, "load")], start=1):
            tau = compute_torque_nm(m, setup.crank_length_mm)
            r = true_r0 + tau / true_slope
            pts.append(
                make_calibration_point(idx, m, d, 1, self._synth_codes(r, gain), gain, 90.0, setup)
            )
        xt_tau = compute_torque_nm(20.0, setup.crank_length_mm)
        xt_r = true_r0 + (0.02 * xt_tau) / true_slope
        pts.append(
            make_calibration_point(4, 20.0, "crosstalk", 1, self._synth_codes(xt_r, gain), gain, 90.0, setup)
        )

        res = fit_calibration(pts, setup)
        self.assertEqual(res.polarity, -1)
        self.assertAlmostEqual(res.slope_nm_per_mv_v, true_slope, delta=0.1)
        self.assertAlmostEqual(res.crosstalk_max_pct, 2.0, delta=0.1)

    def test_unit_conversions(self):
        half_fs = int(FULL_SCALE_CODE / 2)
        self.assertAlmostEqual(code_to_mv_per_v(half_fs, 64), 7.8125, places=6)
        self.assertAlmostEqual(code_to_uv(half_fs, 64, 3.0), 23437.5, places=4)
        stats = summarize_samples([half_fs, half_fs], gain=64, sps=90.0)
        self.assertAlmostEqual(stats["fs_percent"], 50.0, places=4)


if __name__ == "__main__":
    unittest.main()
