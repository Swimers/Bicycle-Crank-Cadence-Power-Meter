# BCCPM V1.3.5 firmware (BCCPM V1.3 board)

Firmware version 1.3.5 (`VERSION`), project directory `nRF52832_BCCPM_V1.3.5`.
The board target is `bccpm/nrf52832`, using NCS 3.2.4 and sdk-ant 2.1.1.
Run this command from the application directory to build with sysbuild:

```powershell
west build --sysbuild -p always -b bccpm/nrf52832 -d build-bccpm . -- "-DBOARD_ROOT=$($PWD.Path)" "-DDTS_ROOT=$($PWD.Path)"
```

The equivalent CMake preset is `build-bccpm`. The build directory name is kept
short on purpose: the versioned source directory name already makes generated
object paths long, and Windows' 260-character limit is exceeded with a longer
build directory (for example `build-bccpm-V1.3.5`).

## Strain-gauge acquisition & calibration mode (currently default)

When `CONFIG_BCCPM_STRAIN_ONLY_MODE=y` is enabled in `prj.conf`, the application
bypasses LSM6DSR IMU initialization and buzzer beeps, keeping:

1. **Board power-safe init & status LED (`board_io_init`)**: keeps PMIC pins low, buzzer PWM at 0%, verifies the TPS22917 `bridge_supply` regulator (P0.15), and runs LED1 (P0.03) in a 2-second breathing cycle on normal startup (400 ms fast breathing if BLE init fails).
2. **BLE DFU entry (`ble_dfu_start`)**: keeps advertising `CadenceBCCPM` with DFU UUID `85b8f1a0-c8ed-4be7-a48f-47d72e308066` so `Tools/BLE_OTA` works unchanged.
3. **ADS1220 continuous acquisition & BLE Strain GATT service (`src/app/strain_acq.c`, `src/app/ble_strain.c`)**:
   - Service UUID `85b8f200-c8ed-4be7-a48f-47d72e308066` (Data Notify `...f201`, Control Write `...f202`, Status Read/Notify `...f203`).
   - Default configuration `0C 44 40 00`: `AIN0-AIN1`, PGA `64x`, Normal `90 SPS` continuous, external ratiometric `REFP0/REFN0`, dedicated `DRDY#` (P0.20) falling-edge IRQ.
   - Automatically enables TPS22917 (with `100 ms` settling and first-sample discard) on stream start, and puts ADS1220 in `POWERDOWN` with TPS22917 disabled on stop or BLE disconnect.

See [`Tools/Strain_Calibration/README.md`](../../Tools/Strain_Calibration/README.md) for the desktop/CLI calibration tool, GATT protocol, and static torque calibration workflow. Set `CONFIG_BCCPM_STRAIN_ONLY_MODE=n` in `prj.conf` to restore the original startup self-check mode.

Sysbuild links MCUboot at `0x00000`, the application at `0x10000` and
the resident BLE Loader at `0x4C000`. The application slot holds 240 KiB.
For first-time SWD programming use `build-bccpm/merged.hex`.
For BLE OTA use
`build-bccpm/nRF52832_BCCPM_V1.3.5/zephyr/zephyr.signed.bin`.
The default ECDSA key is the SDK development key.

The application advertises as `CadenceBCCPM`. In `Tools/BLE_OTA`, select its
address and use `ota.py enter` with `--address` to write `OTA ENTER` to the
GATT control characteristic. MCUboot reads the retained request on reset
and starts `CadenceDFU` at the same address. Use `ota.py status` or
`ota.py upload --image <signed-bin> --reset`, always passing `--address`.
MCUboot also starts the Loader if the application is invalid. The Loader
updates the application in place and protects MCUboot, its own slot and
settings. BCCPM has no hardware Loader entry button.

The board uses the external 32.768 kHz crystal and enables the nRF52832 DC/DC.
The NFC pins are configured as GPIOs for buzzer PWM on P0.09. LED1 uses
active-low PWM on P0.03 at 1 kHz and starts off. IMU interrupt pins are described
as active high. The current IMU driver polls and leaves sensor interrupt routing
disabled.
Startup checks board I/O, BLE, the IMU and ADS1220 register access. Three
100 ms beeps indicate success. An initialization error produces three short,
three long, then three short beeps. Long beeps and the gaps between groups
last 300 ms. LED1 uses a two-second breathing cycle when board I/O is ready.
Startup and sensor results are available over SWD RTT.
Verify SWD access, reset UICR programming, LF crystal, battery switch, ship
sequence, bridge settling, ADC reference and sensor communications on hardware.
No board UART or USB console is configured.

## Six-axis sampling

Include `app/imu.h`. Call `imu_init()` once in thread context, then call
`imu_sample_read(&sample, timeout_ms)` whenever a fresh sample is needed.
Both functions return zero on success or a negative errno; a zero timeout
returns `-EAGAIN` when no sample is ready, while a positive timeout returns
`-ETIMEDOUT`. Serialize calls from different threads. A failed read does not
modify the output structure.

The fixed profile is 104 Hz, +/-4 g and +/-1000 degrees/s; the returned XYZ
axes are uncalibrated sensor-frame values in g and degrees/s. `timestamp_ms`
is host uptime after the bus read, not a sensor timestamp. BDU protects each
16-bit word but does not guarantee simultaneous six-axis measurements. Poll
at an appropriate rate: this interface reads the latest outputs, not FIFO
history, and cannot report samples missed between calls. The +/-1000 dps range
can saturate above about 167 RPM for a perfectly aligned crank axis; validate
the required range for the application. Interrupts, FIFO and calibration are
not enabled. Hardware identity, startup settling and readings remain to be
verified on the board.

## Bridge ADC sampling

Include `app/bridge_adc.h`, call `bridge_adc_init()` once, then call
`bridge_adc_sample_read(&sample, timeout_ms)` from serialized thread context.
The fixed ADS1220 profile uses AIN0-AIN1, gain 16, external REFP0/REFN0,
normal 20 SPS and single-shot conversion. Initialization enables bridge
excitation continuously, waits 100 ms and discards the first conversion.
The 100 ms settling delay is provisional and must be verified on hardware.
`bridge_adc_set_enabled(false)` switches excitation off; `true` switches it
on, waits for settling and discards a conversion. Switching while a conversion
is pending returns `-EBUSY`; collect the pending conversion first. A failed
first conversion after re-enabling requires `bridge_adc_init()` again. Do not
mix direct ADS1220 bridge control with the application sampling interface.

Each read starts or collects one conversion. Zero timeout returns `-EAGAIN`
while pending; a positive timeout returns `-ETIMEDOUT` without canceling the
conversion, so the next call collects it. SPI/GPIO errors propagate as negative
errno; a later call starts a new conversion. The output is unchanged on error.
The sample contains signed raw code, uncalibrated `input_over_reference`
(raw / (2^23 * 16)), and host read time. This ratio is not a voltage or force
calibration. Reference voltage, PGA common-mode range, settling time, bridge
noise and conversion values must be checked on the actual board. The current
application does not automatically call the sampling interface.

## Battery measurement

Call `power_battery_read()` after `board_io_init()` in serialized thread
context; see `app/power.h`. The sample contains battery millivolts and an
approximate percentage. Measurement asserts the active-high P0.06 enable for
20 ms, discards one SAADC reading,
averages four readings and turns it off. The software reverses the nominal
1.5 Mohm / 220 kohm divider. GPIO and ADC errors return negative errno without
changing the output. The application does not call this interface automatically.

The percentage curve is a provisional approximation for an unloaded single
4.2 V Li-ion cell, not a fuel gauge or protection threshold. Actual voltage
depends on load, charging, temperature, cell chemistry and age. Verify Q1
polarity, high-impedance ADC acquisition and settling against a multimeter on
hardware, then calibrate resistor ratio and the curve for the actual cell.

`power_init()` configures MODE, ISET and POWER_OFF low. `power_set_mode()`,
`power_set_iset()` and `power_set_power_off()` control their physical levels.
ISET controls the VBUS input limit. Verify the actual limit on the board because
the nPM1100 D+ and D− pins are unconnected. To request Ship Mode, hold
POWER_OFF high for at least 200 ms with VBUS disconnected. The GPIO API leaves
hold timing and VBUS checks to the caller.

## Board functions

`board_io_init()` initializes power, SW5 and the buzzer and checks that the
bridge supply is ready. The bridge starts off and `bridge_adc_init()` enables it.
The main entry calls `board_io_init()` once. Use `board_io_button_pressed()` to read SW5: it compares
two samples 20 ms apart and returns `-EAGAIN` if they differ. This is a
blocking stability check, not an event queue. `board_io_buzzer_set(true)`
starts 4 kHz PWM at 50% duty, and `false` stops it. To set another frequency
and duty, call `board_io_buzzer_configure(frequency_hz, duty_percent)`; the
PWM controller may reject unsupported periods. `board_io_buzzer_set()` always
uses the default frequency and duty. Serialize these calls in
thread context. Call `board_io_led_set_brightness(percent)` after board
initialization to set LED1 brightness from 0 (off) to 100 (fully on).
Call `board_io_led_set_breath_period(period_ms)` for a full brighten/dim
cycle of at least 200 ms. A period of 0 stops the cycle and turns LED1 off.
A steady brightness setting stops the cycle and applies the requested level.
ADC DRDY, sensor interrupts, power control and bridge enable
remain assigned to their respective modules; reset remains a hardware reset.
Validate PWM output, acoustic operation and button behavior on the board.
