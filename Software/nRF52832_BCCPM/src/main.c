#include "app/ble_dfu.h"
#include "app/board_io.h"
#include "app/imu.h"
#include "drivers/ads1220.h"

#include <zephyr/app_version.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>

LOG_MODULE_REGISTER(bccpm_app, LOG_LEVEL_INF);

#define STARTUP_BEEP_COUNT 3
#define STARTUP_BEEP_MS 100
#define STARTUP_BEEP_GAP_MS 100
#define STATUS_LED_BREATH_MS 2000

static void init_business_sensors(void)
{
	int err = imu_init();
	if (err != 0) {
		LOG_WRN("LSM6DSR unavailable (%d)", err);
	}
	err = ads1220_init();
	if (err != 0) {
		LOG_WRN("ADS1220 unavailable (%d)", err);
	}
}

static int play_startup_beeps(void)
{
	for (int count = 0; count < STARTUP_BEEP_COUNT; count++) {
		int err = board_io_buzzer_set(true);

		if (err != 0) {
			return err;
		}
		k_msleep(STARTUP_BEEP_MS);
		err = board_io_buzzer_set(false);
		if (err != 0) {
			return err;
		}
		if (count + 1 < STARTUP_BEEP_COUNT) {
			k_msleep(STARTUP_BEEP_GAP_MS);
		}
	}
	return 0;
}

int main(void)
{
	int peripheral_err = board_io_init();
	/* Keep the OTA entry available when board I/O fails. */
	int err = ble_dfu_start();

	if (err != 0) {
		LOG_ERR("BLE DFU service initialization failed (%d)", err);
		return err;
	}
	if (peripheral_err != 0) {
		LOG_ERR("Board I/O initialization failed (%d)", peripheral_err);
		return peripheral_err;
	}
	err = play_startup_beeps();
	if (err != 0) {
		LOG_ERR("Startup buzzer failed (%d)", err);
		return err;
	}
	err = board_io_led_set_breath_period(STATUS_LED_BREATH_MS);
	if (err != 0) {
		LOG_ERR("Startup LED failed (%d)", err);
		return err;
	}
	LOG_INF("BCCPM %s board I/O and BLE startup complete", APP_VERSION_STRING);

	/* Prepare sensors for the reserved power-meter application. */
	init_business_sensors();
	k_sleep(K_FOREVER);
	return 0;
}
