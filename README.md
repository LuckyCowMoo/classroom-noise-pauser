# Classroom Noise Pauser

Monitors classroom microphone volume in a separate live-meter window and automatically pauses your Firefox video when the room gets louder than the cutoff level. It can also automatically resume playback after the room stays quiet for a configurable delay (default: 10 seconds), or you can resume it manually anytime.

## Quick Start

1. Double-click `run.bat`.
   - If Python 3.11+ is not installed, `run.bat` will automatically install it using `winget` (on Windows 10/11).
   - If any required packages are missing, `run.bat` will install them from `requirements.txt` automatically.
2. Start your video in Firefox (or another media player).
3. Drag the **Cutoff** slider (or click/drag directly on the level meter bar) to set the noise threshold.

## Controls

- **Live Meter & Cutoff Line**: Shows the current room audio level in dBFS (green below cutoff, yellow approaching cutoff, red above cutoff) with a peak-hold marker and a vertical cutoff line.
- **Hide Controls (Transparent Overlay)**: Hides all sliders, settings, and window borders, making the background 100% transparent so you can overlay the meter bar directly on top of your Firefox video. In overlay mode, the countdown banner only appears when paused/counting down. Use **Move** (or right-drag the bar) to reposition it and **Show Controls** to restore the full window.
- **Cutoff Slider**: Adjusts the threshold between `-80 dB` and `0 dB`.
- **Monitoring Enabled**: Turns automatic pausing/resuming on or off without closing the window.
- **Auto-resume after quiet**: Automatically resumes a video that this app paused once noise stays below the cutoff for the configured delay.
- **Resume delay (s)**: Seconds of continuous quiet before auto-resuming (default `10`).
- **Trigger time (s)**: How long noise must stay above the cutoff before pausing, preventing brief claps or coughs from triggering a pause (default `0.5`).
- **Microphone**: Select which input microphone to monitor.
- **Ignore computer speakers**: Captures the exact Windows speaker output via WASAPI loopback, measures the acoustic delay (including HDMI/TV latency and room distance), models room echo and per-band speaker tone, and subtracts the speaker sound from the mic signal across 20 frequency bands.
- **Speaker margin (dB)**: Safety margin added to the speaker subtraction (default `9 dB`). Increase slightly (e.g., `11–12 dB`) if loud movie scenes still bleed through; decrease slightly (e.g., `6 dB`) if pupils talking over a loud video aren't detected soon enough.
- **Calibrate Speakers**: Plays ~8 seconds of test bursts (use when the classroom is quiet and any video is paused) to measure your room's exact speaker delay, echo time, and speaker frequency response, saving the result to `settings.json`.
- **Always on top**: Keep the meter window floating above Firefox or other apps.
- **Dark mode**: Switch the meter window between light and dark themes.
- **Test Pause / Play**: Sends a play/pause command to verify media control works.
- **I resumed it / Reset state** (fallback mode): Clears the app's paused state if you manually resumed the video while in media-key fallback mode.

## Troubleshooting

- **Firefox doesn't pause or shows fallback mode**:
  - Make sure Firefox hardware media key integration is enabled: open `about:config` in Firefox and verify `media.hardwaremediakeys.enabled` is `true` (this is the default).
  - Start playing a video in Firefox first so Windows registers its media session.
- **Meter isn't moving / wrong microphone**:
  - Pick the correct microphone from the **Microphone** dropdown.
  - Check Windows microphone privacy permissions (`Settings > Privacy & security > Microphone`) and ensure desktop apps are allowed to access the mic.
- **Triggers too easily or not easily enough**:
  - Watch the meter during normal quiet work vs. when the room gets too loud, then drag the cutoff line just above normal background noise.
  - Increase **Trigger time (s)** (e.g., `0.8` or `1.0`) to ignore sudden short noises.
