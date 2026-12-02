# -*- coding: utf-8 -*-
"""Авторизация: роли «админ» (полный доступ) и «просмотр» (только чтение)."""

import json
import os
import unittest
from pathlib import Path

from test_app import PanelApiTest, panel


class AuthApiTest(PanelApiTest):
    """Наследует setUp с залогиненным админом и сидом станции station-1."""

    def test_login_page_and_guard(self):
        # /login открыт без авторизации (setUp уже залогинен — берём анонима)
        anon = panel.app.test_client()
        res = anon.get("/login")
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/html", res.headers.get("Content-Type", ""))
        # вошедшего на /login редиректит в панель
        self.assertEqual(self.client.get("/login").status_code, 302)

        # аноним: API отвечает 401, страница панели редиректит на /login
        res = anon.get("/api/streams")
        self.assertEqual(res.status_code, 401)
        res = anon.get("/")
        self.assertEqual(res.status_code, 302)
        self.assertIn("/login", res.headers["Location"])
        # статика доступна без входа
        self.assertEqual(anon.get("/static/app.js").status_code, 200)

    def test_login_wrong_credentials_rejected(self):
        anon = panel.app.test_client()
        res = anon.post("/login", json={"username": "admin", "password": "неверный"})
        self.assertEqual(res.status_code, 401)
        res = anon.get("/api/streams")
        self.assertEqual(res.status_code, 401)

    def test_login_success_and_me(self):
        anon = panel.app.test_client()
        res = anon.post("/login", json={"username": "admin", "password": "admin123"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json()["role"], "admin")
        res = anon.get("/api/me")
        self.assertEqual(res.status_code, 200)
        me = res.get_json()
        self.assertEqual(me["username"], "admin")
        self.assertTrue(me["default_passwords"])

    def test_viewer_can_read_but_not_write(self):
        viewer = panel.app.test_client()
        res = viewer.post("/login", json={"username": "user", "password": "user123"})
        self.assertEqual(res.status_code, 200)
        # чтение — можно
        self.assertEqual(viewer.get("/api/streams").status_code, 200)
        self.assertEqual(viewer.get("/api/streams/station-1/status").status_code, 200)
        self.assertEqual(viewer.get("/api/health").status_code, 200)
        # изменения — 403
        res = viewer.post("/api/streams", json={"name": "X"})
        self.assertEqual(res.status_code, 403)
        self.assertIn("администратор", res.get_json()["error"])
        self.assertEqual(viewer.post("/api/streams/station-1/start").status_code, 403)
        self.assertEqual(viewer.post("/api/streams/station-1/stop").status_code, 403)
        self.assertEqual(viewer.post("/api/streams/station-1/restart").status_code, 403)
        self.assertEqual(viewer.put("/api/streams/station-1", json={"name": "Y"}).status_code, 403)
        self.assertEqual(viewer.delete("/api/streams/station-1").status_code, 403)
        self.assertEqual(viewer.put("/api/settings", json={"ffmpeg_path": "x"}).status_code, 403)
        self.assertEqual(viewer.post("/api/streams/station-1/bypass", json={"bypass": True}).status_code, 403)

    def test_viewer_changes_own_password(self):
        viewer = panel.app.test_client()
        viewer.post("/login", json={"username": "user", "password": "user123"})
        res = viewer.post("/api/me/password",
                          json={"old_password": "неверный", "new_password": "newpass1"})
        self.assertEqual(res.status_code, 400)
        res = viewer.post("/api/me/password",
                          json={"old_password": "user123", "new_password": "newpass1"})
        self.assertEqual(res.status_code, 200, res.get_json())
        # старым паролем уже не войти, новым — входим
        anon = panel.app.test_client()
        self.assertEqual(anon.post("/login", json={"username": "user", "password": "user123"}).status_code, 401)
        self.assertEqual(anon.post("/login", json={"username": "user", "password": "newpass1"}).status_code, 200)

    def test_admin_change_password_clears_default_banner(self):
        # смена пароля админа гасит флаг стартовых паролей (user уже сменён в
        # другом тесте — порядок unittest-методов алфавитный, делаем независимо)
        other = panel.app.test_client()
        other.post("/login", json={"username": "user", "password": "user123"})
        other.post("/api/me/password", json={"old_password": "user123", "new_password": "userpw1"})
        me = self.client.get("/api/me").get_json()
        self.assertTrue(me["default_passwords"])  # админ ещё со стартовым
        res = self.client.post("/api/me/password",
                               json={"old_password": "admin123", "new_password": "adminpw1"})
        self.assertEqual(res.status_code, 200)
        me = self.client.get("/api/me").get_json()
        self.assertFalse(me["default_passwords"])
        # сессия прежняя, админские права на месте
        self.assertEqual(self.client.post("/api/streams", json={"name": "Z"}).status_code, 201)

    def test_password_minimum_length(self):
        res = self.client.post("/api/me/password",
                               json={"old_password": "admin123", "new_password": "123"})
        self.assertEqual(res.status_code, 400)

    def test_logout(self):
        res = self.client.post("/logout")
        self.assertEqual(res.status_code, 302)
        self.assertEqual(self.client.get("/api/me").status_code, 401)

    def test_auth_file_created_with_hashed_passwords(self):
        self.assertTrue(os.path.exists(panel.AUTH_PATH))
        doc = json.loads(Path(panel.AUTH_PATH).read_text(encoding="utf-8"))
        self.assertIn("secret", doc)
        self.assertEqual(doc["users"]["admin"]["role"], "admin")
        self.assertEqual(doc["users"]["user"]["role"], "viewer")
        # пароли не хранятся открытым текстом — только хэш
        self.assertNotIn("password", doc["users"]["admin"])
        self.assertTrue(doc["users"]["admin"]["password_hash"].startswith("scrypt:"))


if __name__ == "__main__":
    unittest.main()
