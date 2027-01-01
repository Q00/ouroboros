"""Preview or explicitly send one public criterion to Bivia."""

import argparse
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import sys

from ouroboros.core.seed import Seed
from ouroboros.core.seed_contract import SeedContract

BASE = Path(__file__).resolve().parent
MAX_RESPONSE = 65536
TIMEOUT = 10


class ExampleError(Exception):
    """A sanitized error suitable for displaying to the user."""


def request_bytes(seed_path, evidence_path, index):
    """Build only the selected contract criterion and its public evidence."""
    try:
        seed = Seed.model_validate(json.loads(Path(seed_path).read_text(encoding="utf-8")))
        criteria = SeedContract.from_seed(seed).acceptance_criteria
        evidence = json.loads(Path(evidence_path).read_text(encoding="utf-8"))
        if not isinstance(index, int) or index < 1 or index > len(criteria):
            raise ExampleError("Criterion index is out of range")
        criterion = criteria[index - 1]
        if criteria.count(criterion) != 1 or not criterion.strip():
            raise ExampleError("Criterion must be unique and nonempty")
        if not isinstance(evidence, list):
            raise ExampleError("Evidence must be a list")
        matches = [
            item
            for item in evidence
            if isinstance(item, dict) and item.get("criterion") == criterion
        ]
        if (
            len(matches) != 1
            or not isinstance(matches[0].get("evidence"), str)
            or not matches[0]["evidence"].strip()
        ):
            raise ExampleError("A unique nonempty evidence entry is required")
        payload = {
            "state": {"criterion": criterion, "evidence": matches[0]["evidence"]},
            "question": "Is the evidence consistent with the acceptance criterion?",
            "outcomes": ["consistent", "conflicting"],
            "allow_abstain": True,
            "mode": "deep",
        }
        return json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")
    except ExampleError:
        raise
    except (OSError, ValueError, TypeError, KeyError):
        raise ExampleError("Invalid seed or evidence input") from None


def validate_response(raw):
    """Validate the dec-1 decision envelope and return an advisory label."""
    try:

        def unique_pairs(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("duplicate key")
                result[key] = value
            return result

        data = json.loads(
            raw,
            object_pairs_hook=unique_pairs,
            parse_constant=lambda _: (_ for _ in ()).throw(ValueError()),
        )
        if (
            not isinstance(data, dict)
            or data.get("type") not in ("decide", "choice")
            or data.get("mode") != "deep"
        ):
            raise ValueError
        status = data.get("status")
        if "value" not in data:
            raise ValueError
        value = data["value"]
        if status == "answered" and value in ("consistent", "conflicting"):
            return value
        if status == "abstained" and value is None:
            return "abstained"
        raise ValueError
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ExampleError("Invalid Bivia response") from None


def send_request(body, key, connection_factory=http.client.HTTPSConnection):
    """Send once, without redirects or retries; never expose response errors."""
    connection = None
    try:
        connection = connection_factory("api.articul8.ai", timeout=TIMEOUT)
        connection.request(
            "POST",
            "/bivia/decide",
            body=body,
            headers={
                "Authorization": "Bearer " + key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        response = connection.getresponse()
        if response.status != 200:
            raise ExampleError("Bivia request failed")
        raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise ExampleError("Bivia response too large")
        return validate_response(raw)
    except ExampleError:
        raise
    except (OSError, http.client.HTTPException, ValueError):
        raise ExampleError("Bivia request failed") from None
    finally:
        if connection is not None:
            connection.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seed", default=BASE / "seed.json")
    parser.add_argument("--evidence", default=BASE / "evidence.json")
    parser.add_argument(
        "--criterion", type=int, required=True, help="1-based contract criterion index"
    )
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--sha256", help="hash of the reviewed canonical request")
    args = parser.parse_args(argv)
    try:
        body = request_bytes(args.seed, args.evidence, args.criterion)
        digest = hashlib.sha256(body).hexdigest()
        print("Canonical JSON:", body.decode("utf-8"))
        print("SHA-256:", digest)
        if args.send:
            if (
                not args.sha256
                or not re.fullmatch(r"[0-9a-f]{64}", args.sha256)
                or not hmac.compare_digest(args.sha256, digest)
            ):
                raise ExampleError("Matching preview SHA-256 required")
            key = os.environ.get("A8_API_KEY")
            if not key or not key.strip():
                raise ExampleError("A8_API_KEY is required")
            result = send_request(body, key)
            print("Advisory outcome:", result)
        return 0
    except ExampleError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
