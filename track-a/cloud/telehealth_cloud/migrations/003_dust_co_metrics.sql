-- Track A adds two metrics (firmware 0.4.0, sensor revision dht22-ldr-gp2y-mq7-r3).
--
-- dust_raw: raw ADC count of a Sharp GP2Y1010AU0F optical dust sensor. Like light_raw it is uncalibrated and is
-- never relabelled as ug/m3 or PM2.5 mass: the catalog name, unit and every consumer say "ADC count".
-- co_raw: raw ADC count of the AO pin of a common 4-pin MQ-7 module (heater held at 5 V, no 5 V / 1.4 V cycling,
-- no burn-in compensation, DO unused). Uncalibrated and never relabelled as ppm, a CO concentration or a safety
-- reading. Quality semantics and aggregations are exactly those of dust_raw.
--
-- Batches from a Pi that predates these metrics carry only the first three and stay valid: the catalog is
-- only consulted for the metrics a record names.
INSERT INTO metric_catalog (metric_id, name, unit, valid_min, valid_max, aggregation) VALUES
  ('dust_raw', 'Dust (ADC count)',                  'raw_count', 0, 1023, ARRAY['min','max','avg']),
  ('co_raw',   'Carbon monoxide MQ-7 (ADC count)',  'raw_count', 0, 1023, ARRAY['min','max','avg']);
