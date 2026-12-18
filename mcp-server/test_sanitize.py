"""
test_sanitize.py — direct coverage for the privacy firewall.

sanitize.py is the output boundary every response passes through, yet it had
no dedicated tests — TEST-001. These tests pin both the protection behavior
(real secrets must never pass through) and the utility behavior (innocent
numbers must survive), which is what makes the checksum-gated false-positive
fixes (SAN-001/SAN-002) safe to evolve.

Run: python mcp-server/test_sanitize.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sanitize  # noqa: E402

PASS = 0
FAIL = 0
FAILURES = []


def test(name: str, condition: bool, detail: str = ""):
    global PASS, FAIL
    if condition:
        PASS += 1
    else:
        FAIL += 1
        FAILURES.append(f"{name}: {detail}")


def redacted_in(text: str) -> bool:
    return sanitize.REDACTED in sanitize.redact(text) or "****" in sanitize.redact(text)


def survives(text: str) -> bool:
    return sanitize.redact(text) == text


print("\nA. Labeled secrets are always masked")

test("line-anchored password", redacted_in("password: hunter2"))
test("line-anchored api key", redacted_in("api_key: sk-abc123"))
test("markdown bold label", redacted_in("- **API Key**: sk-abc123"))
test("inline assignment", redacted_in("use password=hunter2 here"))
test("client secret", redacted_in("client_secret: abc123"))
test("bearer token", redacted_in("bearer_token: abc123"))
test("upi pin masked", redacted_in("upi pin: 1234"))
test("otp masked", redacted_in("otp: 482913"))
test("ssn label masked", redacted_in("ssn: 123-45-6789"))
test("idempotency — double run identical", (lambda once: sanitize.redact(once) == once)(sanitize.redact("password: hunter2")))

print("\nB. PEM private keys are removed entirely")

pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA7\n-----END RSA PRIVATE KEY-----"
out = sanitize.redact(pem)
test("pem body gone", "MIIEowIBAAKCAQEA7" not in out)
test("pem replaced with note", "private key removed" in out)

print("\nC. Number-pattern redaction fires on real secrets")

test("luhn-valid test card masked", not survives("card is 4111 1111 1111 1111 ok"), "visa test pan must be masked")
test("ssn shape masked", not survives("ssn 123-45-6789"))
# Verhoeff-valid aadhaar (generated with the same algorithm): 299912345354
test("verhoeff-valid aadhaar masked", not survives("aadhaar 2999 1234 5354"), "checksum-valid aadhaar must be masked")

print("\nD. False-positive class eliminated by checksum gates")

test("unix ms timestamp survives", survives("shipped at 1797524967610 today"), "13-digit ms timestamps are not cards")
test("random 16-digit order id survives", survives("order 7392018465027193"), "non-luhn digit strings are not cards")
test("random 12-digit order id survives", survives("order 739201846502"), "non-verhoeff digit strings are not aadhaar")
test("year-like clustering survives", survives("on 2024 0115 0930 we met"), "date fragments are not aadhaar")

print("\nE. Prose resilience")

test("plain sentence survives", survives("the session token rotation happens hourly"))
test("empty input safe", sanitize.redact("") == "")
test("none input safe", sanitize.redact(None) == "")


class FakePage:
    def __init__(self, stem="", folder="", tags=None, frontmatter=None, content=""):
        self.stem = stem
        self.folder = folder
        self.tags = tags or []
        self.frontmatter = frontmatter or {}
        self.content = content


print("\nF. Whole-page privacy gates")

test("secrets folder private", sanitize.is_private(FakePage(stem="x", folder="secrets")))
test("private tag private", sanitize.is_private(FakePage(stem="x", tags=["private"])))
test("frontmatter private:true", sanitize.is_private(FakePage(stem="x", frontmatter={"private": "true"})))
test("visibility private", sanitize.is_private(FakePage(stem="x", frontmatter={"visibility": "private"})))
test("stem passwords private", sanitize.is_private(FakePage(stem="passwords")))
test("normal page not private", not sanitize.is_private(FakePage(stem="recipes", folder="cooking")))
test("safe_content placeholder for private", "hidden by the" in sanitize.safe_content(FakePage(stem="x", folder="secrets", content="show me")))
test("safe_content redacts normal pages", "hunter2" not in sanitize.safe_content(FakePage(stem="recipes", content="password: hunter2")))

print(f"\n{'=' * 44}\n  Results: {PASS}/{PASS + FAIL} passed, {FAIL} failed")
if FAILURES:
    print("  failures:")
    for f in FAILURES:
        print("   -", f)
    sys.exit(1)
print("=" * 44)
