-- SROVA Spotify private graph — WirePlumber 0.4 exact ALSA binding prototype.
--
-- Physical output identity is supplied by the parent process strictly as
-- numeric ALSA card/device values. No hardware make/model identity is embedded.

local selected_card = os.getenv("SROVA_SPOTIFY_ALSA_CARD")
local selected_device = os.getenv("SROVA_SPOTIFY_ALSA_DEVICE")

if selected_card == nil or string.match(selected_card, "^%d+$") == nil then
  error("SROVA selected ALSA card is unavailable")
end

if selected_device == nil or string.match(selected_device, "^%d+$") == nil then
  error("SROVA selected ALSA device is unavailable")
end

alsa_monitor.enabled = true

alsa_monitor.properties = {
  ["alsa.reserve"] = false,
  ["alsa.midi"] = false,
  ["alsa.midi.monitoring"] = false,
}

alsa_monitor.rules = {
  -- Fail closed at the physical-card boundary.
  {
    matches = {
      {
        { "device.name", "matches", "alsa_card.*" },
      },
    },
    apply_properties = {
      ["device.disabled"] = true,
    },
  },

  -- Re-enable only the selected physical ALSA card.
  {
    matches = {
      {
        { "api.alsa.card", "=", selected_card },
      },
      {
        { "alsa.card", "=", selected_card },
      },
    },
    apply_properties = {
      ["device.disabled"] = false,

      -- ACP is required on WP0.4 to enumerate profiles.
      ["api.alsa.use-acp"] = true,
      ["api.alsa.use-ucm"] = false,

      -- Profile activation is explicit and deterministic.
      ["api.acp.auto-profile"] = false,
      ["api.acp.auto-port"] = false,
    },
  },

  -- Once Pro Audio is activated, suppress every playback node on the card.
  {
    matches = {
      {
        { "node.name", "matches", "alsa_output.*" },
        { "alsa.card", "=", selected_card },
        { "api.alsa.pcm.stream", "=", "playback" },
      },
    },
    apply_properties = {
      ["node.disabled"] = true,
    },
  },

  -- Last rule wins for the exact immutable SROVA binding.
  {
    matches = {
      {
        { "node.name", "matches", "alsa_output.*" },
        { "alsa.card", "=", selected_card },
        { "alsa.device", "=", selected_device },
        { "api.alsa.pcm.stream", "=", "playback" },
      },
    },
    apply_properties = {
      ["node.disabled"] = false,
    },
  },
}
