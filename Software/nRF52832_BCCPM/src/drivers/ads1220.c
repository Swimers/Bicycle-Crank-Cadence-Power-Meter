#include "ads1220.h"

#include <errno.h>
#include <stdbool.h>
#include <string.h>
#include <zephyr/devicetree.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/drivers/regulator.h>
#include <zephyr/drivers/spi.h>
#include <zephyr/kernel.h>
#include <zephyr/sys/atomic.h>

#define ADC_NODE DT_NODELABEL(ads1220)
#define ADS1220_RESET_DELAY_MS 1
#define ADS1220_TEMP_TIMEOUT_MS 200

/* ADS1220 supports SPI Mode 1 (CPOL=0, CPHA=1), 8-bit, MSB first. */
static const struct spi_dt_spec adc = SPI_DT_SPEC_GET(
	ADC_NODE,
	SPI_WORD_SET(8) | SPI_TRANSFER_MSB | SPI_MODE_CPHA,
	0);
static const struct gpio_dt_spec drdy = GPIO_DT_SPEC_GET(ADC_NODE, drdy_gpios);
static const struct device *const bridge = DEVICE_DT_GET(DT_PHANDLE(ADC_NODE, bridge_supply));

static struct gpio_callback drdy_cb_data;
static K_SEM_DEFINE(drdy_sem, 0, 1);
static atomic_t last_drdy_ts_us;
static bool drdy_cb_installed;

static bool initialized;
static bool pending;
static bool bridge_ready;
static bool bridge_enabled;
static uint8_t current_regs[ADS1220_REG_COUNT];

static uint32_t now_us32(void)
{
	return (uint32_t)k_ticks_to_us_floor64(k_uptime_ticks());
}

static void drdy_isr(const struct device *port, struct gpio_callback *cb, gpio_port_pins_t pins)
{
	ARG_UNUSED(port);
	ARG_UNUSED(cb);
	ARG_UNUSED(pins);

	atomic_set(&last_drdy_ts_us, (atomic_val_t)now_us32());
	k_sem_give(&drdy_sem);
}

static int spi_transfer(const struct spi_dt_spec *bus, const uint8_t *tx, uint8_t *rx, size_t len)
{
	if (tx == NULL || len == 0) {
		return -EINVAL;
	}

	struct spi_buf tx_buf = {
		.buf = (void *)tx,
		.len = len,
	};
	struct spi_buf_set tx_set = {
		.buffers = &tx_buf,
		.count = 1,
	};

	if (rx == NULL) {
		return spi_write_dt(bus, &tx_set);
	}

	struct spi_buf rx_buf = {
		.buf = rx,
		.len = len,
	};
	struct spi_buf_set rx_set = {
		.buffers = &rx_buf,
		.count = 1,
	};

	return spi_transceive_dt(bus, &tx_set, &rx_set);
}

static int command(const struct spi_dt_spec *bus, uint8_t cmd)
{
	return spi_transfer(bus, &cmd, NULL, 1);
}

int ads1220_validate_config(const uint8_t regs[ADS1220_REG_COUNT])
{
	if (regs == NULL) {
		return -EINVAL;
	}

	uint8_t mux = (regs[0] >> 4) & 0x0Fu;
	uint8_t gain = (regs[0] >> 1) & 0x07u;
	bool bypass = (regs[0] & 0x01u) != 0;

	uint8_t dr = (regs[1] >> 5) & 0x07u;
	uint8_t mode = (regs[1] >> 3) & 0x03u;

	uint8_t vref = (regs[2] >> 6) & 0x03u;
	uint8_t filter = (regs[2] >> 4) & 0x03u;
	bool psw = (regs[2] & 0x08u) != 0;
	uint8_t idac = regs[2] & 0x07u;

	uint8_t i1mux = (regs[3] >> 5) & 0x07u;
	uint8_t i2mux = (regs[3] >> 2) & 0x07u;
	bool reg3_reserved = (regs[3] & 0x01u) != 0;

	/* Reject datasheet reserved bit combinations. */
	if (mux == ADS1220_MUX_RESERVED || dr == ADS1220_DR_RESERVED ||
	    mode == ADS1220_MODE_RESERVED || i1mux == 0x07u || i2mux == 0x07u ||
	    reg3_reserved) {
		return -EINVAL;
	}

	/* PGA bypass is only valid for gain 1, 2, or 4. */
	if (bypass && gain > ADS1220_GAIN_4) {
		return -EINVAL;
	}

	/* Single-ended inputs (AINx vs AVSS) require PGA bypass and gain <= 4. */
	if (mux >= 0x08u && mux <= 0x0Bu && (!bypass || gain > ADS1220_GAIN_4)) {
		return -EINVAL;
	}

	/* 50/60 Hz FIR rejection only valid at 20 SPS Normal or 5 SPS Duty-cycle. */
	if (filter != ADS1220_FILTER_NONE) {
		bool allowed = (dr == ADS1220_DR_20_SPS) &&
			       (mode == ADS1220_MODE_NORMAL || mode == ADS1220_MODE_DUTY);
		if (!allowed) {
			return -EINVAL;
		}
	}

	/* BCCPM V1.3.2 hardware rules:
	 * - REFP0/REFN0 (VREF=1) is the primary ratiometric reference via TPS22917.
	 * - AVDD-AVSS (VREF=3) and Internal 2.048 V (VREF=0) are also valid.
	 * - REFP1/REFN1 (VREF=2) shares AIN0/AIN3 and is unused.
	 * - Internal PSW and IDACs are unused on this bridge circuit.
	 */
	if (vref == ADS1220_VREF_REFP1) {
		return -EINVAL;
	}
	if (psw || idac != 0 || i1mux != 0 || i2mux != 0) {
		return -EINVAL;
	}

	return 0;
}

int ads1220_bridge_init(void)
{
	if (!device_is_ready(bridge)) {
		return -ENODEV;
	}
	bridge_ready = true;
	return 0;
}

int ads1220_bridge_set(bool enabled)
{
	int ret;

	if (!bridge_ready) {
		return -EACCES;
	}
	if (pending) {
		return -EBUSY;
	}
	if (bridge_enabled == enabled) {
		return 0;
	}
	ret = enabled ? regulator_enable(bridge) : regulator_disable(bridge);
	if (ret == 0) {
		bridge_enabled = enabled;
	}
	return ret;
}

bool ads1220_bridge_is_enabled(void)
{
	return bridge_enabled;
}

static int write_and_verify_regs(const struct spi_dt_spec *bus,
				 const uint8_t regs[ADS1220_REG_COUNT])
{
	uint8_t write_bytes[1 + ADS1220_REG_COUNT];
	uint8_t read_bytes[1 + ADS1220_REG_COUNT] = { ADS1220_RREG(ADS1220_REG0, ADS1220_REG_COUNT) };
	uint8_t received[1 + ADS1220_REG_COUNT] = { 0 };
	int ret;

	write_bytes[0] = ADS1220_WREG(ADS1220_REG0, ADS1220_REG_COUNT);
	memcpy(&write_bytes[1], regs, ADS1220_REG_COUNT);

	ret = spi_transfer(bus, write_bytes, NULL, sizeof(write_bytes));
	if (ret < 0) {
		return ret;
	}
	ret = spi_transfer(bus, read_bytes, received, sizeof(read_bytes));
	if (ret < 0) {
		return ret;
	}
	if (memcmp(&received[1], regs, ADS1220_REG_COUNT) != 0) {
		return -EIO;
	}
	return 0;
}

int ads1220_reset(void)
{
	int ret = command(&adc, ADS1220_CMD_RESET);

	if (ret == 0) {
		pending = false;
		/* Datasheet requires >= 50 us + 32 * tCLK recovery after RESET. */
		k_msleep(ADS1220_RESET_DELAY_MS);
	}
	return ret;
}

int ads1220_read_regs(uint8_t first, uint8_t *dest, uint8_t count)
{
	if (dest == NULL || count == 0 || count > ADS1220_REG_COUNT ||
	    (uint16_t)first + count > ADS1220_REG_COUNT) {
		return -EINVAL;
	}

	uint8_t tx[1 + ADS1220_REG_COUNT] = { 0 };
	uint8_t rx[1 + ADS1220_REG_COUNT] = { 0 };

	tx[0] = ADS1220_RREG(first, count);
	int ret = spi_transfer(&adc, tx, rx, (size_t)count + 1u);

	if (ret == 0) {
		memcpy(dest, &rx[1], count);
	}
	return ret;
}

int ads1220_write_regs(uint8_t first, const uint8_t *src, uint8_t count)
{
	if (src == NULL || count == 0 || count > ADS1220_REG_COUNT ||
	    (uint16_t)first + count > ADS1220_REG_COUNT) {
		return -EINVAL;
	}

	uint8_t tx[1 + ADS1220_REG_COUNT];

	tx[0] = ADS1220_WREG(first, count);
	memcpy(&tx[1], src, count);
	return spi_transfer(&adc, tx, NULL, (size_t)count + 1u);
}

int ads1220_set_config(const uint8_t regs[ADS1220_REG_COUNT])
{
	int ret = ads1220_validate_config(regs);

	if (ret != 0) {
		return ret;
	}
	ret = write_and_verify_regs(&adc, regs);
	if (ret == 0) {
		memcpy(current_regs, regs, ADS1220_REG_COUNT);
	}
	return ret;
}

int ads1220_get_config(uint8_t regs[ADS1220_REG_COUNT])
{
	return ads1220_read_regs(ADS1220_REG0, regs, ADS1220_REG_COUNT);
}

int ads1220_init_config(const uint8_t initial_regs[ADS1220_REG_COUNT])
{
	int ret = ads1220_validate_config(initial_regs);

	if (ret != 0) {
		return ret;
	}

	initialized = false;
	pending = false;

	ret = ads1220_bridge_init();
	if (ret < 0) {
		return ret;
	}
	if (!spi_is_ready_dt(&adc) || !gpio_is_ready_dt(&drdy)) {
		return -ENODEV;
	}
	ret = gpio_pin_configure_dt(&drdy, GPIO_INPUT);
	if (ret < 0) {
		return ret;
	}
	if (!drdy_cb_installed) {
		gpio_init_callback(&drdy_cb_data, drdy_isr, BIT(drdy.pin));
		ret = gpio_add_callback(drdy.port, &drdy_cb_data);
		if (ret < 0) {
			return ret;
		}
		drdy_cb_installed = true;
	}
	ret = gpio_pin_interrupt_configure_dt(&drdy, GPIO_INT_EDGE_TO_ACTIVE);
	if (ret < 0) {
		return ret;
	}

	k_msleep(1);
	ret = ads1220_reset();
	if (ret < 0) {
		return ret;
	}
	ret = ads1220_set_config(initial_regs);
	if (ret == 0) {
		ads1220_clear_drdy();
		initialized = true;
	}
	return ret;
}

int ads1220_init(void)
{
	/* Legacy default: AIN0-AIN1, gain 16, 20 SPS single-shot, external REFP0/REFN0. */
	const uint8_t legacy_regs[ADS1220_REG_COUNT] = { 0x08u, 0x00u, 0x40u, 0x00u };

	return ads1220_init_config(legacy_regs);
}

#ifdef CONFIG_BCCPM_ADS1220_SCOPE_TEST
int ads1220_run_scope_test(void)
{
	struct spi_dt_spec scope_adc = adc;
	const uint8_t test_regs[ADS1220_REG_COUNT] = { 0x08u, 0x00u, 0x40u, 0x00u };
	int ret;

	if (!spi_is_ready_dt(&adc)) {
		return -ENODEV;
	}
	ret = gpio_pin_configure_dt(&adc.config.cs.gpio, GPIO_OUTPUT_ACTIVE);
	if (ret < 0) {
		return ret;
	}
	/* P0.19 stays asserted while SPIM clocks each command without GPIO CS. */
	scope_adc.config.cs.gpio.port = NULL;
	scope_adc.config.frequency = 125000U;
	k_msleep(1);

	for (;;) {
		(void)command(&scope_adc, ADS1220_CMD_RESET);
		k_msleep(1);
		(void)write_and_verify_regs(&scope_adc, test_regs);
		k_msleep(100);
	}
}
#endif

int ads1220_start(void)
{
	int ret;

	if (!initialized) {
		return -EACCES;
	}
	/* External REFP0/REFN0 requires TPS22917 bridge excitation to be enabled. */
	uint8_t vref = (current_regs[2] >> 6) & 0x03u;
	bool ts_mode = (current_regs[1] & 0x02u) != 0;

	if (!ts_mode && vref == ADS1220_VREF_REFP0 && !bridge_enabled) {
		return -EACCES;
	}
	if (pending) {
		return -EBUSY;
	}
	ret = command(&adc, ADS1220_CMD_START);
	if (ret == 0 && (current_regs[1] & 0x04u) == 0) {
		/* Track single-shot pending state only when CM=0. */
		pending = true;
	}
	return ret;
}

int ads1220_powerdown(void)
{
	if (!initialized) {
		return -EACCES;
	}
	pending = false;
	return command(&adc, ADS1220_CMD_POWERDOWN);
}

void ads1220_clear_drdy(void)
{
	k_sem_reset(&drdy_sem);
}

int ads1220_wait_drdy(k_timeout_t timeout, uint32_t *timestamp_us)
{
	if (!initialized) {
		return -EACCES;
	}

	int ret = k_sem_take(&drdy_sem, timeout);

	if (ret == 0) {
		if (timestamp_us != NULL) {
			*timestamp_us = (uint32_t)atomic_get(&last_drdy_ts_us);
		}
		return 0;
	}

	/* Fallback if DRDY was already low before waiting started. */
	int level = gpio_pin_get_dt(&drdy);

	if (level > 0) {
		if (timestamp_us != NULL) {
			*timestamp_us = now_us32();
		}
		return 0;
	}
	return (level < 0) ? level : -ETIMEDOUT;
}

int ads1220_read_conversion_direct(int32_t *out)
{
	if (out == NULL) {
		return -EINVAL;
	}
	if (!initialized) {
		return -EACCES;
	}

	uint8_t zeros[3] = { 0, 0, 0 };
	uint8_t data[3] = { 0, 0, 0 };
	int ret = spi_transfer(&adc, zeros, data, sizeof(data));

	if (ret == 0) {
		*out = ads1220_decode_s24(data);
	}
	return ret;
}

int ads1220_read_conversion_rdata(int32_t *out)
{
	if (out == NULL) {
		return -EINVAL;
	}
	if (!initialized) {
		return -EACCES;
	}

	uint8_t tx[4] = { ADS1220_CMD_RDATA, 0, 0, 0 };
	uint8_t rx[4] = { 0, 0, 0, 0 };
	int ret = spi_transfer(&adc, tx, rx, sizeof(rx));

	if (ret == 0) {
		*out = ads1220_decode_s24(&rx[1]);
	}
	return ret;
}

int ads1220_read(int32_t *code)
{
	int ret;

	if (!code) {
		return -EINVAL;
	}
	if (!initialized || !pending) {
		return -EACCES;
	}
	ret = gpio_pin_get_dt(&drdy);
	if (ret < 0) {
		pending = false;
		return ret;
	}
	if (!ret) {
		return -EAGAIN;
	}
	ret = ads1220_read_conversion_direct(code);
	pending = false;
	return ret;
}

int ads1220_measure_temp_c_x100(int16_t *temp_c_x100)
{
	if (temp_c_x100 == NULL) {
		return -EINVAL;
	}
	if (!initialized) {
		return -EACCES;
	}

	uint8_t saved[ADS1220_REG_COUNT];
	int ret = ads1220_get_config(saved);

	if (ret != 0) {
		return ret;
	}

	/* Single-shot 20 SPS Normal with internal temperature sensor enabled (TS=1). */
	const uint8_t temp_regs[ADS1220_REG_COUNT] = {
		ads1220_make_reg0(ADS1220_MUX_AIN0_AIN1, ADS1220_GAIN_1, false),
		ads1220_make_reg1(ADS1220_DR_20_SPS, ADS1220_MODE_NORMAL, false, true, false),
		ads1220_make_reg2(ADS1220_VREF_INTERNAL, ADS1220_FILTER_NONE, false, 0),
		ads1220_make_reg3(0, 0, false),
	};

	pending = false;
	ret = ads1220_set_config(temp_regs);
	if (ret == 0) {
		ads1220_clear_drdy();
		ret = command(&adc, ADS1220_CMD_START);
	}
	if (ret == 0) {
		ret = ads1220_wait_drdy(K_MSEC(ADS1220_TEMP_TIMEOUT_MS), NULL);
	}
	if (ret == 0) {
		uint8_t zeros[3] = { 0, 0, 0 };
		uint8_t data[3] = { 0, 0, 0 };

		ret = spi_transfer(&adc, zeros, data, sizeof(data));
		if (ret == 0) {
			*temp_c_x100 = ads1220_decode_temp_c_x100(data);
		}
	}

	int restore_ret = ads1220_set_config(saved);

	return (ret != 0) ? ret : restore_ret;
}
