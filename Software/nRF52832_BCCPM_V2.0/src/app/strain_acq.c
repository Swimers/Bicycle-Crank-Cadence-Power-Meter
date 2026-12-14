#include "strain_acq.h"
#include "ble_strain.h"
#include "drivers/ads1220.h"

#include <errno.h>
#include <string.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/sys/byteorder.h>

LOG_MODULE_REGISTER(strain_acq, LOG_LEVEL_INF);

#define STRAIN_DRDY_TIMEOUT_MS 250
#define STRAIN_RETRY_DELAY_MS  500
#define STRAIN_OFFSET_MIN_AVG  1u
#define STRAIN_OFFSET_MAX_AVG  64u

static K_MUTEX_DEFINE(state_lock);
static K_SEM_DEFINE(ctrl_sem, 0, 1);

static struct strain_status cur_status = {
	.proto_ver = STRAIN_PROTO_VERSION,
	.state = STRAIN_STATE_IDLE,
	.regs = { 0, 0, 0, 0 },
	.last_err = 0,
	.temp_c_x100 = STRAIN_TEMP_NA,
	.short_offset_code = STRAIN_OFFSET_NA,
	.sample_count = 0,
	.drop_count = 0,
};

static bool want_streaming;
static bool pending_config;
static uint8_t pending_regs[ADS1220_REG_COUNT];
static bool pending_temp;
static bool pending_offset;
static uint8_t pending_offset_avg;
static bool pending_reset_stats;

static void default_regs(uint8_t out[ADS1220_REG_COUNT])
{
	/* BCCPM V1.3.2 default: 0C 44 40 00
	 * AIN0-AIN1, PGA 64x, Normal 90 SPS continuous, external REFP0/REFN0, dedicated DRDY#.
	 */
	out[0] = ads1220_make_reg0(ADS1220_MUX_AIN0_AIN1,
				   (uint8_t)CONFIG_BCCPM_STRAIN_DEFAULT_GAIN_CODE,
				   false);
	out[1] = ads1220_make_reg1((uint8_t)CONFIG_BCCPM_STRAIN_DEFAULT_DR_CODE,
				   ADS1220_MODE_NORMAL, true, false, false);
	out[2] = ads1220_make_reg2(ADS1220_VREF_REFP0, ADS1220_FILTER_NONE, false, 0);
	out[3] = ads1220_make_reg3(0, 0, false);
}

static void pack_status_locked(uint8_t out[STRAIN_STATUS_LEN])
{
	out[0] = cur_status.proto_ver;
	out[1] = cur_status.state;
	memcpy(&out[2], cur_status.regs, ADS1220_REG_COUNT);
	sys_put_le16((uint16_t)cur_status.last_err, &out[6]);
	sys_put_le16((uint16_t)cur_status.temp_c_x100, &out[8]);
	sys_put_le32((uint32_t)cur_status.short_offset_code, &out[10]);
	sys_put_le32(cur_status.sample_count, &out[14]);
	sys_put_le16(cur_status.drop_count, &out[18]);
}

static void publish_status(void)
{
	uint8_t wire[STRAIN_STATUS_LEN];

	k_mutex_lock(&state_lock, K_FOREVER);
	pack_status_locked(wire);
	k_mutex_unlock(&state_lock);

	ble_strain_notify_status(wire);
}

static uint8_t batch_size_for_regs(const uint8_t regs[ADS1220_REG_COUNT])
{
	uint8_t dr = (regs[1] >> 5) & 0x07u;
	uint8_t mode = (regs[1] >> 3) & 0x03u;

	if (mode == ADS1220_MODE_DUTY) {
		return 1u;
	}
	if (mode == ADS1220_MODE_NORMAL) {
		if (dr == ADS1220_DR_20_SPS) {
			return 1u;
		}
		if (dr == ADS1220_DR_45_SPS) {
			return 2u;
		}
	}
	return STRAIN_MAX_BATCH_SAMPLES;
}

static uint8_t make_cfg_tag(const uint8_t regs[ADS1220_REG_COUNT])
{
	uint8_t gain = (regs[0] >> 1) & 0x07u;
	uint8_t dr = (regs[1] >> 5) & 0x07u;
	uint8_t vref = (regs[2] >> 6) & 0x03u;

	return (uint8_t)((vref << 6) | (dr << 3) | gain);
}

static void put_s24_le(uint8_t *dst, int32_t val)
{
	uint32_t u = (uint32_t)val;

	dst[0] = (uint8_t)(u & 0xFFu);
	dst[1] = (uint8_t)((u >> 8) & 0xFFu);
	dst[2] = (uint8_t)((u >> 16) & 0xFFu);
}

int strain_acq_build_preset(uint8_t gain_code, uint8_t dr_code, uint8_t mode_flags,
			    uint8_t out_regs[ADS1220_REG_COUNT])
{
	const uint8_t valid_mask = STRAIN_PRESET_SHORT_MODE | STRAIN_PRESET_VREF_INTERNAL |
				   STRAIN_PRESET_FILTER_50_60 | STRAIN_PRESET_SWAP_POLARITY |
				   STRAIN_PRESET_VREF_AVDD;

	if (out_regs == NULL || gain_code > ADS1220_GAIN_128 || dr_code > ADS1220_DR_1000_SPS) {
		return -EINVAL;
	}
	if ((mode_flags & ~valid_mask) != 0) {
		return -EINVAL;
	}
	if ((mode_flags & STRAIN_PRESET_VREF_INTERNAL) != 0 &&
	    (mode_flags & STRAIN_PRESET_VREF_AVDD) != 0) {
		return -EINVAL;
	}

	uint8_t mux = ADS1220_MUX_AIN0_AIN1;

	if ((mode_flags & STRAIN_PRESET_SHORT_MODE) != 0) {
		mux = ADS1220_MUX_SHORT_MID;
	} else if ((mode_flags & STRAIN_PRESET_SWAP_POLARITY) != 0) {
		mux = ADS1220_MUX_AIN1_AIN0;
	}

	uint8_t vref = ADS1220_VREF_REFP0;

	if ((mode_flags & STRAIN_PRESET_VREF_INTERNAL) != 0) {
		vref = ADS1220_VREF_INTERNAL;
	} else if ((mode_flags & STRAIN_PRESET_VREF_AVDD) != 0) {
		vref = ADS1220_VREF_AVDD;
	}

	uint8_t filter = ((mode_flags & STRAIN_PRESET_FILTER_50_60) != 0)
				 ? ADS1220_FILTER_50_60
				 : ADS1220_FILTER_NONE;

	out_regs[0] = ads1220_make_reg0(mux, gain_code, false);
	out_regs[1] = ads1220_make_reg1(dr_code, ADS1220_MODE_NORMAL, true, false, false);
	out_regs[2] = ads1220_make_reg2(vref, filter, false, 0);
	out_regs[3] = ads1220_make_reg3(0, 0, false);

	return ads1220_validate_config(out_regs);
}

void strain_acq_set_streaming(bool enabled)
{
	k_mutex_lock(&state_lock, K_FOREVER);
	want_streaming = enabled;
	k_mutex_unlock(&state_lock);
	k_sem_give(&ctrl_sem);
}

int strain_acq_request_config(const uint8_t regs[ADS1220_REG_COUNT])
{
	int err = ads1220_validate_config(regs);

	if (err != 0) {
		return err;
	}

	k_mutex_lock(&state_lock, K_FOREVER);
	memcpy(pending_regs, regs, ADS1220_REG_COUNT);
	pending_config = true;
	k_mutex_unlock(&state_lock);
	k_sem_give(&ctrl_sem);
	return 0;
}

void strain_acq_request_measure_temp(void)
{
	k_mutex_lock(&state_lock, K_FOREVER);
	pending_temp = true;
	k_mutex_unlock(&state_lock);
	k_sem_give(&ctrl_sem);
}

int strain_acq_request_measure_offset(uint8_t avg_count)
{
	if (avg_count < STRAIN_OFFSET_MIN_AVG || avg_count > STRAIN_OFFSET_MAX_AVG) {
		return -EINVAL;
	}

	k_mutex_lock(&state_lock, K_FOREVER);
	pending_offset_avg = avg_count;
	pending_offset = true;
	k_mutex_unlock(&state_lock);
	k_sem_give(&ctrl_sem);
	return 0;
}

void strain_acq_request_reset_stats(void)
{
	k_mutex_lock(&state_lock, K_FOREVER);
	pending_reset_stats = true;
	k_mutex_unlock(&state_lock);
	k_sem_give(&ctrl_sem);
}

void strain_acq_get_status_wire(uint8_t out[STRAIN_STATUS_LEN])
{
	k_mutex_lock(&state_lock, K_FOREVER);
	pack_status_locked(out);
	k_mutex_unlock(&state_lock);
}

static int ensure_bridge_power(bool enabled)
{
	bool was_on = ads1220_bridge_is_enabled();
	int err = ads1220_bridge_set(enabled);

	if (err == 0 && enabled && !was_on) {
		/* Allow TPS22917 output, REFP0 cap, and RC filter to settle. */
		k_msleep(CONFIG_BCCPM_BRIDGE_SETTLE_MS);
	}
	return err;
}

static int measure_short_offset(const uint8_t active_regs[ADS1220_REG_COUNT],
				uint8_t avg_count, int32_t *out_offset)
{
	uint8_t short_regs[ADS1220_REG_COUNT];
	bool was_bridge_on = ads1220_bridge_is_enabled();
	uint8_t vref = (active_regs[2] >> 6) & 0x03u;
	int err = 0;

	if (vref == ADS1220_VREF_REFP0 && !was_bridge_on) {
		err = ensure_bridge_power(true);
		if (err != 0) {
			return err;
		}
	}

	memcpy(short_regs, active_regs, sizeof(short_regs));
	/* Keep current gain, data rate, and VREF; select MUX=0xE (internal short) & CM=1. */
	short_regs[0] = (uint8_t)((short_regs[0] & 0x0Fu) | (ADS1220_MUX_SHORT_MID << 4));
	short_regs[1] = (uint8_t)((short_regs[1] & ~0x02u) | 0x04u);

	err = ads1220_set_config(short_regs);
	if (err == 0) {
		ads1220_clear_drdy();
		err = ads1220_start();
	}

	int64_t sum = 0;

	/* Discard first conversion after MUX change, then average avg_count samples. */
	for (uint8_t i = 0; err == 0 && i <= avg_count; i++) {
		int32_t raw = 0;

		err = ads1220_wait_drdy(K_MSEC(STRAIN_DRDY_TIMEOUT_MS), NULL);
		if (err == 0) {
			err = ads1220_read_conversion_direct(&raw);
		}
		if (err == 0 && i > 0) {
			sum += raw;
		}
	}

	int restore_err = ads1220_set_config(active_regs);

	if (!was_bridge_on) {
		(void)ads1220_powerdown();
		(void)ads1220_bridge_set(false);
	}

	if (err == 0) {
		*out_offset = (int32_t)(sum / avg_count);
	}
	return (err != 0) ? err : restore_err;
}

static void strain_thread_fn(void *p1, void *p2, void *p3)
{
	ARG_UNUSED(p1);
	ARG_UNUSED(p2);
	ARG_UNUSED(p3);

	uint8_t active_regs[ADS1220_REG_COUNT];
	bool adc_ready = false;
	bool streaming = false;
	bool discard_first = false;

	uint16_t pkt_seq = 0;
	uint8_t batch_idx = 0;
	uint8_t batch_flags = 0;
	uint32_t batch_ts_us = 0;
	int32_t batch_samples[STRAIN_MAX_BATCH_SAMPLES];

	default_regs(active_regs);
	k_mutex_lock(&state_lock, K_FOREVER);
	memcpy(cur_status.regs, active_regs, ADS1220_REG_COUNT);
	k_mutex_unlock(&state_lock);

	for (;;) {
		/* Initialize and verify ADS1220 registers over SPI. */
		if (!adc_ready) {
			int err = ads1220_init_config(active_regs);

			k_mutex_lock(&state_lock, K_FOREVER);
			cur_status.last_err = (int16_t)err;
			if (err == 0) {
				memcpy(cur_status.regs, active_regs, ADS1220_REG_COUNT);
				cur_status.state = STRAIN_STATE_IDLE;
				adc_ready = true;
			} else {
				cur_status.state = STRAIN_STATE_ERROR;
			}
			k_mutex_unlock(&state_lock);

			if (err == 0) {
				(void)ads1220_powerdown();
				(void)ads1220_bridge_set(false);
				LOG_INF("ADS1220 ready: REG=%02X %02X %02X %02X (idle, bridge OFF)",
					active_regs[0], active_regs[1],
					active_regs[2], active_regs[3]);
				publish_status();
			} else {
				LOG_WRN("ADS1220 init failed (%d), retrying", err);
				publish_status();
				k_msleep(STRAIN_RETRY_DELAY_MS);
				continue;
			}
		}

		/* Snapshot and consume pending control requests. */
		bool do_stream;
		bool do_cfg = false;
		uint8_t new_regs[ADS1220_REG_COUNT];
		bool do_temp = false;
		bool do_offset = false;
		uint8_t offset_avg = 0;
		bool do_reset_stats = false;

		k_mutex_lock(&state_lock, K_FOREVER);
		do_stream = want_streaming;
		if (pending_config) {
			memcpy(new_regs, pending_regs, ADS1220_REG_COUNT);
			pending_config = false;
			do_cfg = true;
		}
		if (pending_temp) {
			pending_temp = false;
			do_temp = true;
		}
		if (pending_offset) {
			offset_avg = pending_offset_avg;
			pending_offset = false;
			do_offset = true;
		}
		if (pending_reset_stats) {
			pending_reset_stats = false;
			do_reset_stats = true;
		}
		k_mutex_unlock(&state_lock);

		bool status_dirty = false;
		bool need_restart = false;

		if (do_reset_stats) {
			pkt_seq = 0;
			batch_idx = 0;
			k_mutex_lock(&state_lock, K_FOREVER);
			cur_status.sample_count = 0;
			cur_status.drop_count = 0;
			k_mutex_unlock(&state_lock);
			status_dirty = true;
		}

		if (do_cfg) {
			int err = ads1220_set_config(new_regs);

			k_mutex_lock(&state_lock, K_FOREVER);
			cur_status.last_err = (int16_t)err;
			if (err == 0) {
				memcpy(active_regs, new_regs, ADS1220_REG_COUNT);
				memcpy(cur_status.regs, active_regs, ADS1220_REG_COUNT);
				batch_idx = 0;
				need_restart = streaming;
				LOG_INF("ADS1220 config updated: %02X %02X %02X %02X",
					active_regs[0], active_regs[1],
					active_regs[2], active_regs[3]);
			} else {
				cur_status.state = STRAIN_STATE_ERROR;
				adc_ready = false;
				streaming = false;
				LOG_ERR("ADS1220 config failed (%d)", err);
			}
			k_mutex_unlock(&state_lock);
			status_dirty = true;
		}

		if (adc_ready && do_temp) {
			int16_t temp_c_x100 = STRAIN_TEMP_NA;
			int err = ads1220_measure_temp_c_x100(&temp_c_x100);

			k_mutex_lock(&state_lock, K_FOREVER);
			cur_status.last_err = (int16_t)err;
			if (err == 0) {
				cur_status.temp_c_x100 = temp_c_x100;
				batch_idx = 0;
				need_restart = streaming;
				LOG_INF("ADS1220 die temp: %d.%02d C",
					temp_c_x100 / 100,
					(temp_c_x100 < 0 ? -temp_c_x100 : temp_c_x100) % 100);
			} else {
				cur_status.state = STRAIN_STATE_ERROR;
				adc_ready = false;
				streaming = false;
			}
			k_mutex_unlock(&state_lock);
			if (!streaming && adc_ready) {
				(void)ads1220_powerdown();
			}
			status_dirty = true;
		}

		if (adc_ready && do_offset) {
			int32_t offset_code = STRAIN_OFFSET_NA;
			int err = measure_short_offset(active_regs, offset_avg, &offset_code);

			k_mutex_lock(&state_lock, K_FOREVER);
			cur_status.last_err = (int16_t)err;
			if (err == 0) {
				cur_status.short_offset_code = offset_code;
				batch_idx = 0;
				need_restart = streaming;
				LOG_INF("ADS1220 short offset (%u avg): %d counts",
					offset_avg, offset_code);
			} else {
				cur_status.state = STRAIN_STATE_ERROR;
				adc_ready = false;
				streaming = false;
			}
			k_mutex_unlock(&state_lock);
			status_dirty = true;
		}

		if (!adc_ready) {
			(void)ads1220_bridge_set(false);
			if (status_dirty) {
				publish_status();
			}
			continue;
		}

		/* Handle streaming start / restart / stop transitions. */
		if (do_stream && (!streaming || need_restart)) {
			/* Ensure continuous mode (CM=1) and TPS22917 bridge excitation ON. */
			int err = 0;

			if ((active_regs[1] & 0x04u) == 0) {
				active_regs[1] |= 0x04u;
				err = ads1220_set_config(active_regs);
			}
			if (err == 0) {
				err = ensure_bridge_power(true);
			}
			if (err == 0) {
				ads1220_clear_drdy();
				err = ads1220_start();
			}

			k_mutex_lock(&state_lock, K_FOREVER);
			cur_status.last_err = (int16_t)err;
			if (err == 0) {
				streaming = true;
				discard_first = true;
				batch_idx = 0;
				cur_status.state = STRAIN_STATE_STREAMING;
				memcpy(cur_status.regs, active_regs, ADS1220_REG_COUNT);
				LOG_INF("Strain streaming started (bridge ON)");
			} else {
				streaming = false;
				adc_ready = false;
				cur_status.state = STRAIN_STATE_ERROR;
				LOG_ERR("Strain start failed (%d)", err);
			}
			k_mutex_unlock(&state_lock);
			status_dirty = true;
		} else if (!do_stream && streaming) {
			(void)ads1220_powerdown();
			(void)ads1220_bridge_set(false);
			streaming = false;
			batch_idx = 0;
			k_mutex_lock(&state_lock, K_FOREVER);
			cur_status.state = STRAIN_STATE_IDLE;
			k_mutex_unlock(&state_lock);
			LOG_INF("Strain streaming stopped (bridge OFF, ADS powerdown)");
			status_dirty = true;
		}

		if (status_dirty) {
			publish_status();
		}

		if (!streaming) {
			k_sem_take(&ctrl_sem, K_FOREVER);
			continue;
		}

		/* Wait for next DRDY falling edge and read 24-bit signed conversion directly. */
		uint32_t sample_ts_us = 0;
		int err = ads1220_wait_drdy(K_MSEC(STRAIN_DRDY_TIMEOUT_MS), &sample_ts_us);
		int32_t raw = 0;

		if (err == 0) {
			err = ads1220_read_conversion_direct(&raw);
		}
		if (err != 0) {
			LOG_ERR("ADS1220 sample read failed (%d)", err);
			(void)ads1220_powerdown();
			(void)ads1220_bridge_set(false);
			k_mutex_lock(&state_lock, K_FOREVER);
			cur_status.last_err = (int16_t)err;
			cur_status.state = STRAIN_STATE_ERROR;
			k_mutex_unlock(&state_lock);
			streaming = false;
			adc_ready = false;
			publish_status();
			continue;
		}

		/* Discard first conversion after START / config change for filter settling. */
		if (discard_first) {
			discard_first = false;
			continue;
		}

		if (batch_idx == 0) {
			batch_ts_us = sample_ts_us;
			batch_flags = 0;
			uint8_t mux = (active_regs[0] >> 4) & 0x0Fu;

			if (mux == ADS1220_MUX_SHORT_MID) {
				batch_flags |= STRAIN_FLAG_SHORT_MODE;
			} else if (mux == ADS1220_MUX_AIN1_AIN0) {
				batch_flags |= STRAIN_FLAG_SWAPPED_POL;
			}
		}

		if (raw == ADS1220_RAW_MAX || raw == ADS1220_RAW_MIN) {
			batch_flags |= STRAIN_FLAG_SATURATED;
		}

		batch_samples[batch_idx++] = raw;

		k_mutex_lock(&state_lock, K_FOREVER);
		cur_status.sample_count++;
		k_mutex_unlock(&state_lock);

		uint8_t target_batch = batch_size_for_regs(active_regs);

		if (batch_idx >= target_batch) {
			uint8_t pkt[STRAIN_DATA_MAX_LEN];
			size_t pkt_len = STRAIN_DATA_HEADER_LEN + (size_t)batch_idx * 3u;

			sys_put_le16(pkt_seq++, &pkt[0]);
			sys_put_le32(batch_ts_us, &pkt[2]);
			pkt[6] = (uint8_t)((batch_idx << 4) | (batch_flags & 0x0Fu));
			pkt[7] = make_cfg_tag(active_regs);

			for (uint8_t i = 0; i < batch_idx; i++) {
				put_s24_le(&pkt[STRAIN_DATA_HEADER_LEN + i * 3u],
					   batch_samples[i]);
			}

			int notify_err = ble_strain_notify_data(pkt, pkt_len);

			if (notify_err != 0 && ble_strain_is_data_subscribed()) {
				k_mutex_lock(&state_lock, K_FOREVER);
				if (cur_status.drop_count < UINT16_MAX) {
					cur_status.drop_count++;
				}
				k_mutex_unlock(&state_lock);
			}

			batch_idx = 0;
		}
	}
}

K_THREAD_DEFINE(strain_acq_thread, 2048, strain_thread_fn, NULL, NULL, NULL, 6, 0, SYS_FOREVER_MS);

void strain_acq_start(void)
{
	k_thread_start(strain_acq_thread);
}
