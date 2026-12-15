import gc
import hashlib
import hmac
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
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
            conn.execute("""INSERT INTO inbound_demo_configs (tenant_id, number, agent_id, source, transport, authentication)
                            VALUES (1, '+390444123456', 'agent_demo', 'document:9', 'tls', 'acl')""")
            conn.execute("UPDATE tenant_configs SET tool_webhook_secret = 'test-secret' WHERE tenant_id = 1")
        self.client = TestClient(core.app)
        self.addCleanup(gc.collect)

    def test_post_call_for_agent_without_existing_call_can_write(self):
        with sqlite3.connect(core.DB_PATH) as conn:
            conn.execute("UPDATE tenant_configs SET post_call_webhook_secret = 'post-call-test' WHERE tenant_id = 1")
        body = json.dumps({
            "type": "post_call_transcription",
            "data": {"agent_id": "agent_other", "conversation_id": "conv_new",
                     "transcript": [{"role": "agent", "message": "Buongiorno"}]},
        }).encode()
        timestamp = str(int(time.time()))
        signature = hmac.new(b"post-call-test", timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        response = self.client.post("/api/webhooks/elevenlabs/post-call", content=body,
                                    headers={"ElevenLabs-Signature": f"t={timestamp},v0={signature}"})
        self.assertEqual(response.status_code, 200)
        with sqlite3.connect(core.DB_PATH) as conn:
            self.assertEqual(conn.execute(
                "SELECT transcript_text FROM outbound_calls WHERE tenant_id = 1 AND conversation_id = 'conv_new'"
            ).fetchone(), ("Agente: Buongiorno",))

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

    def test_demo_scope_pinned_by_conversation_but_all_is_explicit(self):
        headers = {"X-JK-Automa-Key": "test-secret"}
        init = self.client.post("/api/tools/inbound-demo/initiation", headers=headers, json={
            "agent_id": "agent_demo", "conversation_id": "conv_1",
        })
        self.assertEqual(init.status_code, 200)
        with sqlite3.connect(core.DB_PATH) as conn:
            conn.execute("UPDATE inbound_demo_configs SET source = 'all' WHERE tenant_id = 1")
        with patch.object(core, "resolve_scope_sources", return_value=["demo.pdf"]), \
                patch.object(core, "search_vector_chunks", return_value=[]) as search:
            for conversation_id, expected in (("conv_1", "document:9"), ("conv_2", None), (None, None)):
                response = self.client.post("/api/tools/inbound-demo/search-knowledge", headers=headers, json={
                    "agent_id": "agent_demo", "conversation_id": conversation_id, "query": "azienda",
                })
                self.assertEqual(response.status_code, 200)
                search.assert_called_with("azienda", 4, expected)

    def test_initiation_only_greets_matching_caller_on_demo_agent(self):
        with sqlite3.connect(core.DB_PATH) as conn:
            conn.execute("INSERT INTO inbound_demo_contacts VALUES (1, '+393331234567', 'Mario')")
            conn.execute("INSERT INTO inbound_demo_contacts VALUES (2, '+393339999999', 'Luigi')")
        url = "/api/tools/inbound-demo/initiation"
        payload = {"caller_id": "0039 333 1234567", "agent_id": "agent_demo", "called_number": "+390444123456"}
        self.assertEqual(self.client.post(url, json=payload).status_code, 401)
        headers = {"X-JK-Automa-Key": "test-secret"}
        result = self.client.post(url, json=payload, headers=headers).json()
        self.assertIn("Buongiorno, Mario.", result["conversation_config_override"]["agent"]["first_message"])
        for overrides in ({"caller_id": "+393339999999"}, {"caller_id": None},
                          {"agent_id": "other"}, {"called_number": "+390444123999"}):
            result = self.client.post(url, json={**payload, **overrides}, headers=headers).json()
            self.assertNotIn("conversation_config_override", result)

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

    def test_clear_history_and_callbacks_are_independent_and_tenant_scoped(self):
        with sqlite3.connect(core.DB_PATH) as conn:
            conn.executemany("""
                INSERT INTO inbound_demo_calls (tenant_id, conversation_id, agent_id, outcome, completed_at, callback_status, transcript)
                VALUES (?, 'conversation', 'agent_demo', 'completed', '2026-12-04T10:00:00Z', 'pending', 'Agente: Ciao')
            """, [(1,), (2,)])
        with patch.object(core, "request_user", return_value=SimpleNamespace(role="admin", can_inbound=True)):
            calls = core.clear_inbound_demo("history", None)["calls"]
            self.assertEqual([(row["history_hidden"], row["callback_status"]) for row in calls], [(1, "pending")])
            self.assertEqual(core.clear_inbound_demo("callbacks", None)["calls"], [])
        with sqlite3.connect(core.DB_PATH) as conn:
            self.assertEqual(conn.execute(
                "SELECT history_hidden, callback_status, transcript FROM inbound_demo_calls ORDER BY tenant_id"
            ).fetchall(), [(1, "done", "Agente: Ciao"), (0, "pending", "Agente: Ciao")])

    def test_completed_demo_records_transcript_and_simulated_callback(self):
        with sqlite3.connect(core.DB_PATH) as conn:
            conn.execute("UPDATE inbound_demo_configs SET auto_callback = 1")
        data = {
            "agent_id": "agent_demo",
            "metadata": {"phone_call": {"external_number": "+393331234567"}},
            "transcript": [{"role": "agent", "message": "Buongiorno"}],
        }
        core.save_inbound_demo_call("conversation", data, "post_call_transcription", core.utc_now())
        with sqlite3.connect(core.DB_PATH) as conn:
            self.assertEqual(conn.execute("SELECT transcript, callback_status, simulated FROM inbound_demo_calls").fetchone(),
                             ("Agente: Buongiorno", "pending", 1))
            conn.execute("UPDATE inbound_demo_calls SET callback_status = 'done'")
        core.save_inbound_demo_call("conversation", data, "post_call_transcription", core.utc_now())
        with sqlite3.connect(core.DB_PATH) as conn:
            self.assertEqual(conn.execute("SELECT callback_status FROM inbound_demo_calls").fetchall(), [("done",)])
        self.assertEqual(self.client.get("/api/inbound-demo/calls/conversation/transcript").status_code, 401)
