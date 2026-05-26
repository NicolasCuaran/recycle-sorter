"""
gate_controller.py — control de las compuertas (servos) por MQTT.

Habla con el firmware `esp32-servo-mqtt-control` usando su API MQTT existente:
  - Abrir  compuerta i (pos2): {"action":"load_preset","servo":i,"slot":1}
  - Cerrar compuerta i (pos1): {"action":"load_preset","servo":i,"slot":0}

Las posiciones 1 (cerrada) y 2 (abierta) ya están guardadas en la NVS del ESP32;
aquí solo las invocamos. Un "pulso" abre la compuerta, espera `dwell_ms` y la
cierra sola, con un `cooldown_ms` posterior para no re-disparar el mismo objeto.

Todo el secuenciado se hace con threading.Timer (no bloquea el loop de inferencia).
"""

import json
import logging
import threading
import time

import paho.mqtt.client as mqtt

log = logging.getLogger("sorter.gates")


class GateController:
    # Estados por compuerta
    IDLE = "idle"
    BUSY = "busy"  # abierta o en dwell/cooldown -> no aceptar nuevos disparos

    def __init__(self, host, port, device_id, default_dwell_ms,
                 cooldown_ms, transport_delay_ms, per_gate_dwell_ms=None,
                 num_gates=4):
        self.host = host
        self.port = port
        self.device_id = device_id
        self.topic_cmd = "servos/{}/cmd".format(device_id)
        self.topic_state = "servos/{}/state".format(device_id)
        self.topic_online = "servos/{}/online".format(device_id)

        self.default_dwell_ms = default_dwell_ms
        self.cooldown_ms = cooldown_ms
        self.transport_delay_ms = transport_delay_ms
        self.per_gate_dwell_ms = {int(k): int(v) for k, v in (per_gate_dwell_ms or {}).items()}
        self.num_gates = num_gates

        self._lock = threading.Lock()
        self._state = [self.IDLE] * num_gates
        self._timers = []

        # Estado reportado por el ESP32 (presets, online) — informativo.
        self.esp_online = False
        self.presets = None

        self._client = mqtt.Client(client_id="recycle-sorter-{}".format(device_id))
        self._client.on_connect = self._on_connect
        self._client.on_message = self._on_message
        # Last Will: si el sorter muere, no afecta al ESP32; solo log local.

    # ---------- ciclo de vida ----------
    def connect(self):
        log.info("Conectando MQTT a %s:%s ...", self.host, self.port)
        self._client.connect(self.host, self.port, keepalive=30)
        self._client.loop_start()

    def stop(self):
        for t in self._timers:
            t.cancel()
        try:
            self._client.loop_stop()
            self._client.disconnect()
        except Exception:
            pass

    # ---------- callbacks MQTT ----------
    def _on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            log.info("MQTT conectado.")
            client.subscribe(self.topic_state, qos=1)
            client.subscribe(self.topic_online, qos=1)
        else:
            log.error("MQTT connect rc=%s", rc)

    def _on_message(self, client, userdata, msg):
        if msg.topic == self.topic_online:
            self.esp_online = msg.payload.decode(errors="ignore") == "online"
            log.info("ESP32 -> %s", "ONLINE" if self.esp_online else "OFFLINE")
        elif msg.topic == self.topic_state:
            try:
                data = json.loads(msg.payload.decode())
                self.presets = data.get("presets")
                self.esp_online = True
            except Exception:
                pass

    # ---------- comandos crudos ----------
    def _publish(self, payload):
        self._client.publish(self.topic_cmd, json.dumps(payload, separators=(",", ":")), qos=1)

    def open(self, gate):
        self._publish({"action": "load_preset", "servo": gate, "slot": 1})

    def close(self, gate):
        self._publish({"action": "load_preset", "servo": gate, "slot": 0})

    def close_all(self):
        """Seguridad: todas las compuertas a posición 1 (cerradas)."""
        self._publish({"action": "load_all_preset", "slot": 0})
        log.info("Todas las compuertas -> cerradas (pos1).")

    def _dwell_for(self, gate):
        return self.per_gate_dwell_ms.get(gate, self.default_dwell_ms)

    # ---------- pulso (abrir -> dwell -> cerrar -> cooldown) ----------
    def trigger(self, gate):
        """Dispara un ciclo de la compuerta `gate`. Devuelve True si lo aceptó,
        False si CUALQUIER compuerta está ocupada (operación 1 a 1: nunca dos
        compuertas a la vez)."""
        if gate < 0 or gate >= self.num_gates:
            return False
        with self._lock:
            # 1 a 1: solo una compuerta puede estar operando (abierta/dwell/cooldown).
            if any(s != self.IDLE for s in self._state):
                return False
            self._state[gate] = self.BUSY

        delay = self.transport_delay_ms / 1000.0
        if delay > 0:
            self._schedule(delay, self._do_open, gate)
        else:
            self._do_open(gate)
        return True

    def _schedule(self, secs, fn, *args):
        t = threading.Timer(secs, fn, args)
        t.daemon = True
        self._timers.append(t)
        t.start()

    def _do_open(self, gate):
        dwell = self._dwell_for(gate)
        log.info("Compuerta %d ABRE (pos2), dwell=%dms", gate, dwell)
        self.open(gate)
        self._schedule(dwell / 1000.0, self._do_close, gate)

    def _do_close(self, gate):
        log.info("Compuerta %d CIERRA (pos1)", gate)
        self.close(gate)
        self._schedule(self.cooldown_ms / 1000.0, self._release, gate)

    def _release(self, gate):
        with self._lock:
            self._state[gate] = self.IDLE
