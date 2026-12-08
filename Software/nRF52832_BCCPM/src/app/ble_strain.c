#include "ble_strain.h"
#include "strain_acq.h"
#include "drivers/ads1220.h"

#include <errno.h>
#include <zephyr/bluetooth/att.h>
#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/bluetooth/conn.h>
#include <zephyr/bluetooth/gatt.h>
#include <zephyr/bluetooth/uuid.h>
#include <zephyr/kernel.h>
#include <zephyr/sys/atomic.h>

/* Custom Strain Acquisition & Calibration Service (coexists with ble_dfu 85b8f1xx). */
#define STRAIN_SERVICE_UUID_VAL \
	BT_UUID_128_ENCODE(0x85b8f200, 0xc8ed, 0x4be7, 0xa48f, 0x47d72e308066)
#define STRAIN_DATA_UUID_VAL \
	BT_UUID_128_ENCODE(0x85b8f201, 0xc8ed, 0x4be7, 0xa48f, 0x47d72e308066)
#define STRAIN_CTRL_UUID_VAL \
	BT_UUID_128_ENCODE(0x85b8f202, 0xc8ed, 0x4be7, 0xa48f, 0x47d72e308066)
#define STRAIN_STATUS_UUID_VAL \
	BT_UUID_128_ENCODE(0x85b8f203, 0xc8ed, 0x4be7, 0xa48f, 0x47d72e308066)

#define STRAIN_SERVICE_UUID BT_UUID_DECLARE_128(STRAIN_SERVICE_UUID_VAL)
#define STRAIN_DATA_UUID    BT_UUID_DECLARE_128(STRAIN_DATA_UUID_VAL)
#define STRAIN_CTRL_UUID    BT_UUID_DECLARE_128(STRAIN_CTRL_UUID_VAL)
#define STRAIN_STATUS_UUID  BT_UUID_DECLARE_128(STRAIN_STATUS_UUID_VAL)

#define CMD_START_STREAM    0x01u
#define CMD_STOP_STREAM     0x02u
#define CMD_SET_CONFIG      0x03u
#define CMD_SET_PRESET      0x04u
#define CMD_MEASURE_TEMP    0x05u
#define CMD_MEASURE_OFFSET  0x06u
#define CMD_RESET_STATS     0x07u

static atomic_t data_subscribed;
static atomic_t status_subscribed;

static void data_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	ARG_UNUSED(attr);

	if (value == BT_GATT_CCC_NOTIFY) {
		atomic_set(&data_subscribed, 1);
		strain_acq_set_streaming(true);
	} else {
		atomic_clear(&data_subscribed);
		strain_acq_set_streaming(false);
	}
}

static void status_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	ARG_UNUSED(attr);

	if (value == BT_GATT_CCC_NOTIFY) {
		atomic_set(&status_subscribed, 1);
		uint8_t wire[STRAIN_STATUS_LEN];

		strain_acq_get_status_wire(wire);
		ble_strain_notify_status(wire);
	} else {
		atomic_clear(&status_subscribed);
	}
}

static ssize_t read_status(struct bt_conn *conn, const struct bt_gatt_attr *attr,
			   void *buf, uint16_t len, uint16_t offset)
{
	uint8_t wire[STRAIN_STATUS_LEN];

	strain_acq_get_status_wire(wire);
	return bt_gatt_attr_read(conn, attr, buf, len, offset, wire, sizeof(wire));
}

static ssize_t write_control(struct bt_conn *conn, const struct bt_gatt_attr *attr,
			     const void *buf, uint16_t len, uint16_t offset, uint8_t flags)
{
	ARG_UNUSED(conn);
	ARG_UNUSED(attr);

	if (flags != 0) {
		return BT_GATT_ERR(BT_ATT_ERR_WRITE_NOT_PERMITTED);
	}
	if (offset != 0) {
		return BT_GATT_ERR(BT_ATT_ERR_INVALID_OFFSET);
	}
	if (len == 0) {
		return BT_GATT_ERR(BT_ATT_ERR_INVALID_ATTRIBUTE_LEN);
	}

	const uint8_t *cmd = (const uint8_t *)buf;

	switch (cmd[0]) {
	case CMD_START_STREAM:
		if (len != 1) {
			return BT_GATT_ERR(BT_ATT_ERR_INVALID_ATTRIBUTE_LEN);
		}
		strain_acq_set_streaming(true);
		return len;

	case CMD_STOP_STREAM:
		if (len != 1) {
			return BT_GATT_ERR(BT_ATT_ERR_INVALID_ATTRIBUTE_LEN);
		}
		strain_acq_set_streaming(false);
		return len;

	case CMD_SET_CONFIG:
		if (len != 5) {
			return BT_GATT_ERR(BT_ATT_ERR_INVALID_ATTRIBUTE_LEN);
		}
		if (strain_acq_request_config(&cmd[1]) != 0) {
			return BT_GATT_ERR(BT_ATT_ERR_VALUE_NOT_ALLOWED);
		}
		return len;

	case CMD_SET_PRESET: {
		if (len != 4) {
			return BT_GATT_ERR(BT_ATT_ERR_INVALID_ATTRIBUTE_LEN);
		}
		uint8_t regs[ADS1220_REG_COUNT];

		if (strain_acq_build_preset(cmd[1], cmd[2], cmd[3], regs) != 0) {
			return BT_GATT_ERR(BT_ATT_ERR_VALUE_NOT_ALLOWED);
		}
		if (strain_acq_request_config(regs) != 0) {
			return BT_GATT_ERR(BT_ATT_ERR_VALUE_NOT_ALLOWED);
		}
		return len;
	}

	case CMD_MEASURE_TEMP:
		if (len != 1) {
			return BT_GATT_ERR(BT_ATT_ERR_INVALID_ATTRIBUTE_LEN);
		}
		strain_acq_request_measure_temp();
		return len;

	case CMD_MEASURE_OFFSET:
		if (len != 2) {
			return BT_GATT_ERR(BT_ATT_ERR_INVALID_ATTRIBUTE_LEN);
		}
		if (strain_acq_request_measure_offset(cmd[1]) != 0) {
			return BT_GATT_ERR(BT_ATT_ERR_VALUE_NOT_ALLOWED);
		}
		return len;

	case CMD_RESET_STATS:
		if (len != 1) {
			return BT_GATT_ERR(BT_ATT_ERR_INVALID_ATTRIBUTE_LEN);
		}
		strain_acq_request_reset_stats();
		return len;

	default:
		return BT_GATT_ERR(BT_ATT_ERR_VALUE_NOT_ALLOWED);
	}
}

BT_GATT_SERVICE_DEFINE(strain_service,
	BT_GATT_PRIMARY_SERVICE(STRAIN_SERVICE_UUID),
	BT_GATT_CHARACTERISTIC(STRAIN_DATA_UUID, BT_GATT_CHRC_NOTIFY, BT_GATT_PERM_NONE,
			       NULL, NULL, NULL),
	BT_GATT_CCC(data_ccc_changed, BT_GATT_PERM_READ | BT_GATT_PERM_WRITE),
	BT_GATT_CHARACTERISTIC(STRAIN_CTRL_UUID, BT_GATT_CHRC_WRITE, BT_GATT_PERM_WRITE,
			       NULL, write_control, NULL),
	BT_GATT_CHARACTERISTIC(STRAIN_STATUS_UUID, BT_GATT_CHRC_READ | BT_GATT_CHRC_NOTIFY,
			       BT_GATT_PERM_READ, read_status, NULL, NULL),
	BT_GATT_CCC(status_ccc_changed, BT_GATT_PERM_READ | BT_GATT_PERM_WRITE)
);

static void disconnected(struct bt_conn *conn, uint8_t reason)
{
	ARG_UNUSED(conn);
	ARG_UNUSED(reason);

	atomic_clear(&data_subscribed);
	atomic_clear(&status_subscribed);
	strain_acq_set_streaming(false);
}

BT_CONN_CB_DEFINE(strain_conn_callbacks) = {
	.disconnected = disconnected,
};

int ble_strain_notify_data(const uint8_t *payload, size_t len)
{
	if (!atomic_get(&data_subscribed)) {
		return -ENOTCONN;
	}
	return bt_gatt_notify_uuid(NULL, STRAIN_DATA_UUID, strain_service.attrs, payload, len);
}

void ble_strain_notify_status(const uint8_t status_wire[STRAIN_STATUS_LEN])
{
	if (!atomic_get(&status_subscribed)) {
		return;
	}
	(void)bt_gatt_notify_uuid(NULL, STRAIN_STATUS_UUID, strain_service.attrs,
				  status_wire, STRAIN_STATUS_LEN);
}

bool ble_strain_is_data_subscribed(void)
{
	return atomic_get(&data_subscribed) != 0;
}
