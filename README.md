# Classroom Noise Pauser

Monitors classroom microphone volume in a separate live-meter window and automatically pauses your Firefox video when the room gets louder than the cutoff level. It can also automatically resume playback after the room stays quiet for a configurable delay (default: 10 seconds), or you can resume it manually anytime.

## Quick Start

1. Install dependencies (if not already installed):
   ```bat
   python -m pip install -r requirements.txt
   ```
2. Double-click `run.bat` (or run `python noise_pauser.py`).
3. Start your video
4. move the window to fill the screen, press the hide controls button to make the background transparent
5. Drag the **Cutoff** slider (or click/drag directly on the level meter bar) to set the noise threshold.
