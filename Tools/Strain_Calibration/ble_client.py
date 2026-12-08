"""Bleak BLE GATT client for BCCPM Strain Calibration service."""
from __future__ import annotations

import asyncio
from typing import Callable, Optional

from bleak import BleakClient, BleakScanner

from protocol import (
    DFU_SERVICE_UUID,
    STRAIN_CTRL_UUID,
    STRAIN_DATA_UUID,
    STRAIN_SERVICE_UUID,
    STRAIN_STATUS_UUID,
    StrainPacket,
    StrainStatus,
    parse_data_packet,
    parse_status_packet,
)


class StrainBleClient:
    """Async BLE client; all methods run on a single asyncio event loop."""

    def __init__(self, emit: Callable[[str, object], None]):
        self.emit = emit
        self.client: Optional[BleakClient] = None
        self.ctrl_char = None
        self.status_char = None
        self.data_char = None

    async def scan(self, seconds: float = 5.0):
        async with BleakScanner() as scanner:
            await asyncio.sleep(seconds)
        found = list(scanner.discovered_devices_and_advertisement_data.values())

        def _sort_key(item):
            dev, adv = item
            uuids = {u.lower() for u in adv.service_uuids}
            name = (adv.local_name or dev.name or "").lower()
            is_bccpm = (
                STRAIN_SERVICE_UUID in uuids
                or DFU_SERVICE_UUID in uuids
                or "bccpm" in name
                or "cadence" in name
            )
            return (not is_bccpm, "bccpm" not in name, -adv.rssi)

        found.sort(key=_sort_key)
        return found

    def _on_disconnected(self, client: BleakClient):
        if self.client is client:
            self.client = None
            self.ctrl_char = None
            self.status_char = None
            self.data_char = None
            self.emit("disconnected", "BLE 连接已断开")

    def _on_data_notify(self, _sender, raw: bytearray):
        try:
            pkt: StrainPacket = parse_data_packet(bytes(raw))
        except ValueError as exc:
            self.emit("error", f"数据包解析失败: {exc}")
            return
        self.emit("data", pkt)

    def _on_status_notify(self, _sender, raw: bytearray):
        try:
            status: StrainStatus = parse_status_packet(bytes(raw))
        except ValueError as exc:
            self.emit("error", f"状态包解析失败: {exc}")
            return
        self.emit("status", status)

    async def connect(self, device_or_address):
        await self.disconnect()
        client = BleakClient(
            device_or_address,
            disconnected_callback=self._on_disconnected,
            pair=False,
            winrt={"use_cached_services": False},
        )
        self.client = client
        try:
            await asyncio.wait_for(client.connect(), timeout=25)
            service = client.services.get_service(STRAIN_SERVICE_UUID)
            if service is None:
                raise RuntimeError(
                    "设备未提供应变采集 GATT 服务 (85b8f200-...)，请确认已烧录 BCCPM 应变采集固件。"
                )
            self.data_char = service.get_characteristic(STRAIN_DATA_UUID)
            self.ctrl_char = service.get_characteristic(STRAIN_CTRL_UUID)
            self.status_char = service.get_characteristic(STRAIN_STATUS_UUID)
            if self.data_char is None or self.ctrl_char is None or self.status_char is None:
                raise RuntimeError("应变采集 GATT 特征不完整。")

            raw_status = await client.read_gatt_char(self.status_char)
            try:
                self.emit("status", parse_status_packet(bytes(raw_status)))
            except ValueError:
                pass

            await client.start_notify(self.status_char, self._on_status_notify)
            await client.start_notify(self.data_char, self._on_data_notify)

            if not client.is_connected:
                raise RuntimeError("订阅通知时设备断开连接。")
            address = getattr(device_or_address, "address", str(device_or_address))
            self.emit("connected", address)
        except BaseException:
            await self.disconnect()
            raise

    async def read_status(self) -> StrainStatus:
        client, status_char = self.client, self.status_char
        if client is None or not client.is_connected or status_char is None:
            raise RuntimeError("请先连接设备。")
        raw = await client.read_gatt_char(status_char)
        status = parse_status_packet(bytes(raw))
        self.emit("status", status)
        return status

    async def send_command(self, payload: bytes):
        client, ctrl_char = self.client, self.ctrl_char
        if client is None or not client.is_connected or ctrl_char is None:
            raise RuntimeError("请先连接设备。")
        await client.write_gatt_char(ctrl_char, payload, response=True)

    async def disconnect(self):
        client = self.client
        self.client = None
        self.ctrl_char = None
        self.status_char = None
        self.data_char = None
        try:
            if client is not None:
                await asyncio.wait_for(client.disconnect(), timeout=8)
        finally:
            if client is not None:
                self.emit("disconnected", "连接已关闭")
