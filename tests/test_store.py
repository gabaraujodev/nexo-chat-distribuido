"""Invariantes reais de transação, acesso e concorrência em SQLite temporário."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from backend.settings import Settings
from backend.store import Repository, RepositoryError, create_app


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "chat.sqlite3")
        self.repo = Repository(self.path)
        self.repo.initialize()
        self.a = self.repo.create_user("aluno_a", "Aluno A", "hash_apenas_fixture_de_repositorio")
        self.b = self.repo.create_user("aluno_b", "Aluno B", "hash_apenas_fixture_de_repositorio")
        self.c = self.repo.create_user("aluno_c", "Aluno C", "hash_apenas_fixture_de_repositorio")

    def tearDown(self):
        self.tmp.cleanup()

    def assert_domain_error(self, status, function, *args, **kwargs):
        with self.assertRaises(RepositoryError) as captured:
            function(*args, **kwargs)
        self.assertEqual(captured.exception.status, status)

    def direct(self):
        return self.repo.create_direct(self.a["id"], self.b["id"])

    def test_public_users_do_not_expose_hash_and_duplicate_username_fails(self):
        self.assertNotIn("password_hash", self.repo.get_user(self.a["id"]))
        self.assertNotIn("password_hash", self.repo.search_users(self.a["id"])[0])
        self.assertIn("password_hash", self.repo.auth_user("aluno_a"))
        self.assert_domain_error(409, self.repo.create_user, "aluno_a", "Outro Nome", "hash")

    def test_private_pair_is_idempotent_under_concurrency(self):
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda i: self.repo.create_direct(
                self.a["id"] if i % 2 else self.b["id"],
                self.b["id"] if i % 2 else self.a["id"]), range(24)))
        self.assertEqual(len({c["id"] for c in results}), 1)
        self.assertEqual(len(self.repo.list_conversations(self.a["id"])), 1)
        self.assertEqual(len(self.repo.events()["events"]), 1)

    def test_group_members_are_unique_and_unknown_member_rolls_back(self):
        group = self.repo.create_group(self.a["id"], "  Grupo Um  ", [self.b["id"], self.b["id"], self.a["id"]])
        self.assertEqual(group["name"], "Grupo Um")
        self.assertEqual({u["id"] for u in group["members"]}, {self.a["id"], self.b["id"]})
        count = len(self.repo.list_conversations(self.a["id"]))
        self.assert_domain_error(404, self.repo.create_group, self.a["id"], "Inválido", [str(uuid4())])
        self.assertEqual(len(self.repo.list_conversations(self.a["id"])), count)

    def test_nonmember_cannot_read_or_send(self):
        cid = self.direct()["id"]
        self.assert_domain_error(403, self.repo.history, self.c["id"], cid)
        self.assert_domain_error(403, self.repo.send_message, self.c["id"], cid, "intrusão", str(uuid4()))
        self.assertEqual(self.repo.list_conversations(self.c["id"]), [])

    def test_message_and_event_commit_together_with_member_recipients(self):
        cid = self.direct()["id"]
        cursor = self.repo.events()["latest_event_id"]
        created = self.repo.send_message(self.a["id"], cid, "Olá\nComputação", str(uuid4()))
        self.assertFalse(created["duplicate"])
        rows = self.repo.history(self.b["id"], cid, after=0)["messages"]
        self.assertEqual(rows, [created["message"]])
        events = self.repo.events(after=cursor)["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["message"], created["message"])
        self.assertEqual(set(events[0]["recipients"]), {self.a["id"], self.b["id"]})
        self.assertEqual(self.repo.events(after=cursor)["events"], events)  # Outro consumidor lê o mesmo log.

    def test_failure_in_event_insert_rolls_back_message(self):
        cid = self.direct()["id"]
        cursor = self.repo.events()["latest_event_id"]
        with patch.object(self.repo, "append_event", side_effect=sqlite3.OperationalError("falha injetada")):
            with self.assertRaises(sqlite3.OperationalError):
                self.repo.send_message(self.a["id"], cid, "não pode persistir", str(uuid4()))
        self.assertEqual(self.repo.history(self.a["id"], cid, after=0)["messages"], [])
        self.assertEqual(self.repo.events()["latest_event_id"], cursor)

    def test_concurrent_retries_create_one_message_and_one_event(self):
        cid, key = self.direct()["id"], str(uuid4())
        cursor = self.repo.events()["latest_event_id"]
        with ThreadPoolExecutor(max_workers=12) as pool:
            values = list(pool.map(lambda _: self.repo.send_message(self.a["id"], cid, "repetição", key), range(24)))
        self.assertEqual(len({v["message"]["id"] for v in values}), 1)
        self.assertEqual(sum(not v["duplicate"] for v in values), 1)
        self.assertEqual(len(self.repo.events(after=cursor)["events"]), 1)

    def test_idempotency_key_cannot_change_content_or_conversation(self):
        cid, key = self.direct()["id"], str(uuid4())
        self.repo.send_message(self.a["id"], cid, "original", key)
        self.assert_domain_error(409, self.repo.send_message, self.a["id"], cid, "alterada", key)
        other = self.repo.create_group(self.a["id"], "Outro Grupo", [self.b["id"]])["id"]
        self.assert_domain_error(409, self.repo.send_message, self.a["id"], other, "original", key)
        self.assertFalse(self.repo.send_message(self.b["id"], cid, "outro remetente", key)["duplicate"])

    def test_history_pagination_no_gaps_and_restart_persistence(self):
        cid = self.direct()["id"]
        ids = [self.repo.send_message(self.a["id"], cid, f"Mensagem {i}", str(uuid4()))["message"]["id"] for i in range(107)]
        recovered, cursor = [], 0
        while True:
            page = self.repo.history(self.b["id"], cid, after=cursor, limit=17)
            recovered.extend(m["id"] for m in page["messages"])
            cursor = page["next_after"]
            if not page["has_more"]:
                break
        self.assertEqual(recovered, ids)
        reopened = Repository(self.path)
        reopened.initialize()
        latest = reopened.history(self.b["id"], cid, limit=10)
        self.assertEqual([m["id"] for m in latest["messages"]], ids[-10:])
        older = reopened.history(self.b["id"], cid, before=ids[-10], limit=10)
        self.assertEqual([m["id"] for m in older["messages"]], ids[-20:-10])
        self.assert_domain_error(422, self.repo.history, self.a["id"], cid, after=0, before=2)

    def test_invalid_message_and_self_conversation_are_rejected(self):
        self.assert_domain_error(422, self.repo.create_direct, self.a["id"], self.a["id"])
        cid = self.direct()["id"]
        for text, key in ((" \n", str(uuid4())), ("x" * 4001, str(uuid4())), ("válida", "não-uuid")):
            self.assert_domain_error(422, self.repo.send_message, self.a["id"], cid, text, key)


class InternalStoreHTTPTests(unittest.TestCase):
    def test_internal_endpoint_requires_service_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(store_url="http://unused", internal_token="interno_teste_" * 4,
                                jwt_secret="jwt_teste_" * 5, instance_id="store-test",
                                db_path=str(Path(tmp) / "db.sqlite3"))
            with TestClient(create_app(settings)) as client:
                self.assertEqual(client.get("/internal/events").status_code, 401)
                self.assertEqual(client.get("/internal/events", headers={"X-Internal-Token": "invalido"}).status_code, 401)
                allowed = client.get("/internal/events", headers={"X-Internal-Token": settings.internal_token})
                self.assertEqual(allowed.status_code, 200)
                self.assertEqual(allowed.headers["x-instance-id"], "store-test")
                self.assertNotIn(settings.internal_token, client.get("/health").text)


if __name__ == "__main__":
    unittest.main()
