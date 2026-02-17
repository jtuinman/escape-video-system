#!/usr/bin/env python3
import json
import os
import signal
import subprocess
import time
from typing import Any, Dict, Optional

import paho.mqtt.client as mqtt

CONFIG_PATH_DEFAULT = "/home/pi/escape-video/config/config.json"
STATUS_INTERVAL_S = 5

LOG_LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}
running = True

def on_signal(signum, frame):
    global running
    running = False

signal.signal(signal.SIGTERM, on_signal)
signal.signal(signal.SIGINT, on_signal)

def now_ms() -> int:
    return int(time.time() * 1000)

def log(cfg: Dict[str, Any], level: str, *parts):
    want = str(cfg.get("logging", {}).get("level", "INFO")).upper()
    if LOG_LEVELS.get(level, 20) >= LOG_LEVELS.get(want, 20):
        print(f"[{level}]", *parts, flush=True)

def load_config(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

def safe_join(base: str, name: str) -> str:
    # prevent path traversal; allow subfolders
    name = (name or "").strip().lstrip("/").replace("..", "")
    return os.path.join(base, name)

def parse_payload(payload: bytes) -> Dict[str, Any]:
    s = payload.decode("utf-8", errors="ignore").strip()
    if not s:
        return {}
    if s.startswith("{"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            return {"raw": s}
    return {"raw": s}

class VideoPlayer:
    def __init__(self, cfg: Dict[str, Any], client: mqtt.Client):
        self.cfg = cfg
        self.client = client

        video = cfg["video"]
        self.base_path = video["base_path"]
        self.player_bin = video.get("player_bin", "mpv")
        self.player_args = list(video.get("player_args", []))
        # optional mpv audio device string, e.g. "alsa/usb" (see: mpv --audio-device=help)
        self.audio_device = video.get("audio_device")
        # mpv volume 0..100
        self.volume = float(video.get("volume", 100))

        mqtt_cfg = cfg["mqtt"]
        topics = mqtt_cfg["topics"]
        self.topic_cmd = topics["cmd"]
        self.topic_panic = topics["panic"]
        self.topic_status = topics["status"]
        self.topic_event = topics["event"]
        self.qos = int(mqtt_cfg.get("qos", 0))

        self.state = "ready"  # ready|playing|black|error
        self.current_file: Optional[str] = None
        self.loop: bool = False

        self.last_token: Optional[str] = None
        self.last_token_ts_ms: int = 0

        self.proc: Optional[subprocess.Popen] = None

    def publish_status(self, extra: Optional[Dict[str, Any]] = None, retain: bool = True):
        payload: Dict[str, Any] = {
            "status": "ok" if self.state != "error" else "error",
            "state": self.state,
            "file": self.current_file,
            "loop": self.loop,
            "ts": now_ms(),
        }
        if extra:
            payload.update(extra)
        self.client.publish(self.topic_status, json.dumps(payload), qos=0, retain=retain)

    def publish_event(self, event: str, token: Optional[str] = None, extra: Optional[Dict[str, Any]] = None):
        payload: Dict[str, Any] = {"event": event, "token": token, "file": self.current_file, "ts": now_ms()}
        if extra:
            payload.update(extra)
        self.client.publish(self.topic_event, json.dumps(payload), qos=0, retain=False)

    def _kill_proc(self):
        if not self.proc:
            return
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
        except Exception:
            pass
        self.proc = None

    def _dedupe(self, token: Optional[str]) -> bool:
        # Ignore same token repeated quickly (QoS0 duplicates/retries)
        if not token:
            return False
        now = now_ms()
        if token == self.last_token and (now - self.last_token_ts_ms) < 2000:
            return True
        self.last_token = token
        self.last_token_ts_ms = now
        return False

    def panic(self):
        log(self.cfg, "WARN", "PANIC: stopping player")
        self._kill_proc()
        self.state = "black"
        self.current_file = None
        self.loop = False
        self.publish_status()
        self.state = "ready"
        self.publish_status()

    def stop(self, token: Optional[str] = None):
        self._kill_proc()
        self.state = "black"
        self.current_file = None
        self.loop = False
        self.publish_event("stopped", token=token)
        self.publish_status()
        self.state = "ready"
        self.publish_status()

    def play(self, filename: str, loop: bool = False, token: Optional[str] = None):
        if self._dedupe(token):
            log(self.cfg, "DEBUG", f"dedupe token={token} ignored")
            return

        path = safe_join(self.base_path, filename)
        if not os.path.isfile(path):
            self.state = "error"
            self.current_file = filename
            self.loop = loop
            self.publish_event("error", token=token, extra={"reason": "file_not_found", "path": path})
            self.publish_status(extra={"reason": "file_not_found", "path": path})
            self.state = "ready"
            self.publish_status()
            return

        # Hard interrupt: stop any current playback first
        self._kill_proc()

        args = [self.player_bin] + self.player_args

        # enforce stable defaults
        defaults = [
            "--fs",
            "--no-border",
            "--ontop",
            "--really-quiet",
            "--input-default-bindings=no",
            "--input-vo-keyboard=no",
            "--stop-screensaver=no",
            "--no-terminal",
            "--keep-open=no",
            "--osd-level=0",
        ]
        for d in defaults:
            if d not in args:
                args.append(d)

        if loop:
            args.append("--loop-file=inf")

        args.append(f"--volume={int(self.volume)}")
        if self.audio_device:
            args.append(f"--audio-device={self.audio_device}")

        args.append(path)

        log(self.cfg, "INFO", "PLAY", filename, f"loop={loop}", f"token={token}")
        try:
            self.proc = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self.state = "playing"
            self.current_file = filename
            self.loop = loop
            self.publish_event("started", token=token, extra={"pid": self.proc.pid})
            self.publish_status()
        except Exception as e:
            self.state = "error"
            self.current_file = filename
            self.loop = loop
            self.publish_event("error", token=token, extra={"reason": "spawn_failed", "err": str(e)})
            self.publish_status(extra={"reason": "spawn_failed", "err": str(e)})
            self.state = "ready"
            self.publish_status()

    def tick(self):
        if not self.proc:
            return
        rc = self.proc.poll()
        if rc is None:
            return

        ended_file = self.current_file
        self.proc = None

        if rc == 0:
            self.state = "ready"
            self.publish_event("finished", token=self.last_token, extra={"rc": rc, "file": ended_file})
            self.publish_status()
        else:
            self.state = "error"
            self.publish_event("error", token=self.last_token, extra={"reason": "player_exit", "rc": rc, "file": ended_file})
            self.publish_status(extra={"reason": "player_exit", "rc": rc})
            self.state = "ready"
            self.publish_status()

def main():
    cfg_path = os.environ.get("ESCAPE_VIDEO_CONFIG", CONFIG_PATH_DEFAULT)
    cfg = load_config(cfg_path)

    client = mqtt.Client()
    vp: Optional[VideoPlayer] = None
    last_status = 0.0

    def on_connect(client, userdata, flags, rc):
        nonlocal vp
        log(cfg, "INFO", f"MQTT connected rc={rc}")
        vp = VideoPlayer(cfg, client)
        t = cfg["mqtt"]["topics"]
        qos = int(cfg["mqtt"].get("qos", 0))
        client.subscribe([(t["cmd"], qos), (t["panic"], qos)])
        vp.publish_status()

    def on_message(client, userdata, msg):
        if not vp:
            return
        log(cfg, "DEBUG", f"recv topic={msg.topic} payload={msg.payload!r}")
        data = parse_payload(msg.payload)

        raw = data.get("raw")
        if raw:
            parts = raw.split()
            cmd = parts[0].lower()
            arg = parts[1] if len(parts) > 1 else None
            if cmd == "play":
                data = {"cmd": "play", "file": arg}
                if len(parts) > 2 and parts[2].lower() in ("1", "true", "loop"):
                    data["loop"] = True
            else:
                data = {"cmd": cmd, "file": arg}

        cmd = (data.get("cmd") or "").lower()
        token = data.get("token")
        file_name = data.get("file")
        loop = bool(data.get("loop", False))

        t = cfg["mqtt"]["topics"]
        if msg.topic == t["panic"]:
            vp.panic()
            return

        if msg.topic == t["cmd"]:
            if cmd == "play":
                if not file_name:
                    vp.publish_event("error", token=token, extra={"reason": "missing_file"})
                    return
                vp.play(file_name, loop=loop, token=token)
            elif cmd == "stop":
                vp.stop(token=token)
            elif cmd in ("black", "idle"):
                vp.stop(token=token)
            elif cmd == "status":
                vp.publish_status()
            elif cmd == "panic":
                vp.panic()
            else:
                vp.publish_event("error", token=token, extra={"reason": "unknown_cmd", "cmd": cmd, "data": data})

    client.on_connect = on_connect
    client.on_message = on_message

    client.connect(cfg["mqtt"]["host"], int(cfg["mqtt"]["port"]), keepalive=60)
    client.loop_start()

    global running
    while running:
        if vp:
            vp.tick()
            now = time.time()
            if now - last_status >= STATUS_INTERVAL_S:
                vp.publish_status()
                last_status = now
        time.sleep(0.05)

    if vp:
        vp.stop(token="shutdown")
    client.loop_stop()
    client.disconnect()

if __name__ == "__main__":
    main()
