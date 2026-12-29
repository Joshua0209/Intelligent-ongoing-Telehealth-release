-- Track A adds one metric (firmware 0.5.0, sensor revision dht22-ldr-gp2y-mq7-max9814-r4; the microphone is a
-- MAX4466 from firmware 0.5.1, sensor revision dht22-ldr-gp2y-mq7-max4466-r5, with no change to this metric).
--
-- sound_raw: root-mean-square of the AC component of one window of back-to-back ADC reads of an electret
-- microphone amplifier (the window mean, i.e. the amplifier's DC bias, is subtracted first), in integer
-- ADC counts. Like light_raw it is uncalibrated and is never relabelled as dB, dB SPL or dBA, nor read as a
-- loudness: the catalog name, unit and every consumer say "ADC count". Its scale depends on the amplifier:
-- the MAX9814 (0.5.0) has automatic gain control that compresses loud sound; the MAX4466 (0.5.1 on) has a
-- fixed gain set by a trimmer. Compare values only within one sensor_revision.
-- No audio is stored or sent: the edge reports one number per interval. Quality semantics and aggregations are
-- exactly those of dust_raw.
--
-- Batches from a Pi that predates this metric carry only the first five and stay valid: the catalog is
-- only consulted for the metrics a record names.
INSERT INTO metric_catalog (metric_id, name, unit, valid_min, valid_max, aggregation) VALUES
  ('sound_raw', 'Sound level RMS (ADC count)', 'raw_count', 0, 1023, ARRAY['min','max','avg']);
