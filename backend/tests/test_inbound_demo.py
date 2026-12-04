import gc
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app import main as core


class InboundDemoTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db = patch.object(core, "DB_PATH", Path(directory.name) / "demo.sqlite")
        db.start()
        self.addCleanup(db.stop)
        core.ensure_storage()
        with sqlite3.connect(core.DB_PATH) as conn:
            conn.execute("INSERT INTO inbound_demo_configs VALUES (1, '+390444123456', 'agent_demo', 'document:9', 'tls', 'acl')")
            conn.execute("UPDATE tenant_configs SET tool_webhook_secret = 'test-secret' WHERE tenant_id = 1")
        self.client = TestClient(core.app)
        self.addCleanup(gc.collect)

    def test_demo_tool_fails_closed(self):
        url = "/api/tools/inbound-demo/search-knowledge"
        headers = {"X-JK-Automa-Key": "test-secret"}
        self.assertEqual(self.client.post(url, json={"query": "azienda"}, headers=headers).status_code, 403)
        with patch.object(core, "search_vector_chunks") as search:
            result = self.client.post(url, headers=headers, json={
                "query": "azienda", "agent_id": "agent_demo", "knowledge_source": "other.pdf",
            })
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json()["results"], [])
            search.assert_not_called()
        with patch.object(core, "resolve_scope_sources", return_value=["demo.pdf"]), \
                patch.object(core, "search_vector_chunks", return_value=[]) as search:
            self.client.post(url, headers=headers, json={
                "query": "azienda", "agent_id": "agent_demo", "knowledge_source": "other.pdf",
            })
            search.assert_called_once_with("azienda", 4, "document:9")

    def test_duplicate_events_do_not_duplicate_calls(self):
        data = {"agent_id": "agent_demo", "metadata": {"phone_call": {"external_number": "+393331234567"}}}
        for _ in range(2):
            core.save_inbound_demo_call("conversation", data, "post_call_transcription", core.utc_now())
        with sqlite3.connect(core.DB_PATH) as conn:
            self.assertEqual(conn.execute("SELECT tenant_id, caller, outcome FROM inbound_demo_calls").fetchall(),
                             [(1, "+393331234567", "completed")])
        token = core.CURRENT_TENANT_ID.set(2)
        try:
            self.assertIsNone(core.inbound_demo_config())
        finally:
            core.CURRENT_TENANT_ID.reset(token)
