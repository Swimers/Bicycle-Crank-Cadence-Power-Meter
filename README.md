# Bicycle Crank Cadence Power Meter

基于 nRF52832 的自行车曲柄踏频与功率计项目，包含 BCCPM V1.3 硬件、踏频固件、机械结构和调试工具。项目通过加速度计检测曲柄运动，并预留应变采集电路，用于后续扭矩与功率测量。

**当前状态：**踏频固件已实现 BLE 踏频、电量监测和无线升级；应变采集、扭矩标定及功率计算尚未在当前固件中实现。测量精度、续航和整机可靠性需以实测结果为准。

## 硬件

- [BCCPM V1.3 立创 EDA 专业版工程](Hardware/原理图/BCCPM_V1.3.eprj2)：当前硬件设计入口；具体连接、器件和 PCB 以该工程为准。
- nRF52832 负责数据处理与 BLE 通信，SC7A20H 用于曲柄运动检测；设计包含 ADS1220 应变采集及 nPM1100 电源管理电路。
- 单节锂电池供电，USB Type-C 用于供电和充电，SWD 用于烧录调试。
- [外壳](Hardware/PowerMeter-Enclosure/)与[曲柄快拆结构](Hardware/PowerMeter-QuickRelease/)提供 STEP、STL 和预览文件。

旧版本工程及 [Doc](Doc/) 中的设计和评审记录可供参考，但不能替代 V1.3 工程及实物核对。投板前请从同一版本工程重新导出制造资料，并完成 ERC、DRC、封装、射频及电源检查。

## 固件

当前固件位于 [Software/nRF52832_CadanceSensor](Software/nRF52832_CadanceSensor/README.md)，基于 nRF Connect SDK 3.2.4，目标板为 `cadence_sensor/nrf52832`。

- 以 100 Hz 采集 SC7A20H 数据，识别曲柄整圈事件，检测范围约 20–240 rpm。
- 以 `CadenceSensor` 广播，通过 BLE Cycling Speed and Cadence 服务（CSC，`0x1816`）提供踏频数据；码表或手机应用可订阅测量特征。
- 提供 BLE 电池服务、低电量提示和 Ship mode 关机；电量由电池电压估算。
- 支持 MCUboot 和常驻 Loader，通过 BLE OTA 更新业务固件。

当前样板电池检测使用基于单个实测工作点的开关压降补偿，低电阈值附近仍需验证；更换或修复 Q1 后应重新测量。当前构建使用 SDK 开发签名密钥，正式使用前需处理签名密钥。

### 构建与烧录

在固件目录运行 PowerShell，SDK 和工具链路径可通过脚本参数指定：

```powershell
cd Software/nRF52832_CadanceSensor
.\scripts\build.ps1
$ncsPython = 'C:/ncs/toolchains/fd21892d0f/opt/bin/python.exe'
& $ncsPython -m pyocd list --probes
& $ncsPython .\scripts\probe.py flash --probe <探针ID> --hex .\build\merged.hex
```

将 `<探针ID>` 替换为实际探针 ID。构建、烧录、按键进入 Loader 及升级步骤详见[固件说明](Software/nRF52832_CadanceSensor/README.md)和 [BLE OTA 工具说明](Tools/BLE_OTA/README.md)。

## 仓库结构

```text
CadenceSensor/
├── Hardware/                  # EDA 工程、器件资料、外壳及快拆结构
├── Software/
│   ├── nRF52832_CadanceSensor/ # 当前踏频固件
│   ├── nRF52832_BCCPM_V1.1/   # 其他版本固件
│   └── nRF52832_Demo/         # 示例工程
├── Tools/                     # BLE OTA、BLE NUS 和 ANT 接收工具
├── Doc/                       # 设计文档与历史评审
├── LICENSE
└── THIRD_PARTY_NOTICES.md
```

## 许可

项目原创内容采用 [CadenceSensor Non-Commercial License 1.0](LICENSE)，允许按许可条款进行非商业学习、修改、分享和个人制作；商业使用须取得权利人另行书面授权。该许可不属于 OSI 定义的开源许可。厂商资料、库及其他第三方内容适用各自的许可，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
