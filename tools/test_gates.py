#!/usr/bin/env python3
"""
test_gates.py — prueba física de las compuertas SIN cámara ni modelo.

Sirve para verificar que cada compuerta va de posición 1 (cerrada) a 2 (abierta)
y vuelve, y para tantear el tiempo de dwell antes de poner el sorter en marcha.

Ejemplos:
  python3 tools/test_gates.py --all                  # cicla las 4 compuertas
  python3 tools/test_gates.py --gate 2 --dwell 500   # solo la 2, 500 ms abierta
  python3 tools/test_gates.py --gate 0 --repeat 5    # 5 ciclos seguidos
  python3 tools/test_gates.py --close-all            # cierra todo y sale
"""

import argparse
import logging
import os
import sys
import time

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from gate_controller import GateController  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(message)s", datefmt="%H:%M:%S")
log = logging.getLogger("test_gates")


def load_cfg():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(here, "config.yaml")) as f:
        return yaml.safe_load(f)


def main():
    cfg = load_cfg()
    ap = argparse.ArgumentParser(description="Prueba física de compuertas.")
    ap.add_argument("--gate", type=int, help="índice de compuerta 0..3")
    ap.add_argument("--all", action="store_true", help="ciclar las 4 compuertas")
    ap.add_argument("--dwell", type=int, default=int(cfg["timing"]["open_dwell_ms"]),
                    help="ms que se queda abierta (default: el de config.yaml)")
    ap.add_argument("--repeat", type=int, default=1, help="repeticiones por compuerta")
    ap.add_argument("--gap", type=float, default=1.0, help="segundos entre ciclos")
    ap.add_argument("--close-all", action="store_true", help="cerrar todo y salir")
    args = ap.parse_args()

    m = cfg["mqtt"]
    gc = GateController(host=m["host"], port=int(m["port"]), device_id=m["device_id"],
                        default_dwell_ms=args.dwell, cooldown_ms=0, transport_delay_ms=0)
    gc.connect()
    time.sleep(1.5)
    log.info("ESP32 online=%s | presets[pos1,pos2]=%s", gc.esp_online, gc.presets)

    try:
        if args.close_all:
            gc.close_all()
            time.sleep(0.5)
            return

        targets = [0, 1, 2, 3] if args.all else ([args.gate] if args.gate is not None else None)
        if targets is None:
            log.error("Indica --gate N, --all o --close-all")
            return

        for r in range(args.repeat):
            for g in targets:
                log.info("Compuerta %d: ABRE (pos2) %d ms ...", g, args.dwell)
                gc.open(g)
                time.sleep(args.dwell / 1000.0)
                log.info("Compuerta %d: CIERRA (pos1)", g)
                gc.close(g)
                time.sleep(args.gap)
        log.info("Listo.")
    finally:
        gc.close_all()
        time.sleep(0.5)
        gc.stop()


if __name__ == "__main__":
    main()
