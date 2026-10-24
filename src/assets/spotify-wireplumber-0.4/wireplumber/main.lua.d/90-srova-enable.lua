-- The private Spotify graph needs only:
--   1. metadata support
--   2. the ALSA monitor
--
-- No default-access portal integration, persistent device defaults,
-- stream defaults, video monitors, MIDI monitor or desktop restoration.

load_module("metadata")
alsa_monitor.enable()
