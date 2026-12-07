# -*- coding: utf-8 -*-
"""
temperature_distribution.py — мониторинг пространственного распределения температуры
по массиву волоконных решёток (FBG) на PyQt5 + pyqtgraph.

Настройки и калибровочные данные хранятся в одном JSON-файле
(по умолчанию ``FBG_thermometry_settings.txt``):

    {
        "alpha_pm_per_C": 10.6,
        "tolerance_nm": 5.0,
        "colorbar_range": [0, 100],
        "update_interval_sec": 1.0,
        "calibration_temperature_C": 25.0,
        "channels": {
            "1": [{"fbg": 1, "coord": 0.0, "wl_nm": 1528.9935}, ...],
            "2": [...]
        }
    }

* ``fbg`` — 1-based номер решётки в канале (как в Params.it.FBGs);
* ``coord`` — координата решётки, м;
* ``wl_nm`` — опорная длина волны (обновляется при калибровке);
* ``alpha_pm_per_C`` — отклик решётки, пм/°C.

Температура считается как
``T = T_cal + (wl_meas - wl_ref) / (alpha_pm_per_C * 1e-3)``.
"""

import json
import math
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
from PyQt5 import QtCore, QtWidgets
import pyqtgraph as pg

from live_plot_qt import LivePlotWindow, _style_plot, _Crosshair

SETTINGS_FILENAME = "FBG_thermometry_settings.txt"

_PALETTE_SYMBOLS = ["o", "s", "t", "d", "p", "h"]


# ---------------------------------------------------------------------------
# Настройки
# ---------------------------------------------------------------------------

def default_settings(it_params: Any = None) -> Dict[str, Any]:
    """Шаблон настроек; каналы/решётки берутся из текущих параметров интеррогатора."""
    channels: Dict[str, List[Dict[str, Any]]] = {}
    enabled = list(getattr(it_params, "channels", []) or [])
    fbg_lists = list(getattr(it_params, "FBGs", []) or [])
    for idx, ch in enumerate(enabled):
        fbgs = fbg_lists[idx] if idx < len(fbg_lists) else []
        if not fbgs:
            fbgs = [1]
        channels[str(int(ch))] = [
            {"fbg": int(f), "coord": None, "wl_nm": None}
            for f in fbgs
        ]
    if not channels:
        channels["1"] = [{"fbg": 1, "coord": None, "wl_nm": None}]
    return {
        "alpha_pm_per_C": 10.6,
        "tolerance_nm": 5.0,
        "colorbar_range": [0, 100],
        "update_interval_sec": 1.0,
        "calibration_temperature_C": None,
        "channels": channels,
    }


def _to_float(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def normalize_settings(data: Any) -> Dict[str, Any]:
    """Приводит произвольный JSON к ожидаемой структуре."""
    if not isinstance(data, dict):
        data = {}
    out = default_settings()
    out["alpha_pm_per_C"] = _to_float(data.get("alpha_pm_per_C")) or 10.6
    out["tolerance_nm"] = _to_float(data.get("tolerance_nm")) or 5.0
    rng = data.get("colorbar_range", [0, 100])
    if isinstance(rng, (list, tuple)) and len(rng) == 2:
        lo, hi = _to_float(rng[0]), _to_float(rng[1])
        if lo is not None and hi is not None and lo < hi:
            out["colorbar_range"] = [lo, hi]
    out["update_interval_sec"] = _to_float(data.get("update_interval_sec")) or 1.0
    out["calibration_temperature_C"] = _to_float(data.get("calibration_temperature_C"))
    cal_time = data.get("calibration_time")
    if isinstance(cal_time, str) and cal_time:
        out["calibration_time"] = cal_time

    channels = data.get("channels")
    norm_channels: Dict[str, List[Dict[str, Any]]] = {}
    if isinstance(channels, dict):
        for ch_key, entries in channels.items():
            if not isinstance(entries, (list, tuple)):
                continue
            norm_entries = []
            for e in entries:
                if not isinstance(e, dict):
                    continue
                fbg = _to_float(e.get("fbg"))
                if fbg is None:
                    fbg = len(norm_entries) + 1
                norm_entries.append({
                    "fbg": int(fbg),
                    "coord": _to_float(e.get("coord")),
                    "wl_nm": _to_float(e.get("wl_nm")),
                })
            if norm_entries:
                norm_channels[str(ch_key)] = norm_entries
    if norm_channels:
        out["channels"] = norm_channels
    return out


def load_settings(path: str, it_params: Any = None, create_if_missing: bool = True) -> Dict[str, Any]:
    """Читает файл настроек; при отсутствии создаёт шаблон."""
    if not os.path.exists(path):
        if not create_if_missing:
            raise FileNotFoundError(path)
        data = default_settings(it_params)
        save_settings(path, data)
        return data
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return normalize_settings(data)


def save_settings(path: str, data: Dict[str, Any]) -> None:
    """Атомарно записывает настройки в файл."""
    folder = os.path.dirname(os.path.abspath(path))
    if folder:
        os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(normalize_settings(data), f, indent=4, ensure_ascii=False)
    os.replace(tmp, path)


def channels_summary(data: Dict[str, Any]) -> str:
    parts = []
    for ch_key, entries in data.get("channels", {}).items():
        n_cal = sum(1 for e in entries if e.get("wl_nm") is not None)
        parts.append(f"CH{ch_key}: {n_cal}/{len(entries)}")
    return ", ".join(parts) if parts else "no channels"


# ---------------------------------------------------------------------------
# Сопоставление пиков решёткам
# ---------------------------------------------------------------------------

def match_peaks(measured: List[float], refs: List[Optional[float]],
                tolerance_nm: float) -> Tuple[Dict[int, float], List[float]]:
    """
    Сопоставляет измеренные пики опорным длинам волн по ближайшему в пределах допуска.

    Возвращает ``(matches, unmatched_peaks)``:
      * ``matches`` — {индекс решётки: измеренная длина волны};
      * ``unmatched_peaks`` — неиспользованные измеренные пики.
    """
    tol = float(tolerance_nm) if tolerance_nm and tolerance_nm > 0 else float("inf")
    measured_sorted = sorted(
        ((i, float(m)) for i, m in enumerate(measured)
         if _to_float(m) is not None),
        key=lambda x: x[1],
    )
    used_meas = set()
    used_ref = set()
    matches: Dict[int, float] = {}

    for mi, mwl in measured_sorted:
        best_dist = tol
        best_ref = None
        for ri, rwl in enumerate(refs):
            r = _to_float(rwl)
            if r is None or ri in used_ref:
                continue
            dist = abs(mwl - r)
            if dist < best_dist:
                best_dist = dist
                best_ref = ri
        if best_ref is not None:
            matches[best_ref] = mwl
            used_ref.add(best_ref)
            used_meas.add(mi)

    unmatched = [wl for idx, wl in measured_sorted if idx not in used_meas]
    return matches, unmatched


def _measured_peaks(measurement: Any, channel: int) -> List[float]:
    if not measurement or channel - 1 >= len(measurement):
        return []
    row = measurement[channel - 1]
    if row is None:
        return []
    out = []
    for x in row:
        f = _to_float(x)
        if f is not None:
            out.append(f)
    return out


# ---------------------------------------------------------------------------
# Калибровка и расчёт температур
# ---------------------------------------------------------------------------

def calibrate(settings: Dict[str, Any], measurement: Any, temperature_C: float,
              enabled_channels: List[int], lock: Optional[threading.RLock] = None
              ) -> Dict[str, Any]:
    """
    Записывает текущие длины волн и температуру в словарь настроек.
    Возвращает статистику по каналам.
    """
    tol = float(settings.get("tolerance_nm", 5.0) or 5.0)
    stats: Dict[str, Any] = {"channels": {}, "matched": 0, "missing": 0}

    def _apply():
        settings["calibration_temperature_C"] = float(temperature_C)
        settings["calibration_time"] = time.strftime("%Y-%m-%d %H:%M:%S")
        for ch in enabled_channels:
            entries = settings.get("channels", {}).get(str(ch))
            if not entries:
                continue
            peaks = _measured_peaks(measurement, ch)
            refs = [e.get("wl_nm") for e in entries]
            matches, unmatched = match_peaks(peaks, refs, tol)

            for ri, wl in matches.items():
                entries[ri]["wl_nm"] = float(wl)

            # Решётки без опорной длины волны получают оставшиеся пики
            # в порядке возрастания номера FBG.
            null_idx = [
                i for i, e in enumerate(entries) if _to_float(e.get("wl_nm")) is None
            ]
            null_idx.sort(key=lambda i: entries[i].get("fbg", i + 1))
            unmatched.sort()
            for i, wl in zip(null_idx, unmatched):
                entries[i]["wl_nm"] = float(wl)

            matched = sum(
                1 for e, r in zip(entries, refs)
                if _to_float(e.get("wl_nm")) is not None
            )
            missing = len(entries) - matched
            stats["channels"][str(ch)] = {
                "peaks": len(peaks),
                "matched": matched,
                "missing": missing,
            }
            stats["matched"] += matched
            stats["missing"] += missing

    if lock is not None:
        with lock:
            _apply()
    else:
        _apply()
    return stats


def compute_points(settings: Dict[str, Any], measurement: Any,
                   enabled_channels: List[int],
                   lock: Optional[threading.RLock] = None
                   ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Возвращает список точек {channel, fbg, coord, temp} и текст ошибки."""
    if lock is not None:
        with lock:
            return _compute_points_unlocked(settings, measurement, enabled_channels)
    return _compute_points_unlocked(settings, measurement, enabled_channels)


def _compute_points_unlocked(settings: Dict[str, Any], measurement: Any,
                             enabled_channels: List[int]
                             ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    cal_t = _to_float(settings.get("calibration_temperature_C"))
    if cal_t is None:
        return [], "no calibration temperature — press 'Calibrate temperatures'"
    alpha = _to_float(settings.get("alpha_pm_per_C")) or 0.0
    if alpha <= 0:
        return [], "invalid alpha_pm_per_C in settings"
    alpha_nm = alpha * 1e-3
    tol = float(settings.get("tolerance_nm", 5.0) or 5.0)

    points: List[Dict[str, Any]] = []
    for ch in enabled_channels:
        entries = settings.get("channels", {}).get(str(ch))
        if not entries:
            continue
        peaks = _measured_peaks(measurement, ch)
        refs = [e.get("wl_nm") for e in entries]
        matches, _ = match_peaks(peaks, refs, tol)
        for ri, wl in matches.items():
            e = entries[ri]
            coord = _to_float(e.get("coord"))
            ref = _to_float(e.get("wl_nm"))
            if coord is None or ref is None:
                continue
            points.append({
                "channel": int(ch),
                "fbg": e.get("fbg"),
                "coord": float(coord),
                "temp": float(cal_t + (wl - ref) / alpha_nm),
            })
    return points, None


# ---------------------------------------------------------------------------
# Live-окно pyqtgraph
# ---------------------------------------------------------------------------

def _cmap_colors(cmap: pg.ColorMap, temps: np.ndarray, cmin: float, cmax: float):
    span = cmax - cmin
    if span <= 0:
        span = 1.0
    norm = np.clip((np.asarray(temps, dtype=float) - cmin) / span, 0.0, 1.0)
    return cmap.map(norm, mode="qcolor")


def live_temperature_distribution(settings: Dict[str, Any], it: Any,
                                  enabled_channels: List[int],
                                  averaging_time: Optional[float] = None,
                                  lock: Optional[threading.RLock] = None,
                                  title: str = "Temperature distribution",
                                  on_error: Optional[Callable[[str], None]] = None,
                                  on_closed: Optional[Callable[[], None]] = None
                                  ) -> Tuple[Callable[[], None], LivePlotWindow]:
    """
    Открывает отдельное окно pyqtgraph с пространственным распределением температуры.

    ``settings`` — словарь из :func:`load_settings`; калибровка может изменять его
    «на лету», окно увидит новые опорные длины волн.
    """
    if QtWidgets.QApplication.instance() is None:
        raise RuntimeError("QApplication не создан: окно нужно открывать из GUI-потока")

    cmin, cmax = settings.get("colorbar_range", [0, 100])
    cmin, cmax = float(cmin), float(cmax)
    if cmin >= cmax:
        cmin, cmax = cmax, cmin
    update_interval = float(settings.get("update_interval_sec", 1.0) or 1.0)
    update_interval = max(0.1, update_interval)
    if averaging_time is None:
        averaging_time = getattr(getattr(it, "params", None),
                                 "averaging_time_for_single_FBG_measurement", 0.5)
    averaging_time = max(0.02, float(averaging_time))

    cmap = pg.colormap.get("plasma")

    win = LivePlotWindow(title, size=(1120, 650))
    head = QtWidgets.QLabel(title)
    fh = head.font()
    fh.setBold(True)
    head.setFont(fh)
    head.setAlignment(QtCore.Qt.AlignHCenter)
    win.body.addWidget(head)
    status = QtWidgets.QLabel("waiting for data…")
    status.setAlignment(QtCore.Qt.AlignHCenter)
    win.body.addWidget(status)

    glw = pg.GraphicsLayoutWidget()
    win.body.addWidget(glw, 1)
    plot = glw.addPlot(row=0, col=0)
    _style_plot(plot, "Position, m", "Temperature, °C")
    plot.setYRange(cmin, cmax, padding=0)
    plot.setTitle(title, size="10pt")
    plot.addLegend(offset=(-10, 10))

    cbar = pg.ColorBarItem(values=(cmin, cmax), colorMap=cmap,
                           label="Temperature, °C", interactive=False)
    glw.addItem(cbar, row=0, col=1)

    scatter_by_ch: Dict[int, pg.ScatterPlotItem] = {}
    for k, ch in enumerate(enabled_channels):
        sym = _PALETTE_SYMBOLS[k % len(_PALETTE_SYMBOLS)]
        sc = pg.ScatterPlotItem(size=12, symbol=sym, pen=pg.mkPen("k", width=1),
                                name=f"CH {ch}")
        plot.addItem(sc)
        scatter_by_ch[int(ch)] = sc

    state = {
        "version": 0,
        "points": [],
        "error": None,
        "closed": False,
        "x_set": False,
        "segments": [],
        "labels": [],
        "last_points": -1,
    }
    data_lock = threading.Lock()
    stop_event = threading.Event()
    last_err_time = {"t": 0.0}

    def _report(msg: str) -> None:
        with data_lock:
            state["error"] = msg
        now = time.monotonic()
        if on_error and now - last_err_time["t"] > 2.0:
            last_err_time["t"] = now
            try:
                on_error(msg)
            except Exception:
                pass

    def _worker() -> None:
        while not stop_event.is_set():
            t0 = time.perf_counter()
            try:
                meas = it.get_averaged_single_FBG_measurement(averaging_time)
                if not meas:
                    raise RuntimeError("no measurement from interrogator")
                points, err = compute_points(settings, meas, enabled_channels, lock=lock)
                with data_lock:
                    state["points"] = points
                    state["version"] += 1
                    state["error"] = err
                if err:
                    _report(err)
            except Exception as e:
                _report(str(e))
            elapsed = time.perf_counter() - t0
            stop_event.wait(max(0.05, update_interval - elapsed))

    def _clear_artists() -> None:
        for seg in state["segments"]:
            try:
                plot.removeItem(seg)
            except Exception:
                pass
        state["segments"] = []
        for lab in state["labels"]:
            try:
                plot.removeItem(lab)
            except Exception:
                pass
        state["labels"] = []

    def _update(points: List[Dict[str, Any]]) -> None:
        _clear_artists()
        by_ch: Dict[int, List[Dict[str, Any]]] = {ch: [] for ch in scatter_by_ch}
        for p in points:
            by_ch.setdefault(int(p["channel"]), []).append(p)

        all_coords = [float(p["coord"]) for p in points]
        if all_coords and not state["x_set"]:
            x0, x1 = min(all_coords), max(all_coords)
            span = x1 - x0
            pad = 0.05 * span if span > 0 else 0.05
            plot.setXRange(x0 - pad, x1 + pad, padding=0)
            state["x_set"] = True

        for ch, sc in scatter_by_ch.items():
            pts = by_ch.get(ch, [])
            if not pts:
                sc.setData([], [])
                continue
            temps = np.array([p["temp"] for p in pts], dtype=float)
            colors = _cmap_colors(cmap, temps, cmin, cmax)
            spots = []
            for p, col in zip(pts, colors):
                spots.append({
                    "pos": (float(p["coord"]), float(p["temp"])),
                    "brush": pg.mkBrush(col),
                })
            sc.setData(spots)

            pts_sorted = sorted(pts, key=lambda p: float(p["coord"]))
            for a, b in zip(pts_sorted[:-1], pts_sorted[1:]):
                tm = 0.5 * (float(a["temp"]) + float(b["temp"]))
                col = cmap.map(
                    float(np.clip((tm - cmin) / (cmax - cmin), 0.0, 1.0)),
                    mode="qcolor",
                )
                seg = pg.PlotCurveItem(
                    [float(a["coord"]), float(b["coord"])],
                    [float(a["temp"]), float(b["temp"])],
                    pen=pg.mkPen(col, width=2),
                )
                plot.addItem(seg)
                state["segments"].append(seg)

            for p in pts:
                lab = pg.TextItem(f"{p['temp']:.1f}", color="#000000", anchor=(0.5, 1.0))
                lab.setPos(float(p["coord"]), float(p["temp"]))
                plot.addItem(lab)
                state["labels"].append(lab)

        if points:
            chs = ", ".join(f"CH{c}" for c in sorted(by_ch) if by_ch[c])
            status.setText(
                f"points: {len(points)}   channels: {chs}   "
                f"T_cal: {settings.get('calibration_temperature_C'):.1f} °C"
            )
        else:
            status.setText("no temperature points — check coordinates / reference wavelengths")

    timer = QtCore.QTimer()
    timer.setInterval(200)

    def _tick() -> None:
        if state["closed"] or win.paused:
            return
        with data_lock:
            version = state["version"]
            points = list(state["points"])
            error = state["error"]
        if version == state["last_points"]:
            if error:
                status.setText("error: " + str(error))
            return
        state["last_points"] = version
        try:
            _update(points)
        except Exception as e:
            status.setText("draw error: " + str(e))
            _report(f"Temperature draw error: {e}")

    timer.timeout.connect(_tick)

    def _reset_view(*_a) -> None:
        state["x_set"] = False
        plot.setYRange(cmin, cmax, padding=0)
        with data_lock:
            pts = list(state["points"])
        if pts:
            _update(pts)

    win.btn_reset.clicked.connect(_reset_view)
    _Crosshair([plot], win, lambda _p, x, y: f"pos={x:.3f} m   T={y:.1f} °C")

    def stop() -> None:
        stop_event.set()
        try:
            timer.stop()
        except Exception:
            pass
        try:
            win.mark_stopped()
        except Exception:
            pass

    def _on_closed() -> None:
        state["closed"] = True
        stop_event.set()
        try:
            timer.stop()
        except Exception:
            pass
        if on_closed:
            try:
                on_closed()
            except Exception:
                pass

    win.closed.connect(_on_closed)

    thr = threading.Thread(target=_worker, name="Temperature-Distribution", daemon=True)
    thr.start()
    win._live_timer = timer
    win._live_tick = _tick
    timer.start()
    win.show()
    return stop, win
