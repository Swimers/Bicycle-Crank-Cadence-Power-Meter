# BCCPM 应变片采集与静态扭矩标定工具

本工具配套 `Software/nRF52832_BCCPM_V1.3.5`（BCCPM V1.3.2，开启 `CONFIG_BCCPM_STRAIN_ONLY_MODE=y`），通过 BLE GATT 接收 **TPS22917 开关激励 + ADS1220 24 位比例式采样** 数据，完成实时波形观测、底噪体检、多点静态砝码标定、温漂拟合以及带 CRC32 的固件参数导出。

---

## 一、快速启动

### 1. 图形界面（Windows + Python 3.10+）

双击 `start.cmd`，或在 PowerShell 中执行：

```powershell
cd D:\Documents\GitHub\CadenceSensor\Tools\Strain_Calibration
.\start.ps1
```

也可直接复用 `Tools\BLE_NUS\.venv`：

```powershell
& ..\BLE_NUS\.venv\Scripts\python.exe app.py
```

### 2. 命令行工具（无头录制与离线重算）

```powershell
# 扫描 BCCPM 设备（广播名 CadenceBCCPM）
.\.venv\Scripts\python.exe cli.py scan

# 读取 ADS1220 状态、寄存器、片内温度与内部短接零偏
.\.venv\Scripts\python.exe cli.py info --address AA:BB:CC:DD:EE:FF --temp --offset 16

# 以 64x / 90 SPS / REFP0-REFN0 比例参考录制 30 秒原始数据到 CSV
.\.venv\Scripts\python.exe cli.py record --address AA:BB:CC:DD:EE:FF --gain 64 --sps 90 --vref refp0 --duration 30 --out zero_noise.csv

# 离线重算已有标定 JSON 并导出固件 C 头文件
.\.venv\Scripts\python.exe cli.py analyze --input calibration_BCCPM-001.json --out-header strain_cal_params.h
```

---

## 二、BLE GATT 协议说明（BCCPM Application 层）

BCCPM 应变采集固件**完整保留原有 `ble_dfu` 广播（设备名 `CadenceBCCPM`、广播 UUID `85b8f1a0-c8ed-4be7-a48f-47d72e308066`）**，因此 `Tools/BLE_OTA` 仍可直接识别为 `业务 / GATT` 并通过 `OTA ENTER` 进入 `CadenceDFU` 完成升级，无需 SWD 介入。

在此基础上，应用层新增自定义应变采集服务：

| 项 | UUID | 权限 | 说明 |
|---|---|---|---|
| **Strain Service** | `85b8f200-c8ed-4be7-a48f-47d72e308066` | Primary | 与 `dfu_service` 共存 |
| **Data** | `85b8f201-c8ed-4be7-a48f-47d72e308066` | `NOTIFY` | 11–20 字节二进制采样批包（兼容默认 ATT MTU 23） |
| **Control** | `85b8f202-c8ed-4be7-a48f-47d72e308066` | `WRITE`（有响应） | 启停采集/桥路开关、在线改增益/速率/MUX/参考、测温度/短接零偏 |
| **Status** | `85b8f203-c8ed-4be7-a48f-47d72e308066` | `READ \| NOTIFY` | 20 字节状态快照（回读 REG0–REG3、错误码、片内温度、短接零偏、统计） |

### 1. 默认硬件与寄存器配置（BCCPM V1.3.2）

- **桥路电源控制**：`BR_ON`（P0.15 → TPS22917）默认关闭；客户端订阅 Data Notify 或下发 `START_STREAM` 时自动开启 TPS22917、等待 `100 ms` 稳定、发送一次 `START/SYNC` 并丢弃首样后进入 DRDY# 中断连续采样；停止采集或 BLE 断开时自动 `POWERDOWN` 并关闭 TPS22917（消除 8.57 mA 静态桥耗）。
- **默认寄存器**：`0C 44 40 00`
  - `REG0 = 0x0C`：`AIN0 − AIN1`，PGA `64x`（3.0 V 参考下满量程 `±46.875 mV`；实板焊接初测零偏约 `+2.4 mV`，仅占 `+5.1% FS`）
  - `REG1 = 0x44`：Normal 模式、`90 SPS`、连续转换（`CM = 1`）
  - `REG2 = 0x40`：外部 `REFP0 / REFN0` 比例式参考（直接跟踪 TPS22917 桥路激励电压），50/60 关，PSW 关，IDAC 关
  - `REG3 = 0x00`：独立 `DRDY#`（P0.20）

### 2. Data 通知包格式（11–20 字节，小端）

| 偏移 | 长度 | 类型 | 字段说明 |
|---:|---:|---|---|
| 0 | 2 | `uint16` | `seq`：数据包序号（用于上位机实时检测丢包） |
| 2 | 4 | `uint32` | `ts_us`：本包首样本 `DRDY#` 下降沿微秒时间戳 |
| 6 | 1 | `uint8` | `flags`：高 4 位 `count`（1..4 样本数）；低 4 位 `bit0=ADC错误, bit1=满量程饱和, bit2=内部短接, bit3=反相` |
| 7 | 1 | `uint8` | `cfg_tag`：`bit[2:0]=gain_code, bit[5:3]=dr_code, bit[7:6]=vref_code` |
| 8 | `3×N` | `int24` | `samples[0..N-1]`：24 位有符号二进制补码（小端，`-8388608..+8388607`） |

### 3. Control 控制命令

| Opcode | 帧内容 | 功能 |
|---|---|---|
| `0x01` | `[0x01]` | 开启 TPS22917、延时稳定并启动 ADS1220 连续采集与 GATT 转发 |
| `0x02` | `[0x02]` | 停止采集、ADS1220 `POWERDOWN` 并关闭 TPS22917 |
| `0x03` | `[0x03, r0, r1, r2, r3]` | 校验并写入 4 字节寄存器（写后回读比对，拒绝非法位及未接线的 `REFP1`） |
| `0x04` | `[0x04, gain_code, dr_code, mode_flags]` | 快捷配置：`bit0=内部短接 MUX=0xE, bit1=内部 2.048V 参考, bit2=50/60Hz 陷波(仅20SPS), bit3=AIN1-AIN0 反相, bit4=AVDD-AVSS 参考`（默认 `bit1=bit4=0` 为 `REFP0/REFN0`） |
| `0x05` | `[0x05]` | 单次测量 ADS1220 片内温度（`TS=1`，0.01 °C 分辨率）并通知 Status |
| `0x06` | `[0x06, avg_count(1..64)]` | 切至 `MUX=0xE` 丢首样平均 `avg_count` 点更新内部短接零偏并恢复原配置 |
| `0x07` | `[0x07]` | 重置样本计数、丢包计数与包序号 |

---

## 三、完整应变片标定流程（SOP）

### 阶段 0：上电热平衡与硬件底噪体检

1. **连接并开启电桥预热 3–5 分钟**：连接 `CadenceBCCPM` 后，TPS22917 自动开启（350 Ω 桥路在 3.0 V 下约耗 8.57 mA / 25.7 mW）。静置预热 3–5 分钟消除电阻自热初漂，可同步录制 CSV 观察零点建立时间。
2. **核查寄存器与链路**：确认状态栏为 `STREAMING (Bridge ON) | REG: [0C 44 40 00] | 64x / 90SPS`，速率稳定约 90 SPS 且无丢包、无 `ERR`。
3. **电子底噪自检（`MUX=0xE` 内部短接）**：
   - 切至 `内部短接自检 (MUX=0xE)` 并点击 **应用配置**，观察/录制 10–30 秒。
   - 核查 **RMS 噪声**（90 SPS、Gain=64/128 时目标约 0.2–0.8 µV RMS）；若偏大，可对比 `REFP0/REFN0` 与 `内部 2.048V` 及不同 nPM1100 供电状态定位干扰源。
   - 点击 **测内部短接零偏(16点)** 记录 ADC 自身失调。
4. **切回真实电桥检查初始零偏**：
   - 切回 `AIN0-AIN1 正常电桥` 与 `REFP0/REFN0 (TPS22917 比例式)`，无载静置 10 秒。
   - 核查 `%FS` 占用（建议 `< ±40% FS`；当前实板约 +2.4 mV 对应 Gain=64x 仅 `+5.1% FS`，有余量可后续评估 128x）。

### 阶段 1：机械装夹与预加载跑合

1. **刚性固定曲柄**：锁死中轴/传动端，水平尺调至 **0° 水平**（如有残余倾角，填入“曲柄水平倾角”自动做 $\cos\theta$ 修正）。
2. **精确测量力臂 $L$**：量取中轴旋转中心到砝码挂点（脚踏轴孔中心）的垂距 $L$（如 170.0 / 172.5 / 175.0 mm）。
3. **预加载 2–3 次**：挂上约 100% 标定满载砝码（如 20–30 kg），稳态 5 秒后卸下，重复 2–3 次，消除胶层初蠕变与夹具微滑移。

### 阶段 2：多点加/卸载循环采集

1. 切换至 **“2. 静态多点标定与分析”**，核对 `曲柄力臂长度`、当地重力加速度 $g$（默认 `9.80665`，可按当地纬度修改）、`电桥类型`（V1.3.2 默认双片半桥 `half`，若已改四片全桥选 `full`）、`应变片 GF`（箔式片通常 `2.0`）。
2. 按 **0% → 25% → 50% → 75% → 100% → 75% → 50% → 25% → 0%** 顺序执行 **2–3 轮**（砝码质量务必计入吊带/挂钩皮重）：
   - 每次加减砝码后等待 **2–3 秒** 消除摆动。
   - 选择对应 `阶段/方向`（起止零点选 `zero`，递增选 `load`，递减选 `unload`）及 `轮次`，点击 **采集当前标定点**（默认 3 s ≈ 270 样本）。
3. **（可选）反向载荷与串扰验证**：
   - 反向弯矩选 `reverse`；沿曲柄轴向（径向力）或侧向施力选 `crosstalk`（不参与弯曲斜率拟合，单独计算串扰百分比）。

### 阶段 3：回归分析、验收与导出

1. 点击 **计算标定结果**，对照工程首轮验收标准检查：
   - $R^2 \ge 0.999$
   - 非线性误差 $\le 1.0\%\text{FS}$
   - 迟滞误差 $\le 1.0\%\text{FS}$
   - 零回差 $\le 1.0\%\text{FS}$
   - 核对 **90 RPM 等效功率底噪**（目标约 $\le 1\text{ W}$）以及 **推荐 PGA 增益**（保证 $|r_0| + |\Delta r_{\text{rated}}| \le 80\%\text{FS}$）。
2. 导出 **JSON 标定报告** 归档原始点与计量指标，并导出 **固件 C 头文件（`strain_cal_params.h`，含 CRC32）** 供后续功率解算固件直接引用。

### 阶段 4：（可选）温度零漂标定

1. 切换至 **“3. 温度零漂标定”**，将无载曲柄在 2–3 个不同温度（如 0–10 °C、20–25 °C、40 °C）充分热平衡（≥ 20 分钟）。
2. 在各温度下采集无载零点（建议优先填入曲柄表面实测温度；片内温度主要反映芯片温升，仅作近似参考）。
3. 点击 **拟合温漂系数**，导出 JSON / C 头文件时将自动包含 $\alpha_T$ 与参考温度。

---

## 四、标定数学模型与算法

### 1. 比例式无量纲比值（抵消 TPS22917 与 VOUT 压降波动）

由于电桥激励与 `REFP0/REFN0` 均来自 TPS22917 输出，采用无量纲电桥输出比值 $r$（单位 $\text{mV/V}$）可一阶抵消激励电压漂移，且跨 PGA 增益不变：

$$
r = 1000 \cdot \frac{V_{\text{in}}}{V_{\text{ref}}} = \frac{1000 \cdot c}{2^{23} \cdot G} \quad [\text{mV/V}]
$$

单点稳态窗口取 **10% 双侧截尾均值（Trimmed Mean）** 作为中心值，同时计算样本标准差 $\sigma$ 与前后半段漂移以剔除摆动异常点。

### 2. 理论静态扭矩与线性回归

$$
\tau_i = m_i \cdot g \cdot L \cdot \cos\theta \quad [\text{N}\cdot\text{m}]
$$

拟合带符号灵敏度斜率 $S$ 与零点 $r_0$：

$$
\hat{\tau}(r) = S \cdot (r - r_0)
$$

工具提供三种拟合模式：
- **OLS（默认）**：普通最小二乘，同时估计最优斜率 $S$ 与回归零点 $r_0$。
- **WLS**：以各点样本方差倒数 $w_i = 1/\sigma_i^2$ 加权，降低抖动较大点的权重。
- **Zero-Anchored OLS**：锚定实测零点均值 $r_0 = \bar{r}_{\text{zero}}$，仅求过零点的最小二乘斜率。

### 3. 计量学误差与分辨率指标

- **非线性误差**：$\text{NL} = \max_i \frac{|\hat{\tau}_i - \tau_i|}{\tau_{\text{FS}}} \times 100\%$
- **迟滞误差**：同载荷质量 $m$ 下卸载均值与加载均值最大差值占电桥满跨度百分比：
  $$H = \frac{\max_m |\bar{r}_{\text{unload}}(m) - \bar{r}_{\text{load}}(m)|}{\Delta r_{\text{FS}}} \times 100\%$$
- **重复性误差**：多轮循环同一 $(m, \text{方向})$ 下极差占 $\Delta r_{\text{FS}}$ 百分比。
- **零回差**：末次零点与首次零点之差占 $\Delta r_{\text{FS}}$ 百分比。
- **功率底噪（90 RPM）**：$\sigma_\tau = |S|\cdot\sigma_{r,\text{zero}}$，$\sigma_P = \sigma_\tau \cdot \frac{2\pi \cdot 90}{60}$（同时报告单侧与 $\times 2$ 估算值）。
- **微应变灵敏度**：双有源半桥 $\varepsilon = \frac{2r}{GF}$，四有源全桥 $\varepsilon = \frac{r}{GF}$。
- **温度零漂补偿**：$r_0(T) = r_0(25^\circ\text{C}) + \alpha_T (T - 25^\circ\text{C})$，$\tau(r,T) = S \cdot (r - r_0(T))$。

---

## 五、单元测试

```powershell
cd D:\Documents\GitHub\CadenceSensor\Tools\Strain_Calibration
& ..\BLE_NUS\.venv\Scripts\python.exe -m unittest -v test_calibration.py
```
