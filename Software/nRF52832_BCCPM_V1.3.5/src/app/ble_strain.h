#ifndef BCCPM_BLE_STRAIN_H_
#define BCCPM_BLE_STRAIN_H_

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "strain_acq.h"

/* Send a 11..20 byte strain sample batch notification. */
int ble_strain_notify_data(const uint8_t *payload, size_t len);

/* Send a 20-byte strain status notification if Status CCC is subscribed. */
void ble_strain_notify_status(const uint8_t status_wire[STRAIN_STATUS_LEN]);

bool ble_strain_is_data_subscribed(void);

#endif /* BCCPM_BLE_STRAIN_H_ */
