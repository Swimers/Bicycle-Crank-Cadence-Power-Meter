"""BLE GATT protocol definitions and packet codecs for BCCPM Strain Acquisition mode."""
from __future__ import annotations

from dataclasses import dataclass
import struct
from typing import List, Optional

STRAIN_SERVICE_UUID = "85b8f200-c8ed-4be7-a48f-47d72e308066"
STRAIN_DATA_UUID = "85b8f201-c8ed-4be7-a48f-47d72e308066"
STRAIN_CTRL_UUID = "85b8f202-c8ed-4be7-a48f-47d72e308066"
STRAIN_STATUS_UUID = "85b8f203-c8ed-4be7-a48f-47d72e308066"
DFU_SERVICE_UUID = "85b8f1a0-c8ed-4be7-a48f-47d72e308066"

PROTO_VERSION = 1

STATE_IDLE = 0
STATE_STREAMING = 1
STATE_ERROR = 2
STATE_NAMES = {
    STATE_IDLE: "IDLE (Bridge OFF / Powerdown)",
    STATE_STREAMING: "STREAMING (Bridge ON)",
    STATE_ERROR: "ERROR",
}

FLAG_ADC_ERROR = 1 << 0
FLAG_SATURATED = 1 << 1
FLAG_SHORT_MODE = 1 << 2
FLAG_SWAPPED_POL = 1 << 3

PRESET_SHORT_MODE = 1 << 0
PRESET_VREF_INTERNAL = 1 << 1
PRESET_FILTER_50_60 = 1 << 2
PRESET_SWAP_POLARITY = 1 << 3
PRESET_VREF_AVDD = 1 << 4

CMD_START_STREAM = 0x01
CMD_STOP_STREAM = 0x02
CMD_SET_CONFIG = 0x03
CMD_SET_PRESET = 0x04
CMD_MEASURE_TEMP = 0x05
CMD_MEASURE_OFFSET = 0x06
CMD_RESET_STATS = 0x07

TEMP_NA_RAW = -32768
OFFSET_NA_RAW = -2147483648

FULL_SCALE_CODE = 8388608.0  # 2^23
RAW_MAX = 8388607
RAW_MIN = -8388608

GAIN_MAP = {
    0: 1,
    1: 2,
    2: 4,
    3: 8,
    4: 16,
    5: 32,
    6: 64,
    7: 128,
}
GAIN_TO_CODE = {v: k for k, v in GAIN_MAP.items()}

DR_SPS_NORMAL = {
    0: 20.0,
    1: 45.0,
    2: 90.0,
    3: 175.0,
    4: 330.0,
    5: 600.0,
    6: 1000.0,
}
SPS_TO_DR_CODE = {int(v): k for k, v in DR_SPS_NORMAL.items()}

VREF_NAMES = {
    0: "Internal 2.048V",
    1: "REFP0/REFN0 (TPS22917 比例式)",
    2: "REFP1/REFN1 (未接线)",
    3: "AVDD-AVSS (3.0V 电源)",
}

MUX_NAMES = {
    0x0: "AIN0-AIN1 (电桥正相)",
    0x6: "AIN1-AIN0 (电桥反相)",
    0xC: "VREF/4 监测",
    0xD: "(AVDD-AVSS)/4",
    0xE: "内部短接自检",
}


def decode_s24_le(b0: int, b1: int, b2: int) -> int:
    """Decode a 3-byte little-endian two's complement signed 24-bit integer."""
    raw = b0 | (b1 << 8) | (b2 << 16)
    return raw - 0x1000000 if (raw & 0x800000) else raw


def encode_s24_le(value: int) -> bytes:
    """Encode a signed 24-bit integer to 3 little-endian bytes."""
    if not (RAW_MIN <= value <= RAW_MAX):
        raise ValueError(f"Value out of signed 24-bit range: {value}")
    u = value & 0xFFFFFF
    return bytes((u & 0xFF, (u >> 8) & 0xFF, (u >> 16) & 0xFF))


def code_to_ratio(code: float, gain: int) -> float:
    """Convert signed 24-bit ADC code to ratiometric V_in / V_ref (V/V)."""
    return float(code) / (FULL_SCALE_CODE * float(gain))


def code_to_mv_per_v(code: float, gain: int) -> float:
    """Convert signed 24-bit ADC code to bridge output ratio in mV/V."""
    return 1000.0 * code_to_ratio(code, gain)


def code_to_uv(code: float, gain: int, vref_v: float = 3.0) -> float:
    """Convert signed 24-bit ADC code to differential input microvolts."""
    return code_to_ratio(code, gain) * float(vref_v) * 1e6


def code_to_fs_percent(code: float) -> float:
    """Return signed percentage of ADS1220 full-scale code (+/- 100%)."""
    return 100.0 * float(code) / FULL_SCALE_CODE


@dataclass(frozen=True)
class StrainPacket:
    seq: int
    ts_us: int
    flags: int
    gain_code: int
    dr_code: int
    vref_code: int
    samples: List[int]

    @property
    def gain(self) -> int:
        return GAIN_MAP.get(self.gain_code, 1)

    @property
    def nominal_sps(self) -> float:
        return DR_SPS_NORMAL.get(self.dr_code, 90.0)

    @property
    def adc_error(self) -> bool:
        return bool(self.flags & FLAG_ADC_ERROR)

    @property
    def saturated(self) -> bool:
        return bool(self.flags & FLAG_SATURATED)

    @property
    def short_mode(self) -> bool:
        return bool(self.flags & FLAG_SHORT_MODE)

    @property
    def swapped_polarity(self) -> bool:
        return bool(self.flags & FLAG_SWAPPED_POL)


@dataclass(frozen=True)
class StrainStatus:
    proto_ver: int
    state: int
    regs: bytes
    last_err: int
    temp_c: Optional[float]
    short_offset_code: Optional[int]
    sample_count: int
    drop_count: int

    @property
    def state_name(self) -> str:
        return STATE_NAMES.get(self.state, f"UNKNOWN({self.state})")

    @property
    def mux(self) -> int:
        return (self.regs[0] >> 4) & 0x0F

    @property
    def mux_name(self) -> str:
        return MUX_NAMES.get(self.mux, f"0x{self.mux:X}")

    @property
    def gain_code(self) -> int:
        return (self.regs[0] >> 1) & 0x07

    @property
    def gain(self) -> int:
        return GAIN_MAP.get(self.gain_code, 1)

    @property
    def dr_code(self) -> int:
        return (self.regs[1] >> 5) & 0x07

    @property
    def nominal_sps(self) -> float:
        return DR_SPS_NORMAL.get(self.dr_code, 90.0)

    @property
    def vref_code(self) -> int:
        return (self.regs[2] >> 6) & 0x03

    @property
    def vref_name(self) -> str:
        return VREF_NAMES.get(self.vref_code, f"0x{self.vref_code:X}")

    @property
    def filter_code(self) -> int:
        return (self.regs[2] >> 4) & 0x03

    @property
    def regs_hex(self) -> str:
        return " ".join(f"{b:02X}" for b in self.regs)


def parse_data_packet(data: bytes) -> StrainPacket:
    """Parse an 11..20 byte Strain Data GATT notification."""
    if len(data) < 11:
        raise ValueError(f"Strain data packet too short: {len(data)} bytes")

    seq, ts_us, flags_byte, cfg_tag = struct.unpack_from("<HIBB", data, 0)
    count = (flags_byte >> 4) & 0x0F
    flags = flags_byte & 0x0F
    expected_len = 8 + count * 3
    if count < 1 or count > 4 or len(data) != expected_len:
        raise ValueError(
            f"Invalid strain packet length {len(data)} for sample count {count}"
        )

    gain_code = cfg_tag & 0x07
    dr_code = (cfg_tag >> 3) & 0x07
    vref_code = (cfg_tag >> 6) & 0x03

    samples = [
        decode_s24_le(data[8 + i * 3], data[9 + i * 3], data[10 + i * 3])
        for i in range(count)
    ]
    return StrainPacket(
        seq=seq,
        ts_us=ts_us,
        flags=flags,
        gain_code=gain_code,
        dr_code=dr_code,
        vref_code=vref_code,
        samples=samples,
    )


def parse_status_packet(data: bytes) -> StrainStatus:
    """Parse a 20-byte Strain Status GATT payload."""
    if len(data) != 20:
        raise ValueError(f"Expected 20-byte status payload, got {len(data)}")

    proto_ver, state = data[0], data[1]
    regs = bytes(data[2:6])
    last_err, temp_raw, offset_raw, sample_count, drop_count = struct.unpack_from(
        "<hhiIH", data, 6
    )
    temp_c = None if temp_raw == TEMP_NA_RAW else temp_raw / 100.0
    short_offset = None if offset_raw == OFFSET_NA_RAW else offset_raw
    return StrainStatus(
        proto_ver=proto_ver,
        state=state,
        regs=regs,
        last_err=last_err,
        temp_c=temp_c,
        short_offset_code=short_offset,
        sample_count=sample_count,
        drop_count=drop_count,
    )


def cmd_start_stream() -> bytes:
    return bytes((CMD_START_STREAM,))


def cmd_stop_stream() -> bytes:
    return bytes((CMD_STOP_STREAM,))


def cmd_set_config(regs: bytes) -> bytes:
    if len(regs) != 4:
        raise ValueError("ADS1220 configuration requires exactly 4 bytes")
    return bytes((CMD_SET_CONFIG,)) + bytes(regs)


def cmd_set_preset(
    gain_code: int,
    dr_code: int,
    *,
    short_mode: bool = False,
    vref_mode: str = "refp0",  # "refp0" (BCCPM default), "avdd", "internal"
    filter_50_60: bool = False,
    swap_polarity: bool = False,
) -> bytes:
    if not (0 <= gain_code <= 7):
        raise ValueError(f"Invalid gain_code: {gain_code}")
    if not (0 <= dr_code <= 6):
        raise ValueError(f"Invalid dr_code: {dr_code}")
    if filter_50_60 and dr_code != 0:
        raise ValueError("50/60 Hz filter is only valid at 20 SPS (dr_code=0)")
    flags = 0
    if short_mode:
        flags |= PRESET_SHORT_MODE
    if vref_mode == "internal":
        flags |= PRESET_VREF_INTERNAL
    elif vref_mode == "avdd":
        flags |= PRESET_VREF_AVDD
    elif vref_mode != "refp0":
        raise ValueError(f"Unsupported vref_mode: {vref_mode}")
    if filter_50_60:
        flags |= PRESET_FILTER_50_60
    if swap_polarity:
        flags |= PRESET_SWAP_POLARITY
    return bytes((CMD_SET_PRESET, gain_code, dr_code, flags))


def cmd_measure_temp() -> bytes:
    return bytes((CMD_MEASURE_TEMP,))


def cmd_measure_offset(avg_count: int = 16) -> bytes:
    if not (1 <= avg_count <= 64):
        raise ValueError("avg_count must be between 1 and 64")
    return bytes((CMD_MEASURE_OFFSET, avg_count))


def cmd_reset_stats() -> bytes:
    return bytes((CMD_RESET_STATS,))
