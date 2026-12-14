#ifndef BCCPM_BOARD_IO_H_
#define BCCPM_BOARD_IO_H_

#include <stdbool.h>
#include <stdint.h>

/* Initialize in thread context before starting IMU or bridge ADC sampling. */
int board_io_init(void);
/* Sample twice 20 ms apart. Returns -EAGAIN on a changing input. */
int board_io_button_pressed(bool *pressed);
/* Default 4 kHz tone. Available once the buzzer PWM has initialized. */
int board_io_buzzer_set(bool on);
/* Set frequency in Hz and duty 0..100%; hardware may reject unsupported periods. */
int board_io_buzzer_configure(uint32_t frequency_hz, uint8_t duty_percent);

/* Set a steady LED1 level from thread context. 0 is off and 100 is fully on. */
int board_io_led_set_brightness(uint32_t brightness_percent);

/* Set a complete brighten/dim cycle in ms (minimum 200). 0 stops and turns off LED1. */
int board_io_led_set_breath_period(uint32_t period_ms);

#endif
