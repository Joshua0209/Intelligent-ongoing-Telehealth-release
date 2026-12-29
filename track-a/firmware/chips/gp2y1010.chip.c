// Wokwi model of the Sharp GP2Y1010AU0F optical dust sensor, with its real
// 6-pin layout (datasheet order): 1 V-LED, 2 LED-GND, 3 LED, 4 S-GND, 5 Vo, 6 Vcc.
//
// Modelled: the LED terminal is an open drain input, active low. While it is
// pulled low the LED is on and Vo is `outputVolts` (the slider); while it is
// high or released the LED is off and Vo is 0 V. The pin has a pull-up here,
// standing for the bias resistor inside the real sensor (datasheet Fig. 1),
// so a pin that nothing drives is LED off. So the firmware only reads a value
// if D2 is wired to LED and pulls it low.
//
// Not modelled: the rise time of Vo, the dust-density to voltage curve, and the
// supply pins (V-LED, LED-GND, S-GND, Vcc are never read; the project's static
// tests check that V-LED is behind the 150 ohm resistor with the 220 uF
// capacitor across V-LED and LED-GND, and that the rest are on 5V and GND).

#include "wokwi-api.h"
#include <stdlib.h>

typedef struct {
  pin_t vo;
  uint32_t output_volts;
} chip_state_t;

static void led_changed(void *user_data, pin_t pin, uint32_t value) {
  (void)pin;
  chip_state_t *chip = (chip_state_t *)user_data;
  pin_dac_write(chip->vo, value == LOW ? attr_read_float(chip->output_volts) : 0.0f);
}

void chip_init(void) {
  chip_state_t *chip = (chip_state_t *)malloc(sizeof(chip_state_t));
  chip->vo = pin_init("Vo", ANALOG);
  chip->output_volts = attr_init_float("outputVolts", 1.0f);
  pin_dac_write(chip->vo, 0.0f);

  const pin_watch_config_t config = {
    .edge = BOTH,
    .pin_change = led_changed,
    .user_data = chip,
  };
  pin_watch(pin_init("LED", INPUT_PULLUP), &config);
}
