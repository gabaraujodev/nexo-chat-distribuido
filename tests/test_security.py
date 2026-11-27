"""Testes de senha/token sem mocks do algoritmo criptográfico."""

import base64
import time
import unittest

import jwt

from backend.security import (JWT_AUDIENCE, JWT_ISSUER, PBKDF2_ITERATIONS,
                              decode_token, hash_password, issue_token, verify_password)


class PasswordTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password = "SenhaDeTeste_2026!"
        cls.encoded = hash_password(cls.password)

    def test_password_round_trip_and_wrong_password(self):
        self.assertTrue(verify_password(self.password, self.encoded))
        self.assertFalse(verify_password("SenhaErrada_2026!", self.encoded))

    def test_random_salt_and_no_plaintext_storage(self):
        other = hash_password(self.password)
        self.assertNotEqual(other, self.encoded)
        self.assertNotIn(self.password, self.encoded)
        algorithm, iterations, salt, digest = self.encoded.split("$")
        self.assertEqual(algorithm, "pbkdf2_sha256")
        self.assertEqual(int(iterations), PBKDF2_ITERATIONS)
        self.assertGreaterEqual(len(base64.b64decode(salt)), 16)
        self.assertEqual(len(base64.b64decode(digest)), 32)

    def test_malformed_hash_is_rejected(self):
        for encoded in ("", "texto", "other$600000$YWJj$YWJj", "pbkdf2_sha256$1$YWJj$YWJj",
                        "pbkdf2_sha256$600000$%%%$%%%", "pbkdf2_sha256$abc$YWJj$YWJj"):
            with self.subTest(encoded=encoded):
                self.assertFalse(verify_password(self.password, encoded))


class TokenTests(unittest.TestCase):
    secret = "segredo_unicamente_dos_testes_" * 2

    def test_valid_token_has_required_identity(self):
        token = issue_token("user-test", self.secret)
        claims = decode_token(token, self.secret)
        self.assertEqual(claims["sub"], "user-test")
        self.assertEqual(claims["iss"], JWT_ISSUER)
        self.assertEqual(claims["aud"], JWT_AUDIENCE)

    def test_wrong_secret_and_modified_payload_are_rejected(self):
        token = issue_token("user-test", self.secret)
        with self.assertRaises(jwt.InvalidTokenError):
            decode_token(token, "outro_segredo_" * 4)
        header, payload, signature = token.split(".")
        replacement = base64.urlsafe_b64encode(b'{"sub":"intruso"}').decode().rstrip("=")
        with self.assertRaises(jwt.InvalidTokenError):
            decode_token(".".join((header, replacement, signature)), self.secret)

    def test_expired_token_is_rejected(self):
        with self.assertRaises(jwt.ExpiredSignatureError):
            decode_token(issue_token("user-test", self.secret, ttl=-1), self.secret)

    def test_wrong_audience_issuer_missing_claim_and_none_algorithm(self):
        base = decode_token(issue_token("user-test", self.secret), self.secret)
        for change in ({"aud": "outra-app"}, {"iss": "outro-emissor"}, {"sub": ""}):
            with self.subTest(change=change), self.assertRaises(jwt.InvalidTokenError):
                decode_token(jwt.encode(base | change, self.secret, algorithm="HS256"), self.secret)
        base.pop("jti")
        with self.assertRaises(jwt.InvalidTokenError):
            decode_token(jwt.encode(base, self.secret, algorithm="HS256"), self.secret)
        with self.assertRaises(jwt.InvalidTokenError):
            decode_token(jwt.encode(base, key="", algorithm="none"), self.secret)


if __name__ == "__main__":
    unittest.main()
