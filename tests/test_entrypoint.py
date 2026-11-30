"""Тесты entrypoint панели: получение образов воркера и анализатора (мок Docker API).

Приоритет: локальный образ → pull из реестра (+retag) → сборка из контекста.
"""

import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "app"


def load_entrypoint():
    spec = importlib.util.spec_from_file_location("entrypoint", APP_DIR / "entrypoint.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeImage:
    def __init__(self):
        self.tags = []

    def tag(self, name):
        self.tags.append(name)
        return True


class FakeImages:
    def __init__(self, present, pull_error=None):
        self.present = present
        self.pull_error = pull_error
        self.build_calls = []
        self.pull_calls = []

    def get(self, name):
        import docker.errors
        if name in self.present:
            return FakeImage()
        raise docker.errors.ImageNotFound("no such image")

    def pull(self, name):
        self.pull_calls.append(name)
        if self.pull_error:
            raise self.pull_error
        self.last_pulled = FakeImage()
        return self.last_pulled

    def build(self, **kwargs):
        self.build_calls.append(kwargs)
        return (object(), [])


class FakeClient:
    def __init__(self, present=(), pull_error=None):
        self.images = FakeImages(set(present), pull_error=pull_error)


class EnsureImageTestMixin:
    entrypoint = None  # подставляется в setUp

    image = "audio-worker:2.4.2"
    registry = "ghcr.io/x/y:2.4.2"
    kind_word = "воркера"           # слово из логов
    build_context_rel = "worker"    # каталог контекста в репозитории
    expect_arcname = "."            # имя каталога контекста в tar
    expect_dockerfile = None        # путь Dockerfile внутри контекста

    def ensure(self, image, registry_image, client, log):
        raise NotImplementedError

    def test_image_present_no_pull_no_build(self):
        client = FakeClient(present=[self.image])
        logs = []
        ok = self.ensure(self.image, self.registry, client, logs.append)
        self.assertTrue(ok)
        self.assertEqual(client.images.pull_calls, [])
        self.assertEqual(client.images.build_calls, [])
        self.assertTrue(any("уже есть" in line for line in logs))

    def test_missing_pulls_and_retags(self):
        client = FakeClient()
        ok = self.ensure(self.image, self.registry, client, lambda line: None)
        self.assertTrue(ok)
        self.assertEqual(client.images.pull_calls, [self.registry])
        self.assertEqual(client.images.build_calls, [])
        # после pull локальное имя ставится тегом на скачанный образ
        self.assertEqual(client.images.last_pulled.tags, [self.image])

    def test_missing_pull_same_name_no_retag(self):
        client = FakeClient()
        ok = self.ensure(self.registry, self.registry, client, lambda line: None)
        self.assertTrue(ok)
        self.assertEqual(client.images.pull_calls, [self.registry])
        # имена совпадают — ретег не нужен
        self.assertEqual(client.images.last_pulled.tags, [])

    def test_pull_failure_falls_back_to_build(self):
        client = FakeClient(pull_error=RuntimeError("registry down"))
        ctx = str(Path(__file__).resolve().parents[1] / self.build_context_rel)
        with mock.patch.object(self.entrypoint, self.context_attr, ctx):
            ok = self.ensure("{}.9.9.9".format(self.image.rsplit(":", 1)[0]),
                             "ghcr.io/x/y:9.9.9", client, lambda line: None)
        self.assertTrue(ok)
        self.assertEqual(client.images.pull_calls, ["ghcr.io/x/y:9.9.9"])
        self.assertEqual(len(client.images.build_calls), 1)
        call = client.images.build_calls[0]
        self.assertEqual(call["tag"], "{}.9.9.9".format(self.image.rsplit(":", 1)[0]))
        self.assertTrue(call["custom_context"])
        # Контекст ушёл tar-потоком с ожидаемым корневым каталогом.
        import tarfile
        call["fileobj"].seek(0)
        with tarfile.open(fileobj=call["fileobj"]) as tar:
            names = tar.getnames()
        if self.expect_arcname == ".":
            self.assertIn("./Dockerfile", names)
        else:
            self.assertIn("{}/Dockerfile".format(self.expect_arcname), names)

    def test_no_registry_image_builds_directly(self):
        client = FakeClient()
        ctx = str(Path(__file__).resolve().parents[1] / self.build_context_rel)
        with mock.patch.object(self.entrypoint, self.context_attr, ctx):
            ok = self.ensure("{}.9.9.9".format(self.image.rsplit(":", 1)[0]),
                             None, client, lambda line: None)
        self.assertTrue(ok)
        self.assertEqual(client.images.pull_calls, [])
        self.assertEqual(len(client.images.build_calls), 1)
        if self.expect_dockerfile:
            self.assertEqual(client.images.build_calls[0]["dockerfile"],
                             self.expect_dockerfile)

    def test_build_error_propagates_after_pull_failure(self):
        class BrokenImages(FakeImages):
            def build(self, **kwargs):
                raise RuntimeError("boom")

        client = FakeClient(pull_error=RuntimeError("registry down"))
        client.images = BrokenImages(set(), pull_error=RuntimeError("registry down"))
        ctx = str(Path(__file__).resolve().parents[1] / self.build_context_rel)
        with mock.patch.object(self.entrypoint, self.context_attr, ctx):
            with self.assertRaises(RuntimeError):
                self.ensure(self.image, self.registry, client, lambda line: None)


class EnsureWorkerImageTest(EnsureImageTestMixin, unittest.TestCase):
    def setUp(self):
        self.entrypoint = load_entrypoint()
        self.context_attr = "WORKER_BUILD_CONTEXT"

    def ensure(self, image, registry_image, client, log):
        return self.entrypoint.ensure_worker_image(
            image, registry_image=registry_image, client=client, log=log)


class EnsureAnalyzerImageTest(EnsureImageTestMixin, unittest.TestCase):
    def setUp(self):
        self.entrypoint = load_entrypoint()
        self.context_attr = "ANALYZER_BUILD_CONTEXT"
        self.image = "audio-analyzer:2.0-panel"
        self.kind_word = "анализатора"
        # В образе панели /analyzer_build — содержимое analyzer/: entrypoint
        # упаковывает его в tar под именем «analyzer».
        self.build_context_rel = "analyzer"
        self.expect_arcname = "analyzer"
        self.expect_dockerfile = "analyzer/Dockerfile"

    def ensure(self, image, registry_image, client, log):
        return self.entrypoint.ensure_analyzer_image(
            image, registry_image=registry_image, client=client, log=log)


class MainFlagTest(unittest.TestCase):
    def setUp(self):
        self.entrypoint = load_entrypoint()

    def _run_main(self, env):
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(self.entrypoint, "ensure_worker_image") as ensure_w, \
             mock.patch.object(self.entrypoint, "ensure_analyzer_image") as ensure_a, \
             mock.patch("os.execvp") as execvp:
            self.entrypoint.main()
        return ensure_w, ensure_a, execvp

    def _clean_env(self, **extra):
        env = {k: v for k, v in os.environ.items()}
        for key in ("WORKER_AUTO_BUILD", "ANALYZER_AUTO_BUILD",
                    "WORKER_IMAGE", "WORKER_REGISTRY_IMAGE",
                    "ANALYZER_IMAGE", "ANALYZER_REGISTRY_IMAGE"):
            env.pop(key, None)
        env.update(extra)
        return env

    def test_autobuild_on_by_default(self):
        ensure_w, ensure_a, execvp = self._run_main(self._clean_env())
        ensure_w.assert_called_once_with(
            "audio-worker:2.4.2",
            registry_image=self.entrypoint.DEFAULT_REGISTRY_IMAGE)
        ensure_a.assert_called_once_with(
            "audio-analyzer:2.0-panel",
            registry_image=self.entrypoint.DEFAULT_ANALYZER_REGISTRY_IMAGE)
        execvp.assert_called_once_with("python", ["python", "app.py"])

    def test_registry_images_from_env(self):
        env = self._clean_env(WORKER_REGISTRY_IMAGE="ghcr.io/acme/w:1.0",
                              ANALYZER_REGISTRY_IMAGE="ghcr.io/acme/a:3.0")
        ensure_w, ensure_a, _ = self._run_main(env)
        ensure_w.assert_called_once_with(
            "audio-worker:2.4.2", registry_image="ghcr.io/acme/w:1.0")
        ensure_a.assert_called_once_with(
            "audio-analyzer:2.0-panel", registry_image="ghcr.io/acme/a:3.0")

    def test_autobuild_disabled_by_env(self):
        ensure_w, ensure_a, execvp = self._run_main(self._clean_env(WORKER_AUTO_BUILD="0"))
        ensure_w.assert_not_called()
        ensure_a.assert_not_called()
        execvp.assert_called_once_with("python", ["python", "app.py"])

    def test_analyzer_autobuild_disabled_separately(self):
        ensure_w, ensure_a, _ = self._run_main(self._clean_env(ANALYZER_AUTO_BUILD="0"))
        ensure_w.assert_called_once()
        ensure_a.assert_not_called()

    def test_autobuild_failure_does_not_block_panel(self):
        with mock.patch.dict(os.environ, self._clean_env(), clear=False), \
             mock.patch.object(self.entrypoint, "ensure_worker_image",
                               side_effect=RuntimeError("no docker")), \
             mock.patch.object(self.entrypoint, "ensure_analyzer_image",
                               side_effect=RuntimeError("no docker")), \
             mock.patch("os.execvp") as execvp:
            self.entrypoint.main()
        execvp.assert_called_once_with("python", ["python", "app.py"])


if __name__ == "__main__":
    unittest.main()
