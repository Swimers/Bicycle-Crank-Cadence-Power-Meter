#include "app/ble_dfu.h"
#include "app/board_io.h"
#include "drivers/ads1220.h"

#ifdef CONFIG_BCCPM_STRAIN_ONLY_MODE
#include "app/strain_acq.h"
#else
#include "app/imu.h"
#endif

#include <zephyr/app_version.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>

LOG_MODULE_REGISTER(bccpm_app, LOG_LEVEL_INF);

#define STATUS_LED_BREATH_MS 2000
#define STATUS_LED_ERR_BREATH_MS 400

#ifdef CONFIG_BCCPM_STRAIN_ONLY_MODE

int main(void)
{
	int board_err = board_io_init();
	/* Keep BLE DFU and Strain GATT available even if board_io_init fails. */
	int ble_err = ble_dfu_start();

	if (ble_err != 0) {
		LOG_ERR("BLE initialization failed (%d)", ble_err);
	}
	if (board_err != 0) {
		LOG_ERR("Board I/O initialization failed (%d)", board_err);
	}
#ifdef CONFIG_BCCPM_ADS1220_SCOPE_TEST
	LOG_INF("ADS1220 scope test: CS held low, SPI at 125 kHz");
	int err = ads1220_run_scope_test();

	LOG_ERR("ADS1220 scope test setup failed (%d)", err);
	return err;
#endif
	if (board_err == 0) {
		uint32_t breath_ms = (ble_err == 0) ? STATUS_LED_BREATH_MS : STATUS_LED_ERR_BREATH_MS;
		int led_err = board_io_led_set_breath_period(breath_ms);

		if (led_err != 0) {
			LOG_ERR("Startup LED failed (%d)", led_err);
		}
	}
	if (board_err == 0 && ble_err == 0) {
		strain_acq_start();
		LOG_INF("BCCPM %s strain-only mode ready", APP_VERSION_STRING);
	} else {
		LOG_WRN("BCCPM %s started in degraded mode (board=%d ble=%d)",
			APP_VERSION_STRING, board_err, ble_err);
	}

	k_sleep(K_FOREVER);
	return 0;
}

#else

#define STARTUP_BEEP_GROUP 3
#define STARTUP_BEEP_SHORT_MS 100
#define STARTUP_BEEP_LONG_MS 300
#define STARTUP_BEEP_GAP_MS 100
#define STARTUP_BEEP_GROUP_GAP_MS 300

static bool init_business_sensors(void)
{
	int imu_err = imu_init();
	int adc_err = ads1220_init();

	if (imu_err != 0) {
		LOG_WRN("LSM6DSR unavailable (%d)", imu_err);
	}
	if (adc_err != 0) {
		LOG_WRN("ADS1220 unavailable (%d)", adc_err);
	}
	return imu_err == 0 && adc_err == 0;
}

static int play_startup_beeps(bool init_ok)
{
	size_t count = init_ok ? STARTUP_BEEP_GROUP : 3 * STARTUP_BEEP_GROUP;

	for (size_t i = 0; i < count; i++) {
		int duration_ms = i / STARTUP_BEEP_GROUP == 1 ?
				  STARTUP_BEEP_LONG_MS : STARTUP_BEEP_SHORT_MS;
		int err = board_io_buzzer_set(true);

		if (err != 0) {
			return err;
		}
		k_msleep(duration_ms);
		err = board_io_buzzer_set(false);
		if (err != 0) {
			return err;
		}
		if (i + 1 < count) {
			int gap_ms = (i + 1) % STARTUP_BEEP_GROUP == 0 ?
				     STARTUP_BEEP_GROUP_GAP_MS : STARTUP_BEEP_GAP_MS;

			k_msleep(gap_ms);
		}
	}
	return 0;
}

int main(void)
{
	int board_err = board_io_init();
	/* Keep the OTA entry available when board I/O fails. */
	int ble_err = ble_dfu_start();
	bool init_ok = board_err == 0 && ble_err == 0;
	int err;

	if (ble_err != 0) {
		LOG_ERR("BLE DFU service initialization failed (%d)", ble_err);
	}
	if (board_err != 0) {
		LOG_ERR("Board I/O initialization failed (%d)", board_err);
	}
#ifdef CONFIG_BCCPM_ADS1220_SCOPE_TEST
	LOG_INF("ADS1220 scope test: CS held low, SPI at 125 kHz");
	err = ads1220_run_scope_test();
	LOG_ERR("ADS1220 scope test setup failed (%d)", err);
	return err;
#endif
	if (board_err == 0) {
		bool sensors_ok = init_business_sensors();

		err = board_io_led_set_breath_period(STATUS_LED_BREATH_MS);
		if (err != 0) {
			LOG_ERR("Startup LED failed (%d)", err);
		}
		init_ok = init_ok && sensors_ok && err == 0;
	}
	if (IS_ENABLED(CONFIG_BCCPM_BUZZER)) {
		err = play_startup_beeps(init_ok);
		if (err != 0) {
			LOG_ERR("Startup buzzer failed (%d)", err);
			init_ok = false;
		}
	}
	LOG_INF("BCCPM %s startup: %s", APP_VERSION_STRING,
		init_ok ? "passed" : "failed");
	k_sleep(K_FOREVER);
	return 0;
}

#endif /* CONFIG_BCCPM_STRAIN_ONLY_MODE */
