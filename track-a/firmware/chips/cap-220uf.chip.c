// Wokwi stand-in for the 220 uF electrolytic capacitor that smooths the LED
// supply of the Sharp GP2Y1010AU0F (datasheet Fig. 1): + on V-LED (behind the
// 150 ohm resistor), - on LED-GND.
//
// Wokwi does not simulate capacitors, so this chip does nothing. It exists so
// the diagram shows the part, its two wires and its polarity, instead of a text
// note that is easy to miss when wiring the real circuit. The project's static
// tests check that + is on the V-LED net and - is on ground.

#include "wokwi-api.h"

void chip_init(void) {}
