# recycle-sorter

Clasificador de reciclaje para la **Jetson Nano** (proyecto `embebidos-3`) que
conecta el modelo de IA con las **compuertas (servos)** del ESP32 vía MQTT.

```
cámara ──▶ servidor YOLO (/ws/local) ──▶ sorter ──MQTT──▶ ESP32 ──▶ servo abre
 (cinta)     glass/paper/plastic/cardboard          (load_preset)   (compuerta)
```

Cada objeto que baja por la cinta cae por un hueco hacia 4 compuertas. El modelo
clasifica el material, el sorter abre la compuerta correspondiente (posición 2),
el objeto cae en su bin y la compuerta se cierra sola (posición 1).

## Hardware / sistema (ya existente)

- **Modelo:** YOLO TensorRT FP16, clases `glass / paper / plastic / cardboard`,
  servido por `embebidos3-server.service` en `http://127.0.0.1:8000`.
- **ESP32 + PCA9685:** 4 servos en canales `0, 7, 8, 15`. Firmware
  `esp32-servo-mqtt-control` (broker `broker.emqx.io`, device `ece88b61`).
- **Posiciones por servo** (presets en la NVS del ESP32):
  - Posición 1 = **cerrada** (0°) · Posición 2 = **abierta** (82–99° según servo).

El sorter **no** define los ángulos: invoca los presets ya guardados con
`load_preset` (slot 0 = cerrar, slot 1 = abrir).

## Configuración — `config.yaml`

Todo se ajusta ahí. Lo más importante (el **apartado de tiempos**):

| Clave | Qué hace |
|---|---|
| `timing.open_dwell_ms` | **Tiempo que la compuerta queda abierta** antes de cerrarse sola. Bájalo para ir más rápido (≤ 1 s). |
| `timing.transport_delay_ms` | Retardo entre detectar y abrir (si la cámara está antes de las compuertas en la cinta). |
| `timing.cooldown_ms` | Tiempo muerto tras cerrar, para no re-disparar con el mismo objeto. |
| `inference.conf_threshold` | Confianza mínima (0..1) para actuar. |
| `gates.*` | Mapeo material → número de servo (0..3). |
| `per_gate_dwell_ms` | Override del dwell por compuerta (opcional). |

## Panel web de control (ajustar tiempos en vivo)

Con el sorter corriendo, abre en el navegador **`http://<jetson>:8090`**
(p. ej. `http://100.64.0.2:8090` por Headscale, o `http://localhost:8090` desde
la propia Jetson). Permite, **sin reiniciar**:

- **Retardo de activación** — ms desde que el objeto sale de la imagen hasta que
  abre la compuerta (`transport_delay_ms`).
- **Tiempo abierta (dwell)** — `open_dwell_ms`.
- Avanzado: cooldown, umbral de confianza, frames de salida.
- Botones para **probar cada compuerta** y ver/sentir los tiempos al instante.
- Estado en vivo: ESP32 online, contadores y log de disparos.

Los cambios se aplican en caliente y se guardan en `runtime_overrides.json`
(se superpone a `config.yaml` sin perder sus comentarios).

## Uso

### 1. Probar las compuertas (sin cámara)
```bash
python3 tools/test_gates.py --all                 # cicla las 4
python3 tools/test_gates.py --gate 2 --dwell 500  # solo la 2, 500 ms
python3 tools/test_gates.py --close-all           # cierra todo
```

### 2. Probar la decisión sin mover servos (dry-run)
```bash
python3 sorter.py --dry-run
```
Loguea qué compuerta abriría por cada detección, sin publicar MQTT.

### 3. Correr el sorter
```bash
./run_sorter.sh
```
Abre el stream local (enciende la cámara), clasifica y mueve las compuertas.

### 4. Como servicio (arranque automático)
```bash
sudo cp systemd/embebidos3-sorter.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now embebidos3-sorter
journalctl -u embebidos3-sorter -f      # ver logs en vivo
```

## Notas

- El servidor permite **una sola** conexión `/ws/local` a la vez (es quien
  enciende la cámara). Mientras el sorter corre, el dashboard puede ver el video
  por `http://127.0.0.1:8000/camera/mjpeg` (espejo de solo lectura), pero no abrir
  otro modo local. Detén el sorter para usar el modo local del dashboard.
- Dependencias (Python 3.6): `paho-mqtt<2.0`, `websocket-client<1.4`, `PyYAML`.
