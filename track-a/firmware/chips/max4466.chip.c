// Wokwi stand-in for a MAX4466 electret microphone amplifier breakout
// (Adafruit 1063 style: VCC, GND, OUT; analog output). Wokwi has no
// sound-sensor part, so this chip only produces the kind of signal the
// firmware has to cope with: an AC waveform riding on a DC bias.
//
// Modelled: `OUT` sits at the amplifier's DC bias, VCC/2 (Adafruit's guide),
// which is 2.5 V on the 5 V rail the diagram feeds it from, plus or minus
// `amplitudeVolts`, as a 1 kHz square wave (toggled every 500 us). A square
// wave's RMS equals its peak, so with the UNO's 5 V ADC reference the firmware
// window RMS reads about amplitudeVolts / 5 * 1023 counts (1 V gives about
// 205). With the default amplitude 0 the output is a perfectly silent,
// constant 2.5 V and the firmware reads exactly 0.
//
// Not modelled: the gain trimmer (25x to 125x on the real breakout), any
// frequency response, noise, and the microphone itself. The real output swings
// rail to rail and clips there; here the amplitude is clamped so OUT stays
// between 0 V and 5 V. VCC and GND are never read (the bias assumes 5 V); the
// project's static tests check that they are wired to 5V and GND. None of this
// has been compared with a real MAX4466.

#include "wokwi-api.h"
#include <stdlib.h>

#define BIAS_VOLTS 2.5f
#define HALF_PERIOD_US 500

typedef struct {
  pin_t out;
  uint32_t amplitude_volts;
  bool is_high;
} chip_state_t;

static void toggle(void *user_data) {
  chip_state_t *chip = (chip_state_t *)user_data;
  float amplitude = attr_read_float(chip->amplitude_volts);
  // Keep OUT between the rails (0 V .. 5 V) whatever the control says.
  if (amplitude < 0.0f) amplitude = 0.0f;
  if (amplitude > BIAS_VOLTS) amplitude = BIAS_VOLTS;
  chip->is_high = !chip->is_high;
  pin_dac_write(chip->out, BIAS_VOLTS + (chip->is_high ? amplitude : -amplitude));
}

void chip_init(void) {
  chip_state_t *chip = (chip_state_t *)malloc(sizeof(chip_state_t));
  chip->out = pin_init("OUT", ANALOG);
  chip->amplitude_volts = attr_init_float("amplitudeVolts", 0.0f);
  chip->is_high = false;
  pin_dac_write(chip->out, BIAS_VOLTS);

  const timer_config_t config = {
    .user_data = chip,
    .callback = toggle,
  };
  timer_start(timer_init(&config), HALF_PERIOD_US, true);
}
