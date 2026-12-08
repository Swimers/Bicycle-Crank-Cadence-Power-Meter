"""Tkinter + Bleak desktop GUI for BCCPM ADS1220 acquisition & strain calibration."""
from __future__ import annotations

import asyncio
from collections import deque
import csv
import json
import math
from pathlib import Path
import queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Dict, List, Optional, Tuple

from ble_client import StrainBleClient
from calibration import (
    CalibrationPoint,
    CalibrationResult,
    CalibrationSetup,
    ThermalFitResult,
    ThermalPoint,
    export_c_header,
    export_result_json,
    fit_calibration,
    fit_thermal_drift,
    make_calibration_point,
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
    cmd_reset_stats,
    cmd_set_preset,
    cmd_start_stream,
    cmd_stop_stream,
    code_to_mv_per_v,
    code_to_uv,
)

VREF_UI_OPTIONS = {
    "REFP0/REFN0 (TPS22917 比例式)": "refp0",
    "AVDD-AVSS (3.0V 电源)": "avdd",
    "内部 2.048V": "internal",
}


class StrainCalibrationApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("BCCPM 应变片采集与静态扭矩标定工具")
        self.root.geometry("1260x840")
        self.root.minsize(1060, 720)

        self.events: "queue.Queue[Tuple[str, object]]" = queue.Queue()
        self.loop = asyncio.new_event_loop()
        self.ble = StrainBleClient(lambda ev, data: self.events.put((ev, data)))
        self.ble_thread = threading.Thread(target=self._run_loop, daemon=True)
        self.ble_thread.start()

        self.devices: Dict[str, object] = {}
        self.connected = False
        self.last_status: Optional[StrainStatus] = None
        self.last_gain = 64
        self.last_sps = 90.0
        self.last_vref_code = 1
        self.last_seq: Optional[int] = None
        self.host_missed_pkts = 0
        self.recent_sample_times: deque[float] = deque(maxlen=400)

        # Rolling live buffers
        self.wave_codes: deque[int] = deque(maxlen=600)
        self.wave_mv_v: deque[float] = deque(maxlen=600)
        self.wave_uv: deque[float] = deque(maxlen=600)
        self.wave_gain: int = 64

        # CSV recording state
        self.csv_file = None
        self.csv_writer = None
        self.csv_t0 = 0.0
        self.csv_rows = 0

        # Active calibration capture state
        self.capturing_point = False
        self.capture_mode = "cal"  # "cal" or "thermal"
        self.capture_duration = 3.0
        self.capture_deadline = 0.0
        self.capture_codes: List[int] = []
        self.capture_gain = 64
        self.capture_sps = 90.0
        self.capture_vref_code = 1

        # Calibration dataset & results
        self.next_point_id = 1
        self.points: List[CalibrationPoint] = []
        self.cal_result: Optional[CalibrationResult] = None
        self.thermal_points: List[ThermalPoint] = []
        self.thermal_result: Optional[ThermalFitResult] = None

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(40, self._poll_events)
        self.root.after(100, self._refresh_visuals)

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _submit(self, coro, on_done=None):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)

        def _cb(f):
            try:
                res = f.result()
                if on_done:
                    self.events.put(("task_ok", (on_done, res)))
            except Exception as exc:
                self.events.put(("error", f"{type(exc).__name__}: {exc}"))

        fut.add_done_callback(_cb)
        return fut

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        top = ttk.Frame(self.root, padding=(10, 8, 10, 4))
        top.pack(fill=tk.X)

        ttk.Label(top, text="BLE 设备:").pack(side=tk.LEFT)
        self.dev_var = tk.StringVar()
        self.dev_combo = ttk.Combobox(top, textvariable=self.dev_var, width=46, state="readonly")
        self.dev_combo.pack(side=tk.LEFT, padx=(6, 6))

        self.btn_scan = ttk.Button(top, text="扫描设备", command=self._on_scan)
        self.btn_scan.pack(side=tk.LEFT, padx=3)
        self.btn_conn = ttk.Button(top, text="连接", command=self._on_connect_toggle)
        self.btn_conn.pack(side=tk.LEFT, padx=3)

        self.conn_label = ttk.Label(top, text="未连接", foreground="#777")
        self.conn_label.pack(side=tk.LEFT, padx=(12, 6))

        self.rate_label = ttk.Label(top, text="速率: -- SPS | 丢包: 0")
        self.rate_label.pack(side=tk.RIGHT)

        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill=tk.BOTH, expand=True, padx=10, pady=(4, 4))

        self.tab_live = ttk.Frame(self.nb, padding=8)
        self.tab_cal = ttk.Frame(self.nb, padding=8)
        self.tab_temp = ttk.Frame(self.nb, padding=8)
        self.nb.add(self.tab_live, text=" 1. 实时采集与波形 ")
        self.nb.add(self.tab_cal, text=" 2. 静态多点标定与分析 ")
        self.nb.add(self.tab_temp, text=" 3. 温度零漂标定 ")

        self._build_live_tab()
        self._build_cal_tab()
        self._build_temp_tab()

        bot = ttk.Frame(self.root, padding=(10, 2, 10, 6))
        bot.pack(fill=tk.X)
        self.status_msg = tk.StringVar(
            value="就绪。请先扫描并连接烧录了 BCCPM 应变采集固件的 CadenceBCCPM。"
        )
        ttk.Label(bot, textvariable=self.status_msg).pack(side=tk.LEFT)

    def _build_live_tab(self):
        cfg = ttk.LabelFrame(self.tab_live, text="ADS1220 采样参数与 TPS22917 桥路控制", padding=8)
        cfg.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(cfg, text="PGA 增益:").grid(row=0, column=0, sticky=tk.W, padx=4)
        self.gain_var = tk.StringVar(value="64")
        ttk.Combobox(
            cfg, textvariable=self.gain_var, values=["1", "2", "4", "8", "16", "32", "64", "128"],
            width=6, state="readonly"
        ).grid(row=0, column=1, padx=4)

        ttk.Label(cfg, text="速率 (SPS):").grid(row=0, column=2, sticky=tk.W, padx=4)
        self.sps_var = tk.StringVar(value="90")
        ttk.Combobox(
            cfg, textvariable=self.sps_var, values=["20", "45", "90", "175", "330", "600", "1000"],
            width=6, state="readonly"
        ).grid(row=0, column=3, padx=4)

        ttk.Label(cfg, text="输入模式:").grid(row=0, column=4, sticky=tk.W, padx=4)
        self.mux_var = tk.StringVar(value="AIN0-AIN1 正常电桥")
        ttk.Combobox(
            cfg, textvariable=self.mux_var,
            values=["AIN0-AIN1 正常电桥", "AIN1-AIN0 反相", "内部短接自检 (MUX=0xE)"],
            width=22, state="readonly"
        ).grid(row=0, column=5, padx=4)

        ttk.Label(cfg, text="参考源:").grid(row=0, column=6, sticky=tk.W, padx=4)
        self.vref_var = tk.StringVar(value="REFP0/REFN0 (TPS22917 比例式)")
        ttk.Combobox(
            cfg, textvariable=self.vref_var,
            values=list(VREF_UI_OPTIONS.keys()),
            width=26, state="readonly"
        ).grid(row=0, column=7, padx=4)

        self.notch_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(cfg, text="50/60Hz 陷波(仅20SPS)", variable=self.notch_var).grid(
            row=0, column=8, padx=6
        )

        act = ttk.Frame(cfg)
        act.grid(row=1, column=0, columnspan=9, sticky=tk.W, pady=(8, 0))
        ttk.Button(act, text="应用配置", command=self._on_apply_config).pack(side=tk.LEFT, padx=3)
        ttk.Button(act, text="启动采集 (开桥)", command=lambda: self._send_cmd(cmd_start_stream(), "已请求开桥并启动采集")).pack(side=tk.LEFT, padx=3)
        ttk.Button(act, text="停止采集 (关桥掉电)", command=lambda: self._send_cmd(cmd_stop_stream(), "已请求停止采集并关闭 TPS22917 桥路激励")).pack(side=tk.LEFT, padx=3)
        ttk.Button(act, text="测芯片温度", command=lambda: self._send_cmd(cmd_measure_temp(), "已请求测量 ADS1220 片内温度")).pack(side=tk.LEFT, padx=3)
        ttk.Button(act, text="测内部短接零偏(16点)", command=lambda: self._send_cmd(cmd_measure_offset(16), "已请求测量内部短接零偏")).pack(side=tk.LEFT, padx=3)
        ttk.Button(act, text="重置统计", command=self._on_reset_stats).pack(side=tk.LEFT, padx=3)
        self.btn_csv = ttk.Button(act, text="开始录制 CSV", command=self._on_toggle_csv)
        self.btn_csv.pack(side=tk.LEFT, padx=(16, 3))
        ttk.Button(act, text="清空波形", command=self._on_clear_wave).pack(side=tk.LEFT, padx=3)

        st = ttk.LabelFrame(self.tab_live, text="设备硬件与统计状态", padding=6)
        st.pack(fill=tk.X, pady=(0, 6))
        self.hw_status_var = tk.StringVar(
            value="状态: -- | REG: -- | MUX: -- | 温度: -- °C | 内部短接零偏: -- | 样本/MCU丢包: 0/0"
        )
        ttk.Label(st, textvariable=self.hw_status_var, font=("Consolas", 10)).pack(anchor=tk.W)

        body = ttk.Frame(self.tab_live)
        body.pack(fill=tk.BOTH, expand=True)

        wave_box = ttk.LabelFrame(body, text="实时波形", padding=6)
        wave_box.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 6))

        wctrl = ttk.Frame(wave_box)
        wctrl.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(wctrl, text="显示单位:").pack(side=tk.LEFT)
        self.unit_var = tk.StringVar(value="mV/V")
        for u in ("mV/V", "Raw Code", "uV", "Torque (N·m)"):
            ttk.Radiobutton(wctrl, text=u, value=u, variable=self.unit_var).pack(side=tk.LEFT, padx=6)

        self.wave_canvas = tk.Canvas(wave_box, bg="#101418", highlightthickness=1, highlightbackground="#333")
        self.wave_canvas.pack(fill=tk.BOTH, expand=True)

        stat_box = ttk.LabelFrame(body, text="实时窗口统计 (最近 200 点)", padding=8, width=300)
        stat_box.pack(side=tk.RIGHT, fill=tk.Y)
        stat_box.pack_propagate(False)

        self.live_vars: Dict[str, tk.StringVar] = {}
        fields = [
            ("latest_code", "最新原码"),
            ("mean_code", "截尾均值 (counts)"),
            ("ratio_mv_v", "电桥比值 (mV/V)"),
            ("rms_uv", "RMS 噪声 (µV)"),
            ("p2p_uv", "峰峰值噪声 (µV)"),
            ("fs_pct", "满量程占用 (%FS)"),
            ("live_torque", "实时扭矩 (N·m)"),
            ("live_power90", "90 RPM 估算功率 (W)"),
            ("sat_warn", "饱和 / 异常状态"),
            ("csv_state", "CSV 录制"),
        ]
        for row_i, (key, label) in enumerate(fields):
            ttk.Label(stat_box, text=f"{label}:").grid(row=row_i * 2, column=0, sticky=tk.W, pady=(4, 0))
            v = tk.StringVar(value="--")
            self.live_vars[key] = v
            ttk.Label(stat_box, textvariable=v, font=("Consolas", 11, "bold")).grid(
                row=row_i * 2 + 1, column=0, sticky=tk.W, padx=(6, 0)
            )

    def _build_cal_tab(self):
        left = ttk.Frame(self.tab_cal, width=330)
        left.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 8))
        left.pack_propagate(False)

        sf = ttk.LabelFrame(left, text="机械与电桥参数", padding=8)
        sf.pack(fill=tk.X, pady=(0, 8))

        self.setup_vars: Dict[str, tk.StringVar] = {
            "crank_id": tk.StringVar(value="BCCPM-001"),
            "crank_length_mm": tk.StringVar(value="172.5"),
            "gravity_m_s2": tk.StringVar(value="9.80665"),
            "crank_angle_deg": tk.StringVar(value="0.0"),
            "rated_torque_nm": tk.StringVar(value="100.0"),
            "vexc_nominal_v": tk.StringVar(value="3.0"),
            "bridge_type": tk.StringVar(value="half"),
            "gauge_factor": tk.StringVar(value="2.0"),
            "capture_sec": tk.StringVar(value="3.0"),
        }
        setup_rows = [
            ("曲柄编号:", "crank_id", None),
            ("曲柄力臂长度 (mm):", "crank_length_mm", None),
            ("重力加速度 g (m/s²):", "gravity_m_s2", None),
            ("曲柄水平倾角 (°):", "crank_angle_deg", None),
            ("额定最大扭矩 (N·m):", "rated_torque_nm", None),
            ("激励电压 Vexc (V):", "vexc_nominal_v", None),
            ("电桥类型:", "bridge_type", ["half", "full"]),
            ("应变片灵敏系数 GF:", "gauge_factor", None),
            ("单点采集时长 (s):", "capture_sec", None),
        ]
        for idx, (lbl, key, choices) in enumerate(setup_rows):
            ttk.Label(sf, text=lbl).grid(row=idx, column=0, sticky=tk.W, pady=2)
            if choices:
                ttk.Combobox(sf, textvariable=self.setup_vars[key], values=choices, width=12, state="readonly").grid(
                    row=idx, column=1, sticky=tk.E, pady=2
                )
            else:
                ttk.Entry(sf, textvariable=self.setup_vars[key], width=14).grid(
                    row=idx, column=1, sticky=tk.E, pady=2
                )

        cf = ttk.LabelFrame(left, text="采集标定点 (挂砝码)", padding=8)
        cf.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(cf, text="砝码总质量 (kg):").grid(row=0, column=0, sticky=tk.W, pady=2)
        self.mass_var = tk.StringVar(value="0.0")
        ttk.Entry(cf, textvariable=self.mass_var, width=12).grid(row=0, column=1, sticky=tk.E, pady=2)

        ttk.Label(cf, text="阶段 / 方向:").grid(row=1, column=0, sticky=tk.W, pady=2)
        self.dir_var = tk.StringVar(value="zero")
        ttk.Combobox(
            cf, textvariable=self.dir_var,
            values=["zero", "load", "unload", "reverse", "crosstalk"],
            width=12, state="readonly"
        ).grid(row=1, column=1, sticky=tk.E, pady=2)

        ttk.Label(cf, text="循环轮次:").grid(row=2, column=0, sticky=tk.W, pady=2)
        self.cycle_var = tk.StringVar(value="1")
        ttk.Entry(cf, textvariable=self.cycle_var, width=12).grid(row=2, column=1, sticky=tk.E, pady=2)

        self.btn_capture = ttk.Button(cf, text="采集当前标定点", command=self._on_capture_cal_point)
        self.btn_capture.grid(row=3, column=0, columnspan=2, sticky=tk.EW, pady=(8, 3))

        self.capture_prog = ttk.Progressbar(cf, mode="determinate", maximum=100)
        self.capture_prog.grid(row=4, column=0, columnspan=2, sticky=tk.EW, pady=2)

        row_btns = ttk.Frame(cf)
        row_btns.grid(row=5, column=0, columnspan=2, sticky=tk.EW, pady=(4, 0))
        ttk.Button(row_btns, text="删除选中", command=self._on_delete_point).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(0, 2))
        ttk.Button(row_btns, text="清空全部", command=self._on_clear_points).pack(side=tk.LEFT, expand=True, fill=tk.X, padx=(2, 0))

        ff = ttk.LabelFrame(left, text="回归算法与导出", padding=8)
        ff.pack(fill=tk.X)

        self.fit_mode_var = tk.StringVar(value="OLS")
        for m in ("OLS", "WLS", "Zero-Anchored OLS"):
            ttk.Radiobutton(ff, text=m, value=m, variable=self.fit_mode_var).pack(anchor=tk.W)

        ttk.Button(ff, text="计算标定结果", command=self._on_compute_calibration).pack(fill=tk.X, pady=(6, 3))
        ttk.Button(ff, text="加载已有 JSON 数据", command=self._on_load_json).pack(fill=tk.X, pady=2)
        ttk.Button(ff, text="导出 JSON 标定报告", command=self._on_export_json).pack(fill=tk.X, pady=2)
        ttk.Button(ff, text="导出固件 C 头文件 (.h)", command=self._on_export_header).pack(fill=tk.X, pady=2)

        right = ttk.Frame(self.tab_cal)
        right.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)

        tbl_frame = ttk.LabelFrame(right, text="已采集标定点", padding=4)
        tbl_frame.pack(fill=tk.BOTH, expand=False, pady=(0, 6))

        cols = ("id", "cycle", "dir", "mass", "torque", "ratio", "code", "std", "temp", "n")
        self.pt_tree = ttk.Treeview(tbl_frame, columns=cols, show="headings", height=8)
        headers = {
            "id": ("#", 34),
            "cycle": ("轮", 34),
            "dir": ("方向", 68),
            "mass": ("质量(kg)", 72),
            "torque": ("扭矩(N·m)", 84),
            "ratio": ("比值(mV/V)", 95),
            "code": ("原码均值", 90),
            "std": ("σ(mV/V)", 80),
            "temp": ("温度°C", 62),
            "n": ("样本", 52),
        }
        for c, (text, w) in headers.items():
            self.pt_tree.heading(c, text=text)
            self.pt_tree.column(c, width=w, anchor=tk.CENTER)
        scroll = ttk.Scrollbar(tbl_frame, orient=tk.VERTICAL, command=self.pt_tree.yview)
        self.pt_tree.configure(yscrollcommand=scroll.set)
        self.pt_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)

        lower = ttk.Frame(right)
        lower.pack(fill=tk.BOTH, expand=True)

        plot_frame = ttk.LabelFrame(lower, text="标定拟合曲线 (扭矩 vs mV/V)", padding=4)
        plot_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 6))
        self.cal_canvas = tk.Canvas(plot_frame, bg="#101418", highlightthickness=1, highlightbackground="#333")
        self.cal_canvas.pack(fill=tk.BOTH, expand=True)

        rep_frame = ttk.LabelFrame(lower, text="标定结果与质量评估", padding=4, width=380)
        rep_frame.pack(side=tk.RIGHT, fill=tk.BOTH)
        rep_frame.pack_propagate(False)
        self.report_text = tk.Text(rep_frame, wrap=tk.WORD, font=("Consolas", 9))
        self.report_text.pack(fill=tk.BOTH, expand=True)

    def _build_temp_tab(self):
        info = ttk.Label(
            self.tab_temp,
            text="说明：在不同环境温度热平衡（无负载）状态下采集零点，可拟合零点温度系数 α_T (mV/V/°C)。"
                 "温度优先使用外部贴近曲柄的温度计输入；留空则自动使用 ADS1220 片内温度。",
            wraplength=1100,
        )
        info.pack(anchor=tk.W, pady=(0, 8))

        ctrl = ttk.Frame(self.tab_temp)
        ctrl.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(ctrl, text="当前温度 (°C，留空取芯片温度):").pack(side=tk.LEFT)
        self.temp_input_var = tk.StringVar(value="")
        ttk.Entry(ctrl, textvariable=self.temp_input_var, width=10).pack(side=tk.LEFT, padx=6)
        ttk.Button(ctrl, text="采集当前温度无载零点", command=self._on_capture_thermal_point).pack(side=tk.LEFT, padx=4)
        ttk.Button(ctrl, text="拟合温漂系数", command=self._on_fit_thermal).pack(side=tk.LEFT, padx=4)
        ttk.Button(ctrl, text="清空温漂点", command=self._on_clear_thermal).pack(side=tk.LEFT, padx=4)

        cols = ("temp", "ratio", "code", "gain", "std", "n", "ts")
        self.temp_tree = ttk.Treeview(self.tab_temp, columns=cols, show="headings", height=10)
        for c, t, w in [
            ("temp", "温度 (°C)", 100),
            ("ratio", "零点 (mV/V)", 130),
            ("code", "零点原码", 120),
            ("gain", "Gain", 70),
            ("std", "σ (mV/V)", 110),
            ("n", "样本数", 80),
            ("ts", "时间", 180),
        ]:
            self.temp_tree.heading(c, text=t)
            self.temp_tree.column(c, width=w, anchor=tk.CENTER)
        self.temp_tree.pack(fill=tk.BOTH, expand=False, pady=(0, 8))

        self.temp_result_text = tk.Text(self.tab_temp, height=10, font=("Consolas", 10))
        self.temp_result_text.pack(fill=tk.BOTH, expand=True)

    # ------------------------------------------------------------------ Actions
    def _get_setup(self) -> CalibrationSetup:
        return CalibrationSetup(
            crank_length_mm=float(self.setup_vars["crank_length_mm"].get()),
            gravity_m_s2=float(self.setup_vars["gravity_m_s2"].get()),
            crank_angle_deg=float(self.setup_vars["crank_angle_deg"].get()),
            rated_torque_nm=float(self.setup_vars["rated_torque_nm"].get()),
            vexc_nominal_v=float(self.setup_vars["vexc_nominal_v"].get()),
            bridge_type=self.setup_vars["bridge_type"].get(),
            gauge_factor=float(self.setup_vars["gauge_factor"].get()),
            crank_id=self.setup_vars["crank_id"].get().strip() or "BCCPM-001",
        )

    def _on_scan(self):
        self.btn_scan.config(state=tk.DISABLED)
        self.status_msg.set("正在扫描 BLE 设备 (5s)...")

        def _done(found):
            self.btn_scan.config(state=tk.NORMAL)
            self.devices.clear()
            labels = []
            for dev, adv in found:
                uuids = {u.lower() for u in adv.service_uuids}
                name = adv.local_name or dev.name or "<unnamed>"
                tag = "[BCCPM] " if (
                    STRAIN_SERVICE_UUID in uuids
                    or DFU_SERVICE_UUID in uuids
                    or "bccpm" in name.lower()
                ) else ""
                label = f"{tag}{name} ({dev.address}) {adv.rssi} dBm"
                self.devices[label] = dev
                labels.append(label)
            self.dev_combo["values"] = labels
            if labels:
                self.dev_var.set(labels[0])
                self.status_msg.set(f"扫描完成，发现 {len(labels)} 个设备。")
            else:
                self.status_msg.set("未发现 BLE 设备，请检查蓝牙开关与设备供电。")

        self._submit(self.ble.scan(5.0), on_done=_done)

    def _on_connect_toggle(self):
        if self.connected:
            self.status_msg.set("正在断开连接...")
            self._submit(self.ble.disconnect())
            return

        label = self.dev_var.get()
        dev = self.devices.get(label)
        if dev is None:
            messagebox.showwarning("提示", "请先扫描并选择一个 BLE 设备。")
            return

        self.btn_conn.config(state=tk.DISABLED)
        self.status_msg.set(f"正在连接 {dev.address} ...")
        self._submit(self.ble.connect(dev))

    def _send_cmd(self, payload: bytes, ok_msg: str):
        if not self.connected:
            messagebox.showwarning("提示", "请先连接设备。")
            return
        self._submit(self.ble.send_command(payload), on_done=lambda _: self.status_msg.set(ok_msg))

    def _on_apply_config(self):
        gain = int(self.gain_var.get())
        sps = int(self.sps_var.get())
        mux_text = self.mux_var.get()
        short_mode = "短接" in mux_text
        swap_pol = "反相" in mux_text
        vref_mode = VREF_UI_OPTIONS.get(self.vref_var.get(), "refp0")
        filter_50_60 = self.notch_var.get()

        if filter_50_60 and sps != 20:
            messagebox.showerror("配置冲突", "ADS1220 的 50/60 Hz 陷波滤波仅支持 20 SPS 模式。")
            return
        try:
            payload = cmd_set_preset(
                GAIN_TO_CODE[gain],
                SPS_TO_DR_CODE[sps],
                short_mode=short_mode,
                vref_mode=vref_mode,
                filter_50_60=filter_50_60,
                swap_polarity=swap_pol,
            )
        except ValueError as exc:
            messagebox.showerror("参数错误", str(exc))
            return
        self._on_clear_wave()
        self._send_cmd(payload, f"已下发配置: Gain={gain}x, {sps} SPS, VREF={vref_mode}")

    def _on_reset_stats(self):
        self.host_missed_pkts = 0
        self.last_seq = None
        self._send_cmd(cmd_reset_stats(), "已重置统计计数")

    def _on_clear_wave(self):
        self.wave_codes.clear()
        self.wave_mv_v.clear()
        self.wave_uv.clear()

    def _on_toggle_csv(self):
        if self.csv_file is not None:
            self.csv_file.close()
            self.csv_file = None
            self.csv_writer = None
            self.btn_csv.config(text="开始录制 CSV")
            self.status_msg.set(f"CSV 录制已停止，共写入 {self.csv_rows} 行。")
            return

        path = filedialog.asksaveasfilename(
            title="保存原始应变数据 CSV",
            defaultextension=".csv",
            filetypes=[("CSV 文件", "*.csv")],
            initialfile=f"bccpm_strain_{time.strftime('%Y%m%d_%H%M%S')}.csv",
        )
        if not path:
            return
        self.csv_file = open(path, "w", newline="", encoding="utf-8")
        self.csv_writer = csv.writer(self.csv_file)
        self.csv_writer.writerow(
            ["host_s", "seq", "device_ts_us", "raw_code", "ratio_mv_v", "voltage_uv", "gain", "sps", "vref_code", "flags"]
        )
        self.csv_t0 = time.monotonic()
        self.csv_rows = 0
        self.btn_csv.config(text="停止录制 CSV")
        self.status_msg.set(f"正在录制 CSV: {path}")

    def _on_capture_cal_point(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先连接设备并确保数据正在采集。")
            return
        if self.capturing_point:
            return
        try:
            float(self.mass_var.get())
            int(self.cycle_var.get())
            dur = float(self.setup_vars["capture_sec"].get())
            if dur < 0.5 or dur > 60.0:
                raise ValueError("采集时长需在 0.5 ~ 60 秒之间")
            self._get_setup()
        except ValueError as exc:
            messagebox.showerror("参数错误", f"输入参数无效: {exc}")
            return

        self.capturing_point = True
        self.capture_mode = "cal"
        self.capture_codes = []
        self.capture_gain = self.last_gain
        self.capture_sps = self.last_sps
        self.capture_vref_code = self.last_vref_code
        self.capture_duration = dur
        self.capture_deadline = time.monotonic() + dur
        self.btn_capture.config(state=tk.DISABLED)
        self.capture_prog["value"] = 0
        self.status_msg.set(f"正在采集标定点 ({dur:.1f}s)，请保持曲柄和砝码静止...")

    def _on_capture_thermal_point(self):
        if not self.connected:
            messagebox.showwarning("提示", "请先连接设备。")
            return
        if self.capturing_point:
            return
        t_str = self.temp_input_var.get().strip()
        if t_str:
            try:
                float(t_str)
            except ValueError:
                messagebox.showerror("参数错误", "温度请输入有效数字或留空。")
                return
        elif self.last_status is None or self.last_status.temp_c is None:
            messagebox.showwarning("提示", "尚未获取芯片温度，请先在首页点击“测芯片温度”，或手动输入温度。")
            return

        dur = max(1.0, float(self.setup_vars["capture_sec"].get()))
        self.capturing_point = True
        self.capture_mode = "thermal"
        self.capture_codes = []
        self.capture_gain = self.last_gain
        self.capture_sps = self.last_sps
        self.capture_vref_code = self.last_vref_code
        self.capture_duration = dur
        self.capture_deadline = time.monotonic() + dur
        self.status_msg.set(f"正在采集无载温度零点 ({dur:.1f}s)...")

    def _finish_capture(self):
        self.capturing_point = False
        self.btn_capture.config(state=tk.NORMAL)
        self.capture_prog["value"] = 100

        if len(self.capture_codes) < 5:
            messagebox.showerror("采集失败", "捕获样本不足 5 点，请确认设备已启动采集。")
            return

        setup = self._get_setup()
        if self.capture_mode == "cal":
            mass = float(self.mass_var.get())
            direction = self.dir_var.get()
            cycle = int(self.cycle_var.get())
            temp_c = self.last_status.temp_c if self.last_status else None
            pt = make_calibration_point(
                point_id=self.next_point_id,
                mass_kg=mass,
                direction=direction,
                cycle=cycle,
                codes=self.capture_codes,
                gain=self.capture_gain,
                sps=self.capture_sps,
                setup=setup,
                vref_code=self.capture_vref_code,
                temp_c=temp_c,
            )
            self.next_point_id += 1
            self.points.append(pt)
            self._refresh_point_table()
            self.status_msg.set(
                f"已采集点 #{pt.point_id}: {pt.direction} {pt.mass_kg:.2f} kg -> {pt.ratio_mv_v:.5f} mV/V (N={pt.sample_count})"
            )
            if len(self.points) >= 2:
                try:
                    self._on_compute_calibration(silent=True)
                except Exception:
                    pass
        else:
            t_str = self.temp_input_var.get().strip()
            temp_c = float(t_str) if t_str else float(self.last_status.temp_c)
            stats = summarize_samples(
                self.capture_codes,
                gain=self.capture_gain,
                sps=self.capture_sps,
                vref_code=self.capture_vref_code,
                vref_v=setup.vexc_nominal_v,
            )
            tp = ThermalPoint(
                temp_c=temp_c,
                zero_ratio_mv_v=stats["ratio_mv_v"],
                zero_code=stats["trimmed_mean_code"],
                gain=self.capture_gain,
                std_mv_v=stats["std_mv_v"],
                sample_count=len(self.capture_codes),
            )
            self.thermal_points.append(tp)
            self._refresh_thermal_table()
            self.status_msg.set(f"已采集温漂点: {tp.temp_c:.2f} °C -> {tp.zero_ratio_mv_v:.5f} mV/V")

    def _refresh_point_table(self):
        for item in self.pt_tree.get_children():
            self.pt_tree.delete(item)
        for p in self.points:
            self.pt_tree.insert(
                "",
                tk.END,
                iid=str(p.point_id),
                values=(
                    p.point_id,
                    p.cycle,
                    p.direction,
                    f"{p.mass_kg:.3f}",
                    f"{p.torque_nm:.3f}",
                    f"{p.ratio_mv_v:.5f}",
                    f"{p.trimmed_mean_code:.1f}",
                    f"{p.std_mv_v:.5f}",
                    f"{p.temp_c:.1f}" if p.temp_c is not None else "--",
                    p.sample_count,
                ),
            )

    def _refresh_thermal_table(self):
        for item in self.temp_tree.get_children():
            self.temp_tree.delete(item)
        for tp in self.thermal_points:
            self.temp_tree.insert(
                "",
                tk.END,
                values=(
                    f"{tp.temp_c:.2f}",
                    f"{tp.zero_ratio_mv_v:.5f}",
                    f"{tp.zero_code:.1f}",
                    f"{tp.gain}x",
                    f"{tp.std_mv_v:.5f}",
                    tp.sample_count,
                    tp.timestamp_iso,
                ),
            )

    def _on_delete_point(self):
        sel = self.pt_tree.selection()
        if not sel:
            return
        ids = {int(s) for s in sel}
        self.points = [p for p in self.points if p.point_id not in ids]
        self._refresh_point_table()

    def _on_clear_points(self):
        self.points.clear()
        self.cal_result = None
        self.next_point_id = 1
        self._refresh_point_table()
        self.report_text.delete("1.0", tk.END)
        self.cal_canvas.delete("all")

    def _on_compute_calibration(self, silent: bool = False):
        try:
            setup = self._get_setup()
            mode = self.fit_mode_var.get()
            res = fit_calibration(
                self.points,
                setup,
                use_weighted=(mode == "WLS"),
                zero_anchored=(mode == "Zero-Anchored OLS"),
            )
        except Exception as exc:
            if not silent:
                messagebox.showerror("标定计算失败", str(exc))
            return

        self.cal_result = res
        self._render_report(res, setup)
        self._draw_cal_plot(res)

    def _render_report(self, r: CalibrationResult, setup: CalibrationSetup):
        lines = [
            f"=== 标定结果 ({r.method}, N={r.point_count}) ===",
            f"综合判定:      {'[PASS 合格]' if r.passed else '[CHECK 需核查警告]'}",
            f"灵敏度斜率 S:  {r.slope_nm_per_mv_v:+.6f} N·m/(mV/V)",
            f"零点偏置 r0:   {r.zero_ratio_mv_v:+.6f} mV/V ({r.zero_offset_pct_fs:+.2f}% FS @ {r.ref_gain}x)",
            f"信号极性:      {'+1 (正向)' if r.polarity > 0 else '-1 (反向)'}",
            f"计数灵敏度:    {r.counts_per_nm:+.2f} counts/(N·m) @ {r.ref_gain}x",
            f"微应变灵敏度:  {r.microstrain_per_nm:.2f} µε/(N·m) ({setup.bridge_type}, GF={setup.gauge_factor})",
            "",
            "--- 计量学指标 ---",
            f"R² 决定系数:   {r.r_squared:.6f}  ({'OK' if r.checks.get('r_squared') else 'FAIL'})",
            f"RMSE 均方根:   {r.rmse_nm:.4f} N·m",
            f"非线性误差:    {r.nonlinearity_pct_fs:.3f} %FS  ({'OK' if r.checks.get('nonlinearity') else 'FAIL'})",
            f"迟滞误差:      {r.hysteresis_pct_fs:.3f} %FS" if r.hysteresis_pct_fs is not None else "迟滞误差:      N/A (需加/卸载成对点)",
            f"重复性误差:    {r.repeatability_pct_fs:.3f} %FS" if r.repeatability_pct_fs is not None else "重复性误差:    N/A (需多轮循环)",
            f"零回差:        {r.zero_return_pct_fs:.3f} %FS" if r.zero_return_pct_fs is not None else "零回差:        N/A (需起止零点)",
        ]
        if r.crosstalk_max_pct is not None:
            lines.append(f"串扰比(最大):  {r.crosstalk_max_pct:.2f} %")
        lines.extend([
            "",
            "--- 噪声与量程裕度 ---",
            f"零点噪声:      {r.zero_noise_rms_uv:.3f} µV RMS" if r.zero_noise_rms_uv is not None else "零点噪声:      N/A",
            f"等效扭矩噪声:  {r.torque_noise_rms_nm:.4f} N·m RMS" if r.torque_noise_rms_nm is not None else "等效扭矩噪声:  N/A",
            (
                f"90rpm 功率底噪: {r.power_noise_90rpm_1x_w:.2f} W (单侧) / {r.power_noise_90rpm_2x_w:.2f} W (×2)"
                if r.power_noise_90rpm_1x_w is not None
                else "90rpm 功率底噪: N/A"
            ),
            f"当前饱和量程:  [{r.full_scale_torque_neg_nm:.1f}, +{r.full_scale_torque_pos_nm:.1f}] N·m @ {r.ref_gain}x",
            f"推荐 PGA 增益: {r.recommended_gain}x (覆盖 {setup.rated_torque_nm:.0f} N·m 且 <80%FS)",
        ])
        if r.warnings:
            lines.append("")
            lines.append("--- 告警与建议 ---")
            for w in r.warnings:
                lines.append(f"! {w}")

        self.report_text.delete("1.0", tk.END)
        self.report_text.insert("1.0", "\n".join(lines))

    def _on_fit_thermal(self):
        try:
            slope = self.cal_result.slope_nm_per_mv_v if self.cal_result else None
            res = fit_thermal_drift(self.thermal_points, slope_nm_per_mv_v=slope)
        except Exception as exc:
            messagebox.showerror("温漂拟合失败", str(exc))
            return
        self.thermal_result = res
        txt = [
            f"=== 温度零漂线性拟合 (N={res.point_count}, T_ref={res.ref_temp_c:.1f} °C) ===",
            f"25 °C 零点 r0(25): {res.r0_at_ref_mv_v:+.6f} mV/V",
            f"温度系数 α_T:      {res.alpha_mv_v_per_c:+.6e} (mV/V)/°C",
            f"拟合 R²:           {res.r_squared:.6f}",
        ]
        if res.alpha_nm_per_c is not None:
            txt.append(f"等效扭矩温漂:      {res.alpha_nm_per_c:+.4f} N·m/°C")
        self.temp_result_text.delete("1.0", tk.END)
        self.temp_result_text.insert("1.0", "\n".join(txt))

    def _on_clear_thermal(self):
        self.thermal_points.clear()
        self.thermal_result = None
        self._refresh_thermal_table()
        self.temp_result_text.delete("1.0", tk.END)

    def _on_load_json(self):
        path = filedialog.askopenfilename(title="加载标定 JSON 文件", filetypes=[("JSON 文件", "*.json")])
        if not path:
            return
        try:
            doc = json.loads(Path(path).read_text(encoding="utf-8"))
            for key, val in doc.get("setup", {}).items():
                if key in self.setup_vars:
                    self.setup_vars[key].set(str(val))
            self.points = [CalibrationPoint(**p) for p in doc.get("points", [])]
            self.next_point_id = max((p.point_id for p in self.points), default=0) + 1
            self.thermal_points = [ThermalPoint(**tp) for tp in (doc.get("thermal_points") or [])]
            self._refresh_point_table()
            self._refresh_thermal_table()
            if len(self.points) >= 2:
                self._on_compute_calibration(silent=True)
            self.status_msg.set(f"已加载 {len(self.points)} 个标定点: {path}")
        except Exception as exc:
            messagebox.showerror("加载失败", str(exc))

    def _on_export_json(self):
        if self.cal_result is None:
            messagebox.showwarning("提示", "请先点击“计算标定结果”。")
            return
        path = filedialog.asksaveasfilename(
            title="导出 JSON 标定报告",
            defaultextension=".json",
            filetypes=[("JSON 文件", "*.json")],
            initialfile=f"calibration_{self.setup_vars['crank_id'].get()}_{time.strftime('%Y%m%d')}.json",
        )
        if not path:
            return
        setup = self._get_setup()
        Path(path).write_text(
            export_result_json(self.cal_result, self.points, setup, self.thermal_result, self.thermal_points),
            encoding="utf-8",
        )
        self.status_msg.set(f"已导出 JSON 标定报告: {path}")

    def _on_export_header(self):
        if self.cal_result is None:
            messagebox.showwarning("提示", "请先点击“计算标定结果”。")
            return
        path = filedialog.asksaveasfilename(
            title="导出固件 C 标定头文件",
            defaultextension=".h",
            filetypes=[("C Header", "*.h")],
            initialfile="strain_cal_params.h",
        )
        if not path:
            return
        setup = self._get_setup()
        Path(path).write_text(
            export_c_header(self.cal_result, setup, self.thermal_result),
            encoding="utf-8",
        )
        self.status_msg.set(f"已导出 C 头文件: {path}")

    # ------------------------------------------------------------------ Event Loop
    def _poll_events(self):
        try:
            while True:
                ev, payload = self.events.get_nowait()
                if ev == "connected":
                    self.connected = True
                    self.btn_conn.config(state=tk.NORMAL, text="断开")
                    self.conn_label.config(text=f"已连接 ({payload})", foreground="#15803d")
                    self.status_msg.set(f"已连接 {payload}，Notify 已订阅，TPS22917 桥路已开启。")
                elif ev == "disconnected":
                    self.connected = False
                    self.btn_conn.config(state=tk.NORMAL, text="连接")
                    self.conn_label.config(text="未连接", foreground="#777")
                    self.status_msg.set(str(payload))
                elif ev == "status":
                    self._handle_status(payload)
                elif ev == "data":
                    self._handle_data(payload)
                elif ev == "task_ok":
                    cb, res = payload
                    cb(res)
                elif ev == "error":
                    self.btn_scan.config(state=tk.NORMAL)
                    self.btn_conn.config(state=tk.NORMAL)
                    self.status_msg.set(f"错误: {payload}")
        except queue.Empty:
            pass

        if self.capturing_point:
            rem = self.capture_deadline - time.monotonic()
            pct = max(0.0, min(100.0, 100.0 * (1.0 - rem / max(self.capture_duration, 0.1))))
            self.capture_prog["value"] = pct
            if rem <= 0:
                self._finish_capture()

        self.root.after(40, self._poll_events)

    def _handle_status(self, st: StrainStatus):
        self.last_status = st
        self.last_gain = st.gain
        self.last_sps = st.nominal_sps
        self.last_vref_code = st.vref_code
        t_str = f"{st.temp_c:.2f}" if st.temp_c is not None else "--"
        off_str = f"{st.short_offset_code}" if st.short_offset_code is not None else "--"
        err_str = f" | ERR={st.last_err}" if st.last_err != 0 else ""
        self.hw_status_var.set(
            f"状态: {st.state_name} | REG: [{st.regs_hex}] | {st.mux_name} | {st.gain}x / {st.nominal_sps:.0f}SPS | "
            f"温度: {t_str} °C | 短接零偏: {off_str} | 样本/MCU丢包: {st.sample_count}/{st.drop_count}{err_str}"
        )

    def _handle_data(self, pkt: StrainPacket):
        now = time.monotonic()
        if self.last_seq is not None:
            gap = (pkt.seq - self.last_seq - 1) & 0xFFFF
            if gap > 0:
                self.host_missed_pkts += gap
        self.last_seq = pkt.seq

        if pkt.gain != self.wave_gain:
            self._on_clear_wave()
            self.wave_gain = pkt.gain

        self.last_gain = pkt.gain
        self.last_sps = pkt.nominal_sps
        self.last_vref_code = pkt.vref_code

        vexc = 2.048 if pkt.vref_code == 0 else float(self.setup_vars["vexc_nominal_v"].get() or 3.0)
        dt_us = 1e6 / pkt.nominal_sps

        for idx, raw in enumerate(pkt.samples):
            mv_v = code_to_mv_per_v(raw, pkt.gain)
            uv = code_to_uv(raw, pkt.gain, vexc)
            self.wave_codes.append(raw)
            self.wave_mv_v.append(mv_v)
            self.wave_uv.append(uv)
            self.recent_sample_times.append(now)

            if self.capturing_point:
                self.capture_codes.append(raw)
                self.capture_gain = pkt.gain
                self.capture_sps = pkt.nominal_sps
                self.capture_vref_code = pkt.vref_code

            if self.csv_writer is not None:
                self.csv_writer.writerow(
                    [
                        f"{now - self.csv_t0:.4f}",
                        pkt.seq,
                        int(pkt.ts_us + idx * dt_us),
                        raw,
                        f"{mv_v:.6f}",
                        f"{uv:.3f}",
                        pkt.gain,
                        int(pkt.nominal_sps),
                        pkt.vref_code,
                        pkt.flags,
                    ]
                )
                self.csv_rows += 1

        if pkt.saturated:
            self.live_vars["sat_warn"].set("SATURATED (满量程饱和!)")
        elif pkt.short_mode:
            self.live_vars["sat_warn"].set("内部短接自检模式 (MUX=0xE)")
        elif pkt.adc_error:
            self.live_vars["sat_warn"].set("ADC 通信异常")
        else:
            self.live_vars["sat_warn"].set("正常")

    # ------------------------------------------------------------------ Drawing
    def _refresh_visuals(self):
        if len(self.recent_sample_times) >= 2:
            span = self.recent_sample_times[-1] - self.recent_sample_times[0]
            real_sps = (len(self.recent_sample_times) - 1) / span if span > 0.05 else 0.0
        else:
            real_sps = 0.0
        self.rate_label.config(text=f"速率: {real_sps:.1f} SPS | 丢包: {self.host_missed_pkts}")

        if self.wave_codes:
            win = list(self.wave_codes)[-200:]
            vexc = 2.048 if self.last_vref_code == 0 else float(self.setup_vars["vexc_nominal_v"].get() or 3.0)
            stats = summarize_samples(win, gain=self.last_gain, sps=self.last_sps, vref_code=self.last_vref_code, vref_v=vexc)
            self.live_vars["latest_code"].set(f"{win[-1]:+d}")
            self.live_vars["mean_code"].set(f"{stats['trimmed_mean_code']:+.1f}")
            self.live_vars["ratio_mv_v"].set(f"{stats['ratio_mv_v']:+.5f}")
            self.live_vars["rms_uv"].set(f"{stats['rms_uv']:.3f}")
            self.live_vars["p2p_uv"].set(f"{stats['p2p_uv']:.3f}")
            self.live_vars["fs_pct"].set(f"{stats['fs_percent']:+.2f} %")
            if self.cal_result is not None:
                tau = self.cal_result.slope_nm_per_mv_v * (stats["ratio_mv_v"] - self.cal_result.zero_ratio_mv_v)
                p90 = tau * (2.0 * math.pi * 90.0 / 60.0)
                self.live_vars["live_torque"].set(f"{tau:+.2f} N·m")
                self.live_vars["live_power90"].set(f"{p90:+.1f} / {2 * p90:+.1f} W")
            else:
                self.live_vars["live_torque"].set("未标定")
                self.live_vars["live_power90"].set("未标定")

        self.live_vars["csv_state"].set(f"录制中 ({self.csv_rows} 行)" if self.csv_writer else "未录制")
        self._draw_wave()
        self.root.after(100, self._refresh_visuals)

    def _draw_wave(self):
        c = self.wave_canvas
        w = c.winfo_width()
        h = c.winfo_height()
        if w < 60 or h < 60:
            return
        c.delete("all")

        unit = self.unit_var.get()
        if unit == "Raw Code":
            vals = list(self.wave_codes)
        elif unit == "uV":
            vals = list(self.wave_uv)
        elif unit == "Torque (N·m)" and self.cal_result is not None:
            r0 = self.cal_result.zero_ratio_mv_v
            s = self.cal_result.slope_nm_per_mv_v
            vals = [s * (x - r0) for x in self.wave_mv_v]
        else:
            vals = list(self.wave_mv_v)

        pad_l, pad_r, pad_t, pad_b = 72, 16, 18, 24
        pw = max(1, w - pad_l - pad_r)
        ph = max(1, h - pad_t - pad_b)

        for i in range(5):
            y = pad_t + ph * i / 4.0
            c.create_line(pad_l, y, w - pad_r, y, fill="#242c35", dash=(2, 4))

        if len(vals) < 2:
            c.create_text(w / 2, h / 2, text="等待应变数据流...", fill="#8899aa", font=("Microsoft YaHei", 11))
            return

        vmin, vmax = min(vals), max(vals)
        span = vmax - vmin
        if span < 1e-9:
            span = max(abs(vmax) * 0.05, 1e-4)
        lo = vmin - span * 0.12
        hi = vmax + span * 0.12
        denom = hi - lo

        for i in range(5):
            y = pad_t + ph * i / 4.0
            v = hi - denom * i / 4.0
            fmt = f"{v:.1f}" if unit == "Raw Code" else f"{v:.4f}"
            c.create_text(pad_l - 6, y, text=fmt, anchor=tk.E, fill="#9cb0c4", font=("Consolas", 8))

        n = len(vals)
        coords = []
        for idx, v in enumerate(vals):
            x = pad_l + pw * idx / max(1, n - 1)
            y = pad_t + ph * (hi - v) / denom
            coords.extend((x, y))

        c.create_line(*coords, fill="#38bdf8", width=1.6)
        c.create_text(
            w - pad_r - 4, pad_t + 4,
            text=f"{unit} | N={n} | Gain={self.wave_gain}x",
            anchor=tk.NE, fill="#e2e8f0", font=("Consolas", 9),
        )

    def _draw_cal_plot(self, res: CalibrationResult):
        c = self.cal_canvas
        c.update_idletasks()
        w = max(c.winfo_width(), 320)
        h = max(c.winfo_height(), 240)
        c.delete("all")

        pts = [p for p in self.points if p.direction != "crosstalk"]
        if len(pts) < 2:
            return

        pad_l, pad_r, pad_t, pad_b = 58, 18, 22, 34
        pw = max(1, w - pad_l - pad_r)
        ph = max(1, h - pad_t - pad_b)

        xs = [p.ratio_mv_v for p in pts]
        ys = [p.torque_nm for p in pts]
        xmin, xmax = min(xs), max(xs)
        ymin, ymax = min(ys), max(ys)
        dx = max(xmax - xmin, 1e-6)
        dy = max(ymax - ymin, 1e-3)
        x0, x1 = xmin - 0.1 * dx, xmax + 0.1 * dx
        y0, y1 = ymin - 0.1 * dy, ymax + 0.1 * dy

        def sx(x):
            return pad_l + pw * (x - x0) / (x1 - x0)

        def sy(y):
            return pad_t + ph * (y1 - y) / (y1 - y0)

        for i in range(5):
            yy = pad_t + ph * i / 4.0
            yv = y1 - (y1 - y0) * i / 4.0
            c.create_line(pad_l, yy, w - pad_r, yy, fill="#242c35", dash=(2, 4))
            c.create_text(pad_l - 6, yy, text=f"{yv:.1f}", anchor=tk.E, fill="#9cb0c4", font=("Consolas", 8))
        c.create_rectangle(pad_l, pad_t, w - pad_r, h - pad_b, outline="#475569")
        c.create_text(w / 2, h - 10, text="电桥输出比值 (mV/V)", fill="#cbd5e1", font=("Microsoft YaHei", 8))

        ly0 = res.slope_nm_per_mv_v * (x0 - res.zero_ratio_mv_v)
        ly1 = res.slope_nm_per_mv_v * (x1 - res.zero_ratio_mv_v)
        c.create_line(sx(x0), sy(ly0), sx(x1), sy(ly1), fill="#f59e0b", width=2)

        colors = {"zero": "#94a3b8", "load": "#38bdf8", "unload": "#4ade80", "reverse": "#f472b6"}
        for p in pts:
            px, py = sx(p.ratio_mv_v), sy(p.torque_nm)
            col = colors.get(p.direction, "#ffffff")
            c.create_oval(px - 4, py - 4, px + 4, py + 4, fill=col, outline="#0f172a")

        c.create_text(
            pad_l + 6, pad_t + 6,
            text=f"R²={res.r_squared:.6f} | NL={res.nonlinearity_pct_fs:.2f}%FS  (蓝=加载 绿=卸载 灰=零点)",
            anchor=tk.NW, fill="#e2e8f0", font=("Consolas", 8),
        )

    def _on_close(self):
        if self.csv_file is not None:
            self.csv_file.close()
            self.csv_file = None
        try:
            fut = asyncio.run_coroutine_threadsafe(self.ble.disconnect(), self.loop)
            fut.result(timeout=4)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.root.destroy()


def main():
    root = tk.Tk()
    StrainCalibrationApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
