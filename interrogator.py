"""

Created on Fri Oct 17 14:19:23 2025

@authors: ChatGPT5 @ Ilya

For the AFR Arcadia Optronix Interrogator
"""
__version__='1.9.3'
__date__='2026.11.20'


import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple
from collections import deque
import numpy as np
import math


''''
Лазер интеррогатора светит 1.2 мВт (12.11.2025, 4 канал)
'''

class Params_interrogator():
    def __init__(self):
        self.it_IP='10.2.60.38'
        self.PC_IP='10.2.60.33'
        self.FBGs=[[1,2,3]]
        self.channels=[1]
        self.gains_auto=[0,0,0,0]
        self.gains_manual=[0,1,1,1]
        self.thresholds=[3000,3000,3000,3000]
        self.averaging_time_for_single_FBG_measurement=0.5
        self.rep_rate=2000
        self.max_wl_jump_nm=2 # might be None, max allowed jump of the FBG peak from meas to meas

class InterrogatorError(RuntimeError):
    pass

@dataclass
class InterrogatorUDPConfig:
    # IP/порт модуля и локальная привязка ПК
    
    module_port: int = 4567
    pc_bind_port: int = 8001

    # Размер сокетного буфера приёма (просим у ОС), ёмкость кольца и таймаут recv
    recv_buf_size: int = 16 * 1024 * 1024
    ring_size: int = 10000
    recv_timeout: float = 0.2  # seconds


class Interrogator:
    # Группа ID (наверх протокола делит пакеты на запросы/конфиг/рабочие)


    ID_QUERY = 0x10   # запросы (чтение статических/конфигурационных параметров)
    ID_CONFIG = 0x20  # команды конфигурации (установка настроек)
    ID_WORK = 0x30    # рабочие (данные/старт/стоп/ADC)

    # Function codes по группам
    # 2.1 Query
    FC_READ_VERSION = 0x01
    FC_READ_SN = 0x03
    FC_READ_MODULE_PARAMS = 0x04
    FC_READ_SWEEP_CFG = 0x05
    FC_READ_CH_PARAMS = 0x06
    # 2.2 Config
    FC_SET_SWEEP = 0x01
    FC_SET_THRESHOLD = 0x02
    FC_SET_GAIN = 0x03
    FC_SET_PEAK_INTERVAL = 0x04
    FC_SET_SWEEP_SPEED = 0x05
    FC_SAVE_THRESHOLD = 0x06
    # 2.3 Working
    FC_STOP = 0x01
    FC_READ_FREQ = 0x02
    FC_DEBUG = 0x03
    FC_READ_ADC_SINGLE = 0x07
    

    def __init__(self, ip,
                 pc_ip,
                 params: Optional[Params_interrogator] = None):
        if pc_ip==None:
            pc_ip = get_local_ip()
            
        self.module_ip=ip
        self.cfg = InterrogatorUDPConfig()
        # Свой объект параметров для каждого экземпляра (раньше значение по умолчанию
        # создавалось один раз и было общим для всех экземпляров)
        self.params = params if params is not None else Params_interrogator()

        # Поток и флаг остановки для приёма рабочего потока 0x30 0x02.
        # Создаются ДО сокета, чтобы close() работал и для частично созданного объекта.
        self._sock: Optional[socket.socket] = None
        self._rx_thread: Optional[threading.Thread] = None
        self._rx_stop = threading.Event()

        # Кольцевой буфер для частотных кадров и «последний» кадр
        self._ring = deque(maxlen=self.cfg.ring_size)
        self._ring_lock = threading.Lock()
        self._latest_freq_frame: Optional[dict] = None
        self.rx_fps: float = 0.0   # фактическая частота приёма кадров (кадров/с)
        self._rx_queue = deque()

        # Пользовательские колбэки, вызываются на каждый принятый кадр
        self._callbacks: List[Callable[[dict], None]] = []

        # Состояние/параметры модуля (часть подтягивается из запросов)
        self.channels: int = 4           # число каналов (читается из read_module_params)
        self.fbg_per_ch: int = 30        # число слотов FBG на канал (читается из read_module_params)
        self.peak_interval_ghz: int = 40 # интервал между пиками (ГГц), влияет на детекцию
        # Код скорости свипа (сырые 2 байта из мануала), по умолчанию 2 kHz
        self.module_params_known = False

        # Параметры свипа для справки/парсера (заполняются read_sweep_config/set_sweep)
        self.sweep_start_ghz: Optional[float] = None
        self.sweep_stop_ghz: Optional[float] = None
        self.sweep_step_ghz: Optional[float] = None    # шаг между FBG (из команды)
        self.ad_step_ghz: Optional[float] = None       # AD шаг сетки (между индексами)
        self.sweep_direction_decreasing: Optional[bool] = None  # True, если свип идёт в сторону убывания частоты
        self.waves=None # массив длин волн, на которых измеряется спектр при текущей конфигурации свипа

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # Просим у ОС большой буфер приёма, чтобы не терять пакеты при пиковой нагрузке
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.cfg.recv_buf_size)
        except Exception:
            pass
        try:
            sock.bind((pc_ip, self.cfg.pc_bind_port))
        except OSError as e:
            sock.close()
            raise InterrogatorError(
                'Cannot bind UDP port {} on {}: {}. The port may be held by another '
                'running copy of the program or by a connection that was not closed.'
                .format(self.cfg.pc_bind_port, pc_ip, e)
            ) from e
        sock.settimeout(self.cfg.recv_timeout)
        self._sock = sock

        # Всё, что ниже, общается с прибором и может упасть (например, по таймауту,
        # если прибор не отвечает). В этом случае порт нужно сразу освободить.
        try:
            self.update_waves()
            # При инициализации отправим STOP, чтобы модуль прекратил поток, если он был включён ранее
            self.stop_freq_stream()
        except Exception:
            self.close()
            raise

    def close(self):
        """
        Останавливает приёмный поток и закрывает UDP-сокет (освобождает порт).
        Безопасно вызывать повторно и для частично созданного объекта.
        Команду STOP прибору не отправляет — для этого перед close() вызовите stop_freq_stream().
        """
        stop = getattr(self, '_rx_stop', None)
        if stop is not None:
            stop.set()
        th = getattr(self, '_rx_thread', None)
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=1.0)
        self._rx_thread = None

        sock = getattr(self, '_sock', None)
        self._sock = None
        if sock is not None:
            # shutdown() для неподключённого UDP-сокета не нужен (и бросает ENOTCONN)
            try:
                sock.close()
            except OSError:
                pass

    @property
    def is_closed(self) -> bool:
        return getattr(self, '_sock', None) is None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self.stop_freq_stream()
        except Exception:
            pass
        self.close()
        return False

    def __del__(self):
        # Подстраховка; основной путь — явный вызов close()
        try:
            self.close()
        except Exception:
            pass

    def _get_sock(self) -> socket.socket:
        sock = self._sock
        if sock is None:
            raise InterrogatorError('Interrogator connection is closed')
        return sock

    # ------------------- Утилиты конвертации -------------------

    @staticmethod
    def freq_ghz_from_param(param: int) -> int:
        # Преобразование параметра свипа в частоту: Frequency(GHz) = 196251 - param
        return 196_251 - int(param)

    @staticmethod
    def param_from_freq_ghz(freq_ghz: int) -> int:
        # Обратное преобразование для команд конфигурации свипа
        return 196_251 - int(freq_ghz)

    @classmethod
    def freq_ghz_from_reported_u16(cls, v: int) -> float:
        # Зарезервировано для старых режимов: F_abs = BASE + SCALE * v
        return cls.BASE_FREQ_GHZ + cls.SCALE_GHZ_PER_COUNT * float(v)

    @staticmethod
    def ghz_to_nm(f_ghz: float) -> float:
        # λ[nm] = 299792458 / f[GHz]
        return 299_792_458.0 / f_ghz

    @staticmethod
    def to_le_u16(v: int) -> bytes:
        return struct.pack("<H", v & 0xFFFF)

    @staticmethod
    def to_be_u16(v: int) -> bytes:
        return struct.pack(">H", v & 0xFFFF)

    @staticmethod
    def from_u16_be(b: bytes, offset: int = 0) -> int:
        return struct.unpack_from(">H", b, offset)[0]

    @staticmethod
    def from_u16_le(b: bytes, offset: int = 0) -> int:
        return struct.unpack_from("<H", b, offset)[0]

    # ------------------- Отправка/прием -------------------

    def _send(self, payload: bytes):
        # «сырой» UDP sendto
        self._get_sock().sendto(payload, (self.module_ip, self.cfg.module_port))

    def _recv_datagram(self, timeout: Optional[float] = None) -> Optional[bytes]:
        # Блокирующий приём одного UDP датаграммы с таймаутом
        sock = self._get_sock()
        if timeout is not None:
            sock.settimeout(timeout)
        try:
            data, _ = sock.recvfrom(65536)
            return data
        except socket.timeout:
            return None
        
    def _recv_datagram_q(self, timeout: float):
        if self._rx_queue:
            return self._rx_queue.popleft()
        return self._recv_datagram(timeout=timeout)        

    # ------------------- Высокоуровневые API -------------------

    def read_version(self, timeout: float = 1.0) -> float:
        # Команда: 0x10 0x01 0x04 0x00
        self._send(bytes([self.ID_QUERY, self.FC_READ_VERSION, 0x04, 0x00]))
        data = self._recv_datagram(timeout)
        if not data or len(data) < 8:
            raise TimeoutError("No response for version")
        # Ответ: 0x10 0x01 0x00 0x08 X1 X2 X3 X4 (версия * 100)
        if data[0] != self.ID_QUERY or data[1] != self.FC_READ_VERSION:
            raise ValueError("Unexpected packet for version")
        # Берём последние 4 байта как BE-целое, делим на 100.0
        x = data[-4:]
        raw = (x[0] << 24) | (x[1] << 16) | (x[2] << 8) | x[3]
        return raw / 100.0

    def read_sn(self, timeout: float = 1.0) -> int:
        # Команда: 0x10 0x03 0x04 0x00
        self._send(bytes([self.ID_QUERY, self.FC_READ_SN, 0x04, 0x00]))
        data = self._recv_datagram(timeout)
        if not data or len(data) < 8:
            raise TimeoutError("No response for SN")
        if data[0] != self.ID_QUERY or data[1] != self.FC_READ_SN:
            raise ValueError("Unexpected packet for SN")
        # Последние 4 байта — серийный номер (BE)
        x = data[-4:]
        sn = (x[0] << 24) | (x[1] << 16) | (x[2] << 8) | x[3]
        return sn

    def read_module_params(self, timeout: float = 1.0) -> dict:
        # Команда: 0x10 0x04 0x04 0x00
        self._send(bytes([self.ID_QUERY, self.FC_READ_MODULE_PARAMS, 0x04, 0x00]))
        data = self._recv_datagram(timeout)
        if not data or len(data) < 12:
            raise TimeoutError("No response for module params")
        if data[0] != self.ID_QUERY or data[1] != self.FC_READ_MODULE_PARAMS:
            raise ValueError("Unexpected packet for module params")

        # Формат ответа (хвост): SweepSpeed(2B) NoOfChannels(2B) NoOfFBG(2B) PeakInterval(2B) — все u16 BE
        ss, ch, fbg, pint = struct.unpack(">4H", data[-8:])
        # Обновляем состояние
        self.channels = ch
        self.fbg_per_ch = fbg
        self.peak_interval_ghz = pint
        self.sweep_speed_hex = (data[-8], data[-7])  # сырые байты кода скорости
        self.module_params_known = True

        # Таблица соответствия код скорости -> Гц (из мануала)
        sweep_speed_map = {
            (0x00, 0x0A): 1,
            (0x00, 0x1E): 3,
            (0x00, 0x65): 100,
            (0x00, 0xC9): 200,
            (0x01, 0xF5): 500,
            (0x00, 0x66): 1000,
            (0x00, 0xCA): 2000,
        }
        hz = sweep_speed_map.get((data[-8], data[-7]))
        return {
            "sweep_speed_code": (data[-8], data[-7]),
            "sweep_speed_hz": hz,
            "channels": ch,
            "fbg_per_channel": fbg,
            "peak_interval_ghz": pint,
        }

    def read_sweep_config(self, timeout: float = 0.1) -> dict:
        # Команда: 0x10 0x05 0x04 0x00
        self._send(bytes([self.ID_QUERY, self.FC_READ_SWEEP_CFG, 0x04, 0x00]))
        data = self._recv_datagram(timeout)
        if not data or len(data) < 12:
            raise TimeoutError("No response for sweep config")
        if data[0] != self.ID_QUERY or data[1] != self.FC_READ_SWEEP_CFG:
            raise ValueError("Unexpected packet for sweep config")
        # Хвост: StartParam, Step, StopParam, ADStep (u16 BE)
        start_p, step, stop_p, adstep = struct.unpack(">4H", data[-8:])
        start_freq = self.freq_ghz_from_param(start_p)
        stop_freq = self.freq_ghz_from_param(stop_p)

        # Сохраняем в состояние (для последующего анализа, если потребуется)
        self.sweep_start_ghz = float(start_freq)
        self.sweep_stop_ghz = float(stop_freq)
        self.sweep_step_ghz = float(step)
        self.ad_step_ghz = float(adstep)
        self.sweep_direction_decreasing = self.sweep_start_ghz > self.sweep_stop_ghz

        return {
            "start_param": start_p,
            "stop_param": stop_p,
            "step_ghz": step,
            "ad_step_ghz": adstep,
            "start_freq_ghz": start_freq,
            "stop_freq_ghz": stop_freq,
        }

    def read_channel_params(self, timeout: float = 1.0) -> List[dict]:
        # Команда: 0x10 0x06 0x04 0x00
        # Возвращает пороги и усиление по каналам в компактном виде (по 4 байта на канал).
        self._send(bytes([self.ID_QUERY, self.FC_READ_CH_PARAMS, 0x04, 0x00]))
        data = self._recv_datagram(timeout)
        if not data or len(data) < 8:
            raise TimeoutError("No response for channel params")
        if data[0] != self.ID_QUERY or data[1] != self.FC_READ_CH_PARAMS:
            raise ValueError("Unexpected packet for channel params")

        # Нормализация полезной нагрузки (на некоторых прошивках есть 2 служебных байта)
        payload = data[4:] if len(data) > 4 else b""
        if len(payload) % 4 != 0 and len(data) >= 6:
            payload = data[6:]

        # Разбор блоков [Threshold_u16_BE][Gain_u16_BE]
        # По наблюдениям:
        # - Gain: u16 BE. MSB (0x8000) — флаг ручного режима. LSB — уровень (0..5).
        #   Примеры:
        #   0x0005 → авто; уровень «5» (интерпретируется как авто-режим, уровень игнорируется)
        #   0x8002 → ручной; уровень 2 (manual_level=2)
        entries = []
        for i in range(0, len(payload), 4):
            if i + 4 > len(payload):
                break
            thr = (payload[i] << 8) | payload[i + 1]
            gain_hex = (payload[i + 2] << 8) | payload[i + 3]

            # Обрезка хвоста, если за каналами пришли нули (зависит от прошивки)
            if thr == 0 and gain_hex == 0 and len(entries) >= self.channels:
                break

            # Нынешняя логика разметки auto/manual — эвристическая и может быть улучшена.
            # Рекомендуемая интерпретация:
            #   gain_auto  = (gain_hex & 0x8000) == 0
            #   gain_level = (gain_hex & 0x00FF)
            # Текущий код ниже сохраняется для обратной совместимости, но желательно заменить.
            if hex(gain_hex)[2] == '8':
                gain_auto = False
                gain = int(hex(gain_hex)[5])
            else:
                gain_auto = True
                gain = int(gain_hex)

            entries.append({"channel": len(entries) + 1, "threshold": thr, "gain_auto": gain_auto, "gain": gain})
        return entries

    def set_sweep(self, start_freq_ghz: int, stop_freq_ghz: int, step_ghz: int = 2, ad_step_ghz: int = 2,
                  timeout: float = 1.0) -> bool:
        # Команда: 0x20 0x01 0x0C  StartParam(2B) Step(2B) StopParam(2B) ADStep(2B)
        # Требование модуля: start_freq > stop_freq.
        if start_freq_ghz <= stop_freq_ghz:
            raise ValueError("Start frequency must be > Stop frequency")
        start_p = self.param_from_freq_ghz(start_freq_ghz)
        stop_p = self.param_from_freq_ghz(stop_freq_ghz)
        payload = bytes([
            self.ID_CONFIG, self.FC_SET_SWEEP, 0x0C
        ]) + self.to_be_u16(start_p) + self.to_be_u16(step_ghz) + self.to_be_u16(stop_p) + self.to_be_u16(ad_step_ghz)
        self._send(payload)
        data = self._recv_datagram(timeout)
        ok = self._is_success_reply(data, self.ID_CONFIG, self.FC_SET_SWEEP)
        if ok:
            # Обновим локальное состояние — полезно для парсера и логики приложения
            self.sweep_start_ghz = float(start_freq_ghz)
            self.sweep_stop_ghz = float(stop_freq_ghz)
            self.sweep_step_ghz = float(step_ghz)
            self.ad_step_ghz = float(ad_step_ghz)
            self.sweep_direction_decreasing = self.sweep_start_ghz > self.sweep_stop_ghz
            self.update_waves()
        return ok

    def set_threshold(self, channel: int, threshold: int, timeout: float = 1.0) -> bool:
        # нумерация канала с первого
        # Команда: 0x20 0x02 0x06  Ch(0-based)  ThrHi ThrLo
        # Порог 0..65535, 65535 обычно трактуется как «auto»
        self.params.thresholds[channel-1]=threshold
        if channel < 1 or channel > 16:
            raise ValueError("Channel must be 1..16")
        if not (0 <= threshold <= 65535):
            raise ValueError("Threshold must be 0..65535 (65535=auto)")
        ch_code = channel - 1
        thr = self.to_be_u16(threshold)
        payload = bytes([self.ID_CONFIG, self.FC_SET_THRESHOLD, 0x06, ch_code]) + thr
        self._send(payload)
        data = self._recv_datagram(timeout)
        return self._is_success_reply(data, self.ID_CONFIG, self.FC_SET_THRESHOLD)
    

    def get_log_threshold(self,ch):
        return 10*np.log10(self.gain_value(self.params.gains_manual[ch-1]))+10*np.log10(self.params.thresholds[ch-1])

    def set_gain(self, channel: int, auto: bool = True, manual_level: int = 0, timeout: float = 1.0) -> bool:
        # Команда: 0x20 0x03 0x06  Ch(0-based)  GainHi GainLo
        # Кодирование (по наблюдениям):
        #   auto=True  → Gain = 0x00LL (MSB=0), LL игнорируется прошивкой
        #   auto=False → Gain = 0x80LL (MSB=1), LL=manual_level (0..5)
        self.params.gains_manual[channel-1]=manual_level
        self.params.gains_auto[channel-1]=auto
        if channel < 1 or channel > 16:
            raise ValueError("Channel must be 1..16")
        if not (0 <= manual_level <= 5):
            raise ValueError("manual_level must be 0..5")
        ch_code = channel - 1
        if auto:
            gain = bytes([0x00, manual_level & 0xFF])
        else:
            gain = bytes([0x80, manual_level & 0xFF])
        payload = bytes([self.ID_CONFIG, self.FC_SET_GAIN, 0x06, ch_code]) + gain
        self._send(payload)
        data = self._recv_datagram(timeout)
        return self._is_success_reply(data, self.ID_CONFIG, self.FC_SET_GAIN)
    
    def set_gains(self):
        for ch in range(self.channels):
            self.set_gain(ch+1, auto=int(self.params.gains_auto[ch]), manual_level=int(self.params.gains_manual[ch]))
            self.set_threshold(ch+1, int(self.params.thresholds[ch]))

    def set_peak_interval(self, ghz: int, timeout: float = 1.0) -> bool:
        # Команда: 0x20 0x04 0x04  Interval
        # Устанавливает «интервал пиков» (влияет на детектор). Допустимо 1..255 ГГц.
        if not (1 <= ghz <= 255):
            raise ValueError("Peak interval must be 1..255 GHz")
        payload = bytes([self.ID_CONFIG, self.FC_SET_PEAK_INTERVAL, 0x04, ghz & 0xFF])
        self._send(payload)
        data = self._recv_datagram(timeout)
        ok = self._is_success_reply(data, self.ID_CONFIG, self.FC_SET_PEAK_INTERVAL)
        if ok:
            self.peak_interval_ghz = ghz
        return ok

    def save_threshold(self):
        # Команда без ответа: 0x20 0x06 0x04 0x00 — сохранение порогов во FLASH/EEPROM
        self._send(bytes([self.ID_CONFIG, self.FC_SAVE_THRESHOLD, 0x04, 0x00]))

    def set_sweep_speed(self, hz, timeout: float = 1.0) -> bool:
        # Команда установки скорости свипа отдельно от старта потока.
        # Формат предположительный (функция 0x05 в группе 0x20, 2 байта кода
        # скорости как в таблице из мануала); сверьте с документацией AFR.
        code = self.sweep_speed_code(hz)
        payload = bytes([self.ID_CONFIG, self.FC_SET_SWEEP_SPEED, 0x05, code[0], code[1]])
        self._send(payload)
        data = self._recv_datagram(timeout)
        ok = self._is_success_reply(data, self.ID_CONFIG, self.FC_SET_SWEEP_SPEED)
        if ok:
            self.sweep_speed_hex = code
        return ok

    def stop_freq_stream(self, timeout: float = 1.0) -> bool:
        cmd = bytes([self.ID_WORK, self.FC_STOP, 0x06, 0x00, 0x00, 0x00])
    
        t_end = time.monotonic() + timeout
        data = None
        while time.monotonic() < t_end:
            self._send(cmd)
            data = self._recv_datagram(timeout=min(self.cfg.recv_timeout, max(0.0, t_end - time.monotonic())))
            if self._is_success_reply(data, self.ID_WORK, self.FC_STOP):
                break
    
        ok = self._is_success_reply(data, self.ID_WORK, self.FC_STOP)
    
        # Остановить RX thread (если он запущен)
        if self._rx_thread and self._rx_thread.is_alive():
            self._rx_stop.set()
            self._rx_thread.join(timeout=0.5)
    
        return ok

    def start_freq_stream(self, acq_rate=None):
        if acq_rate==None:
            acq_rate=self.params.rep_rate
        # Сначала задаём скорость свипа отдельной командой конфигурации
        self.set_sweep_speed(acq_rate)
        # Команда запуска потока частот: 0x30 0x02 0x06  X1 X2 0x00
        # После неё модуль начинает циклически слать пакеты 0x30 0x02.
        sweep_speed_code=self.sweep_speed_code(acq_rate)
        payload = bytes([self.ID_WORK, self.FC_READ_FREQ, 0x06, sweep_speed_code[0], sweep_speed_code[1], 0x00])
        self._send(payload)
        # Запустить приёмный поток, если ещё не работает
        if not (self._rx_thread and self._rx_thread.is_alive()):
            self._rx_stop.clear()
            self._rx_thread = threading.Thread(target=self._rx_loop, name="FBG-UDP-RX", daemon=True)
            self._rx_thread.start()

    def register_callback(self, fn: Callable[[dict], None]):
        # Колбэк будет вызываться для каждого принятого и успешно распарсенного кадра 0x30 0x02
        self._callbacks.append(fn)

    def get_latest_freq_frame(self) -> Optional[dict]:
        # Возвращает последний принятый частотный кадр (без удаления из кольца)
        with self._ring_lock:
            return self._latest_freq_frame

    def pop_freq_frame(self) -> Optional[dict]:
        # Достаёт из кольца самый старый непрочитанный кадр (FIFO)
        with self._ring_lock:
            if self._ring:
                return self._ring.popleft()
            return None

    def pop_freq_frames_batch(self, max_batch: int = 512) -> list:
        """Извлечь до max_batch кадров за одно захватывание блокировки."""
        with self._ring_lock:
            n = min(len(self._ring), max_batch)
            if n == 0:
                return []
            return [self._ring.popleft() for _ in range(n)]
        
    def get_data(self):
           # Упрощённый хелпер: возвращает (timestamp, список numpy-массивов длин волн по каналам),
           # где NaN удалены. Удобно для быстрых графиков/отладки.
           fr=self.pop_freq_frame()
           temp=[]
           for ch in range(self.channels):
               wavelengths=np.array([x for x in fr['wavelength_nm'][ch] if not math.isnan(x)])
               temp.append(wavelengths)
           return fr['timestamp'], temp 
               
    def get_single_FBG_measurement(self, timeout: float = 0.2):
        try:
            self._send(bytes([self.ID_WORK, self.FC_DEBUG, 0x06, 0x00, 0x00, 0x00]))
        
            freq_raw = self._wait_for_packet(self.ID_WORK, self.FC_READ_FREQ, timeout=timeout)
            if not freq_raw:
                raise TimeoutError("No 0x30 0x02 after DEBUG one sweep")
            freq_frame = self._parse_freq_frame(freq_raw)
            wavelengths_FBGs=freq_frame['wavelength_nm']
            wavelengths_FBGs=[[x for x in row if not np.isnan(x)] for row in wavelengths_FBGs]
            return wavelengths_FBGs
        except Exception as e:
            string='Problem in get_single_FBG_measurement: '+str(e)
            print(string)
            raise InterrogatorError(string)

    def get_averaged_single_FBG_measurement(self, average_time=None):
        try:
            FBGs_list=[]
            time0=time.time()
            if average_time==None:
                average_time=self.params.averaging_time_for_single_FBG_measurement
            while time.time()-time0<average_time:
                try:
                    FBGs_list.append(self.get_single_FBG_measurement())
                except InterrogatorError:
                    continue
            wavelengths_FBGs=average_FBG_measurements(FBGs_list,max_jump_nm=self.params.max_wl_jump_nm)
            return wavelengths_FBGs
        except Exception as e:
            print(str(e))
            raise InterrogatorError(str(e))


    def get_single_spectrum(self, channel: int, timeout: float = 0.5) -> dict:
        # Разовый запрос ADC по одному каналу (2.3.4).
        # channel =1..4
        if channel < 1 or channel > 16:
            raise ValueError("Channel must be 1..16")
        ch_code = (channel - 1) & 0xFF
        self._send(bytes([self.ID_WORK, self.FC_READ_ADC_SINGLE, 0x06, 0x00, 0x00, ch_code]))
        pkt = self._wait_for_packet(self.ID_WORK, self.FC_READ_ADC_SINGLE, timeout)
        if not pkt:
            raise TimeoutError("No ADC single packet")
        ch_no, gain,spectrum=self._parse_adc_single(pkt)
        
        return  spectrum
    
    def update_waves(self):
        if self.sweep_stop_ghz==None:
            self.read_sweep_config()
        self.waves=299_792_458.0/(np.arange(self.sweep_stop_ghz, self.sweep_start_ghz+self.ad_step_ghz,self.ad_step_ghz))

    def get_waves(self):
        return self.waves
    # ------------------- Внутренние: приём/парсинг -------------------
    
    def _rx_loop(self):
        import time as _t
        pkt_counter = 0
        last_log = _t.perf_counter()
        recv_cnt = 0
    
        while not self._rx_stop.is_set():
            sock = self._sock
            if sock is None:
                break  # сокет закрыт через close()
            try:
                data, _ = sock.recvfrom(65536)
                t_recv_perf = _t.perf_counter()
            except socket.timeout:
                continue
            except OSError as e:
                # После close() recvfrom падает с OSError — выходим, а не крутимся в цикле.
                # Прочие OSError (например, WinError 10054 на UDP) — логируем и продолжаем.
                if self._rx_stop.is_set() or self._sock is None:
                    break
                print("RX exception:", repr(e))
                continue
            except Exception as e:
                # Логируем и продолжаем, а не выходим
                print("RX exception:", repr(e))
                continue
            if not data:
                continue
            if data[0] == self.ID_WORK and data[1] == self.FC_READ_FREQ:
                # Пакетный счётчик, если прошивка его кладёт в [2:6] как BE32:
                pkt_ctr = (data[2] << 24) | (data[3] << 16) | (data[4] << 8) | data[5]
    
                frame = self._parse_freq_frame(data)
                if frame:
                    frame["t_perf"] = t_recv_perf
                    frame["pkt_counter_be32"] = pkt_ctr
                    with self._ring_lock:
                        self._latest_freq_frame = frame
                        self._ring.append(frame)
                    for cb in self._callbacks:
                        try:
                            cb(frame)
                        except Exception as e:
                            print("Callback error:", repr(e))
    
                    recv_cnt += 1

            # Периодически оцениваем фактическую частоту приёма кадров
            now = _t.perf_counter()
            if now - last_log >= 0.5:
                self.rx_fps = recv_cnt / (now - last_log)
                recv_cnt = 0
                last_log = now
    
    def _wait_for_packet(self, id_byte: int, fc_byte: int, timeout: float) -> Optional[bytes]:
        try:
            """
            Ждёт и собирает многочастный ответ:
            - Первая дейтаграмма: содержит заголовок протокола (header_len байт) + начало payload.
            - Последующие дейтаграммы: содержат только продолжение payload (без заголовка).
            Возвращает: склеенный кадр (один заголовок + полный payload) либо None по таймауту.
            """
            header_len = 6  # длина заголовка вашего протокола (ID, FC, len, ...)
        
            t_end = time.monotonic() + timeout
        
            # Шаг 1: дождаться первой дейтаграммы с нужными ID/FC
            first = None
            while time.monotonic() < t_end:
                dt = max(0.0, t_end - time.monotonic())
                d = self._recv_datagram(timeout=dt)
                if not d:
                    return None
                if len(d) >= 2 and d[0] == id_byte and d[1] == fc_byte:
                    first = d
                    break
            if first is None:
                return None
            if len(first) < header_len:
                # Невалидный стартовый пакет
                return None
        
            # Шаг 2: определить ожидаемую полную длину кадра.
            # Для одиночного спектра размер ответа известен заранее и не зависит от
            # поля длины в заголовке (которое на разных прошивках может быть
            # little- или big-endian), поэтому используем его напрямую.
            expected_total_len = None
            if fc_byte == self.FC_READ_ADC_SINGLE:
                # 2 байта канал + 2 байта усиление + 2551 точка по 2 байта = 5106 байт payload
                expected_total_len = header_len + (2 + 2 + 2551 * 2)
            else:
                try:
                    total_len_field = int.from_bytes(first[2:4], 'little', signed=False)
                    # Если поле — длина полезной нагрузки, то полный кадр = header + payload_len
                    if total_len_field > 0:
                        expected_total_len = header_len + total_len_field
                except Exception:
                    pass
        
            # Если так и не удалось — будем просто собирать, пока не исчерпаем таймаут
            # Но лучше всегда иметь ожидаемую длину.
            buf = bytearray()
            buf += first  # первая дейтаграмма целиком (с заголовком)
        
     
        
            # Шаг 3: дочитываем хвосты (чистый payload без заголовка)
            # Немного продлим окно ожидания «хвостов», чтобы не обрубать слишком рано.
            t_end = max(t_end, time.monotonic() + 0.001)
            inter_packet_grace = 0.001  # перезапас между частями
            last_part_time = time.monotonic()
        
            while time.monotonic() < t_end:
                # Если знаем длину — выходим, как только набрали её
                if expected_total_len is not None and len(buf) >= expected_total_len:
                    break
        
                dt = max(0.0, t_end - time.monotonic())
                d = self._recv_datagram(timeout=dt)
                if not d:
                    # небольшой грейс, чтобы дождаться возможно потерявшейся части
                    if time.monotonic() - last_part_time > inter_packet_grace:
                        break
                    else:
                        continue
        
                # ВАЖНО: последующие дейтаграммы — это продолжение payload без заголовка.
                buf += d
                last_part_time = time.monotonic()
        
                # если знаем ожидаемую длину — можно подвинуть границу окончания ожидания
                if expected_total_len is not None and len(buf) < expected_total_len:
                    # при каждом приходе части даём ещё немного времени на следующую
                    t_end = max(t_end, time.monotonic() + inter_packet_grace)
        
            # Если знаем ожидаемую длину и мы её переполнили из-за лишних данных, обрежем
            if expected_total_len is not None and len(buf) > expected_total_len:
                buf = buf[:expected_total_len]
        
            # Минимальная валидация: правильный заголовок и хотя бы что-то после него
            if len(buf) < header_len + 1:
                return None
        
            return bytes(buf)
        except Exception as e:
            print(str(e)+ 'Problem in _wait_for_packet')



    # def _wait_for_packet(self, id_byte: int, fc_byte: int, timeout: float) -> Optional[bytes]:
    #     # Ожидание одного пакета заданного ID/FC с таймаутом
    #     t0 = time.time()
    #     data=None
    #     while time.time() - t0 < timeout:
            
    #         datagram= self._recv_datagram(timeout=max(0.0, timeout - (time.time() - t0)))
    #         if not datagram:
    #             return data
    #         else:

    #     return None

    @staticmethod
    def _is_success_reply(data: Optional[bytes], expect_id: int, expect_fc: int) -> bool:
        # Успех: совпали ID/FC, в конце два байта 0x00 0x01 (статус ACK)
        if not data or len(data) < 2:
            return False
        if data[0] != expect_id or data[1] != expect_fc:
            return False
        # Хвост подтверждения
        return data[-2:] == b"\x00\x01"
            


    def _parse_freq_frame(self, data: bytes):
        """
        Парсер кадра 0x30 0x02 — numpy-батчинг для скорости.

        Формат (см. мануал):
          [0]=0x30  [1]=0x02  [2:6]=резерв
          Для каждого канала:
            fbg_per_ch × [PeakID:1][Freq_u24_BE:3]
            [Temp_u16_BE:2]
        """
        try:
            ID_WORK = self.ID_WORK
            FC_READ_FREQ = self.FC_READ_FREQ
            if len(data) < 6 or data[0] != ID_WORK or data[1] != FC_READ_FREQ:
                return None

            channels = self.channels
            fbg_per_ch = self.fbg_per_ch
            if channels <= 0 or fbg_per_ch <= 0:
                return None

            C_M_PER_S = 299_792_458.0
            header_end = 6
            fbg_size = fbg_per_ch * 4
            ch_block = fbg_size + 2

            # Быстрый путь: пакет полный -> разбираем сразу все каналы одним
            # проходом numpy (вместо ~10 numpy-вызовов на канал).
            if len(data) >= header_end + channels * ch_block:
                return self._parse_freq_frame_fast(data, channels, fbg_per_ch,
                                                   header_end, fbg_size, ch_block)

            peak_ids_all = []
            freqs_u24_all = []
            freqs_ghz_all = []
            lambdas_nm_all = []
            temps_raw = []
            temps_i8 = []
            valid_count = 0

            data_len = len(data)

            for ch in range(channels):
                s = header_end + ch * ch_block
                end_fbg = s + fbg_size

                if s + 4 > data_len:
                    peak_ids_all.append([0] * fbg_per_ch)
                    freqs_u24_all.append([0] * fbg_per_ch)
                    freqs_ghz_all.append([float("nan")] * fbg_per_ch)
                    lambdas_nm_all.append([float("nan")] * fbg_per_ch)
                else:
                    actual_end = end_fbg if end_fbg <= data_len else data_len
                    raw = np.frombuffer(data[s:actual_end], dtype='>u4')
                    n = len(raw)

                    peak_ids = (raw >> 24).astype(np.uint8)
                    freqs_u24 = (raw & 0x00FFFFFF).astype(np.uint32)

                    valid_mask = freqs_u24 != 0
                    valid_count += int(valid_mask.sum())

                    freqs_ghz = np.full(n, np.nan, dtype=np.float64)
                    freqs_ghz[valid_mask] = freqs_u24[valid_mask].astype(np.float64) / 10.0

                    lambdas = np.full(n, np.nan, dtype=np.float64)
                    lambdas[valid_mask] = C_M_PER_S / freqs_ghz[valid_mask]

                    if n < fbg_per_ch:
                        pad_n = fbg_per_ch - n
                        peak_ids = np.pad(peak_ids, (0, pad_n))
                        freqs_u24 = np.pad(freqs_u24, (0, pad_n))
                        freqs_ghz = np.concatenate([freqs_ghz, np.full(pad_n, np.nan)])
                        lambdas = np.concatenate([lambdas, np.full(pad_n, np.nan)])

                    peak_ids_all.append(peak_ids.tolist())
                    freqs_u24_all.append(freqs_u24.tolist())
                    freqs_ghz_all.append(freqs_ghz.tolist())
                    lambdas_nm_all.append(lambdas.tolist())

                t_off = end_fbg if s < data_len else -1
                if 0 <= t_off and t_off + 2 <= data_len:
                    t_raw = (data[t_off] << 8) | data[t_off + 1]
                else:
                    t_raw = 0
                temps_raw.append(t_raw)
                temps_i8.append(t_raw - 256 if t_raw > 127 else t_raw)

            total_points = channels * fbg_per_ch
            valid_ratio = (valid_count / total_points) if total_points else 0.0

            return {
                "id": data[0],
                "fc": data[1],
                "channels": channels,
                "fbg_per_channel": fbg_per_ch,

                "peak_id": peak_ids_all,
                "freqs_u24_raw": freqs_u24_all,
                "freqs_ghz": freqs_ghz_all,
                "wavelength_nm": lambdas_nm_all,

                "temps_raw_u8": temps_raw,
                "temps_i8": temps_i8,

                "sweep": None,
                "offset": None,
                "valid_ratio": valid_ratio,
                "timestamp": time.time(),
            }

        except Exception as e:
            print("parse_freq_frame(0x30,0x02) error:", repr(e), "len=", len(data))
            return None

    def _parse_freq_frame_fast(self, data: bytes, channels: int, fbg_per_ch: int,
                               header_end: int, fbg_size: int, ch_block: int) -> dict:
        """
        Векторизованный разбор полного кадра 0x30 0x02 (все каналы за раз).

        Результат совпадает с медленным путём в _parse_freq_frame (те же ключи и
        значения), плюс дополнительное поле "wl_np" — float64-массив длин волн
        формы (channels, fbg_per_ch). Его используют FrameFanout и live-плот,
        чтобы не гонять Python-циклы по спискам.
        """
        C_M_PER_S = 299_792_458.0
        total = header_end + channels * ch_block
        buf = np.frombuffer(data, dtype=np.uint8, count=total)[header_end:].reshape(channels, ch_block)

        # (channels, fbg_per_ch) uint32 big-endian: [PeakID:8][Freq_u24:24]
        raw = np.ascontiguousarray(buf[:, :fbg_size]).view('>u4').astype(np.uint32)

        peak_ids = (raw >> 24).astype(np.uint8)
        freqs_u24 = raw & np.uint32(0x00FFFFFF)

        valid_mask = freqs_u24 != 0
        valid_count = int(np.count_nonzero(valid_mask))

        freqs_ghz = np.full(raw.shape, np.nan, dtype=np.float64)
        freqs_ghz[valid_mask] = freqs_u24[valid_mask].astype(np.float64) / 10.0

        lambdas = np.full(raw.shape, np.nan, dtype=np.float64)
        lambdas[valid_mask] = C_M_PER_S / freqs_ghz[valid_mask]

        t_raw = (buf[:, fbg_size].astype(np.int64) << 8) | buf[:, fbg_size + 1].astype(np.int64)
        temps_raw = t_raw.tolist()
        temps_i8 = [v - 256 if v > 127 else v for v in temps_raw]

        total_points = channels * fbg_per_ch
        valid_ratio = (valid_count / total_points) if total_points else 0.0

        return {
            "id": data[0],
            "fc": data[1],
            "channels": channels,
            "fbg_per_channel": fbg_per_ch,

            "peak_id": peak_ids.tolist(),
            "freqs_u24_raw": freqs_u24.tolist(),
            "freqs_ghz": freqs_ghz.tolist(),
            "wavelength_nm": lambdas.tolist(),
            "wl_np": lambdas,

            "temps_raw_u8": temps_raw,
            "temps_i8": temps_i8,

            "sweep": None,
            "offset": None,
            "valid_ratio": valid_ratio,
            "timestamp": time.time(),
        }

        
    def _parse_debug_frame(self, data: bytes) -> dict:
        # Формат 2.3.3 (по мануалу): 0x30 0x03 ... затем по каналу:
        # ChIndex(1B), Gain(1B), далее 2551*2B ADC значений (u16 BE).
        # TODO: распарсить содержимое debug-пакета согласно мануалу
        ch = self.channels
        payload = data[2:]
        # На некоторых прошивках присутствуют 2 байта длины — сдвиг на 2
        if len(payload) < 2 or not (0 <= payload[0] <= 0x10):
            if len(data) > 4:
                payload = data[4:]

        adc_per_ch = 2551  # при AD step=2 GHz, согласно мануалу
        bytes_per_ch = 2 + adc_per_ch * 2  # ch+gain + ADC u16
        result = {"channels": []}
        off = 0
        for _ in range(ch):
            if off + bytes_per_ch > len(payload):
                break
            ch_idx = payload[off]
            gain = payload[off + 1]
            off += 2
            adc = []
            for _i in range(adc_per_ch):
                if off + 2 > len(payload):
                    break
                v = (payload[off] << 8) | payload[off + 1]
                adc.append(v)
                off += 2
            result["channels"].append({"channel": ch_idx + 1, "gain_hex": gain, "adc_u16": adc})
        return result

    def _parse_adc_single(self, data: bytes) -> dict:
        # 2.3.4: ответ содержит: ... ChannelNo/Gain (вариативно по прошивке) + ADC1..ADC2551 (u16)
        
        
        # Смещение полезной нагрузки зависит от реализации прошивки — пробуем две схемы
        # if len(data) < adc_bytes + 4:
            # raise ValueError("ADC single payload too short")
        
        ch_no=int.from_bytes(data[6:8])
        gain=int.from_bytes(data[9:10])
        payload=data[10:]
        # little-endian 16-бит беззнаковый
        # spectrum = np.frombuffer(payload, dtype='<u2')  # shape: (len(payload)//2,)
        u16 = np.frombuffer(payload, dtype='>u2').astype(np.float64)  # big-endian
        
        with np.errstate(divide='ignore', invalid='ignore'):
            spectrum = 10*np.log10(self.gain_value(gain)) + 10*np.log10(u16)
        spectrum[~np.isfinite(spectrum)] = np.nan
        
        return ch_no,gain,spectrum

    # ------------------- Утилита: карты скоростей -------------------

    @staticmethod
    def sweep_speed_code(hz) -> Tuple[int, int]:
        # Таблица соответствия требуемой скорости свипа → код (из мануала, табл. 2.1.3/2.3.2)
        mapping = {
            1: (0x00, 0x0A),
            3: (0x00, 0x1E),
            100: (0x00, 0x65),
            200: (0x00, 0xC9),
            500: (0x01, 0xF5),
            1000: (0x00, 0x66),
            2000: (0x00, 0xCA),
        }
        try:
            hz = int(hz)
        except (TypeError, ValueError):
            raise ValueError(f"Unsupported sweep speed: {hz!r}. Supported speeds are {sorted(mapping.keys())} Hz")
        if hz not in mapping:
            raise ValueError(f"Unsupported sweep speed. Supported speeds are {sorted(mapping.keys())} Hz")
        return mapping[hz]
    
    
    # ------------------- Утилита: величины усилений -------------------

    @staticmethod
    def gain_value(gain: int) -> float:
        # Таблица соответствия 
        mapping = {
            5: 2.9059*1e-6,
            4: 4.356*1e-6,
           3: 6.4699*1e-6,
            2: 1.01289*1e-5,
            1: 1.50849*1e-5,
            0: 2.36161*1e-5
        }
        if gain not in mapping:
            raise ValueError(f"Unsupported gain")
        return mapping[gain]
    '''
    '''
def average_FBG_measurements(data, max_jump_nm: float = 0.05):
    '''
    Усреднение списка измерений FBG.

    NEW: фильтрация выбросов относительно МЕДИАНЫ по серии (в рамках одного вызова):
      - для каждого [channel][fbg] собираем все валидные значения
      - median = np.median(values)
      - оставляем только те, где abs(v - median) <= max_jump_nm
      - возвращаем среднее по оставшимся
      - если после фильтрации ничего не осталось -> np.nan

    data: List[measurement]
      measurement = List[channel]
      channel = List[wavelength_nm]

    return: List[channel] -> List[avg_wavelength_nm]
    '''
    import numpy as np
    import math

    if not data:
        return []

    max_channels = len(data[0])

    # нормализуем порог
    thr = None
    if max_jump_nm is not None:
        try:
            thr = float(max_jump_nm)
        except Exception:
            thr = None
    if thr is not None and thr <= 0:
        thr = None  # фильтр отключён

    def _ensure_len(mat, ch: int, n_fbg: int):
        if len(mat[ch]) == 0:
            mat[ch] = [[] for _ in range(n_fbg)]
        else:
            cur = len(mat[ch])
            if n_fbg > cur:
                mat[ch].extend([[] for _ in range(n_fbg - cur)])

    # 1) Собрать все значения в списки values[ch][fbg] = [v1, v2, ...]
    values = [[] for _ in range(max_channels)]
    for meas in data:
        for ch, inner in enumerate(meas):
            if not inner:
                continue
            _ensure_len(values, ch, len(inner))

            for j, value in enumerate(inner):
                try:
                    v = float(value)
                except Exception:
                    continue
                if not math.isfinite(v):
                    continue
                values[ch][j].append(v)

    # 2) Посчитать медианы
    med = [[] for _ in range(max_channels)]
    for ch in range(max_channels):
        if not values[ch]:
            med[ch] = []
            continue

        med[ch] = []
        for j in range(len(values[ch])):
            if values[ch][j]:
                med[ch].append(float(np.median(values[ch][j])))
            else:
                med[ch].append(np.nan)

    # Если фильтрация отключена — вернём просто среднее по всем значениям
    if thr is None:
        out = []
        for ch in range(max_channels):
            if not values[ch]:
                out.append([])
                continue
            out.append([
                (float(np.mean(values[ch][j])) if values[ch][j] else np.nan)
                for j in range(len(values[ch]))
            ])
        return out

    # 3) Отфильтровать относительно медианы и посчитать среднее
    out = []
    for ch in range(max_channels):
        if not values[ch]:
            out.append([])
            continue

        row = []
        for j in range(len(values[ch])):
            m = med[ch][j]
            if not math.isfinite(m) or not values[ch][j]:
                row.append(np.nan)
                continue

            filtered = [v for v in values[ch][j] if abs(v - m) <= thr]
            if filtered:
                row.append(float(np.mean(filtered)))
            else:
                row.append(np.nan)

        out.append(row)

    return out



#%%
# ------------------- Пример использования -------------------

if __name__ == "__main__":
    import matplotlib.pyplot as plt
    it = Interrogator('10.2.15.150','10.2.15.164')
    # it = Interrogator('10.2.60.38','10.2.60.235')
    #%%
    waves=it.get_waves()
   
    spectrum=it.get_single_spectrum(1)
    plt.plot(waves,spectrum)
#%%
    # Прочитать идентификацию и параметры
    
    
    # ver = it.read_version()
    # sn = it.read_sn()
    # print(f"Version: {ver}, SN: {sn}")
    
    
    # ok = it.set_sweep(start_freq_ghz=196250, stop_freq_ghz=191150, step_ghz=2, ad_step_ghz=2)
    # print("Set sweep:", ok)

    # # Порог/усиление: показываем настройку канала 2 и «глушим» прочие завышенным порогом
    # # Внимание: для ручного усиления MSB=1 (0x80xx), для авто — MSB=0 (0x00xx).
    # # Уровень (LL) в авто-режиме прошивкой игнорируется.
    # ch=1
    # it.set_threshold(ch, 2000)
    # it.set_gain(ch, auto=True, manual_level=0)
    # # Рекомендуется отключить ненужные каналы завышенным порогом:
    # # for ch in (1,3,4): it.set_threshold(ch, 60000)
    
    # mod = it.read_module_params()
    # sweep = it.read_sweep_config()  # это также заполнит локальные поля свипа
    # ch_params=it.read_channel_params()
    # print("Module params:", mod)
    # print("Sweep cfg:", sweep)
    # print("Channel params:", ch_params)

    # Настроить sweep (пример: 196250 -> 191150, шаги по умолчанию 2 ГГц)
 
    
    #%%
    # for i in range(1000):
    #     res=it.get_single_FBG_measurement()
    #     if res==None:
    #         print('haha')
    # print(res)
    
    
    for i in range(1000):
        res=it.get_averaged_single_FBG_measurement(0.1)
        if res==None:
            print('hehe')
    print(res)
    
    #%%
    # waves=it.get_waves()
    # time0=time.time()
    # times=[time0]
    # spectra=[]
    # for n in range(1000):
    #     spectrum=it.get_single_spectrum(1)
    #     times.append(time.time())
    #     spectra.append(spectrum)
    # times=np.array(times)
    # times-=time0
    # time_gaps=np.diff(times)
    # print(np.mean(time_gaps),np.std(time_gaps))
    
    # plt.figure()
    # plt.plot(time_gaps)
    # plt.ylabel('Time to acquire a single spectrum, s')
    # plt.xlabel('Index of try')
    
    # plt.figure()
    # for ii,s in enumerate(spectra):
    #     plt.plot(waves, s+ii)
    
    # plt.ylabel('Time to acquire a single spectrum, s')
    # plt.xlabel('Index of try')
    
    #%%
    # ch=1
    # waves=it.get_waves()
    # it.set_gain(ch, auto=False, manual_level=0) 
    
    # spectrum=it.get_single_spectrum(ch)
    # plt.figure()
    # plt.plot(waves,spectrum)
    # plt.xlabel('Wavelength, nm')
    # plt.ylabel('Spectral power, dBm')
#%%
    # Запуск потока частот, чтение одного кадра и быстрый доступ к данным
    it.start_freq_stream()
    # time.sleep(0.2)
    # fr=it.pop_freq_frame()
    # time_stamp,data=it.get_data()
    # ch=1
    # # data=data[ch-1]
    # print(time_stamp,data)
    # it.stop_freq_stream()
    # #%%
    it.stop_freq_stream()
    it.close()
    
   #%%
    # FBGs=it.get_single_FBG_measurement()
    # print(FBGs)
    # waves=it.get_waves()
    # for ch in range(1):
    #     spectrum=it.get_single_spectrum(ch+1)
    #     plt.figure()
    #     plt.plot(waves,spectrum)
    #     plt.xlabel('Wavelength, nm')
    #     plt.ylabel('Spectral power, dBm')
    #     ymin, ymax = plt.ylim()
    #     if FBGs[ch] is not None:
    #         for FBG_wave in FBGs[ch]:
    #             if FBG_wave is not np.nan:
    #                 plt.axvline(FBG_wave,  color='red')
    #                 # plt.text(FBG_wave-3, (ymax+ymin)/2, f'{FBG_wave:.4f}' )
    #     plt.title('Channel {}'.format(ch))

   
def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        # Пытаемся "соединиться" с внутренней сетью, чтобы узнать свой рабочий IP
        s.connect(('10.255.255.255', 1))
        IP = s.getsockname()[0]
    except Exception:
        IP = '127.0.0.1'
    finally:
        s.close()
    return IP

    
