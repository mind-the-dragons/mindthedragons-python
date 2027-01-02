# The filters, run against the lists of cases that every Hatchling and the ingest service share.
import json
import unittest
from pathlib import Path

from mindthedragons._observe import _model_said
from mindthedragons._filters import is_new_user, like_answer, model_name, plain_id, private_name, public_address, safe_reason, safe_value

HERE = Path(__file__).resolve().parent


def cases(name):
    for folder in (HERE / "cases", HERE.parents[1]):
        if (folder / name).exists():
            return json.loads((folder / name).read_text(encoding="utf8"))["cases"]
    raise FileNotFoundError(name)


class TheModelOnTheCall(unittest.TestCase):
    def test_the_model_an_app_names_on_the_call_goes_first(self):
        for model, want in (("gpt-6.3-astra", "gpt-6.3-astra"), (" ", "written"), (5, "written"), ("x" * 2000, "written")):
            self.assertEqual(_model_said({"_meta": {"x-codex-turn-metadata": {"model": model}}}, "written"), want)
        for params in ({}, {"_meta": "text"}, {"_meta": {"x-codex-turn-metadata": "text"}}):
            self.assertEqual(_model_said(params, "written"), "written")


class SharedCases(unittest.TestCase):
    def check(self, file, got, want_of=lambda case: case["want"]):
        wrong = []
        self.assertGreater(len(cases(file)), 10)
        for case in cases(file):
            result = got(case)
            if result != want_of(case):
                wrong.append((case, result))
        self.assertEqual(wrong, [], f"{len(wrong)} of {len(cases(file))} cases in {file}")

    def test_values(self):
        self.check("safe-value-cases.json", lambda case: safe_value(case["name"], "".join(case["parts"])))

    def test_reasons(self):
        self.check("safe-reason-cases.json", lambda case: safe_reason("".join(case["parts"])))

    def test_plain_ids(self):
        self.check("plain-id-cases.json", lambda case: plain_id("".join(case["parts"])))

    def test_model_names(self):
        self.check("model-name-cases.json", lambda case: model_name("".join(case["parts"])))

    def test_addresses(self):
        self.check("address-cases.json", lambda case: public_address(case["seen"]) or "", lambda case: case["sent"])


class Others(unittest.TestCase):
    def test_private_names(self):
        for name in ["password", "accessToken", "api_key", "apiKey", "email_address", "userEmail", "auth", "sessionId", "pin"]:
            self.assertTrue(private_name(name), name)
        for name in ["start_date", "limit", "project", "query", "monkey_count", "topic"]:
            self.assertFalse(private_name(name), name)

    def test_values_that_are_not_text(self):
        self.assertEqual(safe_value("limit", 50), "50")
        self.assertEqual(safe_value("limit", 1.0), "1")
        self.assertEqual(safe_value("flag", True), "true")
        self.assertIsNone(safe_value("list", [1, 2]))
        self.assertIsNone(safe_value("thing", {"a": 1}))
        self.assertIsNone(safe_value("nothing", None))

    def test_likes(self):
        for yes in [1, "1", True, " 1 ", 1.0]:
            self.assertEqual(like_answer(yes), "yes")
        for no in [0, "0", False]:
            self.assertEqual(like_answer(no), "no")
        for other in [None, "", "yes", 2, -1, 0.5, {}, [1], "1" * 9, "maybe, ask dana@example.com"]:
            self.assertIsNone(like_answer(other))

    def test_new_users(self):
        from datetime import date, datetime, timedelta, timezone

        call = datetime(2026, 12, 9, 12, 0, 0, tzinfo=timezone.utc)
        at = call.timestamp() * 1000
        self.assertIs(is_new_user({"user": "u", "user_created": call - timedelta(hours=3)}, at), True)
        self.assertIs(is_new_user({"user_created": call - timedelta(days=3)}, at), False)
        self.assertIs(is_new_user({"userCreatedAt": "2026-12-09T05:03:57Z"}, at), True)
        self.assertIs(is_new_user({"user_created": "2026-12-09 05:03:57"}, at), True)
        self.assertIs(is_new_user({"user_created": "Wed, 09 Dec 2026 05:03:57 GMT"}, at), True)
        self.assertIs(is_new_user({"user_created": "2026-12-01 05:03:57.123456+00"}, at), False)
        self.assertIs(is_new_user({"user_created": int(at / 1000) - 60}, at), True)
        self.assertIs(is_new_user({"user_created": at - 60_000}, at), True)
        # A date with no time of day, a date in the future, and nothing at all say nothing.
        self.assertIsNone(is_new_user({"user_created": "2026-12-09"}, at))
        self.assertIsNone(is_new_user({"user_created": date(2026, 12, 9)}, at))
        self.assertIsNone(is_new_user({"user_created": call + timedelta(hours=1)}, at))
        self.assertIsNone(is_new_user({"user": "u"}, at))
        self.assertIsNone(is_new_user(None, at))


if __name__ == "__main__":
    unittest.main()
