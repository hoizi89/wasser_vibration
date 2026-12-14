"""Regressions-Schaetzer (seit 28.10.2026, Version 2.6.0).

Schaetzt die Liter seit dem letzten 10-L-Tick aus mehreren ESP-Merkmalen:
Achsen X/Y und drei Frequenzbaender. Je Merkmal wird der Ueberschuss ueber der
Ruheschwelle (Ruhe-Median + Abstand) ueber die Zeit aufsummiert, dazu die
Minuten mit Durchfluss. Gezaehlt wird nur waehrend eines Durchflusses mit Hysterese
(Beginn: Y-5-s-Mittel ueber Ruhe-p99,5; Ende: Y unter Ruhe-p95), sonst wuerde das
Grundrauschen im Ruhezustand laufend Liter aufsummieren. Die Ruhe-Mediane werden
ausserhalb von Durchfluss laufend nachgefuehrt. Startgewichte aus der Auswertung
21.-28.10.2026 (Kreuzvalidierung ca. 2,2 L Fehler je 10 L); sie werden
ab MIN_SAMPLES gemessenen Ticks laufend aus den letzten HISTORY Ticks neu gerechnet.
"""
from __future__ import annotations

import logging
import statistics
import time
from collections import deque

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

FEATURE_ENTITIES = {
    "x": "sensor.bierraum_wasser_vibration_roh_x_std",
    "y": "sensor.bierraum_wasser_vibration_roh_y_std",
    "bt": "sensor.bierraum_wasser_vibration_band_tief_y",
    "bh": "sensor.bierraum_wasser_vibration_band_hoch_y",
    "bx": "sensor.bierraum_wasser_vibration_band_hoch_x",
}
KEYS = ["x", "y", "bt", "bh", "bx", "yt"]

# Auswertung 21.-28.10.2026: Ruhe-Median und Abstand zur Schwelle (Ruhe-p95 - Median)
INITIAL_MEDIAN = {"x": 0.0451, "y": 0.0579, "bt": 0.0496, "bh": 0.01361, "bx": 0.01060}
OFFSET = {"x": 0.00167, "y": 0.00163, "bt": 0.00153, "bh": 0.000397, "bx": 0.000400}
ON_OFFSET_Y = 0.00271  # Durchfluss-Beginn: Ruhe-p99,5 - Median (Y)
INITIAL_WEIGHTS = {"x": 9.507, "y": -151.750, "bt": 118.962, "bh": 222.189, "bx": -35.563, "yt": 3.641}

HISTORY = 100
MIN_SAMPLES = 30
RIDGE = 1e-6
STORE_VERSION = 1


class RegressionModel:
    def __init__(self, hass: HomeAssistant, entry_id: str, max_l: float):
        self.hass = hass
        self.max_l = max_l
        self._store = Store(hass, STORE_VERSION, f"wasser_vibration_{entry_id}_modell")
        self.weights = dict(INITIAL_WEIGHTS)
        self.history: deque = deque(maxlen=HISTORY)
        self.errors: deque = deque(maxlen=20)
        self.last_tick_estimate: float | None = None
        self._baseline = {k: deque([v] * 10, maxlen=360) for k, v in INITIAL_MEDIAN.items()}
        self.flow = False
        self._median = dict(INITIAL_MEDIAN)
        self._n_base = 0
        self._last_v: dict[str, float] = {}
        self._win: dict[str, list] = {}  # je Merkmal [Summe, Anzahl, Fensterbeginn]
        self.acc = {k: 0.0 for k in KEYS}

    # --- Persistenz ---------------------------------------------------------
    async def async_load(self) -> None:
        data = await self._store.async_load()
        if not data:
            return
        for row in data.get("history", []):
            if all(k in row for k in KEYS):
                self.history.append({k: float(row[k]) for k in KEYS})
        self.errors.extend(float(e) for e in data.get("errors", []))
        for k, v in data.get("median", {}).items():
            if k in self._baseline:
                self._baseline[k] = deque([float(v)] * 10, maxlen=360)
                self._median[k] = float(v)
        self._refit()
        _LOGGER.info("Modell geladen: %d Ticks, Gewichte %s", len(self.history), self._fmt_w())

    def _save(self) -> None:
        self._store.async_delay_save(lambda: {
            "history": list(self.history),
            "errors": list(self.errors),
            "median": self._median,
        }, 5)

    # --- Merkmale ------------------------------------------------------------
    def threshold(self, k: str) -> float:
        return self._median[k] + OFFSET[k]

    # Die ESP-Werte kommen etwa sekuendlich und streuen staerker als die 5-s-Mittel der
    # Auswertung. Deshalb werden sie wie dort zu 5-s-Fenstern gemittelt, erst dann zaehlt
    # der Ueberschuss ueber der Schwelle.
    WINDOW_S = 5.0

    def _close_window(self, k: str, now: float) -> None:
        w = self._win.get(k)
        if not w or w[1] == 0:
            return
        mean = w[0] / w[1]
        dt = min(max(now - w[2], 0.0), 30.0)
        self._last_v[k] = mean
        if k == "y":
            if not self.flow and mean > self._median["y"] + ON_OFFSET_Y:
                self.flow = True
            elif self.flow and mean <= self.threshold("y"):
                self.flow = False
        if self.flow:
            self.acc[k] += max(0.0, mean - self.threshold(k)) * dt
            if k == "y":
                self.acc["yt"] += dt / 60.0
        elif k != "y" or mean <= self.threshold("y"):
            # Ruhe-Basis nachfuehren (nur ausserhalb von Durchfluss)
            self._baseline[k].append(mean)
            self._n_base += 1
            if self._n_base % 12 == 0:
                for kk, dq in self._baseline.items():
                    self._median[kk] = statistics.median(dq)
        self._win[k] = [0.0, 0, now]

    # Nach einem Verbindungsabbruch oder Neustart des ESP liefern die Merkmale kurz erhoehte
    # Werte. Im leeren Haus 02.-04.11.2026 summierten sich so 12 "Durchfluss"-Minuten und
    # das Modell kam auf 10 L, obwohl der Zaehler stand. Deshalb danach eine Weile ignorieren.
    SETTLE_S = 90.0

    def settle(self, now: float) -> None:
        self._pause_until = now + self.SETTLE_S
        self._win = {}
        self.flow = False

    def on_value(self, k: str, value: float, now: float) -> None:
        if now < getattr(self, "_pause_until", 0.0):
            return
        w = self._win.get(k)
        if w is None:
            self._win[k] = [value, 1, now]
            return
        if now - w[2] >= self.WINDOW_S:
            self._close_window(k, now)
            w = self._win[k]
        w[0] += value
        w[1] += 1

    def flush(self, now: float | None = None) -> None:
        now = now or time.time()
        for k in list(self._win):
            self._close_window(k, now)

    # --- Schaetzung -----------------------------------------------------------
    def estimate(self) -> float:
        val = sum(self.weights[k] * self.acc[k] for k in KEYS)
        return max(0.0, min(val, self.max_l))

    def on_tick(self, learn: bool, now: float | None = None) -> None:
        """10-L-Tick: Merkmale als Lernbeispiel ablegen, Fehler merken, neu rechnen."""
        self.flush(now)
        est = self.estimate()
        self.last_tick_estimate = est
        if learn:
            self.errors.append(abs(est - 10.0))
            self.history.append(dict(self.acc))
            self._refit()
            _LOGGER.info("MODELL-TICK: geschaetzt %.2f L (soll 10), Ticks %d, Gewichte %s",
                         est, len(self.history), self._fmt_w())
            self._save()
        self.reset()

    def reset(self) -> None:
        self.acc = {k: 0.0 for k in KEYS}

    # --- Lernen ---------------------------------------------------------------
    def _refit(self) -> None:
        if len(self.history) < MIN_SAMPLES:
            return
        n = len(KEYS)
        a = [[0.0] * n for _ in range(n)]
        b = [0.0] * n
        for row in self.history:
            for i, ki in enumerate(KEYS):
                b[i] += row[ki] * 10.0
                for j, kj in enumerate(KEYS):
                    a[i][j] += row[ki] * row[kj]
        for i in range(n):
            a[i][i] += RIDGE * (a[i][i] or 1.0)
        try:
            for i in range(n):
                p = a[i][i]
                if abs(p) < 1e-18:
                    return
                for j in range(i + 1, n):
                    m = a[j][i] / p
                    for c in range(i, n):
                        a[j][c] -= m * a[i][c]
                    b[j] -= m * b[i]
            w = [0.0] * n
            for i in range(n - 1, -1, -1):
                s = b[i] - sum(a[i][j] * w[j] for j in range(i + 1, n))
                w[i] = s / a[i][i]
        except (ZeroDivisionError, OverflowError):
            return
        if any(x != x or abs(x) > 1e6 for x in w):  # NaN oder unsinnig gross
            return
        self.weights = dict(zip(KEYS, w))

    # --- Anzeige --------------------------------------------------------------
    @property
    def mean_error(self) -> float | None:
        return round(sum(self.errors) / len(self.errors), 2) if self.errors else None

    def _fmt_w(self) -> str:
        return " ".join(f"{k}={self.weights[k]:.2f}" for k in KEYS)

    def attributes(self) -> dict:
        return {
            "lern_ticks": len(self.history),
            "eigene_gewichte_ab": MIN_SAMPLES,
            "letzter_tick_geschaetzt_l": None if self.last_tick_estimate is None else round(self.last_tick_estimate, 2),
            "fehler_letzte_20_l": self.mean_error,
            "gewichte": {k: round(v, 3) for k, v in self.weights.items()},
            "durchfluss": self.flow,
            "ruhe_median": {k: round(v, 5) for k, v in self._median.items()},
            "merkmale_seit_tick": {k: round(v, 4) for k, v in self.acc.items()},
        }
