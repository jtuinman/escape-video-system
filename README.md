# Escape Video Pi Daemon (two-zone setup)

This is the **Video Pi** daemon. It listens on MQTT and plays fullscreen video **with audio** via `mpv`.

In your **two-zone** design:
- Audio Pi: music + hints (existing `player.py`)
- Video Pi: video + its own audio (this project)

## Install on Video Pi

```bash
sudo apt update
sudo apt install -y mpv python3-pip unclutter x11-xserver-utils
pip3 install --break-system-packages paho-mqtt
```

Copy this folder to `/home/pi/escape-video/`, put video files in `/home/pi/videos/` (or change config).

Edit `config/config.json` and set `mqtt.host` to your **Sound Pi** broker address.

Enable the service:

```bash
sudo cp systemd/escape-video.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now escape-video.service
journalctl -u escape-video.service -f
```

## Disable screen blanking (X11)

Add this to your X session autostart (see `scripts/disable_screen_blanking_x11.sh`).

## MQTT commands

JSON:
- `{"cmd":"play","file":"intro.mp4","loop":false,"token":"abc123"}` → `escape/video/cmd`
- `{"cmd":"stop","token":"abc123"}` → `escape/video/cmd`
- `{"cmd":"status"}` → `escape/video/cmd`

Raw string fallback:
- `play intro.mp4`
- `stop`

Status (retained): `escape/video/status`
Events: `escape/video/event` (started/finished/error)
