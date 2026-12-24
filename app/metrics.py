# -*- coding: utf-8 -*-
"""Фоновый сбор нагрузки в ротируемый лог: CPU/RAM хоста, CPU/RAM воркеров.

Панель раз в METRICS_INTERVAL сек (по умолчанию 60) дописывает одну строку
в <каталог данных>/logs/metrics-YYYYMMDD-HH.log (в общем томе panel-data,
том же, где streams.json — файл доступен и с хоста). Файлы старше
METRICS_KEEP_HOURS часов (по умолчанию 6) удаляются: лог занимает ровно
последние N часов, накопления нет.

Хостовая нагрузка читается из /proc (внутри контейнера это данные ядра
хоста — /proc/stat и /proc/meminfo не изолированы), load average — тоже
хостовый (общее ядро). По воркерам — Docker API через сокет панели:
разовый stats() на контейнер с меткой audio-panel.station.

Зачем: диагностика эфирных инцидентов (например, волнообразного трафика
по выходам после ~суток работы) — по логу видно, совпала ли аномалия
с утилизацией CPU хоста или конкретного воркера.
"""

import os
import threading
import time

# Каталог данных панели — там же, где streams.json (STREAMS_PATH).
_DATA_DIR = os.path.dirname(os.environ.get("STREAMS_PATH", "/data/streams.json"))
DEFAULT_LOG_DIR = os.path.join(_DATA_DIR, "logs")
DEFAULT_INTERVAL = float(os.environ.get("METRICS_INTERVAL", "60"))
DEFAULT_KEEP_HOURS = float(os.environ.get("METRICS_KEEP_HOURS", "6"))

_started = False
_start_lock = threading.Lock()


def cpu_percent_between(prev, cur):
    """Утилизация CPU, %, между двумя снимками (idle, total) из /proc/stat.

    Первый снимок после старта даёт None (нет дельты).
    """
    if not prev or not cur:
        return None
    idle_delta = cur[0] - prev[0]
    total_delta = cur[1] - prev[1]
    if total_delta <= 0:
        return None
    busy = 1.0 - idle_delta / float(total_delta)
    return max(0.0, min(100.0, busy * 100.0))


def log_path_for(base_dir, now=None):
    """Имя файла метрик для момента now: почасовая ротация."""
    now = time.time() if now is None else now
    return os.path.join(
        base_dir, time.strftime("metrics-%Y%m%d-%H.log", time.localtime(now)))


def cleanup_old_logs(base_dir, keep_hours, now=None):
    """Удаляет metrics-*.log старше keep_hours часов. Возвращает список имён."""
    now = time.time() if now is None else now
    cutoff = now - keep_hours * 3600.0
    removed = []
    try:
        names = os.listdir(base_dir)
    except OSError:
        return removed
    for name in names:
        if not (name.startswith("metrics-") and name.endswith(".log")):
            continue
        path = os.path.join(base_dir, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.remove(path)
                removed.append(name)
        except OSError:
            pass
    return removed


def _read_cpu_times():
    with open("/proc/stat") as fh:
        fields = fh.readline().split()[1:]
    values = [int(v) for v in fields]
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return idle, sum(values)


def _read_mem_percent():
    total = available = None
    with open("/proc/meminfo") as fh:
        for line in fh:
            if line.startswith("MemTotal:"):
                total = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                available = int(line.split()[1])
    if not total or available is None:
        return None
    return (1.0 - available / float(total)) * 100.0


def _container_cpu_percent(st):
    try:
        cpu_stats = st["cpu_stats"]
        pre = st["precpu_stats"]
        cpu_delta = (cpu_stats["cpu_usage"]["total_usage"] -
                     pre["cpu_usage"]["total_usage"])
        sys_delta = cpu_stats["system_cpu_usage"] - pre["system_cpu_usage"]
        ncpu = cpu_stats.get("online_cpus")
        if not ncpu:
            percpu = cpu_stats["cpu_usage"].get("percpu_usage") or [1]
            ncpu = len(percpu)
        if sys_delta <= 0 or ncpu <= 0:
            return None
        return (cpu_delta / float(sys_delta)) * ncpu * 100.0
    except Exception:
        return None


def _worker_rows(client):
    rows = []
    try:
        containers = client.containers.list(
            filters={"label": "audio-panel.station"})
    except Exception:
        return rows
    for container in containers:
        sid = container.labels.get("audio-panel.station") or container.name
        try:
            st = container.stats(stream=False)
            cpu = _container_cpu_percent(st)
            usage = st.get("memory_stats", {}).get("usage")
            rows.append((sid, cpu, usage))
        except Exception:
            rows.append((sid, None, None))
    return rows


def _fmt_percent(value):
    return "n/a" if value is None else "%.1f" % value


def _collect_line(prev_cpu, client=None):
    """Формирует одну строку метрик. Возвращает (строка, новый prev_cpu)."""
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    parts = [ts]
    cur_cpu = prev_cpu
    try:
        cur_cpu = _read_cpu_times()
        host_cpu = cpu_percent_between(prev_cpu, cur_cpu)
        load1 = os.getloadavg()[0]
        mem = _read_mem_percent()
        parts.append("host cpu=%s%% load1=%.2f mem=%s%%" % (
            _fmt_percent(host_cpu), load1, _fmt_percent(mem)))
    except (OSError, AttributeError):
        parts.append("host n/a")
    if client is not None:
        for sid, cpu, usage in _worker_rows(client):
            mem_mb = "n/a" if usage is None else str(int(usage / 1048576))
            parts.append("%s cpu=%s%% mem=%sMB" % (sid, _fmt_percent(cpu), mem_mb))
    return " | ".join(parts), cur_cpu


def _loop(log_dir, interval, keep_hours, stop_event):
    prev_cpu = None
    client = None
    try:
        import docker
        client = docker.from_env()
    except Exception:
        client = None
    while not stop_event.wait(interval):
        try:
            line, prev_cpu = _collect_line(prev_cpu, client)
            os.makedirs(log_dir, exist_ok=True)
            with open(log_path_for(log_dir), "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            cleanup_old_logs(log_dir, keep_hours)
        except Exception:
            # Сбор метрик — подсобная функция, он никогда не должен
            # влиять на работу панели.
            pass


_LINE_TS_FMT = "%Y-%m-%d %H:%M:%S"


def _parse_percent(token):
    """«12.3%» -> 12.3; «n/a%» и мусор -> None."""
    if token.endswith("%"):
        try:
            return float(token[:-1])
        except ValueError:
            return None
    return None


def _parse_line(line):
    """Парсит одну строку журнала в точку {t, host_cpu, load1, host_mem,
    workers: {sid: {cpu, mem_mb}}}. Битые сегменты пропускаются молча."""
    parts = line.split(" | ")
    if len(parts) < 2:
        return None
    try:
        t = time.mktime(time.strptime(parts[0].strip(), _LINE_TS_FMT))
    except (ValueError, OverflowError):
        return None
    point = {"t": t, "host_cpu": None, "load1": None,
             "host_mem": None, "workers": {}}
    for seg in parts[1:]:
        toks = seg.split()
        if not toks:
            continue
        if toks[0] == "host":
            for tok in toks[1:]:
                if tok.startswith("cpu="):
                    point["host_cpu"] = _parse_percent(tok[4:])
                elif tok.startswith("mem="):
                    point["host_mem"] = _parse_percent(tok[4:])
                elif tok.startswith("load1="):
                    try:
                        point["load1"] = float(tok[6:])
                    except ValueError:
                        pass
        else:
            sid, cpu, mem_mb = toks[0], None, None
            for tok in toks[1:]:
                if tok.startswith("cpu="):
                    cpu = _parse_percent(tok[4:])
                elif tok.startswith("mem=") and tok.endswith("MB"):
                    try:
                        mem_mb = int(tok[4:-2])
                    except ValueError:
                        pass
            point["workers"][sid] = {"cpu": cpu, "mem_mb": mem_mb}
    return point


def read_recent(log_dir=None, minutes=60, now=None):
    """Точки метрик за последние minutes минут из всех metrics-*.log
    каталога, отсортированные по времени. При недоступном каталоге — []."""
    log_dir = log_dir or DEFAULT_LOG_DIR
    now = time.time() if now is None else now
    cutoff = now - minutes * 60.0
    points = []
    try:
        names = sorted(os.listdir(log_dir))
    except OSError:
        return points
    for name in names:
        if not (name.startswith("metrics-") and name.endswith(".log")):
            continue
        try:
            with open(os.path.join(log_dir, name), encoding="utf-8") as fh:
                for line in fh:
                    point = _parse_line(line)
                    if point is not None and point["t"] >= cutoff:
                        points.append(point)
        except OSError:
            continue
    points.sort(key=lambda p: p["t"])
    return points


def host_mem_total_gb():
    """Полный объём RAM хоста, ГБ (из /proc/meminfo); None если недоступно."""
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) / 1048576.0
    except OSError:
        pass
    return None


def start_metrics_logger(log_dir=None, interval=None, keep_hours=None):
    """Запускает фоновый сбор метрик (один на процесс). Возвращает stop-событие
    или None, если сбор уже был запущен."""
    global _started
    with _start_lock:
        if _started:
            return None
        _started = True
    log_dir = log_dir or DEFAULT_LOG_DIR
    interval = DEFAULT_INTERVAL if interval is None else float(interval)
    keep_hours = DEFAULT_KEEP_HOURS if keep_hours is None else float(keep_hours)
    stop_event = threading.Event()
    thread = threading.Thread(
        target=_loop,
        args=(log_dir, interval, keep_hours, stop_event),
        daemon=True,
        name="metrics-logger",
    )
    thread.start()
    return stop_event
