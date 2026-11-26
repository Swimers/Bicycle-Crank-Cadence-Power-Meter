# CadenceSensor 固件发布包

版本：1.0.1；目标板：cadence_sensor/nrf52832；NCS：3.2.4。
基于仓库提交 9f5d128 的固件源码构建。

- `MCUBoot.hex`：MCUboot，起始地址 0x00000。
- `Application.signed.hex`：已签名业务固件，起始地址 0x10000。
- `BLE_Loader.signed.hex`：已签名 BLE Loader，起始地址 0x4C000。
- `merged.hex`：上述三个镜像的合并文件，用于 SWD 初次烧录。
- `Application.signed.bin`：用于 BLE OTA 的已签名业务镜像。
- `SHA256SUMS.txt`：固件文件的 SHA-256 校验值。

构建脚本已检查镜像配置、分区和合并地址。烧录与 OTA 方法参见 `Software/nRF52832_CadanceSensor/README.md` 和 `Tools/BLE_OTA/README.md`。

本构建使用 SDK 默认开发签名密钥，仅适用于开发测试；正式发布前应更换并妥善管理签名密钥，重新构建全部镜像。
