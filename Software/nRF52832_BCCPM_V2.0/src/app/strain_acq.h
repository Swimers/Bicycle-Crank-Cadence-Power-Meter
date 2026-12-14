#ifndef BCCPM_STRAIN_ACQ_H_
#define BCCPM_STRAIN_ACQ_H_

#include <stdbool.h>
#include <stdint.h>

#define STRAIN_PROTO_VERSION 1u

#define STRAIN_STATE_IDLE      0u
#define STRAIN_STATE_STREAMING 1u
#define STRAIN_STATE_ERROR     2u

#define STRAIN_FLAG_ADC_ERROR   BIT(0)
#define STRAIN_FLAG_SATURATED   BIT(1)
#define STRAIN_FLAG_SHORT_MODE  BIT(2)
#define STRAIN_FLAG_SWAPPED_POL BIT(3)

#define STRAIN_PRESET_SHORT_MODE    BIT(0)
#define STRAIN_PRESET_VREF_INTERNAL BIT(1)
#define STRAIN_PRESET_FILTER_50_60  BIT(2)
#define STRAIN_PRESET_SWAP_POLARITY BIT(3)
#define STRAIN_PRESET_VREF_AVDD     BIT(4)

#define STRAIN_TEMP_NA   INT16_MIN
#define STRAIN_OFFSET_NA INT32_MIN

#define STRAIN_DATA_HEADER_LEN   8u
#define STRAIN_MAX_BATCH_SAMPLES 4u
#define STRAIN_DATA_MAX_LEN      (STRAIN_DATA_HEADER_LEN + STRAIN_MAX_BATCH_SAMPLES * 3u)
#define STRAIN_STATUS_LEN        20u

struct strain_status {
	uint8_t proto_ver;
	uint8_t state;
	uint8_t regs[4];
	int16_t last_err;
	int16_t temp_c_x100;
	int32_t short_offset_code;
	uint32_t sample_count;
	uint16_t drop_count;
};

/* Start the ADS1220 continuous acquisition worker thread. */
void strain_acq_start(void);

/* Build and validate ADS1220 registers for BCCPM V1.3.2 from preset fields. */
int strain_acq_build_preset(uint8_t gain_code, uint8_t dr_code, uint8_t mode_flags,
			    uint8_t out_regs[4]);

/* Asynchronous control requests (validated synchronously in GATT write handler). */
void strain_acq_set_streaming(bool enabled);
int strain_acq_request_config(const uint8_t regs[4]);
void strain_acq_request_measure_temp(void);
int strain_acq_request_measure_offset(uint8_t avg_count);
void strain_acq_request_reset_stats(void);

/* Serialize current status into the 20-byte GATT Status wire format. */
void strain_acq_get_status_wire(uint8_t out[STRAIN_STATUS_LEN]);

#endif /* BCCPM_STRAIN_ACQ_H_ */
