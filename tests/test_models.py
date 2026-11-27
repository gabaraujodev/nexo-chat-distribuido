"""Validações compartilhadas precisam valer para HTTP e WebSocket."""

import unittest
from uuid import uuid4

from pydantic import ValidationError

from backend.models import GroupInput, MessageInput, RegisterInput


class ValidationTests(unittest.TestCase):
    def test_registration_trims_display_name_without_changing_password(self):
        account = RegisterInput(username="aluno_01", display_name="  Gabriel Barbosa  ", password=" senha123 ")
        self.assertEqual(account.display_name, "Gabriel Barbosa")
        self.assertEqual(account.password, " senha123 ")

    def test_invalid_username_password_and_extra_identity_are_rejected(self):
        base = {"username": "aluno_01", "display_name": "Aluno Um", "password": "senha123"}
        for patch in ({"username": "a"}, {"username": "User@"}, {"password": "curta"},
                      {"display_name": "  "}, {"is_admin": True}):
            with self.subTest(patch=patch), self.assertRaises(ValidationError):
                RegisterInput(**(base | patch))

    def test_message_blank_oversized_or_bad_identifier(self):
        base = {"content": "mensagem", "client_message_id": str(uuid4())}
        for patch in ({"content": " \n\t"}, {"content": "x" * 4001},
                      {"client_message_id": "nao-uuid"}, {"sender_id": "intruso"}):
            with self.subTest(patch=patch), self.assertRaises(ValidationError):
                MessageInput(**(base | patch))

    def test_message_preserves_text_and_linebreaks(self):
        text = "  Engenharia\nComputação 😊"
        self.assertEqual(MessageInput(content=text, client_message_id=uuid4()).content, text)

    def test_group_empty_name_and_empty_members_are_rejected(self):
        for values in ({"name": "  ", "member_ids": [uuid4()]}, {"name": "Grupo", "member_ids": []}):
            with self.subTest(values=values), self.assertRaises(ValidationError):
                GroupInput(**values)


if __name__ == "__main__":
    unittest.main()
