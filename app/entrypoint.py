"""Точка входа контейнера панели: обеспечение образов воркера и анализатора,
затем app.py.

Если образа воркера (WORKER_IMAGE) в демоне нет, сначала пытается скачать
его из реестра (WORKER_REGISTRY_IMAGE, по умолчанию GHCR проекта) и
перетегировать в локальное имя; реестр недоступен — собирает из зашитого
в образ панели контекста /worker_build (tar-поток уходит демону через
docker.sock — хостовые пути не нужны). Отключается WORKER_AUTO_BUILD=0.
Сбой не роняет панель: образ можно собрать/скачать вручную позже.

Анализатор (ANALYZER_IMAGE, кнопка «Анализ уровня и громкости») —
то же самое из /analyzer_build, флаг ANALYZER_AUTO_BUILD (по умолчанию
наследует WORKER_AUTO_BUILD).
"""

import io
import os
import sys
import tarfile

WORKER_BUILD_CONTEXT = "/worker_build"
ANALYZER_BUILD_CONTEXT = "/analyzer_build"
DEFAULT_REGISTRY_IMAGE = "ghcr.io/svaganov/audio-worker:2.4.2"
DEFAULT_ANALYZER_REGISTRY_IMAGE = "ghcr.io/svaganov/audio-analyzer:2.0-panel"


def _log(line):
    """Лог entrypoint с немедленным сбросом: stdout буферизуется при выводе
    в pipe, а os.execvp ниже заменит процесс, не сбросив буфер — без
    flush строки «уже есть / скачан / собран» терялись бы из docker logs."""
    print(line, flush=True)


def _ensure_image(kind, image, registry_image, build_context,
                  build_arcname=".", dockerfile=None, client=None, log=_log):
    """Общая логика: локальный образ → pull из реестра (+retag) → сборка.

    Возвращает True, если образ есть (получен любым способом).
    Ошибка сборки пробрасывается (после исчерпания остальных путей);
    ошибка pull — нет, она лишь переключает на сборку.
    build_arcname — имя каталога контекста в tar-потоке; dockerfile — путь
    к Dockerfile внутри контекста (по умолчанию «Dockerfile» в корне).
    client подставляется в тестах (мок Docker API).
    """
    if client is None:
        import docker
        client = docker.from_env()
    import docker.errors
    try:
        client.images.get(image)
        log("[entrypoint] образ {} {} уже есть".format(kind, image))
        return True
    except docker.errors.ImageNotFound:
        pass

    if registry_image:
        try:
            log("[entrypoint] скачиваю образ {} {} ...".format(kind, registry_image))
            pulled = client.images.pull(registry_image)
            if registry_image != image:
                pulled.tag(image)
            log("[entrypoint] образ {} {} скачан из реестра".format(kind, registry_image))
            return True
        except Exception as exc:
            log("[entrypoint] реестр недоступен ({}), пробую собрать локально".format(exc))

    log("[entrypoint] собираю образ {} {} из {} ...".format(kind, image, build_context))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        tar.add(build_context, arcname=build_arcname)
    buf.seek(0)
    build_kwargs = dict(fileobj=buf, custom_context=True, tag=image, rm=True)
    if dockerfile:
        build_kwargs["dockerfile"] = dockerfile
    client.images.build(**build_kwargs)
    log("[entrypoint] образ {} {} собран".format(kind, image))
    return True


def ensure_worker_image(image, registry_image=None, client=None, log=_log):
    """Обеспечивает образ воркера: pull из реестра или сборка из контекста."""
    return _ensure_image("воркера", image, registry_image,
                         WORKER_BUILD_CONTEXT, client=client, log=log)


def ensure_analyzer_image(image, registry_image=None, client=None, log=_log):
    """Обеспечивает образ анализатора: pull из реестра или сборка из контекста.

    Контекст /analyzer_build содержит каталог analyzer/ репозитория;
    Dockerfile анализатора лежит внутри него (analyzer/Dockerfile), а его
    инструкции COPY ждут analyzer/ в корне контекста — поэтому в tar
    каталог идёт под именем «analyzer», а dockerfile указывает внутрь."""
    return _ensure_image("анализатора", image, registry_image,
                         ANALYZER_BUILD_CONTEXT,
                         build_arcname="analyzer", dockerfile="analyzer/Dockerfile",
                         client=client, log=log)


def _auto_build_enabled(specific_flag):
    """Флаг автополучения образа: свой (ANALYZER_AUTO_BUILD) или общий
    наследуемый (WORKER_AUTO_BUILD, по умолчанию включён)."""
    specific = os.environ.get(specific_flag)
    if specific is not None:
        return specific != "0"
    return os.environ.get("WORKER_AUTO_BUILD", "1") != "0"


def main():
    worker_image = os.environ.get("WORKER_IMAGE", "audio-worker:2.4.2")
    worker_registry = os.environ.get("WORKER_REGISTRY_IMAGE", DEFAULT_REGISTRY_IMAGE)
    if _auto_build_enabled("WORKER_AUTO_BUILD"):
        try:
            ensure_worker_image(worker_image, registry_image=worker_registry)
        except Exception as exc:
            print("[entrypoint] получение образа воркера не удалось: {}".format(exc),
                  file=sys.stderr)
            print("[entrypoint] панель стартует; получите образ вручную: "
                  "docker pull {} или docker build -t {} <repo>/worker".format(
                      worker_registry, worker_image), file=sys.stderr)

    analyzer_image = os.environ.get("ANALYZER_IMAGE", "audio-analyzer:2.0-panel")
    analyzer_registry = os.environ.get("ANALYZER_REGISTRY_IMAGE",
                                       DEFAULT_ANALYZER_REGISTRY_IMAGE)
    if _auto_build_enabled("ANALYZER_AUTO_BUILD"):
        try:
            ensure_analyzer_image(analyzer_image, registry_image=analyzer_registry)
        except Exception as exc:
            print("[entrypoint] получение образа анализатора не удалось: {}".format(exc),
                  file=sys.stderr)
            print("[entrypoint] панель стартует; получите образ вручную: "
                  "docker pull {} или docker build -f analyzer/Dockerfile "
                  "-t {} .".format(analyzer_registry, analyzer_image), file=sys.stderr)

    os.execvp("python", ["python", "app.py"])


if __name__ == "__main__":
    main()
