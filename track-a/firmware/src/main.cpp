// Track A UNO firmware, USB serial protocol v2 (docs/track-a/spec.md).
//
// One `boot` line after every reset, then one `sample` line per interval.
// A metric that cannot be read is sent as `null`; the other metrics are
// still sent. `light_raw`, `dust_raw` and `co_raw` are unscaled 0-1023 ADC
// values, never lux, never ug/m3 and never ppm: the dust and MQ-7 sensors
// are not calibrated against a reference instrument. `co_raw` is one
// analogRead of the MQ-7 module with its heater held at 5 V and no
// warm-up handling, so it drifts for the first minutes after power-on and
// needs a long first burn-in; it is not a CO alarm.
//
// `sound_raw` is the RMS of the AC part of one 256-sample window of a
// MAX4466 microphone amplifier on A4, in ADC counts. It is not dB, not
// dB SPL and not a loudness meter. The MAX4466 has no automatic gain
// control: its gain is set by the trimmer on the breakout (25x to 125x), so
// the scale of the count depends on that setting, and very loud sound clips
// at the supply rails and flattens the count. The window mean and the samples
// are never sent or kept; no audio leaves this sketch, only this one number.

#include <Arduino.h>
#include <DHT.h>

#ifndef SAMPLE_INTERVAL_MS
#define SAMPLE_INTERVAL_MS 5000UL
#endif
#ifndef FIRMWARE_VERSION
#define FIRMWARE_VERSION "0.5.1"
#endif
#ifndef SENSOR_REVISION
#define SENSOR_REVISION "dht22-ldr-gp2y-mq7-max4466-r5"
#endif

namespace {

// Pins follow the planned Grove wiring: DHT22 on A0 (used as a digital
// pin), light sensor on A1 (analog). The Sharp GP2Y1010AU0F dust sensor
// reads on A2; its LED terminal is on D2, an open drain input (pulled low =
// LED on, released = LED off). The MQ-7 carbon monoxide module AO output
// is on A3 (analog); its DO pin is not connected. The MAX4466 microphone
// amplifier OUT is on A4 (analog); with VCC on 5 V its quiet output sits at
// VCC/2, about 2.5 V, the middle of the ADC range.
constexpr uint8_t kDhtPin = A0;
constexpr uint8_t kLightPin = A1;
constexpr uint8_t kDustPin = A2;
constexpr uint8_t kCoPin = A3;
constexpr uint8_t kSoundPin = A4;
constexpr uint8_t kDustLedPin = 2;

constexpr unsigned long kSampleIntervalMs = SAMPLE_INTERVAL_MS;

// DHT22 datasheet: no more than one reading every 2 s.
constexpr unsigned long kDhtMinIntervalMs = 2000UL;
static_assert(SAMPLE_INTERVAL_MS >= kDhtMinIntervalMs,
              "SAMPLE_INTERVAL_MS is shorter than the DHT22 minimum");

// GP2Y1010AU0F LED terminal (datasheet p. 4 and 5, Fig. 1 and 2): an open
// drain input. The LED is on while the pin is pulled low and off while it is
// released (input, no pull-up); the pin is never driven high. Recommended
// pulse: 0.32 +/- 0.02 ms every 10 +/- 1 ms, with Vo sampled 0.28 ms after
// the LED turns on.
constexpr unsigned int kDustPulseUs = 320;
constexpr unsigned int kDustOffDelayUs = 9680;
constexpr unsigned long kDustCycleUs = kDustPulseUs + kDustOffDelayUs;
// analogRead() blocks for about 112 us, which would keep the LED on for
// about 430 us. The conversion is started by hand instead, and the LED is
// released while it is still running. The ADC holds its input 1.5 ADC clocks
// after a conversion starts (12 us at the default 125 kHz), plus up to one
// more clock (8 us) until the next clock edge, so starting 264 us after the
// LED turns on samples at about 280 us.
constexpr unsigned int kDustAdcStartUs = 264;
static_assert(kDustAdcStartUs < kDustPulseUs,
              "the dust ADC conversion must start while the LED is on");
// Readings averaged into one `dust_raw`.
constexpr uint8_t kDustReadings = 10;
// Reading blocks loop(); keep it a small part of one interval.
static_assert(kDustReadings * kDustCycleUs <= SAMPLE_INTERVAL_MS * 100UL,
              "dust averaging takes more than 10% of SAMPLE_INTERVAL_MS");

// Back-to-back analogRead()s at the default ADC prescaler (128, 13 ADC
// clocks at 125 kHz), about 104 us each: 256 samples are about 27 ms.
constexpr uint16_t kSoundSamples = 256;
constexpr unsigned long kSoundSampleUs = 104;
static_assert(kSoundSamples * kSoundSampleUs <= SAMPLE_INTERVAL_MS * 100UL,
              "sound window takes more than 10% of SAMPLE_INTERVAL_MS");

DHT dht(kDhtPin, DHT22);
unsigned long lastSlotMs = 0;
unsigned long sequence = 0;

void printNullableFloat(float value) {
  if (isnan(value) || isinf(value)) {
    Serial.print(F("null"));
  } else {
    Serial.print(value, 1);
  }
}

int readDustRaw() {
  analogRead(kDustPin);  // selects the channel for the conversions below
  unsigned long sum = 0;
  for (uint8_t i = 0; i < kDustReadings; i++) {
    // The PORT bit of the pin stays 0, so output mode pulls it low.
    pinMode(kDustLedPin, OUTPUT);  // LED on
    delayMicroseconds(kDustAdcStartUs);
    ADCSRA |= _BV(ADSC);  // ATmega328P: start one conversion, no waiting
    delayMicroseconds(kDustPulseUs - kDustAdcStartUs);
    pinMode(kDustLedPin, INPUT);  // LED off: released, not driven high
    // The conversion ends about 100 us after it starts, but the ADC held its
    // input 12 us after the start, while the LED was still on.
    while (ADCSRA & _BV(ADSC)) {
    }
    sum += ADC;
    delayMicroseconds(kDustOffDelayUs);
  }
  return (sum + kDustReadings / 2) / kDustReadings;
}

// RMS of the AC component of one window of A4 samples, in ADC counts:
// sqrt(mean(x^2) - mean(x)^2), so the amplifier's DC bias drops out. The
// variance is exact in integers (kSoundSamples * sumSq - sum^2 is never
// negative) and only the final square root uses floating point.
int readSoundRaw() {
  uint32_t sum = 0;
  uint64_t sumSq = 0;
  for (uint16_t i = 0; i < kSoundSamples; i++) {
    const uint32_t sample = analogRead(kSoundPin);
    sum += sample;
    sumSq += static_cast<uint64_t>(sample) * sample;
  }
  const uint64_t scaledVariance =
      kSoundSamples * sumSq - static_cast<uint64_t>(sum) * sum;
  const float rms = sqrt(static_cast<float>(scaledVariance)) / kSoundSamples;
  const int counts = static_cast<int>(rms + 0.5f);
  return counts > 1023 ? 1023 : counts;
}

void printBoot() {
  Serial.print(F("{\"type\":\"boot\",\"firmware_version\":\""));
  Serial.print(F(FIRMWARE_VERSION));
  Serial.print(F("\",\"sensor_revision\":\""));
  Serial.print(F(SENSOR_REVISION));
  Serial.print(F("\",\"interval_ms\":"));
  Serial.print(kSampleIntervalMs);
  Serial.println(F("}"));
}

void printSample() {
  // One DHT transaction per sample: the library serves the second call
  // from the first reading, so temperature and humidity share one result.
  const float temperature = dht.readTemperature();
  const float humidity = dht.readHumidity();
  const int lightRaw = analogRead(kLightPin);
  const int dustRaw = readDustRaw();
  const int coRaw = analogRead(kCoPin);
  const int soundRaw = readSoundRaw();

  Serial.print(F("{\"type\":\"sample\",\"seq\":"));
  Serial.print(sequence++);
  Serial.print(F(",\"uptime_ms\":"));
  // millis() is 32-bit and wraps after about 49.7 days; the Pi identifies samples by seq, not uptime.
  Serial.print(millis());
  Serial.print(F(",\"temp_c\":"));
  printNullableFloat(temperature);
  Serial.print(F(",\"rh_pct\":"));
  printNullableFloat(humidity);
  Serial.print(F(",\"light_raw\":"));
  Serial.print(lightRaw);
  Serial.print(F(",\"dust_raw\":"));
  Serial.print(dustRaw);
  Serial.print(F(",\"co_raw\":"));
  Serial.print(coRaw);
  Serial.print(F(",\"sound_raw\":"));
  Serial.print(soundRaw);
  Serial.println(F("}"));
}

}  // namespace

void setup() {
  Serial.begin(115200);
  dht.begin();
  pinMode(kDustLedPin, INPUT);  // LED off: open drain, never driven high
  printBoot();
  lastSlotMs = millis();
}

void loop() {
  const unsigned long now = millis();
  if (now - lastSlotMs >= kSampleIntervalMs) {
    lastSlotMs += kSampleIntervalMs;  // keep the cadence free of drift
    printSample();
  }
}
