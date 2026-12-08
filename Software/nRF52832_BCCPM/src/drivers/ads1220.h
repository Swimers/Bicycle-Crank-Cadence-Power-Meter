#ifndef BCCPM_ADS1220_H_
#define BCCPM_ADS1220_H_

#include <stdbool.h>
#include <stdint.h>
#include <zephyr/kernel.h>

/* ADS1220 register addresses */
#define ADS1220_REG0 0x00u
#define ADS1220_REG1 0x01u
#define ADS1220_REG2 0x02u
#define ADS1220_REG3 0x03u
#define ADS1220_REG_COUNT 4u

/* ADS1220 SPI command opcodes */
#define ADS1220_CMD_RESET     0x06u
#define ADS1220_CMD_START     0x08u
#define ADS1220_CMD_POWERDOWN 0x02u
#define ADS1220_CMD_RDATA     0x10u

#define ADS1220_RREG(addr, count) \
	((uint8_t)(0x20u | (((addr) & 0x03u) << 2) | (((count) - 1u) & 0x03u)))
#define ADS1220_WREG(addr, count) \
	((uint8_t)(0x40u | (((addr) & 0x03u) << 2) | (((count) - 1u) & 0x03u)))

/* REG0 field definitions */
#define ADS1220_MUX_AIN0_AIN1   0x0u
#define ADS1220_MUX_AIN1_AIN0   0x6u
#define ADS1220_MUX_VREF_DIV_4  0xCu
#define ADS1220_MUX_AVDD_DIV_4  0xDu
#define ADS1220_MUX_SHORT_MID   0xEu
#define ADS1220_MUX_RESERVED    0xFu

#define ADS1220_GAIN_1    0x0u
#define ADS1220_GAIN_2    0x1u
#define ADS1220_GAIN_4    0x2u
#define ADS1220_GAIN_8    0x3u
#define ADS1220_GAIN_16   0x4u
#define ADS1220_GAIN_32   0x5u
#define ADS1220_GAIN_64   0x6u
#define ADS1220_GAIN_128  0x7u

/* REG1 field definitions */
#define ADS1220_DR_20_SPS    0x0u
#define ADS1220_DR_45_SPS    0x1u
#define ADS1220_DR_90_SPS    0x2u
#define ADS1220_DR_175_SPS   0x3u
#define ADS1220_DR_330_SPS   0x4u
#define ADS1220_DR_600_SPS   0x5u
#define ADS1220_DR_1000_SPS  0x6u
#define ADS1220_DR_RESERVED  0x7u

#define ADS1220_MODE_NORMAL    0x0u
#define ADS1220_MODE_DUTY      0x1u
#define ADS1220_MODE_TURBO     0x2u
#define ADS1220_MODE_RESERVED  0x3u

/* REG2 field definitions */
#define ADS1220_VREF_INTERNAL  0x0u /* Internal 2.048 V */
#define ADS1220_VREF_REFP0     0x1u /* External REFP0/REFN0 (BCCPM TPS22917 ratiometric default) */
#define ADS1220_VREF_REFP1     0x2u /* Shared AIN0/AIN3 (unused on BCCPM) */
#define ADS1220_VREF_AVDD      0x3u /* AVDD - AVSS analog supply */

#define ADS1220_FILTER_NONE    0x0u
#define ADS1220_FILTER_50_60   0x1u
#define ADS1220_FILTER_50HZ    0x2u
#define ADS1220_FILTER_60HZ    0x3u

#define ADS1220_RAW_MAX  8388607
#define ADS1220_RAW_MIN (-8388608)

static inline uint8_t ads1220_make_reg0(uint8_t mux, uint8_t gain_code, bool pga_bypass)
{
	return (uint8_t)(((mux & 0x0Fu) << 4) | ((gain_code & 0x07u) << 1) |
			 (pga_bypass ? 0x01u : 0x00u));
}

static inline uint8_t ads1220_make_reg1(uint8_t dr, uint8_t mode, bool continuous,
					bool temp_sensor, bool burnout)
{
	return (uint8_t)(((dr & 0x07u) << 5) | ((mode & 0x03u) << 3) |
			 (continuous ? 0x04u : 0x00u) | (temp_sensor ? 0x02u : 0x00u) |
			 (burnout ? 0x01u : 0x00u));
}

static inline uint8_t ads1220_make_reg2(uint8_t vref, uint8_t filter, bool psw, uint8_t idac)
{
	return (uint8_t)(((vref & 0x03u) << 6) | ((filter & 0x03u) << 4) |
			 (psw ? 0x08u : 0x00u) | (idac & 0x07u));
}

static inline uint8_t ads1220_make_reg3(uint8_t i1mux, uint8_t i2mux, bool shared_drdy)
{
	return (uint8_t)(((i1mux & 0x07u) << 5) | ((i2mux & 0x07u) << 2) |
			 (shared_drdy ? 0x02u : 0x00u));
}

static inline int32_t ads1220_decode_s24(const uint8_t bytes[3])
{
	uint32_t raw = ((uint32_t)bytes[0] << 16) |
		       ((uint32_t)bytes[1] << 8) |
		       (uint32_t)bytes[2];

	return (raw & 0x800000u) ? ((int32_t)raw - 0x1000000) : (int32_t)raw;
}

static inline int16_t ads1220_decode_temp_c_x100(const uint8_t bytes[3])
{
	uint32_t raw24 = ((uint32_t)bytes[0] << 16) |
			 ((uint32_t)bytes[1] << 8) |
			 (uint32_t)bytes[2];
	uint32_t u14 = (raw24 >> 10) & 0x3FFFu;
	int32_t s14 = (u14 & 0x2000u) ? ((int32_t)u14 - 0x4000) : (int32_t)u14;

	/* 1 LSB = 0.03125 deg C = 1/32 deg C; round to nearest 0.01 deg C. */
	return (int16_t)((s14 * 100 + (s14 >= 0 ? 16 : -16)) / 32);
}

/* Validate registers against ADS1220 datasheet and BCCPM V1.3.2 hardware rules. */
int ads1220_validate_config(const uint8_t regs[ADS1220_REG_COUNT]);

/* Legacy init (fixed AIN0-AIN1, gain 16, REFP0/REFN0, 20 SPS single-shot). */
int ads1220_init(void);

/* Configurable init: SPI, DRDY IRQ, bridge regulator, RESET, WREG + readback verify. */
int ads1220_init_config(const uint8_t initial_regs[ADS1220_REG_COUNT]);

#ifdef CONFIG_BCCPM_ADS1220_SCOPE_TEST
/* Holds CS active and repeats until reset. Returns on setup failure. */
int ads1220_run_scope_test(void);
#endif

/* TPS22917 bridge excitation & REFP0 switch (defaults off). */
int ads1220_bridge_init(void);
int ads1220_bridge_set(bool enabled);
bool ads1220_bridge_is_enabled(void);

int ads1220_reset(void);
int ads1220_start(void);
int ads1220_powerdown(void);

int ads1220_read_regs(uint8_t first, uint8_t *dest, uint8_t count);
int ads1220_write_regs(uint8_t first, const uint8_t *src, uint8_t count);
int ads1220_set_config(const uint8_t regs[ADS1220_REG_COUNT]);
int ads1220_get_config(uint8_t regs[ADS1220_REG_COUNT]);

/* Legacy polling read: returns -EAGAIN until DRDY is active. */
int ads1220_read(int32_t *code);

/* Interrupt-driven DRDY wait and direct / RDATA conversion reads. */
void ads1220_clear_drdy(void);
int ads1220_wait_drdy(k_timeout_t timeout, uint32_t *timestamp_us);
int ads1220_read_conversion_direct(int32_t *out);
int ads1220_read_conversion_rdata(int32_t *out);

/* One-shot internal die temperature measurement (0.01 deg C), then restores registers. */
int ads1220_measure_temp_c_x100(int16_t *temp_c_x100);

#endif /* BCCPM_ADS1220_H_ */
