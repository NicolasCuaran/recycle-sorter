#!/usr/bin/env python3
"""
sorter.py — clasificador de reciclaje en la cinta transportadora.

Conecta el modelo de IA (servidor local del proyecto embebidos-3) con las
compuertas (servos del ESP32) vía MQTT:

  cámara -> /ws/local (YOLO: glass/paper/plastic/cardboard) -> abrir la
  compuerta del material detectado -> el objeto cae en su bin -> se cierra sola.

Modo `on_exit`: el objeto se clasifica mientras está en cámara y la compuerta se
dispara cuando SALE por debajo de la imagen (1 objeto -> 1 disparo). Solo una
compuerta opera a la vez (no chocan).

Trae un panel web de control en vivo (ver control_server.py) para ajustar tiempos
sin reiniciar: http://<jetson>:<control.port>

Uso:
  python3 sorter.py [--config config.yaml] [--dry-run]
"""

import argparse
import collections
import json
import logging
import os
import signal
import sys
import threading
import time

import websocket  # websocket-client
import yaml

from gate_controller import GateController
from control_server import ControlServer

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-5s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("sorter")


class Sorter:
    def __init__(self, cfg, dry_run=False, overrides_path=None):
        self.cfg = cfg
        self.dry_run = dry_run
        self.overrides_path = overrides_path

        t = cfg["timing"]
        m = cfg["mqtt"]
        self.gates = GateController(
            host=m["host"], port=int(m["port"]), device_id=m["device_id"],
            default_dwell_ms=int(t["open_dwell_ms"]),
            cooldown_ms=int(t["cooldown_ms"]),
            transport_delay_ms=int(t["transport_delay_ms"]),
            per_gate_dwell_ms=cfg.get("per_gate_dwell_ms") or {},
        )
        self.class_to_gate = {str(k): int(v) for k, v in cfg["gates"].items()}
        self.conf_th = float(cfg["inference"]["conf_threshold"])
        self.ws_url = cfg["inference"]["ws_url"]

        tr = cfg.get("tracking") or {}
        self.trigger_mode = str(tr.get("trigger_mode", "immediate"))
        self.min_frames_seen = int(tr.get("min_frames_seen", 3))
        self.exit_frames = int(tr.get("exit_frames", 3))
        # Posición de la línea de disparo (modo "line"), fracción 0..1 de la altura.
        self.trigger_line = float(tr.get("trigger_line", 0.7))

        self.FRAME_H = 480.0  # alto nativo del frame de la cámara (640x480)

        ctrl = cfg.get("control") or {}
        self.control_host = str(ctrl.get("host", "0.0.0.0"))
        self.control_port = int(ctrl.get("port", 8090))

        self._ws = None
        self._stop = threading.Event()
        self._fired = 0
        self._frames = 0
        # Tracker del objeto que está cruzando ahora (modo on_exit).
        self._track_conf = {}
        self._track_frames = 0
        self._empty_run = 0
        # Confirmación temporal en modo immediate (anti-falsos-positivos).
        self._imm_class = None
        self._imm_count = 0
        self._line_fired = False  # latch para no re-disparar el mismo objeto (modo line)
        # Estado para el panel web.
        self._ui_lock = threading.Lock()
        self._recent = collections.deque(maxlen=25)
        self._started_at = time.time()
        self._last_bboxes = []   # últimas detecciones crudas (para la vista en vivo)

    # ---------- arranque ----------
    def start(self):
        if not self.dry_run:
            self.gates.connect()
            time.sleep(1.0)
            self.gates.close_all()
        else:
            log.warning("DRY-RUN: no se publica MQTT, solo se loguean decisiones.")

        # Panel web de control en vivo.
        self._control = ControlServer(self, self.control_host, self.control_port)
        self._control.start()
        log.info("Panel de control en http://%s:%d  (ajusta tiempos en vivo)",
                 self.control_host, self.control_port)
        log.info("Mapeo clase->compuerta: %s | conf>=%.2f | dwell=%dms | retardo=%dms",
                 self.class_to_gate, self.conf_th,
                 self.gates.default_dwell_ms, self.gates.transport_delay_ms)
        self._run_ws()

    def _run_ws(self):
        while not self._stop.is_set():
            log.info("Conectando al stream de inferencia: %s", self.ws_url)
            self._ws = websocket.WebSocketApp(
                self.ws_url,
                on_open=self._on_open,
                on_message=self._on_message,
                on_error=self._on_error,
                on_close=self._on_close,
            )
            self._ws.run_forever(ping_interval=20, ping_timeout=10)
            if self._stop.is_set():
                break
            log.warning("Stream cerrado; reintento en 2 s ...")
            time.sleep(2.0)

    # ---------- callbacks WS ----------
    def _on_open(self, ws):
        log.info("Stream conectado. Cámara encendida.")
        self._send_conf()

    def _send_conf(self):
        try:
            if self._ws:
                self._ws.send(json.dumps({"type": "conf", "value": self.conf_th}))
        except Exception:
            pass

    def _on_message(self, ws, message):
        if isinstance(message, (bytes, bytearray)):
            return
        try:
            data = json.loads(message)
        except Exception:
            return
        if not data.get("ok"):
            if data.get("error"):
                log.warning("WS error: %s", data["error"])
            return
        self._process(data.get("bboxes") or [])

    def _on_error(self, ws, error):
        log.warning("WS error: %s", error)

    def _on_close(self, ws, code, msg):
        log.info("WS cerrado (code=%s)", code)

    # ---------- decisión (on_exit / immediate) ----------
    def _process(self, bboxes):
        self._last_bboxes = bboxes  # para la vista en vivo (todas, sin filtrar)
        dets = [b for b in bboxes if float(b.get("conf", 0.0)) >= self.conf_th]
        if dets:
            self._frames += 1

        if self.trigger_mode == "immediate":
            self._proc_immediate(dets)
        elif self.trigger_mode == "line":
            self._proc_line(dets)
        else:  # on_exit
            self._proc_on_exit(dets)

    def _reset_track(self):
        self._track_conf = {}
        self._track_frames = 0
        self._empty_run = 0
        self._imm_class = None
        self._imm_count = 0
        self._line_fired = False

    def _proc_immediate(self, dets):
        # La MISMA clase debe verse en `min_frames_seen` frames seguidos para
        # disparar (un parpadeo de 1 frame = falso positivo, se ignora).
        if dets:
            best = max(dets, key=lambda b: float(b.get("conf", 0.0)))
            name = best.get("cls_name")
            if name == self._imm_class:
                self._imm_count += 1
            else:
                self._imm_class = name
                self._imm_count = 1
            if self._imm_count == self.min_frames_seen:  # 1 vez por racha
                self._fire(name, float(best.get("conf", 0.0)))
        else:
            self._imm_class = None
            self._imm_count = 0

    def _proc_line(self, dets):
        """Dispara cuando el CENTRO del objeto (confirmado) cruza la línea roja
        (trigger_line). La posición de la línea la ajusta el usuario en el panel
        para que coincida con la caída en la compuerta."""
        if not dets:
            self._reset_track()
            return
        best = max(dets, key=lambda b: float(b.get("conf", 0.0)))
        name = best.get("cls_name")
        cy = (float(best.get("y1", 0.0)) + float(best.get("y2", 0.0))) / 2.0
        frac = cy / self.FRAME_H
        self._track_frames += 1
        self._track_conf[name] = self._track_conf.get(name, 0.0) + float(best.get("conf", 0.0))
        if (not self._line_fired
                and self._track_frames >= self.min_frames_seen
                and frac >= self.trigger_line):
            voted = max(self._track_conf.items(), key=lambda kv: kv[1])[0]
            self._fire(voted, float(best.get("conf", 0.0)), exited=True)
            self._line_fired = True

    def _proc_on_exit(self, dets):
        if dets:
            self._empty_run = 0
            self._track_frames += 1
            for b in dets:
                n = b.get("cls_name")
                self._track_conf[n] = self._track_conf.get(n, 0.0) + float(b.get("conf", 0.0))
        elif self._track_frames > 0:
            self._empty_run += 1
            if self._empty_run >= self.exit_frames:
                self._commit_exit()

    def _commit_exit(self):
        if self._track_frames >= self.min_frames_seen and self._track_conf:
            name = max(self._track_conf.items(), key=lambda kv: kv[1])[0]
            self._fire(name, None, exited=True)
        self._track_conf = {}
        self._track_frames = 0
        self._empty_run = 0

    def _fire(self, name, conf, exited=False):
        gate = self.class_to_gate.get(name)
        if gate is None:
            log.debug("clase '%s' sin compuerta asignada", name)
            return
        tag = "salió, " if exited else ""
        cstr = "" if conf is None else " (%.2f)" % conf
        if self.dry_run:
            log.info("[dry-run] %s%-9s%s -> compuerta %d", tag, name, cstr, gate)
            self._record(name, gate, "dry-run")
            return
        if self.gates.trigger(gate):
            self._fired += 1
            log.info("%s%-9s%s -> ABRE compuerta %d  [#%d]", tag, name, cstr, gate, self._fired)
            self._record(name, gate, "fire")
        else:
            log.info("%s%-9s -> compuerta %d OCUPADA (otra en curso), se omite",
                     tag, name, gate)
            self._record(name, gate, "busy")

    def _record(self, name, gate, action):
        with self._ui_lock:
            self._recent.appendleft({
                "ts": time.strftime("%H:%M:%S"),
                "cls": name, "gate": gate, "action": action,
            })

    # ---------- API para el panel web ----------
    def get_config(self):
        return {
            "transport_delay_ms": self.gates.transport_delay_ms,
            "open_dwell_ms": self.gates.default_dwell_ms,
            "cooldown_ms": self.gates.cooldown_ms,
            "conf_threshold": round(self.conf_th, 2),
            "exit_frames": self.exit_frames,
            "min_frames_seen": self.min_frames_seen,
            "trigger_mode": self.trigger_mode,
            "trigger_line": round(self.trigger_line, 3),
        }

    def apply_config(self, d):
        """Aplica cambios EN CALIENTE y los persiste en runtime_overrides.json."""
        changed = {}
        if "transport_delay_ms" in d:
            self.gates.transport_delay_ms = max(0, int(d["transport_delay_ms"]))
            changed["transport_delay_ms"] = self.gates.transport_delay_ms
        if "open_dwell_ms" in d:
            self.gates.default_dwell_ms = max(50, int(d["open_dwell_ms"]))
            changed["open_dwell_ms"] = self.gates.default_dwell_ms
        if "cooldown_ms" in d:
            self.gates.cooldown_ms = max(0, int(d["cooldown_ms"]))
            changed["cooldown_ms"] = self.gates.cooldown_ms
        if "exit_frames" in d:
            self.exit_frames = max(1, int(d["exit_frames"]))
            changed["exit_frames"] = self.exit_frames
        if "min_frames_seen" in d:
            self.min_frames_seen = max(1, int(d["min_frames_seen"]))
            changed["min_frames_seen"] = self.min_frames_seen
        if "conf_threshold" in d:
            self.conf_th = min(1.0, max(0.0, float(d["conf_threshold"])))
            changed["conf_threshold"] = round(self.conf_th, 2)
            self._send_conf()  # avisar al modelo
        if "trigger_line" in d:
            self.trigger_line = min(1.0, max(0.0, float(d["trigger_line"])))
            self._line_fired = False
            changed["trigger_line"] = round(self.trigger_line, 3)
        if "trigger_mode" in d and d["trigger_mode"] in ("immediate", "on_exit", "line"):
            self.trigger_mode = d["trigger_mode"]
            self._reset_track()  # arranca limpio en el nuevo modo
            changed["trigger_mode"] = self.trigger_mode
        log.info("Config actualizada en vivo: %s", changed)
        self._persist_overrides()
        return self.get_config()

    def _persist_overrides(self):
        if not self.overrides_path:
            return
        ov = {
            "timing": {
                "transport_delay_ms": self.gates.transport_delay_ms,
                "open_dwell_ms": self.gates.default_dwell_ms,
                "cooldown_ms": self.gates.cooldown_ms,
            },
            "tracking": {"exit_frames": self.exit_frames, "trigger_mode": self.trigger_mode,
                         "min_frames_seen": self.min_frames_seen,
                         "trigger_line": round(self.trigger_line, 3)},
            "inference": {"conf_threshold": round(self.conf_th, 2)},
        }
        try:
            with open(self.overrides_path, "w") as f:
                json.dump(ov, f, indent=2)
        except Exception as e:
            log.warning("No pude guardar overrides: %s", e)

    def get_status(self):
        with self._ui_lock:
            recent = list(self._recent)
        return {
            "esp_online": self.gates.esp_online,
            "presets": self.gates.presets,
            "fired": self._fired,
            "frames": self._frames,
            "uptime_s": int(time.time() - self._started_at),
            "dry_run": self.dry_run,
            "config": self.get_config(),
            "recent": recent,
        }

    def get_detections(self):
        """Últimas cajas para la vista en vivo (coords en el espacio del frame
        nativo, igual que el MJPEG del servidor del modelo)."""
        return {"bboxes": self._last_bboxes, "conf_threshold": round(self.conf_th, 2),
                "trigger_mode": self.trigger_mode, "trigger_line": round(self.trigger_line, 3)}

    def manual_test(self, gate):
        """Pulso manual de una compuerta desde el panel (para sentir los tiempos)."""
        if self.dry_run:
            self._record("TEST", gate, "dry-run")
            return False
        ok = self.gates.trigger(int(gate))
        self._record("TEST", gate, "fire" if ok else "busy")
        return ok

    # ---------- parada ----------
    def stop(self):
        self._stop.set()
        try:
            if self._ws:
                self._ws.close()
        except Exception:
            pass
        if not self.dry_run:
            self.gates.close_all()
            self.gates.stop()
        log.info("Sorter detenido. frames con objeto=%d, disparos=%d",
                 self._frames, self._fired)


def load_config(path):
    with open(path, "r") as f:
        return yaml.safe_load(f)


def apply_overrides(cfg, path):
    """Superpone runtime_overrides.json (lo que tocaste en el panel) sobre el
    config.yaml, sin perder los comentarios del yaml."""
    if not os.path.exists(path):
        return cfg
    try:
        with open(path) as f:
            ov = json.load(f)
        for section in ("timing", "tracking", "inference"):
            if section in ov:
                cfg.setdefault(section, {}).update(ov[section])
        log.info("Overrides aplicados desde %s", os.path.basename(path))
    except Exception as e:
        log.warning("No pude leer overrides: %s", e)
    return cfg


def main():
    ap = argparse.ArgumentParser(description="Clasificador de reciclaje (Jetson -> ESP32).")
    here = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--config", default=os.path.join(here, "config.yaml"))
    ap.add_argument("--dry-run", action="store_true",
                    help="No publica MQTT; solo loguea qué compuerta abriría.")
    args = ap.parse_args()

    cfg = load_config(args.config)
    ov_path = os.path.join(os.path.dirname(os.path.abspath(args.config)), "runtime_overrides.json")
    apply_overrides(cfg, ov_path)
    sorter = Sorter(cfg, dry_run=args.dry_run, overrides_path=ov_path)

    def _sig(signum, frame):
        log.info("Señal %s recibida, cerrando...", signum)
        sorter.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGTERM, _sig)

    try:
        sorter.start()
    except KeyboardInterrupt:
        sorter.stop()


if __name__ == "__main__":
    main()
