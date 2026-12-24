#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Мультипоточная панель обработки аудио: N независимых FFmpeg-пайплайнов → Icecast.

Панель является control plane: хранит реестр станций (streams.json), управляет
жизненным циклом отдельных процессов FFmpeg, ведёт логи и предоставляет UI.
Падение одной станции не останавливает остальные.

Запуск:
    python app.py            # http://127.0.0.1:8770
    HOST=0.0.0.0 PORT=8770 python app.py
"""

import copy
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import deque

from flask import Flask, Response, jsonify, redirect, request, send_file, session, stream_with_context
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LEGACY_CONFIG_PATH = os.environ.get("LEGACY_CONFIG_PATH") or os.path.join(BASE_DIR, "config.json")
STREAMS_PATH = os.environ.get("STREAMS_PATH") or os.path.join(BASE_DIR, "streams.json")
INDEX_PATH = os.path.join(BASE_DIR, "static", "index.html")
# Учётные записи и секрет сессий — рядом с реестром станций (том panel-data
# в контейнерном варианте), чтобы переживать обновления образов.
AUTH_PATH = os.environ.get("AUTH_PATH") or os.path.join(os.path.dirname(STREAMS_PATH) or BASE_DIR, "auth.json")

# Этап 2: воркеры Liquidsoap в Docker-контейнерах. Рантайм-скрипты станций
# лежат в WORKER_RUNTIME_DIR — путь должен быть виден демону Docker
# (в compose это хостовый том, на dev-хосте Windows — обычная папка проекта).
RUNTIME_DIR = os.environ.get("WORKER_RUNTIME_DIR") or os.path.join(BASE_DIR, "runtime")
# Панель в контейнере видит рантайм-каталог по своему пути (например,
# /data/runtime), а демон Docker резолвит bind source на хосте. Если пути не
# совпадают, задают WORKER_BIND_ROOT — хостовый путь того же каталога
# (на Linux-хосте с монтированием /data:/data совпадает сам, env не нужен;
# на Docker Desktop Windows — Windows-путь тома, напр. D:\...\data\runtime).
WORKER_BIND_ROOT = os.environ.get("WORKER_BIND_ROOT", "")
WORKER_IMAGE = os.environ.get("WORKER_IMAGE", "audio-worker:2.4.2")

# Панель запущена внутри контейнера (Docker откладывает /.dockerenv, некоторые
# рантаймы — /run/.containerenv).
_PANEL_INSIDE_CONTAINER = os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv")

# Режим «панель в контейнере» (полная контейнеризация): воркеры создаются
# в общей docker-сети WORKER_NETWORK (telnet панели — по имени контейнера,
# порты на хост не публикуются), а рантайм-скрипты читают с общего named
# volume WORKER_VOLUME, смонтированного панели в /data (воркеру — read-only).
# На хостовом запуске (run.bat / python app.py) — прежняя схема: bind-mount
# скрипта и telnet-порт на 127.0.0.1.
WORKER_NETWORK = os.environ.get("WORKER_NETWORK", "audiopanel_net")
WORKER_VOLUME = os.environ.get("WORKER_VOLUME", "panel-data")

# Контейнер-анализатор (Media-stream-analyzer v2) — запускается по кнопке
# «Анализ уровня и громкости» и смотрит выходной поток станции. Образ —
# производный от локальной сборки анализатора, см. analyzer/Dockerfile.
ANALYZER_IMAGE = os.environ.get("ANALYZER_IMAGE", "audio-analyzer:2.0-panel")
ANALYZER_PORT = 8765
# На каком адресе хоста публикуется порт запущенного анализатора. По умолчанию
# все интерфейсы — UI анализатора тогда открывается с любого ПК в сети, как и
# сама панель (порт открыт только пока работает контейнер, номер случайный).
# Доступ только с локального ПК: ANALYZER_BIND=127.0.0.1.
ANALYZER_BIND = os.environ.get("ANALYZER_BIND", "0.0.0.0")

import importlib.util as _ilu

_liq_spec = _ilu.spec_from_file_location("panel_liq", os.path.join(BASE_DIR, "liq.py"))
liq = _ilu.module_from_spec(_liq_spec)
_liq_spec.loader.exec_module(liq)

_relay_spec = _ilu.spec_from_file_location(
    "panel_metadata_relay", os.path.join(BASE_DIR, "metadata_relay.py"))
metadata_relay = _ilu.module_from_spec(_relay_spec)
_relay_spec.loader.exec_module(metadata_relay)

_metrics_spec = _ilu.spec_from_file_location(
    "panel_metrics", os.path.join(BASE_DIR, "metrics.py"))
metrics = _ilu.module_from_spec(_metrics_spec)
_metrics_spec.loader.exec_module(metrics)

# --------------------------------------------------------------------------
# Шаблон станции. Движок запуска не привязан к этой модели: на этапе 2
# с тем же реестром станций сможет работать Liquidsoap-воркер.
# --------------------------------------------------------------------------

DEFAULT_STREAM_CONFIG = {
    "id": "station-1",
    "name": "Станция 1",
    "enabled": True,
    "bypass": False,        # True = обход всей обработки (decode -> encode без фильтров)
    # Единственный движок — Liquidsoap (Docker-воркер). Поле оставлено в модели
    # для совместимости со статусом/карточками; нормализация всегда ставит
    # "liquidsoap" (миграция станций со старым engine=ffmpeg).
    "engine": "liquidsoap",
    "source": {
        "mode": "pull",     # pull — тянем поток по URL; push — мы маунтпоинт
                            # (как Icecast): внешний клиент шлёт поток к нам
        "url": "http://127.0.0.1:8000/input",
        "reconnect": True,
        "reconnect_delay_max": 5,
        # push-режим (input.harbor воркера): внешний source-клиент подключается
        # сюда, как к Icecast (SOURCE/PUT). Порт публикуется на хосте.
        "push": {
            "port": 9501,
            "mount": "/live",
            "user": "source",
            "password": "hackme",
            # 0 — авто (порт приёма + 1000): HTTP-раздатчик копии входа
            # для подслушки «Вход» в push-режиме
            "monitor_port": 0,
        },
    },
    "fallback": {
        "enabled": False,   # резерв при обрыве входа: эфир не падает
        "mode": "silence",  # silence (тишина) | tone (тихий тон) | url (резервный поток/файл)
        "url": "",          # для mode=url: резервный поток или файл (http/путь в контейнере)
    },
    "equalizer": {
        "enabled": False,
        # усиление полос в dB, частоты — EQ_FREQS ниже
        "gains": [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    },
    "gain": {
        "enabled": False,   # общее усиление после EQ, до компрессора (дБ)
        "db": 0.0,
    },
    "compressor": {
        "enabled": True,
        "threshold": -20,   # dB
        "ratio": 4,
        "attack": 5,        # ms
        "release": 120,     # ms
        "makeup": 6,        # dB
    },
    "loudnorm": {
        "enabled": True,
        "i": -14,           # LUFS
        "tp": -1.5,         # dBTP
        "lra": 11,
    },
    "limiter": {
        "enabled": True,
        "ceiling_db": -1.0, # dBTP
        "attack": 5,        # ms
        "release": 50,      # ms
    },
    # Выходы станции: каждый — кодирование + точка подключения Icecast.
    # Старые одиночные поля encoder/icecast мигрируют в outputs[0]
    # (см. _normalize_station). Модель выхода:
    #   id, name (необяз.; пусто = имя станции), enabled,
    #   encoder: {codec: aac|mp3, bitrate, sample_rate, channels},
    #   icecast: {host, port, mount, user, password}
    "outputs": [
        {
            "id": "out-1",
            "name": "",
            "enabled": True,
            "encoder": {
                "codec": "aac",     # aac (FDK-AAC) | mp3 (lame)
                "bitrate": 128,     # kbps
                "sample_rate": 44100,
                "channels": 2,
            },
            "icecast": {
                "host": "127.0.0.1",
                "port": 8000,
                "mount": "/station-1",
                "user": "source",
                "password": "hackme",
            },
        },
    ],
    # Какой выход слушаем/анализируем (подслушка B, анализатор):
    # "" = автоматически самый высокий битрейт среди включённых.
    "monitor_output": "",
    "autorestart": {
        "enabled": True,
        "delay": 5,         # сек
    },
    # Запускать станцию автоматически при старте панели (рестарт хоста/Docker)
    "autostart": {
        "enabled": False,
    },
}

DEFAULT_SETTINGS = {
    "ffmpeg_path": "",      # пусто = искать ffmpeg в PATH; общий для всех станций
}

STATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

app = Flask(__name__, static_folder=os.path.join(BASE_DIR, "static"), static_url_path="/static")
# Стартовый ключ сессии — до первого чтения auth.json (секрет из тома
# подхватывается в _ensure_session_secret). Без ключа на старте Flask отдаёт
# NullSession и любая работа с сессией падает.
app.secret_key = secrets.token_hex(32)

# ------------------------------------------------------------- auth ---

_auth_lock = threading.RLock()

# Стартовые учётные записи (admin — полный доступ, user — только просмотр).
# Пароли хранятся только хэшами; пока хоть у одного пользователя пароль
# совпадает со стартовым, UI показывает баннер «смените пароли». Свои пароли
# до первого запуска можно задать env ADMIN_PASSWORD / USER_PASSWORD —
# берутся только при создании auth.json.


def _env_or_default_password(env_name, default):
    return os.environ.get(env_name) or default


def _fresh_auth_doc():
    return {
        "secret": secrets.token_hex(32),
        "default_passwords": True,
        "users": {
            username: {
                "password_hash": generate_password_hash(
                    _env_or_default_password(env, password)),
                "role": role,
            }
            # Стартовые пароли — минимум 6 символов: их же проверяет
            # ограничение длины при смене, чтобы можно было вернуть дефолт.
            for username, password, env, role in (
                ("admin", "admin123", "ADMIN_PASSWORD", "admin"),
                ("user", "user123", "USER_PASSWORD", "viewer"),
            )
        },
    }


def _load_auth():
    """auth.json: пользователи, роли и секрет сессий. Создаётся при первом старте."""
    with _auth_lock:
        if os.path.exists(AUTH_PATH):
            try:
                doc = _read_json(AUTH_PATH)
                if isinstance(doc, dict) and isinstance(doc.get("users"), dict):
                    doc.setdefault("secret", secrets.token_hex(32))
                    doc.setdefault("default_passwords", False)
                    return doc
            except (OSError, ValueError):
                pass
            # Повреждённый auth.json не роняем панель: пересоздаём.
        doc = _fresh_auth_doc()
        try:
            _write_json_atomic(AUTH_PATH, doc)
        except OSError:
            # Файл недоступен — работаем в памяти (сессии до первого рестарта).
            pass
        return doc


def _save_auth(doc):
    with _auth_lock:
        _write_json_atomic(AUTH_PATH, doc)


def current_username():
    return session.get("username")


def current_role():
    return session.get("role")


_secret_loaded = False


def _ensure_session_secret():
    """Секрет сессии из тома panel-data: сессии переживают рестарт панели.

    Вызывается из before_request — ДО открытия сессии Flask (иначе в контекст
    запроса попадёт NullSession, который нельзя ни записать, ни прочитать)."""
    global _secret_loaded
    if _secret_loaded:
        return
    secret = _load_auth().get("secret")
    if secret:
        app.secret_key = secret
    _secret_loaded = True

# Частоты полос графического эквалайзера (Гц)
EQ_FREQS = [31, 62, 125, 250, 500, 1000, 2000, 4000, 8000, 16000]

# ------------------------------------------------------------- stream store ---

_streams_lock = threading.RLock()


def _deep_merge(base, override):
    """Рекурсивно накатывает override на base (только существующие ключи)."""
    for key, value in override.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            _deep_merge(base[key], value)
        elif key in base:
            base[key] = value
    return base


def _default_station(station_id="station-1", name="Станция 1"):
    station = copy.deepcopy(DEFAULT_STREAM_CONFIG)
    station["id"] = station_id
    station["name"] = name
    station["outputs"][0]["icecast"]["mount"] = "/" + station_id
    return station


def _default_streams_doc():
    # Чистый реестр: ни одного потока — первую станцию создаёт оператор
    # кнопкой «+ Поток». Авто-заглушка не нужна: воскресала бы при каждой
    # загрузке реестра, даже после удаления последней станции.
    return {
        "settings": copy.deepcopy(DEFAULT_SETTINGS),
        "streams": [],
    }


def _write_json_atomic(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return data if isinstance(data, dict) else {}


OUTPUT_CODECS = ("aac", "mp3")
OUTPUT_SAMPLE_RATES = (22050, 24000, 32000, 44100, 48000)


def _normalize_output(raw, index, station_id):
    """Приводит один выход станции к полной валидной модели."""
    raw = raw if isinstance(raw, dict) else {}
    out_id = str(raw.get("id") or "out-{}".format(index + 1)).strip()
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$", out_id):
        out_id = "out-{}".format(index + 1)

    enc = raw.get("encoder") if isinstance(raw.get("encoder"), dict) else {}
    codec = str(enc.get("codec") or "aac").strip().lower()
    if codec not in OUTPUT_CODECS:
        codec = "aac"
    max_br = 320
    min_br = 32 if codec == "mp3" else 16
    bitrate = int(max(min_br, min(max_br, int(enc.get("bitrate", 128) or 128))))
    try:
        sample_rate = int(enc.get("sample_rate", 44100))
    except (TypeError, ValueError):
        sample_rate = 44100
    if sample_rate not in OUTPUT_SAMPLE_RATES:
        sample_rate = 44100
    channels = 1 if int(enc.get("channels", 2) or 2) == 1 else 2

    ice = raw.get("icecast") if isinstance(raw.get("icecast"), dict) else {}
    mount = str(ice.get("mount") or ("/" + station_id)).strip()
    try:
        port = int(ice.get("port", 8000))
    except (TypeError, ValueError):
        port = 8000
    port = max(1, min(65535, port))

    return {
        "id": out_id,
        "name": str(raw.get("name") or "").strip(),
        "enabled": bool(raw.get("enabled", True)),
        "encoder": {
            "codec": codec,
            "bitrate": bitrate,
            "sample_rate": sample_rate,
            "channels": channels,
        },
        "icecast": {
            "host": str(ice.get("host") or "127.0.0.1").strip(),
            "port": port,
            "mount": "/" + mount.lstrip("/"),
            "user": str(ice.get("user") or "source").strip() or "source",
            "password": str(ice.get("password") or ""),
        },
    }


def get_outputs(station):
    """Список выходов станции (всегда непустой у нормализованной станции)."""
    outputs = station.get("outputs")
    return outputs if isinstance(outputs, list) else []


def enabled_outputs(station):
    return [o for o in get_outputs(station) if o.get("enabled")]


def monitor_output(station):
    """Выход для подслушки B/анализатора.

    station["monitor_output"] задаёт id явно; пусто/нет такого id —
    самый высокий битрейт среди включённых выходов (качественнее = информативнее)."""
    outputs = enabled_outputs(station)
    if not outputs:
        return None
    wanted = str(station.get("monitor_output") or "").strip()
    if wanted:
        for out in outputs:
            if out["id"] == wanted:
                return out
    return max(outputs, key=lambda o: int((o.get("encoder") or {}).get("bitrate", 0)))


def _normalize_station(raw, fallback_id=None, fallback_name=None):
    """Восстанавливает полную модель станции и бережно чинит повреждённые поля."""
    raw = raw if isinstance(raw, dict) else {}
    station = _default_station()
    _deep_merge(station, {k: v for k, v in raw.items()
                          if k not in ("icecast", "encoder")})

    station_id = str(station.get("id") or fallback_id or "station-1").strip()
    if not STATION_ID_RE.match(station_id):
        station_id = fallback_id or "station-1"
    station["id"] = station_id
    station["name"] = str(station.get("name") or fallback_name or station_id).strip() or station_id
    station["enabled"] = bool(station.get("enabled", True))

    # Миграция: станции со старым engine=ffmpeg переводятся на Liquidsoap —
    # FFmpeg-движок (процесс на хосте) удалён, единственный тракт — воркер.
    station["engine"] = "liquidsoap"

    # Источник: режим pull (тянем по URL) или push (мы — маунтпоинт,
    # внешний клиент шлёт поток к нам, как к Icecast).
    src = station.get("source") if isinstance(station.get("source"), dict) else {}
    mode = str(src.get("mode") or "pull").strip().lower()
    if mode not in ("pull", "push"):
        mode = "pull"
    push = src.get("push") if isinstance(src.get("push"), dict) else {}
    try:
        push_port = int(push.get("port", 9501))
    except (TypeError, ValueError):
        push_port = 9501
    push_mount = "/" + str(push.get("mount") or "/live").strip().lstrip("/")
    push_port = max(1, min(65535, push_port))
    try:
        monitor_port = int(push.get("monitor_port") or (push_port + 1000))
    except (TypeError, ValueError):
        monitor_port = push_port + 1000
    station["source"] = {
        "mode": mode,
        "url": str(src.get("url") or "").strip(),
        "reconnect": bool(src.get("reconnect", True)),
        "reconnect_delay_max": max(1, min(300, int(src.get("reconnect_delay_max", 5) or 5))),
        "push": {
            "port": push_port,
            "mount": push_mount,
            "user": str(push.get("user") or "source").strip() or "source",
            "password": str(push.get("password") or ""),
            # встроенный HTTP-раздатчик копии входа (подслушка «Вход»)
            "monitor_port": max(1, min(65535, monitor_port)),
        },
    }

    gain = station.get("gain") if isinstance(station.get("gain"), dict) else {}
    station["gain"] = {
        "enabled": bool(gain.get("enabled", False)),
        "db": max(-24.0, min(24.0, float(gain.get("db", 0.0) or 0.0))),
    }

    autostart = station.get("autostart") if isinstance(station.get("autostart"), dict) else {}
    station["autostart"] = {"enabled": bool(autostart.get("enabled", False))}

    # Выходы: миграция одиночных encoder/icecast старой модели в outputs[0].
    raw_outputs = raw.get("outputs")
    if not isinstance(raw_outputs, list) or not raw_outputs:
        legacy = {}
        if isinstance(raw.get("icecast"), dict) or isinstance(raw.get("encoder"), dict):
            legacy = {"icecast": raw.get("icecast"), "encoder": raw.get("encoder")}
        raw_outputs = [legacy]
    outputs = [_normalize_output(o, i, station_id) for i, o in enumerate(raw_outputs)]
    # id выходов уникальны внутри станции
    seen_ids = set()
    for i, out in enumerate(outputs):
        oid = out["id"]
        n = 2
        while oid in seen_ids:
            oid = "{}-{}".format(out["id"], n)
            n += 1
        out["id"] = oid
        seen_ids.add(oid)
    station["outputs"] = outputs
    # monitor_output, указывающий на несуществующий/выключенный выход, сбрасываем
    # в авто (самый высокий битрейт) — см. monitor_output().
    wanted_monitor = str(station.get("monitor_output") or "").strip()
    if wanted_monitor and all(o["id"] != wanted_monitor for o in outputs):
        station["monitor_output"] = ""

    gains = station["equalizer"].get("gains")
    if not isinstance(gains, list):
        gains = []
    gains = [float(g) for g in gains[:len(EQ_FREQS)]]
    gains += [0.0] * (len(EQ_FREQS) - len(gains))
    station["equalizer"]["gains"] = [max(-12.0, min(12.0, g)) for g in gains]

    fb = station.get("fallback") if isinstance(station.get("fallback"), dict) else {}
    mode = str(fb.get("mode") or "silence").strip().lower()
    if mode not in ("silence", "tone", "url"):
        mode = "silence"
    url = str(fb.get("url") or "").strip()
    station["fallback"] = {
        "enabled": bool(fb.get("enabled", False)),
        "mode": mode,
        "url": url,
    }
    if station["fallback"]["enabled"] and mode == "url" and not url:
        # резервный поток без адреса — режим бессмысленен: тишина
        station["fallback"]["mode"] = "silence"
    return station


def _normalize_streams_doc(raw):
    doc = _default_streams_doc()
    if isinstance(raw, dict):
        settings = raw.get("settings")
        if isinstance(settings, dict):
            _deep_merge(doc["settings"], settings)

        streams = raw.get("streams")
        if isinstance(streams, list):
            doc["streams"] = []
            for i, item in enumerate(streams):
                fallback_id = "station-{}".format(i + 1)
                doc["streams"].append(
                    _normalize_station(item, fallback_id=fallback_id, fallback_name="Станция {}".format(i + 1))
                )

    # Загрузка должна быть отказоустойчивой: поврежденный реестр чиним, а не падаем.
    used_ids = set()
    used_targets = set()  # (host, port, mount) — точки выхода уникальны глобально
    for station in doc["streams"]:
        sid = station["id"]
        n = 2
        while sid in used_ids:
            sid = "{}-{}".format(station["id"], n)
            n += 1
        station["id"] = sid
        used_ids.add(sid)

        for out in get_outputs(station):
            ice = out["icecast"]
            target = (ice["host"].lower(), ice["port"], ice["mount"])
            n = 2
            while target in used_targets:
                mount = "{}-{}".format(ice["mount"], n)
                n += 1
                target = (ice["host"].lower(), ice["port"], mount)
            ice["mount"] = target[2]
            used_targets.add(target)

    return doc


def _load_streams_unlocked():
    if os.path.exists(STREAMS_PATH):
        try:
            return _normalize_streams_doc(_read_json(STREAMS_PATH))
        except (OSError, ValueError):
            pass

    # Однократная миграция одиночного config.json в station-1.
    doc = _default_streams_doc()
    if os.path.exists(LEGACY_CONFIG_PATH):
        try:
            legacy = _read_json(LEGACY_CONFIG_PATH)
            doc["settings"]["ffmpeg_path"] = str(legacy.get("ffmpeg_path") or "")
            legacy_station = {k: v for k, v in legacy.items() if k != "ffmpeg_path"}
            doc["streams"] = [_normalize_station(legacy_station, fallback_id="station-1", fallback_name="Станция 1")]
        except (OSError, ValueError):
            pass

    try:
        _write_json_atomic(STREAMS_PATH, doc)
    except OSError:
        # Панель всё равно может работать в памяти, даже если файл недоступен.
        pass
    return doc


def _save_streams_unlocked(doc):
    normalized = _normalize_streams_doc(doc)
    _write_json_atomic(STREAMS_PATH, normalized)
    return normalized


def _validate_station_identity(station, current_id=None):
    sid = station["id"]
    if not STATION_ID_RE.match(sid):
        raise ValueError("id станции может содержать латиницу, цифры, '-' и '_'")

    doc = _load_streams_unlocked()
    src = station.get("source") or {}
    if src.get("mode") == "push":
        push = src.get("push") or {}
        used = {int(push.get("port", 0)),
                int(push.get("monitor_port") or (int(push.get("port", 0)) + 1000))}
        for other in doc["streams"]:
            if current_id is not None and other["id"] == current_id:
                continue
            other_src = other.get("source") or {}
            if other_src.get("mode") != "push":
                continue
            other_push = other_src.get("push") or {}
            other_port = int(other_push.get("port", 0))
            other_used = {other_port, int(other_push.get("monitor_port") or (other_port + 1000))}
            clash = used & other_used
            if clash:
                raise ValueError(
                    "push-порт/порт монитора {} уже используется станцией «{}»".format(
                        sorted(clash)[0], other.get("name") or other["id"]))
    own_targets = set()
    for out in get_outputs(station):
        ice = out["icecast"]
        target = (ice["host"].lower(), ice["port"], ice["mount"])
        if target in own_targets:
            raise ValueError("два выхода станции смотрят на одну точку Icecast "
                             "({}:{}{})".format(ice["host"], ice["port"], ice["mount"]))
        own_targets.add(target)
    for other in doc["streams"]:
        if current_id is not None and other["id"] == current_id:
            continue
        if other["id"] == sid:
            raise ValueError("станция с таким id уже существует")
        for other_out in get_outputs(other):
            oi = other_out["icecast"]
            target = (oi["host"].lower(), oi["port"], oi["mount"])
            if target in own_targets:
                raise ValueError("точка Icecast {}:{}{} уже используется станцией "
                                 "«{}»".format(oi["host"], oi["port"], oi["mount"],
                                               other.get("name") or other["id"]))


def load_streams():
    with _streams_lock:
        return _load_streams_unlocked()


def save_streams(doc):
    with _streams_lock:
        return _save_streams_unlocked(doc)


def list_stations():
    return load_streams()["streams"]


def get_station(station_id):
    for station in list_stations():
        if station["id"] == station_id:
            return station
    return None


def first_station_id():
    stations = list_stations()
    return stations[0]["id"] if stations else None


def create_station(raw):
    if not isinstance(raw, dict):
        raise ValueError("некорректная станция")
    with _streams_lock:
        doc = _load_streams_unlocked()
        if not str(raw.get("id") or "").strip():
            n = len(doc["streams"]) + 1
            candidate = "station-{}".format(n)
            ids = {s["id"] for s in doc["streams"]}
            while candidate in ids:
                n += 1
                candidate = "station-{}".format(n)
            raw = dict(raw)
            raw["id"] = candidate
        station = _normalize_station(raw, fallback_name=raw.get("name") or raw.get("id"))
        # У новой станции без явного mount у первого выхода — mount по id станции.
        raw_outputs = raw.get("outputs") if isinstance(raw.get("outputs"), list) else []
        raw_icecast = raw.get("icecast") if isinstance(raw.get("icecast"), dict) else {}
        first_raw_ice = (raw_outputs[0].get("icecast") if raw_outputs
                         and isinstance(raw_outputs[0], dict) else raw_icecast)
        if not isinstance(first_raw_ice, dict) or "mount" not in first_raw_ice:
            station["outputs"][0]["icecast"]["mount"] = "/" + station["id"]
        _validate_station_identity(station)
        doc["streams"].append(station)
        _save_streams_unlocked(doc)
        return copy.deepcopy(station)


def update_station(station_id, raw):
    if not isinstance(raw, dict):
        raise ValueError("некорректная станция")
    with _streams_lock:
        doc = _load_streams_unlocked()
        for i, station in enumerate(doc["streams"]):
            if station["id"] != station_id:
                continue
            merged = copy.deepcopy(station)
            _deep_merge(merged, {k: v for k, v in raw.items() if k != "id"})
            merged = _normalize_station(merged, fallback_id=station_id, fallback_name=station["name"])
            merged["id"] = station_id
            _validate_station_identity(merged, current_id=station_id)
            doc["streams"][i] = merged
            _save_streams_unlocked(doc)
            return copy.deepcopy(merged)
    raise KeyError(station_id)


def delete_station(station_id):
    with _streams_lock:
        doc = _load_streams_unlocked()
        original = len(doc["streams"])
        # Последнюю станцию тоже можно удалить: пустой реестр — нормальное
        # состояние (дашборд предложит добавить поток кнопкой «+ Поток»).
        doc["streams"] = [s for s in doc["streams"] if s["id"] != station_id]
        if len(doc["streams"]) == original:
            raise KeyError(station_id)
        _save_streams_unlocked(doc)


def update_settings(raw):
    if not isinstance(raw, dict):
        raise ValueError("некорректные настройки")
    with _streams_lock:
        doc = _load_streams_unlocked()
        _deep_merge(doc["settings"], {k: v for k, v in raw.items() if k in doc["settings"]})
        _save_streams_unlocked(doc)
        return copy.deepcopy(doc["settings"])


def load_config():
    """Плоский конфиг первой станции — обратная совместимость старого UI/API."""
    with _streams_lock:
        doc = _load_streams_unlocked()
        if not doc["streams"]:
            return None
        cfg = copy.deepcopy(doc["streams"][0])
        cfg["ffmpeg_path"] = doc["settings"].get("ffmpeg_path", "")
        return cfg


def save_config(cfg):
    """Сохраняет плоский старый конфиг в первую станцию и общие настройки."""
    if not isinstance(cfg, dict):
        raise ValueError("некорректный конфиг")
    with _streams_lock:
        doc = _load_streams_unlocked()
        if not doc["streams"]:
            doc["streams"].append(_default_station())
        station_update = {k: v for k, v in cfg.items() if k != "ffmpeg_path"}
        merged = copy.deepcopy(doc["streams"][0])
        _deep_merge(merged, station_update)
        doc["streams"][0] = _normalize_station(merged, fallback_id=doc["streams"][0]["id"], fallback_name=doc["streams"][0]["name"])
        # Ключ ffmpeg_path перезаписываем только если клиент его явно прислал:
        # новый UI работает через /api/settings и не включает путь в плоский
        # конфиг — без этой проверки любой старт/сохранение затирали бы его.
        if "ffmpeg_path" in cfg:
            doc["settings"]["ffmpeg_path"] = str(cfg.get("ffmpeg_path") or "")
        _save_streams_unlocked(doc)
        return load_config()


_ICECAST_URL_RE = re.compile(r"(icecast://[^:/\s]+):[^@\s]+@")


def _mask_line(line):
    """Маскирует пароль в URL icecast://user:pass@host, которые печатает сам FFmpeg."""
    return _ICECAST_URL_RE.sub(r"\1:***@", line)


def station_runtime_config(station, settings=None):
    """Склеивает станцию с общими настройками в плоский конфиг FFmpeg."""
    cfg = copy.deepcopy(station)
    cfg["ffmpeg_path"] = (settings or {}).get("ffmpeg_path", "")
    return cfg


def find_ffmpeg(cfg):
    """Возвращает (путь | None, версия | None)."""
    binary = (cfg.get("ffmpeg_path") or "").strip() or "ffmpeg"
    resolved = binary if os.path.sep in binary else shutil.which(binary)
    if not resolved or not os.path.exists(resolved):
        return None, None
    try:
        proc = subprocess.run(
            [resolved, "-version"], capture_output=True, text=True, timeout=10,
        )
        first = (proc.stdout or "").splitlines()[0] if proc.stdout else ""
        return resolved, first.strip() or None
    except (OSError, subprocess.SubprocessError):
        return resolved, None


def _fmt_telnet_float(value):
    """Float в виде, который однозначно парсится как float на стороне Liquidsoap."""
    text = "{:.6f}".format(float(value)).rstrip("0").rstrip(".")
    return text if "." in text else text + ".0"


def _telnet_session(host, port, commands, timeout=4.0):
    """Несколько команд в одном telnet-подключении к серверу Liquidsoap.

    Ответы сервера заканчиваются строкой END; служебные IAC-последовательности
    telnet вырезаются. Возвращает список текстов ответов (по одному на команду)."""
    import socket
    sock = socket.create_connection((host, int(port)), timeout=timeout)
    outputs = []
    try:
        sock.settimeout(0.5)
        try:
            sock.recv(65536)  # баннер/промпт, если сервер его шлёт
        except socket.timeout:
            pass
        sock.settimeout(timeout)
        for command in commands:
            sock.sendall(command.encode("utf-8") + b"\r\n")
            buf = b""
            while b"END" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
            outputs.append(re.sub(rb"\xff...", b"", buf).decode("utf-8", "replace"))
        # прощаемся корректно — иначе воркер пишет в лог
        # «Client disconnected without saying goodbye» на каждый опрос
        try:
            sock.sendall(b"quit\r\n")
        except OSError:
            pass
    finally:
        sock.close()
    return outputs


def _telnet_command(host, port, command, timeout=4.0):
    """Одна команда сервера управления Liquidsoap (telnet-протокол)."""
    return _telnet_session(host, port, [command], timeout=timeout)[0]


LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1", "0.0.0.0")


def containerize_loopback(cfg):
    """Переписывает loopback-адреса конфига воркера на host.docker.internal.

    Воркер живёт в контейнере: 127.0.0.1/localhost внутри контейнера — это
    сам контейнер, а не хост панели. Чтобы Icecast и источники, работающие
    на той же машине, оставались достижимыми, в сгенерированный скрипт
    подставляем host.docker.internal (контейнер создаётся с extra_hosts
    host-gateway). Реестр станций не меняется — возвращается глубокая копия;
    правятся icecast.host и hostname source.url.
    """
    cfg = copy.deepcopy(cfg)
    for out in cfg.get("outputs") or []:
        if not isinstance(out, dict):
            continue
        ice = out.get("icecast")
        if isinstance(ice, dict) and str(ice.get("host", "")).lower() in LOOPBACK_HOSTS:
            ice["host"] = "host.docker.internal"
    source = cfg.get("source")
    if source and source.get("mode") != "push" and source.get("url"):
        source["url"] = _loopback_url_to_host_gateway(source["url"])
    fb = cfg.get("fallback")
    if isinstance(fb, dict) and fb.get("url"):
        fb["url"] = _loopback_url_to_host_gateway(fb["url"])
    return cfg


def _loopback_url_to_host_gateway(url):
    """loopback-хост в URL → host.docker.internal (userinfo/порт сохраняются)."""
    parts = urllib.parse.urlsplit(url)
    if (parts.hostname or "").lower() not in LOOPBACK_HOSTS:
        return url
    userinfo = ""
    if parts.username:
        userinfo = parts.username
        if parts.password:
            userinfo += ":" + parts.password
        userinfo += "@"
    netloc = userinfo + "host.docker.internal"
    if parts.port:
        netloc += ":{}".format(parts.port)
    return urllib.parse.urlunsplit(
        (parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _push_harbor_port(cfg):
    """Внешний порт harbor, если станция в push-режиме (иначе None)."""
    src = cfg.get("source") or {}
    if src.get("mode") != "push":
        return None
    try:
        port = int((src.get("push") or {}).get("port", 0))
    except (TypeError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def _push_monitor_port(cfg):
    """Порт HTTP-монитора входа (output.harbor воркера) в push-режиме."""
    src = cfg.get("source") or {}
    if src.get("mode") != "push":
        return None
    push = src.get("push") or {}
    try:
        port = int(push.get("monitor_port") or 0)
    except (TypeError, ValueError):
        port = 0
    if not port:
        base = _push_harbor_port(cfg) or 9501
        port = base + 1000
    return port if 1 <= port <= 65535 else None


class DockerWorkerManager:
    """Менеджер станции: один Docker-контейнер с Liquidsoap-воркером на станцию.

    Контракт: start/stop/restart/status/logs (+ dispose для остановки фоновых
    потоков). StreamTitle источника Liquidsoap сквозь себя не пропускает
    (input.http на базе ffmpeg не читает in-stream ICY-блоки), поэтому
    метаданные доставляет панельный релей metadata_relay.MetadataRelay
    через telnet-команду воркера «panel.set_title».
    """

    def __init__(self, station_id):
        self.station_id = station_id
        safe = re.sub(r"[^A-Za-z0-9_.-]", "-", station_id)
        self.container_name = "audio-worker-{}".format(safe)
        self.lock = threading.Lock()
        self.container = None
        self.manual_stop = True
        self.started_at = None
        self.restarts = 0
        self.last_exit = None
        self.logs = deque(maxlen=3000)
        self.next_log_id = 1
        self._run_cfg = None
        self._client = None
        self._relay = None
        # Постоянная telnet-сессия опроса флага подключения выхода: без неё
        # каждый опрос статуса (2 с) порождал пару «New client / disconnected»
        # в логе воркера и вымывал из него полезные строки.
        self._ice_sess = None  # (host, port, socket)
        self._ice_cmd_lock = threading.Lock()  # сериализация telnet-обмена
        threading.Thread(target=self._watchdog, daemon=True).start()

    # ------------------------------------------------------------- logging

    def log(self, text):
        with self.lock:
            self.logs.append({
                "id": self.next_log_id,
                "ts": time.strftime("%H:%M:%S"),
                "line": text,
            })
            self.next_log_id += 1

    def logs_since(self, since):
        with self.lock:
            items = [entry for entry in self.logs if entry["id"] > since]
            return items, self.next_log_id - 1

    # ------------------------------------------------------------ docker

    def _docker_client(self):
        if self._client is None:
            import docker
            self._client = docker.from_env()
        return self._client

    def _script_path(self):
        runtime_dir = os.path.join(RUNTIME_DIR, re.sub(r"[^A-Za-z0-9_.-]", "-", self.station_id))
        os.makedirs(runtime_dir, exist_ok=True)
        return os.path.join(runtime_dir, "station.liq")

    @staticmethod
    def _bind_source(script_path):
        """Путь bind source, видимый демону Docker (хостовый).

        См. WORKER_BIND_ROOT: без него возвращается путь как есть."""
        if WORKER_BIND_ROOT:
            rel = os.path.relpath(script_path, RUNTIME_DIR)
            return os.path.join(WORKER_BIND_ROOT, rel)
        return script_path

    @staticmethod
    def _is_running(container):
        try:
            container.reload()
            return container.status == "running"
        except Exception:
            return False

    def _find_container(self, client):
        for container in client.containers.list(all=True, filters={"name": self.container_name}):
            if container.name == self.container_name:
                return container
        return None

    def _ensure_network(self, client):
        """Общая сеть панели и воркеров (режим «панель в контейнере»)."""
        if client.networks.list(names=[WORKER_NETWORK]):
            return
        client.networks.create(WORKER_NETWORK, driver="bridge")
        self.log("[panel] создана docker-сеть {}".format(WORKER_NETWORK))

    # ------------------------------------------------------------ control

    def start(self, cfg):
        with self.lock:
            if self.container is not None and self._is_running(self.container):
                return False, "воркер уже запущен"
        # loopback-адреса (Icecast/источник на этой же машине) недостижимы
        # из контейнера — переписываем на host.docker.internal (только в
        # скрипте; реестр хранит адреса как задал пользователь)
        script = liq.generate_liq_script(containerize_loopback(cfg))
        script_path = self._script_path()
        with open(script_path, "w", encoding="utf-8") as fh:
            fh.write(script)

        try:
            client = self._docker_client()
        except ImportError:
            return False, "docker SDK не установлен (pip install docker)"
        except Exception as exc:
            return False, "демон Docker недоступен: {}".format(exc)

        try:
            existing = self._find_container(client)
            if existing is not None:
                try:
                    existing.remove(force=True)
                except Exception:
                    pass
            import docker
            push_port = _push_harbor_port(cfg)
            publish_ports = {}
            if push_port:
                # Push-станция принимает поток снаружи: порт harbor воркера
                # публикуем на хосте (внешний клиент коннектится к хосту).
                publish_ports["{}/tcp".format(push_port)] = ("0.0.0.0", push_port)
                # Монитор входа: на хосте нужен в режиме «панель НЕ в
                # контейнере» (там панель ходит на 127.0.0.1:порт); в полной
                # контейнеризации панель ходит по имени воркера в общей сети.
                monitor_port = _push_monitor_port(cfg)
                if monitor_port:
                    publish_ports["{}/tcp".format(monitor_port)] =                         ("0.0.0.0", monitor_port)
                self.log("[panel] push-вход: приём потока на порту хоста {}"
                         .format(push_port))
            if _PANEL_INSIDE_CONTAINER:
                # Полная контейнеризация: скрипт воркер читает с общего named
                # volume (тот же том, что смонтирован панели в каталог данных),
                # telnet живой подстройки — по имени контейнера в общей сети,
                # порты на хост не публикуются.
                self._ensure_network(client)
                create_kwargs = dict(
                    name=self.container_name,
                    command=[script_path],
                    mounts=[docker.types.Mount(
                        target=os.path.dirname(RUNTIME_DIR), source=WORKER_VOLUME,
                        type="volume", read_only=True,
                    )],
                    labels={"audio-panel": "1", "audio-panel.station": self.station_id},
                    extra_hosts={"host.docker.internal": "host-gateway"},
                    network=WORKER_NETWORK,
                    # Ротация json-лога контейнера: ~сутки записей воркера.
                    log_config=docker.types.LogConfig(
                        type="json-file",
                        config={"max-size": "512k", "max-file": "2"}),
                )
                if publish_ports:
                    create_kwargs["ports"] = publish_ports
                container = client.containers.create(WORKER_IMAGE, **create_kwargs)
            else:
                container = client.containers.create(
                    WORKER_IMAGE,
                    name=self.container_name,
                    command=["/station.liq"],
                    mounts=[docker.types.Mount(
                        target="/station.liq", source=self._bind_source(script_path),
                        type="bind", read_only=True,
                    )],
                    labels={"audio-panel": "1", "audio-panel.station": self.station_id},
                    extra_hosts={"host.docker.internal": "host-gateway"},
                    # Ротация json-лога контейнера: ~сутки записей воркера.
                    log_config=docker.types.LogConfig(
                        type="json-file",
                        config={"max-size": "512k", "max-file": "2"}),
                    # Telnet-сервер управления: на хосте доступен только с 127.0.0.1
                    # на случайном порту — панель находит его через Docker API.
                    ports=dict(publish_ports, **{
                        "{}/tcp".format(liq.TELNET_PORT): ("127.0.0.1", None)}),
                )
            container.start()
        except Exception as exc:
            return False, "не удалось запустить воркер: {}".format(exc)

        with self.lock:
            self.container = container
            self.manual_stop = False
            self._run_cfg = copy.deepcopy(cfg)
            self.started_at = time.time()
        self.log("[panel] запущен воркер Liquidsoap, контейнер {}".format(self.container_name))
        for line in liq.mask_liq_script(script, cfg).splitlines():
            if line.strip() and not line.startswith("#"):
                self.log("[panel]   " + line)
        threading.Thread(target=self._follow_logs, args=(container,), daemon=True).start()
        self._start_relay(cfg)
        return True, "запущен ({})".format(self.container_name)

    def _start_relay(self, cfg):
        """Релей StreamTitle источника -> telnet воркера (см. metadata_relay)."""
        self._stop_relay()
        run_cfg = containerize_loopback(cfg)
        source = run_cfg.get("source") or {}
        if source.get("mode") == "push":
            # Push-режим: релей не нужен — метаданные приходят от source-
            # клиента через harbor (in-stream ICY / icy метаданные).
            return
        source_url = str(source.get("url") or "").strip()
        if not source_url:
            return
        relay = metadata_relay.MetadataRelay(
            self.station_id, source_url, self.telnet_host_port, self.log)
        relay.start()
        with self.lock:
            self._relay = relay

    def _stop_relay(self):
        with self.lock:
            relay = self._relay
            self._relay = None
        if relay is not None:
            relay.stop()

    def stop(self):
        with self.lock:
            self.manual_stop = True
            container = self.container
        self._ice_sess_close()
        self._stop_relay()
        if container is None or not self._is_running(container):
            return False, "процесс не запущен"
        self.log("[panel] остановка воркера {}...".format(self.container_name))
        try:
            container.stop(timeout=5)
        except Exception:
            try:
                container.kill()
            except Exception:
                pass
        self.log("[panel] остановлен")
        return True, "остановлен"

    def restart(self, cfg=None):
        with self.lock:
            was_running = self.container is not None and self._is_running(self.container)
            next_cfg = copy.deepcopy(cfg if cfg is not None else self._run_cfg)
        if was_running:
            self.stop()
            time.sleep(0.5)
        if next_cfg is None:
            return False, "нет конфигурации станции"
        ok, msg = self.start(next_cfg)
        return ok, ("перезапущен" if ok else msg)

    def telnet_host_port(self):
        """(host, port) telnet-порта воркера для живой подстройки или None."""
        if _PANEL_INSIDE_CONTAINER and not os.environ.get("DOCKER_HOST"):
            # Общая сеть: telnet воркера доступен по имени контейнера,
            # порт на хост не публикуется. (С удалённым DOCKER_HOST сеть
            # чужая — живьём не достичь, как и раньше.)
            with self.lock:
                container = self.container
            if container is None or not self._is_running(container):
                return None
            return self.container_name, liq.TELNET_PORT
        if os.environ.get("DOCKER_HOST"):
            # порт мапится на удалённом хосте — из панели живьём не достичь
            return None
        with self.lock:
            container = self.container
        if container is None:
            return None
        try:
            container.reload()
            bindings = (container.attrs.get("NetworkSettings", {}).get("Ports") or {}).get(
                "{}/tcp".format(liq.TELNET_PORT)) or []
        except Exception:
            return None
        if not bindings:
            return None
        host = bindings[0].get("HostIp") or "127.0.0.1"
        if host in ("", "0.0.0.0", "::"):
            host = "127.0.0.1"
        if host == "127.0.0.1" and _PANEL_INSIDE_CONTAINER:
            # Панель сама в контейнере: 127.0.0.1 — её собственный loopback,
            # а telnet-порт воркера опубликован на loopback ДЕМОНА. Хост
            # достижим через host.docker.internal (compose: extra_hosts).
            host = "host.docker.internal"
        port = bindings[0].get("HostPort")
        if not port:
            return None
        return host, int(port)

    def _ice_sess_close(self):
        with self.lock:
            sess = self._ice_sess
            self._ice_sess = None
        if sess is not None:
            try:
                sess[2].sendall(b"quit\r\n")
            except OSError:
                pass
            try:
                sess[2].close()
            except OSError:
                pass

    def _ice_telnet(self, command):
        """Команда воркеру по ПОСТОЯННОЙ telnet-сессии.

        Одна сессия на время жизни контейнера: при опросе статуса каждые
        2 с отдельные подключения засыпали бы лог воркера строками
        «New client / Client disconnected». Сессия пересоздаётся при обрыве
        (рестарт воркера, смена опубликованного порта).

        Сессия одна на воркер, а читателей несколько (статус API, монитор,
        опрос выходов) — весь обмен сериализуем _ice_cmd_lock, иначе ответы
        соседних команд перемешиваются и статусы мигают."""
        with self._ice_cmd_lock:
            return self._ice_telnet_locked(command)

    def _ice_telnet_locked(self, command):
        import socket
        with self.lock:
            sess = self._ice_sess
        host_port = self.telnet_host_port()
        if host_port is None:
            self._ice_sess_close()
            raise OSError("telnet-порт воркера недоступен")
        if sess is None or (sess[0], sess[1]) != host_port:
            self._ice_sess_close()
            sock = socket.create_connection(host_port, timeout=4.0)
            sock.settimeout(0.5)
            try:
                sock.recv(65536)  # баннер, если сервер его шлёт
            except socket.timeout:
                pass
            sock.settimeout(4.0)
            with self.lock:
                self._ice_sess = (host_port[0], host_port[1], sock)
            sess = self._ice_sess
        sock = sess[2]
        try:
            sock.sendall(command.encode("utf-8") + b"\r\n")
            buf = b""
            while b"END" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise OSError("telnet-сессия закрыта воркером")
                buf += chunk
        except OSError:
            self._ice_sess_close()  # пересоздастся при следующем опросе
            raise
        return re.sub(rb"\xff...", b"", buf).decode("utf-8", "replace")

    def icecast_connected(self, cfg=None):
        """True/False — состояние подключения ВЫХОДОВ к Icecast живьём.

        Читает интерактивные флаги panel_ice_connected_<id> воркера (их
        выставляют on_connect/on_disconnect каждого output.icecast).
        True — все включённые выходы подключены, False — хотя бы один нет.
        None — воркер не запущен, telnet недоступен или воркер работает
        на старом скрипте без флагов (статус неизвестен)."""
        per_output = self.outputs_connected(cfg)
        if per_output is None:
            return None
        if not per_output:
            return None  # нет включённых выходов — состояние не определено
        if any(v is None for v in per_output.values()):
            return None
        return all(per_output.values())

    def outputs_connected(self, cfg=None):
        """{id выхода: True/False/None} — подключение каждого включённого выхода.

        None у отдельного выхода — его флаг не прочитался; None целиком —
        воркер/telnet недоступен."""
        if cfg is None:
            with self.lock:
                cfg = self._run_cfg
        outputs = [o for o in (cfg or {}).get("outputs", [])
                   if isinstance(o, dict) and o.get("enabled")]
        if not outputs:
            return {}
        with self.lock:
            container = self.container
        if container is None or not self._is_running(container):
            self._ice_sess_close()
            return None
        result = {}
        for out in outputs:
            oid = re.sub(r"[^A-Za-z0-9_]", "_", str(out.get("id") or "out"))
            try:
                out_text = self._ice_telnet("var.get panel_ice_connected_{}".format(oid))
            except Exception:
                return None
            first = (out_text.strip().splitlines() or [""])[0].strip().lower()
            if first == "true":
                result[out["id"]] = True
            elif first == "false":
                result[out["id"]] = False
            else:
                result[out["id"]] = None  # «variable not found» — старый скрипт
        return result

    def input_connected(self):
        """True/False — идёт ли входной поток (input.http подключён к источнику).

        Команда «input.status» отвечает «connected <url>», пока источник
        на связи; при обрыве — другое состояние. None — воркер не запущен,
        telnet недоступен или ответ не распознан."""
        with self.lock:
            container = self.container
        if container is None or not self._is_running(container):
            return None
        try:
            out = self._ice_telnet("input.status")
        except Exception:
            return None
        first = (out.strip().splitlines() or [""])[0].strip().lower()
        # input.http: «connected <url>»; input.harbor (push):
        # «source client connected from <ip>» при вещании, «no source client connected» — без
        if (first.startswith("connected")
                or first.startswith("on air")
                or first.startswith("source client connected")):
            return True
        if first and "unknown command" not in first:
            return False  # connecting/disconnected/buffering/off air — входа нет
        return None

    def adjust_gain(self, db):
        """Живая подстройка усиления через telnet воркера (без перезапуска)."""
        db = max(-24.0, min(24.0, float(db)))
        with self.lock:
            container = self.container
        if container is None or not self._is_running(container):
            return False, "воркер не запущен"
        host_port = self.telnet_host_port()
        if host_port is None:
            return False, "telnet-порт воркера недоступен (удалённый демон Docker?)"
        linear = 10.0 ** (db / 20.0)
        try:
            out = _telnet_command(host_port[0], host_port[1],
                                  "var.set panel_gain = {:.6f}".format(linear))
        except Exception as exc:
            return False, "telnet: {}".format(exc)
        lines = out.strip().splitlines()
        # Успех: «Variable panel_gain set.»; неудача — «Syntax error or variable
        # not found.» и др. — единый признак: слово «error» в первой строке.
        if lines and "error" in lines[0].lower():
            return False, lines[0]
        return True, "подстроено живьём: {:+g} дБ".format(db)

    def _telnet_check(self, outputs):
        """Первая строка ответа с «error» — повод считать команду неудавшейся."""
        for out in outputs:
            lines = out.strip().splitlines()
            if lines and "error" in lines[0].lower():
                return lines[0]
        return None

    def adjust_eq(self, gains):
        """Живая подстройка 10 полос EQ через telnet (без перезапуска)."""
        gains = [max(-12.0, min(12.0, float(g))) for g in gains]
        with self.lock:
            container = self.container
        if container is None or not self._is_running(container):
            return False, "воркер не запущен"
        host_port = self.telnet_host_port()
        if host_port is None:
            return False, "telnet-порт воркера недоступен (удалённый демон Docker?)"
        commands = [
            "var.set {name} = {v}".format(name=liq.eq_var_name(freq), v=_fmt_telnet_float(g))
            for freq, g in zip(liq.EQ_FREQS, gains)
        ]
        try:
            outputs = _telnet_session(host_port[0], host_port[1], commands)
        except Exception as exc:
            return False, "telnet: {}".format(exc)
        err = self._telnet_check(outputs)
        if err:
            # Переменные EQ есть в скрипте воркера, только если EQ был включён
            # при его старте: иначе подстройка вступит в силу после перезапуска.
            if "not found" in err.lower():
                return True, ("EQ сохранён — применится при перезапуске воркера "
                              "(EQ был выключен при его старте)")
            return False, err
        return True, "EQ подстроен живьём (10 полос)"

    def adjust_interactive_vars(self, var_values):
        """Живая подстройка произвольных интерактивных переменных воркера.

        var_values — {имя переменной: float}; все имена в одном telnet-подключении.
        Имена и диапазоны задаёт вызывающий код (compressor/limiter и т.п.)."""
        with self.lock:
            container = self.container
        if container is None or not self._is_running(container):
            return False, "воркер не запущен"
        host_port = self.telnet_host_port()
        if host_port is None:
            return False, "telnet-порт воркера недоступен (удалённый демон Docker?)"
        commands = [
            "var.set {name} = {v}".format(name=name, v=_fmt_telnet_float(value))
            for name, value in var_values.items()
        ]
        try:
            outputs = _telnet_session(host_port[0], host_port[1], commands)
        except Exception as exc:
            return False, "telnet: {}".format(exc)
        err = self._telnet_check(outputs)
        if err:
            # Переменные блока есть в скрипте воркера, только если блок был
            # включён при его старте: значения уже сохранены в реестре панелью,
            # подстройка вступит в силу после перезапуска воркера.
            if "not found" in err.lower():
                return True, ("сохранено — применится при перезапуске воркера "
                              "(блок был выключен при его старте)")
            return False, err
        return True, "подстроено живьём: " + ", ".join(var_values)

    def adjust_compressor(self, params):
        """Живая подстройка компрессора (нативный compress, panel_comp_*)."""
        clamped = {
            "threshold": max(-60.0, min(0.0, float(params.get("threshold", -20)))),
            "ratio": max(1.0, min(20.0, float(params.get("ratio", 4)))),
            "attack": max(0.1, min(1000.0, float(params.get("attack", 5)))),
            "release": max(10.0, min(2000.0, float(params.get("release", 120)))),
            "makeup": max(-24.0, min(24.0, float(params.get("makeup", 0)))),
        }
        ok, msg = self.adjust_interactive_vars(
            {"panel_comp_" + k: v for k, v in clamped.items()})
        return ok, (msg if ok else msg), clamped

    def adjust_limiter(self, params):
        """Живая подстройка лимитера (нативный limit, panel_lim_*)."""
        clamped = {
            "ceiling_db": max(-30.0, min(0.0, float(params.get("ceiling_db", -1)))),
            "attack": max(0.1, min(1000.0, float(params.get("attack", 5)))),
            "release": max(10.0, min(2000.0, float(params.get("release", 50)))),
        }
        ok, msg = self.adjust_interactive_vars(
            {"panel_lim_ceiling": clamped["ceiling_db"],
             "panel_lim_attack": clamped["attack"],
             "panel_lim_release": clamped["release"]})
        return ok, (msg if ok else msg), clamped

    def set_bypass(self, enabled):
        """Живое переключение BYPASS воркера через telnet (без перезапуска)."""
        enabled = bool(enabled)
        with self.lock:
            container = self.container
        if container is None or not self._is_running(container):
            return False, "воркер не запущен"
        host_port = self.telnet_host_port()
        if host_port is None:
            return False, "telnet-порт воркера недоступен (удалённый демон Docker?)"
        value = "true" if enabled else "false"
        try:
            out = _telnet_command(host_port[0], host_port[1],
                                  "var.set panel_bypass = " + value)
        except Exception as exc:
            return False, "telnet: {}".format(exc)
        lines = out.strip().splitlines()
        if lines and "error" in lines[0].lower():
            return False, lines[0]
        return True, ("BYPASS включён живьём" if enabled
                      else "BYPASS снят живьём")

    def set_section(self, section, enabled):
        """Живое включение/выключение секции обработки (как BYPASS).

        section — equalizer|gain|compressor|loudnorm|limiter; соответствующая
        переменная panel_<секция>_on есть в скрипте, только если секция была
        включена при старте воркера (иначе применится при перезапуске)."""
        var = liq.SECTION_TOGGLE_VARS.get(section)
        if var is None:
            return False, "неизвестная секция: {}".format(section)
        with self.lock:
            container = self.container
        if container is None or not self._is_running(container):
            return False, "воркер не запущен"
        host_port = self.telnet_host_port()
        if host_port is None:
            return False, "telnet-порт воркера недоступен (удалённый демон Docker?)"
        value = "true" if enabled else "false"
        try:
            out = _telnet_command(host_port[0], host_port[1],
                                  "var.set {} = {}".format(var, value))
        except Exception as exc:
            return False, "telnet: {}".format(exc)
        lines = out.strip().splitlines()
        if lines and "error" in lines[0].lower():
            if "not found" in lines[0].lower():
                return True, ("секция «{}» сохранена — включится при перезапуске "
                              "воркера (была выключена при его старте)".format(section))
            return False, lines[0]
        return True, "секция «{}» {} живьём".format(
            section, "включена" if enabled else "выключена")

    def dispose(self):
        """Остановка + удаление контейнера (при смене движка или удалении станции)."""
        self.stop()
        with self.lock:
            container = self.container
            self.container = None
        if container is not None:
            try:
                container.remove(force=True)
            except Exception:
                pass

    # -------------------------------------------------------------- status

    def status(self, current_cfg=None):
        with self.lock:
            container = self.container
            restarts = self.restarts
            last_exit = self.last_exit
        running = False
        pid = None
        uptime = 0
        if container is not None:
            try:
                container.reload()
                running = container.status == "running"
                if running:
                    pid = container.attrs["State"]["Pid"] or None
                    started_at = container.attrs["State"].get("StartedAt") or ""
                    try:
                        from datetime import datetime
                        started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
                        uptime = max(0, int((datetime.now(started.tzinfo) - started).total_seconds()))
                    except ValueError:
                        uptime = int(time.time() - self.started_at) if self.started_at else 0
                else:
                    pid = None
            except Exception:
                running = False
        if running:
            outputs_conn = self.outputs_connected(current_cfg)
            icecast_connected = self.icecast_connected(current_cfg)
            input_connected = self.input_connected()
        else:
            outputs_conn = None
            icecast_connected = input_connected = None
        return {
            "station_id": self.station_id,
            "running": running,
            "pid": pid,
            "uptime": uptime,
            "restarts": restarts,
            "last_exit": last_exit,
            "engine": "liquidsoap",
            "detail": "Liquidsoap worker · {}".format(WORKER_IMAGE),
            "container": self.container_name if container is not None else None,
            # живой флаг: True — ВСЕ включённые выходы подключены; None — неизвестно
            "icecast_connected": icecast_connected,
            # {id выхода: True/False/None} — подключение по каждому выходу
            "outputs_connected": outputs_conn,
            # input.status источника: connected <url> ↔ прочее; None — неизвестно
            "input_connected": input_connected,
        }

    # ------------------------------------------------------------- threads

    def _follow_logs(self, container):
        try:
            stream = container.logs(stdout=True, stderr=True, stream=True, follow=True)
            for chunk in stream:
                if isinstance(chunk, bytes):
                    chunk = chunk.decode("utf-8", errors="replace")
                for line in chunk.splitlines():
                    if line.strip():
                        self.log(_mask_line(line))
        except Exception:
            pass
        exit_code = None
        try:
            container.reload()
            exit_code = container.attrs["State"].get("ExitCode")
        except Exception:
            pass
        with self.lock:
            if self.container is container:
                self.last_exit = exit_code
        self.log("[panel] воркер завершился, код {}".format(exit_code))

    def _watchdog(self):
        while True:
            time.sleep(1)
            with self.lock:
                container = self.container
                manual = self.manual_stop
                cfg = copy.deepcopy(self._run_cfg)
            if container is None or manual or cfg is None:
                continue
            if self._is_running(container):
                continue
            auto = cfg.get("autorestart", {})
            if not auto.get("enabled"):
                continue
            delay = max(1, int(auto.get("delay", 5)))
            self.log("[panel] автоперезапуск через {} с...".format(delay))
            time.sleep(delay)
            with self.lock:
                if self.manual_stop or self.container is not container:
                    continue
            ok, msg = self.start(cfg)
            if ok:
                with self.lock:
                    self.restarts += 1
                self.log("[panel] автоперезапуск выполнен")
            else:
                self.log("[panel] автоперезапуск не удался: {}".format(msg))
                time.sleep(5)


_managers_lock = threading.Lock()
_managers = {}


def get_manager(station_id):
    """Возвращает менеджер станции (единственный движок — Liquidsoap-воркер)."""
    with _managers_lock:
        manager = _managers.get(station_id)
        if manager is None:
            manager = DockerWorkerManager(station_id)
            _managers[station_id] = manager
        return manager


def remove_manager(station_id):
    with _managers_lock:
        return _managers.pop(station_id, None)


def runtime_config_for_station(station_id):
    doc = load_streams()
    for station in doc["streams"]:
        if station["id"] == station_id:
            return station_runtime_config(station, doc["settings"])
    raise KeyError(station_id)


def stop_and_forget_station(station_id):
    """Останавливает только процессы удаляемой станции и убирает её менеджер."""
    manager = remove_manager(station_id)
    if manager is not None:
        if hasattr(manager, "dispose"):
            manager.dispose()
        else:
            manager.stop()
    stop_listeners(station_id)
    stop_analyzer(station_id)


# A/B-прослушки отделены от основного pipeline: они живут, пока клиент слушает
# HTTP-ответ, и принудительно останавливаются при удалении станции.
# Ключ — (станция, канал input/output): повторная прослушка того же канала
# заменяет предыдущую, чтобы ffmpeg-мониторы не плодились дублями.
_listeners_lock = threading.Lock()
_listeners = {}


def register_listener(station_id, proc, which):
    key = (station_id or "__legacy__", which)
    with _listeners_lock:
        old = list(_listeners.pop(key, set()))
        _listeners.setdefault(key, set()).add(proc)
    for old_proc in old:
        try:
            old_proc.kill()
        except OSError:
            pass


def unregister_listener(station_id, proc, which):
    key = (station_id or "__legacy__", which)
    with _listeners_lock:
        procs = _listeners.get(key)
        if procs is not None:
            procs.discard(proc)
            if not procs:
                _listeners.pop(key, None)


def stop_listeners(station_id):
    key_id = station_id or "__legacy__"
    with _listeners_lock:
        keys = [k for k in _listeners if k[0] == key_id]
        procs = [p for k in keys for p in _listeners.pop(k)]
    for proc in procs:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            pass


# ------------------------------------------------------------- analyzer ---
# Контейнер-анализатор (Media-stream-analyzer v2): поднимается по кнопке
# «Анализ уровня и громкости», декодирует выходной поток станции и рисует
# dBFS/LUFS/спектр в собственном UI. Живёт, пока пользователь не нажмёт
# «Остановить анализатор»; принудительно снимается при удалении станции.


def _analyzer_container_name(station_id):
    return "audio-analyzer-" + re.sub(r"[^A-Za-z0-9_.-]", "-", station_id)


def _analyzer_stream_url(cfg):
    """URL выходного потока с точки зрения контейнера анализатора.

    Анализатор всегда в контейнере: loopback из конфига — это loopback
    хоста, поэтому переписываем на host.docker.internal (контейнеру
    добавляется extra_hosts host-gateway). Реальные адреса не трогаем.
    Анализируется выход мониторинга (monitor_output / самый высокий битрейт)."""
    out = monitor_output(cfg)
    if out is None:
        return ""
    ice = out["icecast"]
    host = str(ice["host"])
    if host.lower() in LOOPBACK_HOSTS:
        host = "host.docker.internal"
    return "http://{}:{}/{}".format(
        host, ice["port"], str(ice["mount"]).lstrip("/"))


def analyzer_state(station_id):
    """(running, host_port) контейнера анализатора станции."""
    try:
        import docker
        client = docker.from_env()
        name = _analyzer_container_name(station_id)
        for container in client.containers.list(all=True, filters={"name": name}):
            if container.name != name:
                continue
            container.reload()
            if container.status != "running":
                return False, None
            ports = container.attrs["NetworkSettings"]["Ports"]
            binding = ports.get("{}/tcp".format(ANALYZER_PORT))
            return True, int(binding[0]["HostPort"]) if binding else None
        return False, None
    except Exception:
        return False, None


def _analyzer_health_url(station_id, host_port):
    """URL health-чека анализатора с точки зрения панели."""
    if _PANEL_INSIDE_CONTAINER:
        # общая docker-сеть: стучимся по имени контейнера
        return "http://{}:{}/api/health".format(
            _analyzer_container_name(station_id), ANALYZER_PORT)
    return "http://127.0.0.1:{}/api/health".format(host_port)


def _wait_analyzer_ready(health_url, timeout=10.0):
    """Ждёт, пока HTTP-сервер анализатора начнёт отвечать (uvicorn грузится
    1–3 с после старта контейнера; без этого окно открывается в мёртвый порт)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            import urllib.request
            with urllib.request.urlopen(health_url, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.3)
    return False


def start_analyzer(station_id, cfg):
    """Запускает контейнер анализатора выхода станции.

    Возвращает (ok, message, port, stream_url): port — опубликованный
    хостовый порт UI анализатора; stream_url — адрес анализируемого потока
    с точки зрения контейнера (подставляется в ?url= страницы). Страницу
    строит клиент от location.hostname — тогда UI открывается и с других
    ПК в сети, а не только с хоста панели."""
    try:
        import docker
        client = docker.from_env()
    except ImportError:
        return False, "docker SDK не установлен (pip install docker)", None
    except Exception as exc:
        return False, "демон Docker недоступен: {}".format(exc), None
    try:
        client.images.get(ANALYZER_IMAGE)
    except Exception:
        return False, ("образ {} не собран: соберите его командой "
                       "«docker build -f analyzer/Dockerfile -t {} .» "
                       "из корня репозитория"
                       .format(ANALYZER_IMAGE, ANALYZER_IMAGE)), None, None
    name = _analyzer_container_name(station_id)
    try:
        for old in client.containers.list(all=True, filters={"name": name}):
            if old.name == name:
                old.remove(force=True)
        kwargs = dict(
            name=name,
            detach=True,
            labels={"audio-panel": "1", "audio-panel.analyzer": station_id},
            extra_hosts={"host.docker.internal": "host-gateway"},
            log_config=docker.types.LogConfig(
                type="json-file",
                config={"max-size": "512k", "max-file": "2"}),
            # UI и WebSocket анализатора публикуются на ANALYZER_BIND
            # (по умолчанию все интерфейсы — UI доступен с любого ПК в сети,
            # как и сама панель; контейнер не запущен — порта нет)
            ports={"{}/tcp".format(ANALYZER_PORT): (ANALYZER_BIND, None)},
        )
        if _PANEL_INSIDE_CONTAINER:
            kwargs["network"] = WORKER_NETWORK
        container = client.containers.run(ANALYZER_IMAGE, **kwargs)
        container.reload()
        binding = container.attrs["NetworkSettings"]["Ports"].get(
            "{}/tcp".format(ANALYZER_PORT))
        if not binding:
            raise RuntimeError("порт анализатора не опубликован")
        host_port = int(binding[0]["HostPort"])
        if not _wait_analyzer_ready(
                _analyzer_health_url(station_id, host_port)):
            container.remove(force=True)
            return False, "анализатор не ответил после запуска (см. логи контейнера {})".format(name), None, None
        return True, "запущен ({})".format(name), host_port, _analyzer_stream_url(cfg)
    except Exception as exc:
        return False, "не удалось запустить анализатор: {}".format(exc), None, None


def stop_analyzer(station_id):
    try:
        import docker
        client = docker.from_env()
        name = _analyzer_container_name(station_id)
        for container in client.containers.list(all=True, filters={"name": name}):
            if container.name == name:
                container.remove(force=True)
    except Exception:
        pass


# ------------------------------------------------------------------- API ---


def _station_not_found():
    return jsonify({"ok": False, "error": "станция не найдена"}), 404


def _station_config_or_404(station_id):
    try:
        return runtime_config_for_station(station_id)
    except KeyError:
        return None


LOGIN_PAGE = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Вход · Аудиопроцессор</title>
<style>
  body { margin: 0; min-height: 100vh; display: flex; align-items: center;
         justify-content: center; background: #0b0e14; color: #f5f6f8;
         font-family: "Inter", "Segoe UI", system-ui, sans-serif; }
  .box { width: 320px; padding: 32px; background: #12161f; border: 1px solid #232838;
         border-radius: 14px; box-shadow: 0 12px 40px rgba(0,0,0,.45); }
  h1 { margin: 0 0 6px; font-size: 20px; }
  .sub { color: #6e6e75; font-size: 12.5px; margin-bottom: 20px; }
  label { display: block; font-size: 12px; color: #9aa0ab; margin: 12px 0 4px; }
  input { width: 100%; box-sizing: border-box; padding: 9px 11px; border-radius: 8px;
          border: 1px solid #2a3040; background: #0d1119; color: #f5f6f8;
          font-size: 14px; outline: none; }
  input:focus { border-color: #6aa4ff; }
  button { margin-top: 18px; width: 100%; padding: 10px; border: 0; border-radius: 8px;
           background: #6aa4ff; color: #0b0e14; font-weight: 700; font-size: 14px;
           cursor: pointer; }
  .err { margin-top: 14px; padding: 9px 11px; border-radius: 8px; font-size: 12.5px;
         background: rgba(255, 82, 82, .12); border: 1px solid rgba(255, 82, 82, .4);
         color: #ff8585; }
  .hint { margin-top: 16px; color: #555c68; font-size: 11.5px; line-height: 1.5; }
</style>
</head>
<body>
  <form class="box" method="post" action="/login">
    <h1>Аудиопроцессор</h1>
    <div class="sub">Вход в панель управления</div>
    <label for="u">Пользователь</label>
    <input id="u" name="username" autocomplete="username" autofocus required>
    <label for="p">Пароль</label>
    <input id="p" name="password" type="password" autocomplete="current-password" required>
    <button type="submit">Войти</button>
    __ERROR__
    <div class="hint">Стартовые учётные записи: <b>admin</b> (полный доступ)
      и <b>user</b> (только просмотр). Стартовые пароли:
      <b>admin123</b> и <b>user123</b> — смените их после первого входа.</div>
  </form>
</body>
</html>
"""


@app.route("/login", methods=["GET", "POST"])
def login():
    _ensure_session_secret()
    if request.method == "GET":
        if current_username():
            return redirect("/")
        err = ""
        if request.args.get("error"):
            err = '<div class="err">Неверный логин или пароль</div>'
        return Response(LOGIN_PAGE.replace("__ERROR__", err),
                        mimetype="text/html; charset=utf-8")

    # POST: форма (urlencoded) или JSON (UI/скрипты)
    if request.is_json:
        body = request.get_json(silent=True) or {}
        username = str(body.get("username") or "")
        password = str(body.get("password") or "")
    else:
        username = request.form.get("username", "")
        password = request.form.get("password", "")
    auth = _load_auth()
    record = (auth.get("users") or {}).get(username)
    if record is None or not check_password_hash(record.get("password_hash", ""), password):
        if request.is_json or request.accept_mimetypes.best == "application/json":
            return jsonify({"ok": False, "error": "неверный логин или пароль"}), 401
        return redirect("/login?error=1")
    session.clear()
    session["username"] = username
    session["role"] = record.get("role", "viewer")
    session.permanent = True
    if request.is_json or "application/json" in request.headers.get("Accept", ""):
        return jsonify({"ok": True, "username": username, "role": session["role"]})
    return redirect("/")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect("/login")


@app.route("/api/me")
def api_me():
    auth = _load_auth()
    return jsonify({
        "ok": True,
        "username": current_username(),
        "role": current_role(),
        "default_passwords": bool(auth.get("default_passwords")),
    })


@app.route("/api/me/password", methods=["POST"])
def api_change_password():
    body = request.get_json(silent=True) or {}
    old = str(body.get("old_password") or "")
    new = str(body.get("new_password") or "")
    if len(new) < 6:
        return jsonify({"ok": False, "error": "новый пароль — минимум 6 символов"}), 400
    auth = _load_auth()
    record = auth["users"].get(current_username())
    if record is None or not check_password_hash(record.get("password_hash", ""), old):
        return jsonify({"ok": False, "error": "текущий пароль неверен"}), 400
    record["password_hash"] = generate_password_hash(new)
    # баннер гаснет, когда стартовые пароли сменили все
    default_by_role = {"admin": "admin123", "viewer": "user123"}
    auth["default_passwords"] = any(
        check_password_hash(u.get("password_hash", ""), default_by_role.get(u.get("role"), "user123"))
        for u in auth["users"].values())
    _save_auth(auth)
    return jsonify({"ok": True})


@app.after_request
def _revalidate_static(resp):
    """Кэш: только повторная проверка, без хранения.

    Иначе браузер держит старый index.html/app.js между обновлениями
    панели и пользователь видит зависший интерфейс. Ревизии в query
    (?v=N) остаются для сброса кэша статики принудительно."""
    resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    return resp


@app.before_request
def _guard_panel_page():
    """Единая точка контроля доступа.

    - /login и /static открыты всем;
    - страница панели и /api/* — только вошедшим (иначе редирект на /login
      или 401 для API);
    - изменяющие операции (POST/PUT/DELETE) — только администратору (403);
      исключение — смена собственного пароля.
    Покрытие централизованное: новый изменяющий маршрут защищается сам."""
    if request.path == "/login" or request.path.startswith("/static/"):
        return None
    _ensure_session_secret()
    if not current_username():
        if request.path == "/":
            return redirect("/login")
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "требуется вход"}), 401
        return None
    if request.method in ("POST", "PUT", "DELETE", "PATCH") \
            and request.path.startswith("/api/") \
            and request.path != "/api/me/password" \
            and not request.path.endswith("/command"):
        if current_role() != "admin":
            return jsonify({"ok": False, "error": "только для администратора"}), 403
    return None


@app.route("/")
def index():
    return send_file(INDEX_PATH)


@app.route("/api/streams", methods=["GET"])
def api_streams_list():
    doc = load_streams()
    return jsonify({
        "ok": True,
        "settings": doc["settings"],
        "streams": doc["streams"],
    })


@app.route("/api/streams", methods=["POST"])
def api_stream_create():
    body = request.get_json(silent=True)
    if body is None and request.data:
        # Тело есть, но это не JSON (например, клиент забыл
        # Content-Type: application/json): молча создать дефолтную станцию
        # вместо заданной — ловушка, лучше явная ошибка.
        return jsonify({"ok": False,
                        "error": "некорректный JSON в теле запроса"}), 400
    try:
        station = create_station(body or {})
    except ValueError as exc:
        status = 409 if "уже" in str(exc) else 400
        return jsonify({"ok": False, "error": str(exc)}), status
    return jsonify({"ok": True, "station": station}), 201


@app.route("/api/streams/<station_id>", methods=["GET"])
def api_stream_get(station_id):
    station = get_station(station_id)
    if station is None:
        return _station_not_found()
    return jsonify({"ok": True, "station": station})


@app.route("/api/streams/<station_id>", methods=["PUT"])
def api_stream_update(station_id):
    body = request.get_json(silent=True)
    if body is None and request.data:
        return jsonify({"ok": False,
                        "error": "некорректный JSON в теле запроса"}), 400
    try:
        station = update_station(station_id, body or {})
    except KeyError:
        return _station_not_found()
    except ValueError as exc:
        status = 409 if "уже" in str(exc) else 400
        return jsonify({"ok": False, "error": str(exc)}), status
    return jsonify({"ok": True, "station": station})


@app.route("/api/streams/<station_id>", methods=["DELETE"])
def api_stream_delete(station_id):
    try:
        stop_and_forget_station(station_id)
        delete_station(station_id)
    except KeyError:
        return _station_not_found()
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    return jsonify({"ok": True})


@app.route("/api/settings", methods=["GET", "PUT"])
def api_settings():
    if request.method == "GET":
        return jsonify({"ok": True, "settings": load_streams()["settings"]})
    body = request.get_json(silent=True)
    try:
        settings = update_settings(body or {})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "settings": settings})


@app.route("/api/registry/export", methods=["GET"])
def api_registry_export():
    """Отдаёт весь реестр станций (streams.json) файлом на скачивание."""
    doc = load_streams()
    payload = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
    fname = "audiopanel-settings-{}.json".format(time.strftime("%Y%m%d-%H%M%S"))
    return Response(payload, mimetype="application/json", headers={
        "Content-Disposition": "attachment; filename={}".format(fname),
        "Cache-Control": "no-cache, no-store",
    })


def _validate_registry_doc(doc):
    """Проверяет импортируемый реестр: структура, id станций, уникальность
    точек Icecast. Выбрасывает ValueError с понятным сообщением."""
    if not isinstance(doc, dict):
        raise ValueError("ожидался JSON-объект реестра")
    streams = doc.get("streams")
    if not isinstance(streams, list):
        raise ValueError("в файле нет списка станций (streams)")
    used_ids = set()
    used_targets = set()
    for station in streams:
        if not isinstance(station, dict) or "id" not in station:
            raise ValueError("у одной из станций нет id")
        sid = str(station["id"])
        if not STATION_ID_RE.match(sid):
            raise ValueError("недопустимый id станции «{}» "
                             "(латиница, цифры, '-' и '_')".format(sid))
        if sid in used_ids:
            raise ValueError("id станции «{}» встречается дважды".format(sid))
        used_ids.add(sid)
        for out in get_outputs(station):
            ice = out["icecast"]
            target = (str(ice["host"]).lower(), ice["port"], ice["mount"])
            if target in used_targets:
                raise ValueError("точка Icecast {}:{}{} используется дважды "
                                 "(станция «{}»)".format(ice["host"], ice["port"],
                                                         ice["mount"], sid))
            used_targets.add(target)


@app.route("/api/registry/import", methods=["POST"])
def api_registry_import():
    """Заменяет весь реестр станций содержимым загруженного файла.

    Перед заменой текущий streams.json копируется в streams.json.bak-<дата>.
    Работающие станции продолжают эфир со старыми настройками до перезапуска."""
    body = request.get_json(silent=True)
    if body is None:
        return jsonify({"ok": False,
                        "error": "некорректный JSON в теле запроса"}), 400
    # Валидация до нормализации обязательна: она переименовала бы дубли id
    # и добила битый файл до валидного реестра — импорт молча затёр бы станции.
    try:
        _validate_registry_doc(body)
        normalized = _normalize_streams_doc(body)
        _validate_registry_doc(normalized)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    try:
        if os.path.exists(STREAMS_PATH):
            shutil.copy2(STREAMS_PATH, "{}.bak-{}".format(
                STREAMS_PATH, time.strftime("%Y%m%d-%H%M%S")))
    except OSError:
        pass  # бэкап не удался — не блокируем импорт, реестр атомарен сам
    save_streams(normalized)
    return jsonify({"ok": True, "stations": len(normalized["streams"])})


def _start_station(station_id):
    cfg = _station_config_or_404(station_id)
    if cfg is None:
        return _station_not_found()
    ok, msg = get_manager(station_id).start(cfg)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 409)


def _stop_station(station_id):
    if get_station(station_id) is None:
        return _station_not_found()
    ok, msg = get_manager(station_id).stop()
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 409)


def _restart_station(station_id):
    cfg = _station_config_or_404(station_id)
    if cfg is None:
        return _station_not_found()
    ok, msg = get_manager(station_id).restart(cfg)
    return jsonify({"ok": ok, "message": msg}), (200 if ok else 409)


@app.route("/api/streams/<station_id>/start", methods=["POST"])
def api_station_start(station_id):
    return _start_station(station_id)


@app.route("/api/streams/<station_id>/stop", methods=["POST"])
def api_station_stop(station_id):
    return _stop_station(station_id)


@app.route("/api/streams/<station_id>/restart", methods=["POST"])
def api_station_restart(station_id):
    return _restart_station(station_id)


@app.route("/api/streams/<station_id>/status", methods=["GET"])
def api_station_status(station_id):
    cfg = _station_config_or_404(station_id)
    if cfg is None:
        return _station_not_found()
    return jsonify(get_manager(station_id).status(cfg))


@app.route("/api/streams/<station_id>/logs", methods=["GET"])
def api_station_logs(station_id):
    if get_station(station_id) is None:
        return _station_not_found()
    try:
        since = int(request.args.get("since", "0"))
    except ValueError:
        since = 0
    items, latest = get_manager(station_id).logs_since(since)
    return jsonify({"logs": items, "latest": latest})


@app.route("/api/streams/<station_id>/command", methods=["POST"])
def api_station_command(station_id):
    station = get_station(station_id)
    if station is None:
        return _station_not_found()
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        station = _normalize_station(_deep_merge(copy.deepcopy(station), body))
    settings = load_streams()["settings"]
    script = liq.generate_liq_script(
        containerize_loopback(station_runtime_config(station, settings)))
    return jsonify({"cmd": [], "text": liq.mask_liq_script(script, station)})


@app.route("/api/streams/<station_id>/adjust", methods=["POST"])
def api_station_adjust(station_id):
    """Живая подстройка работающего воркера (без перезапуска).

    Принимает любое сочетание: gain_db, eq_gains, compressor {}, limiter {}.
    Компрессор/лимитер доступны на движке Liquidsoap (нативные compress/limit
    с геттерами); loudnorm остаётся статичным — его параметры применяются
    при перезапуске воркера."""
    station = get_station(station_id)
    if station is None:
        return _station_not_found()
    body = request.get_json(silent=True) or {}
    gain_db = None
    eq_gains = None
    compressor = None
    limiter = None
    sections = None
    if "gain_db" in body:
        try:
            gain_db = float(body["gain_db"])
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "gain_db должен быть числом"}), 400
    if "eq_gains" in body:
        raw = body["eq_gains"]
        if (not isinstance(raw, list)) or len(raw) != len(liq.EQ_FREQS):
            return jsonify({
                "ok": False,
                "error": "eq_gains должен быть списком из {} чисел".format(len(liq.EQ_FREQS)),
            }), 400
        try:
            eq_gains = [float(g) for g in raw]
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "eq_gains должен быть списком чисел"}), 400
    for key in ("compressor", "limiter"):
        if key in body:
            raw = body[key]
            if not isinstance(raw, dict):
                return jsonify({"ok": False, "error": "{} должен быть объектом".format(key)}), 400
            try:
                parsed = {k: float(v) for k, v in raw.items()}
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "{}: все значения должны быть числами".format(key)}), 400
            if key == "compressor":
                compressor = parsed
            else:
                limiter = parsed
    if "sections" in body:
        raw = body["sections"]
        if not isinstance(raw, dict):
            return jsonify({"ok": False, "error": "sections должен быть объектом {секция: bool}"}), 400
        unknown = [k for k in raw if k not in liq.SECTION_TOGGLE_VARS]
        if unknown:
            return jsonify({"ok": False,
                            "error": "неизвестные секции: {}".format(", ".join(unknown))}), 400
        sections = {k: bool(v) for k, v in raw.items()}
    if gain_db is None and eq_gains is None and compressor is None \
            and limiter is None and not sections:
        return jsonify({"ok": False, "error":
                        "укажите gain_db и/или eq_gains и/или compressor и/или "
                        "limiter и/или sections"}), 400
    manager = get_manager(station_id)
    message = []
    if gain_db is not None:
        ok, msg = manager.adjust_gain(gain_db)
        if not ok:
            return jsonify({"ok": False, "error": msg}), 409
        message.append(msg)
    if eq_gains is not None:
        ok, msg = manager.adjust_eq(eq_gains)
        if not ok:
            return jsonify({"ok": False, "error": msg}), 409
        message.append(msg)
    if compressor is not None:
        ok, msg, clamped = manager.adjust_compressor(compressor)
        if not ok:
            return jsonify({"ok": False, "error": msg}), 409
        compressor = clamped
        message.append(msg if msg.startswith("сохранено") else "компрессор подстроен живьём")
    if limiter is not None:
        ok, msg, clamped = manager.adjust_limiter(limiter)
        if not ok:
            return jsonify({"ok": False, "error": msg}), 409
        limiter = clamped
        message.append(msg if msg.startswith("сохранено") else "лимитер подстроен живьём")
    if sections:
        for section, enabled in sections.items():
            ok, msg = manager.set_section(section, enabled)
            if not ok:
                return jsonify({"ok": False, "error": msg}), 409
            message.append(msg)
    patch = {}
    if gain_db is not None:
        patch["gain"] = {"enabled": True, "db": gain_db}
    if eq_gains is not None:
        patch["equalizer"] = {"enabled": True, "gains": eq_gains}
    if compressor is not None:
        patch["compressor"] = {"enabled": True, **compressor}
    if limiter is not None:
        patch["limiter"] = {"enabled": True, **limiter}
    for section, enabled in (sections or {}).items():
        patch[section] = {"enabled": enabled}
    updated = update_station(station_id, patch)
    return jsonify({
        "ok": True,
        "mode": "live",
        "message": "; ".join(message),
        "gain": updated.get("gain"),
        "equalizer": updated.get("equalizer"),
        "compressor": updated.get("compressor"),
        "limiter": updated.get("limiter"),
        "loudnorm": updated.get("loudnorm"),
    })


@app.route("/api/streams/<station_id>/bypass", methods=["POST"])
def api_station_bypass(station_id):
    """Живое переключение BYPASS работающего воркера (без перезапуска)."""
    station = get_station(station_id)
    if station is None:
        return _station_not_found()
    body = request.get_json(silent=True) or {}
    enabled = bool(body.get("enabled"))
    ok, msg = get_manager(station_id).set_bypass(enabled)
    if not ok:
        return jsonify({"ok": False, "error": msg}), 409
    updated = update_station(station_id, {"bypass": enabled})
    return jsonify({"ok": True, "mode": "live", "message": msg,
                    "bypass": updated["bypass"]})


@app.route("/api/health", methods=["GET"])
def api_health():
    doc = load_streams()
    stations = []
    counts = {
        "total": len(doc["streams"]),
        "running": 0,
        "stopped": 0,
    }
    for station in doc["streams"]:
        cfg = station_runtime_config(station, doc["settings"])
        status = get_manager(station["id"]).status(cfg)
        counts["running" if status["running"] else "stopped"] += 1
        stations.append({
            "id": station["id"],
            "name": station["name"],
            "enabled": station["enabled"],
            "engine": station.get("engine") or "liquidsoap",
            "running": status["running"],
            "pid": status["pid"],
            "uptime": status["uptime"],
            "restarts": status["restarts"],
            "last_exit": status["last_exit"],
            # три состояния карточки дашборда: вход+выход (зелёная),
            # нет выхода (жёлтая), нет входа (красная); None — неизвестно
            "icecast_connected": status.get("icecast_connected"),
            "input_connected": status.get("input_connected"),
        })
    return jsonify({"ok": True, "counts": counts, "stations": stations,
                    # панель в контейнере: ffmpeg встроен в образ, поле
                    # «путь к FFmpeg» в UI бессмысленно — скрываем
                    "containerized": _PANEL_INSIDE_CONTAINER,
                    # ffmpeg нужен только подслушке A/B и только на хосте;
                    # поле пути в UI показываем, лишь когда бинарь не найден
                    "ffmpeg_available": _ffmpeg_available(doc["settings"])})


@app.route("/api/metrics", methods=["GET"])
def api_metrics():
    """История нагрузки хоста и воркеров из журнала метрик — для виджета
    дашборда. Только чтение: доступен и режиму просмотра."""
    try:
        minutes = int(request.args.get("minutes", "60"))
    except ValueError:
        minutes = 60
    minutes = max(1, min(minutes, 12 * 60))
    points = metrics.read_recent(minutes=minutes)
    worker_ids = []
    for p in points:
        for sid in p["workers"]:
            if sid not in worker_ids:
                worker_ids.append(sid)
    series = {
        "t": [p["t"] for p in points],
        "host_cpu": [p["host_cpu"] for p in points],
        "host_mem": [p["host_mem"] for p in points],
        "load1": [p["load1"] for p in points],
        "workers": [
            {"id": sid,
             "cpu": [(p["workers"].get(sid) or {}).get("cpu") for p in points],
             "mem_mb": [(p["workers"].get(sid) or {}).get("mem_mb") for p in points]}
            for sid in worker_ids
        ],
    }
    updated = None
    if points:
        updated = max(0, int(time.time() - points[-1]["t"]))
    return jsonify({"ok": True, "minutes": minutes,
                    "interval": metrics.DEFAULT_INTERVAL,
                    "host_mem_total_gb": metrics.host_mem_total_gb(),
                    "updated": updated, "series": series})


# ----------------------------- compatibility API for the single-station UI ---


@app.route("/api/config", methods=["GET"])
def api_get_config():
    cfg = load_config()
    if cfg is None:
        return jsonify({"ok": False, "error": "нет станций"}), 404
    return jsonify(cfg)


@app.route("/api/config", methods=["POST"])
def api_save_config():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"ok": False, "error": "некорректный JSON"}), 400
    try:
        merged = save_config(body)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    return jsonify({"ok": True, "config": merged})


@app.route("/api/command", methods=["POST"])
def api_command():
    body = request.get_json(silent=True)
    cfg = load_config()
    if cfg is None:
        return jsonify({"ok": False, "error": "нет станций"}), 404
    if isinstance(body, dict):
        cfg = _deep_merge(copy.deepcopy(cfg), body)
    script = liq.generate_liq_script(containerize_loopback(cfg))
    return jsonify({"cmd": [], "text": liq.mask_liq_script(script, cfg)})


@app.route("/api/start", methods=["POST"])
def api_start():
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        try:
            save_config(body)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
    station_id = first_station_id()
    if station_id is None:
        return jsonify({"ok": False, "error": "нет станций"}), 409
    return _start_station(station_id)


@app.route("/api/stop", methods=["POST"])
def api_stop():
    station_id = first_station_id()
    if station_id is None:
        return jsonify({"ok": False, "error": "нет станций"}), 409
    return _stop_station(station_id)


@app.route("/api/restart", methods=["POST"])
def api_restart():
    body = request.get_json(silent=True)
    if isinstance(body, dict):
        try:
            save_config(body)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
    station_id = first_station_id()
    if station_id is None:
        return jsonify({"ok": False, "error": "нет станций"}), 409
    return _restart_station(station_id)


@app.route("/api/status", methods=["GET"])
def api_status():
    station_id = first_station_id()
    if station_id is None:
        return jsonify({"ok": False, "error": "нет станций"}), 404
    cfg = _station_config_or_404(station_id)
    return jsonify(get_manager(station_id).status(cfg))


@app.route("/api/logs", methods=["GET"])
def api_logs():
    station_id = first_station_id()
    if station_id is None:
        return jsonify({"ok": False, "error": "нет станций"}), 404
    try:
        since = int(request.args.get("since", "0"))
    except ValueError:
        since = 0
    items, latest = get_manager(station_id).logs_since(since)
    return jsonify({"logs": items, "latest": latest})


# -------------------------------------------------------------- listening ---


def _ffmpeg_binary(cfg):
    binary = (cfg.get("ffmpeg_path") or "").strip() or "ffmpeg"
    if os.path.sep in binary or (os.path.altsep and os.path.altsep in binary):
        return binary
    return shutil.which(binary) or binary


def _ffmpeg_available(settings):
    """FFmpeg для подслушки доступен: задан существующий путь или есть в PATH."""
    binary = (settings.get("ffmpeg_path") or "").strip()
    if binary:
        return os.path.exists(binary)
    return shutil.which("ffmpeg") is not None


def _output_stream_url(cfg, output=None):
    """URL выходного потока станции для чтения с машины панели
    (используется A/B-прослушкой выхода и LUFS-метром).
    По умолчанию — выход мониторинга (monitor_output / самый высокий битрейт)."""
    out = output or monitor_output(cfg)
    if out is None:
        return ""
    ice = out["icecast"]
    host = str(ice["host"])
    # Имя хоста из Docker-контура (host.docker.internal и т.п.) с хоста
    # панели недоступно: Icecast публикуется на loopback — слушаем его.
    if not _PANEL_INSIDE_CONTAINER and host.lower() in (
            "host.docker.internal", "host.containers.internal",
            "gateway.docker.internal"):
        host = "127.0.0.1"
    # Панель в контейнере: loopback в конфиге — это loopback контейнера,
    # а сервер на той же машине достижим через host.docker.internal
    # (воркерам панель делает ту же подстановку в containerize_loopback).
    if _PANEL_INSIDE_CONTAINER and host.lower() in LOOPBACK_HOSTS:
        host = "host.docker.internal"
    url = "http://{}:{}/{}".format(
        host, ice["port"], str(ice["mount"]).lstrip("/"))
    if _PANEL_INSIDE_CONTAINER:
        url = _loopback_url_to_host_gateway(url)
    return url


def _input_monitor_url(cfg, station_id):
    """URL HTTP-монитора входа (output.harbor воркера) для push-станции.

    Полной контейнеризацией пользуемся именем воркера в общей сети;
    хостовый запуск панели — loopback с опубликованным портом."""
    port = _push_monitor_port(cfg)
    if not port:
        return ""
    if _PANEL_INSIDE_CONTAINER:
        safe = re.sub(r"[^A-Za-z0-9_.-]", "-", str(station_id or "station"))
        return "http://audio-worker-{}:{}/input-monitor".format(safe, port)
    return "http://127.0.0.1:{}/input-monitor".format(port)


def _listen_response(cfg, which, station_id=None):
    """Мониторинговый MP3-поток для прослушки в браузере (A/B вход/выход)."""
    if which == "input":
        if (cfg.get("source") or {}).get("mode") == "push":
            # В push-режиме источник шлёт поток НА нас: читать source.url
            # нечего — снимаем сигнал с встроенного монитора входа воркера.
            url = _input_monitor_url(cfg, station_id)
            if not url:
                return jsonify({"ok": False, "error": "нет порта монитора"}), 500
            reconnect, delay_max = False, 5
        else:
            url = cfg["source"]["url"]
            reconnect = cfg["source"].get("reconnect")
            delay_max = cfg["source"].get("reconnect_delay_max", 5)
            if _PANEL_INSIDE_CONTAINER:
                url = _loopback_url_to_host_gateway(url)
    elif which == "output":
        url = _output_stream_url(cfg)
        reconnect, delay_max = False, 5
    else:
        return jsonify({"ok": False, "error": "unknown stream"}), 404

    cmd = [_ffmpeg_binary(cfg), "-hide_banner", "-loglevel", "error"]
    if reconnect:
        cmd += ["-reconnect", "1", "-reconnect_streamed", "1",
                "-reconnect_delay_max", str(delay_max)]
    cmd += ["-i", url, "-vn", "-c:a", "libmp3lame", "-b:a", "128k",
            "-f", "mp3", "pipe:1"]

    kwargs = {}
    if sys.platform.startswith("win"):
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, **kwargs)
    except OSError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    register_listener(station_id, proc, which)

    @stream_with_context
    def generate():
        try:
            while True:
                chunk = proc.stdout.read(8192)
                if not chunk:
                    break
                yield chunk
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                proc.kill()
            except OSError:
                pass
            unregister_listener(station_id, proc, which)

    return Response(generate(), mimetype="audio/mpeg", headers={
        "Cache-Control": "no-cache, no-store",
        "X-Accel-Buffering": "no",
    })


@app.route("/api/streams/<station_id>/listen/<which>")
def api_station_listen(station_id, which):
    cfg = _station_config_or_404(station_id)
    if cfg is None:
        return _station_not_found()
    return _listen_response(cfg, which, station_id)


@app.route("/api/streams/<station_id>/analyzer/start", methods=["POST"])
def api_analyzer_start(station_id):
    cfg = _station_config_or_404(station_id)
    if cfg is None:
        return _station_not_found()
    ok, msg, port, stream_url = start_analyzer(station_id, cfg)
    if not ok:
        return jsonify({"ok": False, "error": msg}), 500
    # Страницу анализатора клиент строит сам: http://<location.hostname>:<port>/
    # — тогда UI открывается с того же адреса, через который пользователь
    # смотрит панель (в т.ч. с другого ПК в сети), а не только с хоста.
    return jsonify({"ok": True, "message": msg, "port": port,
                    "stream_url": stream_url})


@app.route("/api/streams/<station_id>/analyzer/stop", methods=["POST"])
def api_analyzer_stop(station_id):
    stop_analyzer(station_id)
    return jsonify({"ok": True})


@app.route("/api/streams/<station_id>/analyzer")
def api_analyzer_state(station_id):
    running, port = analyzer_state(station_id)
    return jsonify({"ok": True, "running": running, "port": port})


@app.route("/api/listen/<which>")
def api_listen(which):
    station_id = first_station_id()
    if station_id is None:
        return jsonify({"ok": False, "error": "нет станций"}), 404
    cfg = _station_config_or_404(station_id)
    return _listen_response(cfg, which, station_id)


def _autostart_streams(doc):
    """Автозапуск станций с включённым переключателем «Автостарт при загрузке».

    Работает в фоне после старта панели: при перезагрузке хоста или рестарте
    Docker поднимаем те потоки, которые оператор пометил автостартом.
    Первые попытки могут упасть, пока Docker ещё поднимается, — ретраим."""
    stations = [s for s in doc.get("streams", [])
                if (s.get("autostart") or {}).get("enabled")]
    if not stations:
        return
    time.sleep(3)  # дать Docker/entrypoint подняться
    for st in stations:
        cfg = station_runtime_config(st, doc["settings"])
        for attempt in range(1, 4):
            try:
                ok, msg = get_manager(st["id"]).start(cfg)
            except Exception as exc:  # noqa: BLE001 — автозапуск не должен ронять панель
                ok, msg = False, str(exc)
            if ok or "уже запущен" in msg:
                print("[autostart] {}: запущен".format(st["id"]), flush=True)
                break
            print("[autostart] {}: попытка {}/3 — {}".format(st["id"], attempt, msg),
                  flush=True)
            if attempt < 3:
                time.sleep(5)


def main():
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8770"))
    doc = load_streams()
    cfg = station_runtime_config(doc["streams"][0], doc["settings"]) if doc["streams"] else {"ffmpeg_path": ""}
    path, version = find_ffmpeg(cfg)
    print("=" * 60)
    print("  Мультипоточная обработка | панель управления")
    print("  Откройте в браузере: http://{}:{}".format(host, port))
    print("  Станций в реестре: {}".format(len(doc["streams"])))
    threading.Thread(target=_autostart_streams, args=(doc,), daemon=True).start()
    # Фоновый сбор нагрузки (CPU/RAM хоста, CPU/RAM воркеров) в лог с
    # почасовой ротацией и хранением 6 часов — для диагностики эфирных
    # инцидентов по соотношению с нагрузкой.
    stop_metrics = metrics.start_metrics_logger()
    if stop_metrics is not None:
        print("  Метрики нагрузки: {}/ (раз в {} с, хранение {} ч)".format(
            metrics.DEFAULT_LOG_DIR, metrics.DEFAULT_INTERVAL,
            metrics.DEFAULT_KEEP_HOURS))
    if path:
        print("  FFmpeg: {} ({})".format(path, version or "версия не определена"))
    else:
        print("  ВНИМАНИЕ: ffmpeg не найден. Установите FFmpeg или укажите")
        print("  путь к ffmpeg.exe в настройках панели.")
    print("=" * 60)
    app.run(host=host, port=port, threaded=True)


if __name__ == "__main__":
    main()
