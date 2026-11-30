#ifndef BCCPM_ADS1220_H_
#define BCCPM_ADS1220_H_

#include <stdint.h>
#include <stdbool.h>

/* Fixed AIN0-AIN1, gain 16, external REFP0/REFN0, 20 SPS single-shot.
 * Calls must be serialized and made from thread context.
 */
int ads1220_init(void);
#ifdef CONFIG_BCCPM_ADS1220_SCOPE_TEST
/* Holds CS active and repeats until reset. Returns on setup failure. */
int ads1220_run_scope_test(void);
#endif
/* Bridge supply defaults off. Enable it before starting a conversion. */
int ads1220_bridge_init(void);
int ads1220_bridge_set(bool enabled);
int ads1220_start(void);
/* Returns -EAGAIN until the current conversion is ready. */
int ads1220_read(int32_t *code);

#endif
