"""A hand-edited preset file must never take Bootsmith down."""
import unittest

from bootsmith import pipeline, profiles, store


class LoadDeployTests(unittest.TestCase):
    def test_not_an_object_is_dropped(self):
        for raw in (None, "ecs_mk", ["ecs_mk"], 5):
            self.assertEqual(profiles._load_deploy(raw), {})

    def test_a_bad_value_loses_only_that_field(self):
        got = profiles._load_deploy({"package": "ecs_mk", "repo": "file:///etc/", "el": "EL9",
                                     "github": "not a repo", "server": " mkotcsboot-lv1 ", "junk": 1})
        self.assertEqual(got, {"package": "ecs_mk", "el": "el9", "server": "mkotcsboot-lv1"})

    def test_only_http_is_fetched(self):
        with self.assertRaises(OSError):
            pipeline.http_get("file:///etc/passwd")
        pipeline.clear_cache()
        self.assertEqual(pipeline.repo_state("file:///etc/", "x")["state"], "unreachable")


class ParseNvrTests(unittest.TestCase):
    def test_a_date_or_build_number_is_not_a_hash(self):
        self.assertEqual(store.parse_nvr("x-1.0-1.20261203.el9")["git_hash"], "")
        self.assertEqual(store.parse_nvr("x-1.0-1.git.1234567.el9")["git_hash"], "1234567")
        self.assertEqual(store.parse_nvr("scs_mk-2.11-8.nobranch.1045fe5.el8")["git_hash"], "1045fe5")


if __name__ == "__main__":
    unittest.main()
