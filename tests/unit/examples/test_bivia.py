"""Offline contract tests for the Bivia example; no network is used."""

import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from examples.bivia import __main__ as bivia


class BiviaTests(unittest.TestCase):
    def setUp(self):
        self.seed = bivia.BASE / "seed.json"
        self.evidence = bivia.BASE / "evidence.json"
        self.body = bivia.request_bytes(self.seed, self.evidence, 1)
        self.digest = hashlib.sha256(self.body).hexdigest()

    def run_cli(self, args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = bivia.main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_canonical_preview_and_single_criterion(self):
        payload = json.loads(self.body)
        self.assertEqual(
            payload,
            {
                "state": {
                    "criterion": "A task can be added to the list.",
                    "evidence": "A public demonstration transcript shows adding a task and listing it.",
                },
                "question": "Is the evidence consistent with the acceptance criterion?",
                "outcomes": ["consistent", "conflicting"],
                "allow_abstain": True,
                "mode": "deep",
            },
        )
        self.assertNotIn(b"removed", self.body)
        self.assertEqual(
            self.body,
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(),
        )
        with patch.object(bivia, "send_request") as send:
            code, out, _ = self.run_cli(["--criterion", "1"])
        self.assertEqual(code, 0)
        self.assertIn(self.body.decode(), out)
        self.assertIn(self.digest, out)
        send.assert_not_called()

    def test_guarded_send_and_sanitized_key(self):
        with (
            patch.dict("os.environ", {"A8_API_KEY": "SECRET"}),
            patch.object(bivia, "send_request", return_value="consistent") as send,
        ):
            for args in (
                ["--criterion", "1", "--send"],
                ["--criterion", "1", "--send", "--sha256", "bad"],
                ["--criterion", "1", "--send", "--sha256", "é"],
            ):
                code, out, err = self.run_cli(args)
                self.assertEqual(code, 1)
                self.assertNotIn("SECRET", out + err)
            send.assert_not_called()
            code, out, err = self.run_cli(["--criterion", "1", "--send", "--sha256", self.digest])
            self.assertEqual(code, 0)
            self.assertIn("Advisory outcome: consistent", out)
            self.assertNotIn("SECRET", out + err)
            send.assert_called_once_with(self.body, "SECRET")
        with patch.dict("os.environ", {}, clear=True), patch.object(bivia, "send_request") as send:
            self.assertEqual(
                self.run_cli(["--criterion", "1", "--send", "--sha256", self.digest])[0], 1
            )
            send.assert_not_called()

    def test_missing_duplicate_and_empty_evidence_never_send(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "evidence.json"
            entry = {"criterion": "A task can be added to the list.", "evidence": "proof"}
            for records in ([], [entry, entry], [{**entry, "evidence": " "}]):
                path.write_text(json.dumps(records))
                with patch.object(bivia, "send_request") as send:
                    code, _, _ = self.run_cli(
                        [
                            "--criterion",
                            "1",
                            "--evidence",
                            str(path),
                            "--send",
                            "--sha256",
                            self.digest,
                        ]
                    )
                    self.assertEqual(code, 1)
                    send.assert_not_called()
        with self.assertRaises(bivia.ExampleError):
            bivia.request_bytes(self.seed, self.evidence, 0)

    def test_response_validation(self):
        for kind in ("decide", "choice"):
            for value in ("consistent", "conflicting"):
                self.assertEqual(
                    bivia.validate_response(
                        json.dumps(
                            {"type": kind, "mode": "deep", "status": "answered", "value": value}
                        )
                    ),
                    value,
                )
            self.assertEqual(
                bivia.validate_response(
                    json.dumps({"type": kind, "mode": "deep", "status": "abstained", "value": None})
                ),
                "abstained",
            )
        for data in (
            {},
            {"type": "choice", "mode": "deep", "status": "abstained", "value": "consistent"},
            {"type": "choice", "mode": "deep", "status": "answered", "value": None},
            {"type": "choice", "mode": "fast", "status": "answered", "value": "consistent"},
            {"type": "bad", "mode": "deep", "status": "answered", "value": "consistent"},
            {"type": "choice", "mode": "deep", "status": "abstained"},
        ):
            with self.assertRaises(bivia.ExampleError):
                bivia.validate_response(json.dumps(data))
        for raw in (b"not json", b'{"type":"choice","type":"decide"}', b"\xff"):
            with self.assertRaises(bivia.ExampleError):
                bivia.validate_response(raw)

    def test_transport_contract_and_errors(self):
        response = Mock(status=200)
        response.read.return_value = (
            b'{"type":"decide","mode":"deep","status":"answered","value":"conflicting"}'
        )
        connection = Mock()
        connection.getresponse.return_value = response
        factory = Mock(return_value=connection)
        self.assertEqual(bivia.send_request(self.body, "SECRET", factory), "conflicting")
        factory.assert_called_once_with("api.articul8.ai", timeout=bivia.TIMEOUT)
        connection.request.assert_called_once_with(
            "POST",
            "/bivia/decide",
            body=self.body,
            headers={
                "Authorization": "Bearer SECRET",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        response.read.assert_called_once_with(bivia.MAX_RESPONSE + 1)
        connection.close.assert_called_once()
        for status, raw in (
            (302, b"SECRET"),
            (500, b"SECRET"),
            (200, b"x" * (bivia.MAX_RESPONSE + 1)),
            (200, b"SECRET"),
        ):
            response.status, response.read.return_value = status, raw
            with self.assertRaises(bivia.ExampleError) as caught:
                bivia.send_request(self.body, "SECRET", factory)
            self.assertNotIn("SECRET", str(caught.exception))
        connection.request.side_effect = OSError("SECRET")
        with self.assertRaises(bivia.ExampleError) as caught:
            bivia.send_request(self.body, "SECRET", factory)
        self.assertNotIn("SECRET", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
