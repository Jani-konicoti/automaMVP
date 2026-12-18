import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import main as core


class PaghePresentationTests(unittest.TestCase):
    def setUp(self):
        temp_dir = self.enterContext(tempfile.TemporaryDirectory(ignore_cleanup_errors=True))
        self.enterContext(patch.object(core, "DB_PATH", Path(temp_dir) / "app.sqlite3"))
        self.enterContext(patch.object(core, "PAGHE_AUTO_LOGIN", True))
        self.enterContext(patch.object(core, "presentation_agent_id", return_value="agent_paghe"))
        self.client = TestClient(core.app)
        self.headers = {"X-CP-Presentation": "paghe"}

    def login(self, username="maria@cpweb.it"):
        return self.client.post("/api/auth/paghe", json={"username": username})

    def test_creates_and_reuses_an_isolated_account(self):
        first = self.login()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["id"], self.login("MARIA@cpweb.it").json()["id"])
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)
        self.assertEqual(self.client.get("/api/auth/me", headers=self.headers).status_code, 200)
        self.assertEqual(self.client.get("/api/usage", headers=self.headers).status_code, 403)
        self.assertEqual(self.client.get("/api/vector-store/search?q=prova", headers=self.headers).status_code, 403)
        other_agent = "/api/elevenlabs/conversation-token?flow=presentazione&agent_id=agent_altro"
        self.assertEqual(self.client.get(other_agent, headers=self.headers).status_code, 403)
        self.assertEqual(self.client.post("/api/auth/login", json={
            "username": "maria@cpweb.it", "password": "Cambiami24!",
        }).status_code, 401)
        self.assertEqual(self.login("admin").status_code, 403)

    def test_paghe_scope_and_usage_attribution(self):
        self.assertEqual(self.login().status_code, 200)
        with sqlite3.connect(core.DB_PATH) as conn:
            now = core.utc_now()
            areas = [conn.execute(
                "INSERT INTO knowledge_areas (tenant_id, name, created_at, updated_at) VALUES (1, ?, ?, ?)",
                (name, now, now),
            ).lastrowid for name in ("Paghe", "Note cliente e Circolari", "Paghe Web", "CPeople")]
        tree = self.client.get("/api/knowledge-tree", headers=self.headers).json()
        self.assertEqual({area["name"] for area in tree["areas"]}, {"Paghe", "Note cliente e Circolari"})
        payload = {"channel": "presentation", "origin": "web", "agent_id": "agent_paghe"}
        self.assertEqual(self.client.post("/api/usage/sessions", headers=self.headers,
                                          json={**payload, "source": f"area:{areas[2]}"}).status_code, 403)
        event = self.client.post("/api/usage/sessions", headers=self.headers,
                                 json={**payload, "source": f"area:{areas[1]}"})
        self.assertEqual(event.status_code, 200, event.text)
        self.assertEqual(event.json()["operator_username"], "maria@cpweb.it")
        url = f"/api/usage/sessions/{event.json()['id']}"
        self.assertEqual(self.client.put(url, headers=self.headers, json={"status": "completed"}).status_code, 200)
        self.assertEqual(self.login("altro@cpweb.it").status_code, 200)
        self.assertEqual(self.client.put(url, headers=self.headers, json={"status": "completed"}).status_code, 404)
