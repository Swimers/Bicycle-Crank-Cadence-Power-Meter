#include "board_io.h"
#include "power.h"
#include "drivers/ads1220.h"

#include <errno.h>
#include <zephyr/devicetree.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/drivers/led.h>
#include <zephyr/drivers/pwm.h>
#include <zephyr/kernel.h>

#define BOARD_IO DT_NODELABEL(bccpm_io)
#define BUTTON_DEBOUNCE_MS 20
#define LED_BREATH_STEP_MS 20
#define LED_BREATH_MIN_PERIOD_MS 200

static const struct gpio_dt_spec button = GPIO_DT_SPEC_GET(DT_NODELABEL(user_button), gpios);
static const struct pwm_dt_spec buzzer = PWM_DT_SPEC_GET(BOARD_IO);
static const struct led_dt_spec status_led = LED_DT_SPEC_GET(DT_ALIAS(led0));
static bool initialized;
static bool buzzer_initialized;
static uint32_t breath_period_ms;
static int64_t breath_started_ms;

K_MUTEX_DEFINE(status_led_lock);

static void update_breathing_led(struct k_work *work)
{
	struct k_work_delayable *breathing = k_work_delayable_from_work(work);

	k_mutex_lock(&status_led_lock, K_FOREVER);
	if (breath_period_ms > 0) {
		uint32_t phase_ms = (k_uptime_get() - breath_started_ms) % breath_period_ms;
		uint32_t ramp_ms = MIN(phase_ms, breath_period_ms - phase_ms);
		uint32_t level = (uint64_t)ramp_ms * (2U * LED_BRIGHTNESS_MAX) / breath_period_ms;
		uint8_t brightness = level * level / LED_BRIGHTNESS_MAX;

		if (led_set_brightness_dt(&status_led, brightness) == 0) {
			k_work_reschedule(breathing, K_MSEC(LED_BREATH_STEP_MS));
		} else {
			breath_period_ms = 0;
		}
	}
	k_mutex_unlock(&status_led_lock);
}

K_WORK_DELAYABLE_DEFINE(led_breath_work, update_breathing_led);

static int set_led_mode(uint8_t brightness, uint32_t period_ms)
{
	int ret;

	k_mutex_lock(&status_led_lock, K_FOREVER);
	ret = led_set_brightness_dt(&status_led, brightness);
	if (ret == 0) {
		breath_period_ms = period_ms;
		if (period_ms == 0) {
			k_work_cancel_delayable(&led_breath_work);
		} else {
			breath_started_ms = k_uptime_get();
			k_work_reschedule(&led_breath_work, K_MSEC(LED_BREATH_STEP_MS));
		}
	}
	k_mutex_unlock(&status_led_lock);
	return ret;
}

int board_io_init(void)
{
	int ret;

	initialized = false;
	buzzer_initialized = false;
	if (!pwm_is_ready_dt(&buzzer)) {
		return -ENODEV;
	}
	ret = pwm_set_dt(&buzzer, buzzer.period, 0);
	if (ret < 0) { return ret; }
	buzzer_initialized = true;

	if (!gpio_is_ready_dt(&button) || !led_is_ready_dt(&status_led)) {
		return -ENODEV;
	}
	ret = ads1220_bridge_init();
	if (ret < 0) { return ret; }
	ret = gpio_pin_configure_dt(&button, GPIO_INPUT);
	if (ret < 0) { return ret; }
	ret = set_led_mode(0, 0);
	if (ret < 0) { return ret; }
	ret = power_init();
	if (ret < 0) { return ret; }
	initialized = true;
	return 0;
}

int board_io_button_pressed(bool *pressed)
{
	int first, second;

	if (!pressed) { return -EINVAL; }
	if (!initialized) { return -EACCES; }
	first = gpio_pin_get_dt(&button);
	if (first < 0) { return first; }
	k_sleep(K_MSEC(BUTTON_DEBOUNCE_MS));
	second = gpio_pin_get_dt(&button);
	if (second < 0) { return second; }
	if (first != second) { return -EAGAIN; }
	*pressed = second != 0;
	return 0;
}

int board_io_buzzer_set(bool on)
{
	if (on && !IS_ENABLED(CONFIG_BCCPM_BUZZER)) { return -ENOTSUP; }
	if (!buzzer_initialized) { return -EACCES; }
	return pwm_set_dt(&buzzer, buzzer.period, on ? buzzer.period / 2 : 0);
}

int board_io_buzzer_configure(uint32_t frequency_hz, uint8_t duty_percent)
{
	uint32_t period, pulse;
	if (!IS_ENABLED(CONFIG_BCCPM_BUZZER)) { return -ENOTSUP; }
	if (!initialized) { return -EACCES; }
	if (frequency_hz == 0 || frequency_hz > 1000000000U || duty_percent > 100) {
		return -EINVAL;
	}
	period = 1000000000U / frequency_hz;
	pulse = (uint32_t)(((uint64_t)period * duty_percent) / 100U);
	return pwm_set_dt(&buzzer, period, pulse);
}

int board_io_led_set_brightness(uint32_t brightness_percent)
{
	if (!initialized) {
		return -EACCES;
	}
	if (brightness_percent > LED_BRIGHTNESS_MAX) {
		return -EINVAL;
	}
	return set_led_mode((uint8_t)brightness_percent, 0);
}

int board_io_led_set_breath_period(uint32_t period_ms)
{
	if (!initialized) {
		return -EACCES;
	}
	if (period_ms != 0 && period_ms < LED_BREATH_MIN_PERIOD_MS) {
		return -EINVAL;
	}
	return set_led_mode(0, period_ms);
}
