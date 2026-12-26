"""Exercise the Hermes entry points against a cache shared with the real CLI."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "ground-news" / "scripts"


def load(name, path, package=False):
    kwargs = {"submodule_search_locations": [str(path.parent)]} if package else {}
    spec = importlib.util.spec_from_file_location(name, path, **kwargs)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


plugin = load("_grounded_hermes_test_agent", ROOT / "__init__.py", package=True)
api = load("_grounded_hermes_test_dashboard", ROOT / "dashboard" / "plugin_api.py")
cache_client = load("_grounded_hermes_test_cache", SCRIPTS / "ground_news_client.py")


class Context:
    def __init__(self):
        self.tools = {}
        self.skills = {}

    def register_tool(self, *, name, handler, schema, toolset):
        self.tools[name] = (handler, schema, toolset)

    def register_skill(self, name, path):
        self.skills[name] = path


class PluginTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = patch.dict(os.environ, {"GROUND_NEWS_CACHE_DIR": self.temp.name})
        env.start()
        self.addCleanup(env.stop)
        self.cache = cache_client.Cache(Path(self.temp.name))
        self.context = Context()
        plugin.register(self.context)
        app = FastAPI()
        app.include_router(api.router, prefix="/api/plugins/grounded-hermes")
        self.http = self.enterContext(TestClient(app))
        self.story = {
            "id": "story_01",
            "title": "Budget talks resume",
            "slug": "budget-talks-resume",
            "sourceCount": 14,
            "biasSourceCount": 7,
            "blindspotData": {"leftPercent": 0, "centerPercent": 29, "rightPercent": 71},
            "sources": [{
                "url": "https://publisher.example/budget",
                "sourceInfo": {"name": "Publisher", "bias": "center"},
            }],
        }

    def seed(self, kind, label, url, data, body=None):
        request_body = json.dumps(body, sort_keys=True).encode() if body is not None else b""
        digest = hashlib.sha256(url.encode() + b"\x00" + request_body).hexdigest()
        key = f"{kind}:{digest[:24]}"
        self.cache.put(key, kind, label, data)
        return key

    def seed_story(self):
        return self.seed(
            "story", self.story["id"],
            cache_client.API_BASE + f"/public/event/{self.story['id']}/summary",
            {"summary": self.story},
        )

    def tool(self, operation, **args):
        handler = self.context.tools[f"ground_news_{operation}"][0]
        return json.loads(handler(args))

    def read(self, operation, **args):
        response = self.http.post(f"/api/plugins/grounded-hermes/read/{operation}", json=args)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_manifest_tool_and_skill_registration(self):
        manifest = (ROOT / "plugin.yaml").read_text()
        declared = {line.strip()[2:] for line in manifest.splitlines() if line.startswith("  - ")}
        self.assertEqual(set(self.context.tools), declared)
        for name, (_, schema, toolset) in self.context.tools.items():
            self.assertEqual(schema["name"], name)
            self.assertEqual(toolset, "grounded-hermes")
        self.assertTrue(self.context.skills["ground-news"].is_file())

    def test_reuse_cli_story_and_read_snapshot_with_exact_metadata(self):
        key = self.seed_story()
        cli = subprocess.check_output([
            sys.executable, "-B", str(SCRIPTS / "ground_news.py"),
            "story", "--cache-only", self.story["id"],
        ], text=True)
        expected = json.loads(cli)
        self.assertEqual(self.tool("story", story_id=self.story["id"], policy="cache_only"), expected)
        self.assertEqual(self.read("story", story_id=self.story["id"], policy="cache_only"), expected)

        saved = self.read("cache", query="budget talks")["data"]["entries"]
        self.assertEqual([item["cache"]["key"] for item in saved], [key])
        self.assertEqual(saved[0]["sourceCount"], 14)
        self.assertEqual(saved[0]["biasSourceCount"], 7)
        snapshot = self.read("snapshot", key=key)
        self.assertEqual(snapshot["data"], expected["data"])
        self.assertEqual(self.tool("cache", key=key), snapshot)
        self.assertEqual(snapshot["reads"][0]["origin"], "cache")

    def test_search_tool_and_desktop_use_same_request(self):
        query = "--budget"
        self.seed("search-story", query, cache_client.API_BASE + "/public/search?limit=5",
                  {"searchResults": [{"id": self.story["id"], "title": self.story["title"]}]},
                  {"type": "event", "searchText": query})
        result = self.read("search", query=query, kind="story", policy="cache_only")
        self.assertEqual(result, self.tool("search", query=query, kind="story", policy="cache_only"))
        self.assertEqual(result["reads"][0]["origin"], "cache")
        self.assertEqual(result["data"]["searchResults"][0]["id"], self.story["id"])

    def test_cli_keeps_file_diagnostics_but_hermes_hides_the_cache_path(self):
        blocked = Path(self.temp.name) / "private-cache-location"
        blocked.touch()  # An ordinary file cannot serve as the cache directory.
        with patch.dict(os.environ, {"GROUND_NEWS_CACHE_DIR": str(blocked)}):
            local = subprocess.run([
                sys.executable, "-B", str(SCRIPTS / "ground_news.py"),
                "story", "--cache-only", self.story["id"],
            ], capture_output=True, text=True)
            self.assertEqual(local.returncode, 1)
            self.assertIn(blocked.name, json.loads(local.stderr)["error"]["message"])
            for read in (self.tool, self.read):
                result = read("story", story_id=self.story["id"], policy="cache_only")
                self.assertEqual(result["command"], "story")
                self.assertEqual(result["error"]["kind"], "local_io")
                self.assertNotIn(blocked.name, json.dumps(result))
                self.assertEqual(result["error"], read("cache")["error"])

    def test_partial_reads_keep_error_metadata_without_os_diagnostics(self):
        problem = {"kind": "network", "message": "Ground News request failed: private-path",
                   "cache_key": "story:test"}
        entry = {"id": self.story["id"], "error": problem}
        for operation, args, data in (
            ("story", {"story_id": self.story["id"]}, {"expansionError": problem}),
            ("feed", {"interest_id": "news"}, {"stories": [entry]}),
            ("blindspots", {}, {"stories": {"left": [entry], "right": []}}),
        ):
            response = {"schema_version": 1, "command": operation, "reads": [], "data": data}
            with self.subTest(operation=operation), patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(response))
            ):
                result = self.tool(operation, **args)
                self.assertEqual(result, self.read(operation, **args))
                self.assertNotIn("private-path", json.dumps(result))
                self.assertIn("story:test", json.dumps(result))
                self.assertIn("network", json.dumps(result))

    def test_error_filter_preserves_read_history_and_http_retry_details(self):
        for kind in ("network", "timeout", "http"):
            error = {"kind": kind, "message": "Ground News request failed: private-path"}
            if kind == "http":
                error.update(message="Ground News returned HTTP 429.", status=429, retry_after_seconds=30)
            response = {"schema_version": 1, "command": "feed", "reads": [{"key": "interest:prior"}],
                        "error": error}
            with self.subTest(kind=kind), patch.object(
                subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stderr=json.dumps(response))
            ):
                result = self.read("feed", interest_id="news")
                self.assertEqual(result["error"]["kind"], kind)
                self.assertEqual(result["reads"], response["reads"])
                self.assertNotIn("private-path", json.dumps(result))
                if kind == "http":
                    self.assertEqual(result, response)

    def test_gateway_profiles_share_the_default_cache_and_can_select_separate_directories(self):
        root = Path(self.temp.name)
        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(root), "GROUND_NEWS_CACHE_DIR": "",
                                     "HERMES_HOME": str(root / "profile-a")}):
            self.cache = cache_client.Cache(cache_client.cache_path())
            key = self.seed_story()
            os.environ["HERMES_HOME"] = str(root / "profile-b")
            self.assertEqual(self.read("cache")["data"]["entries"][0]["cache"]["key"], key)
            os.environ["GROUND_NEWS_CACHE_DIR"] = str(root / "separate-cache")
            self.assertEqual(self.tool("cache")["data"]["entries"], [])
            self.assertEqual(self.read("cache")["data"]["entries"], [])

    def test_library_limits_stories_after_skipping_misses_and_duplicate_matches(self):
        for index in range(2):
            event = {**self.story, "id": f"story_{index}"}
            self.seed("lookup", "publisher", f"match-{index}", {"event": event, "status": "event"})
        for index in range(8):
            self.seed("lookup", "publisher", f"duplicate-{index}", {"event": event, "status": "event"})
            self.seed("lookup", "publisher", f"miss-{index}", {"status": "not_news"})
        for read in (self.read, self.tool):
            rows = read("cache", limit=2, query="publisher")["data"]["entries"]
            self.assertEqual([row["id"] for row in rows], ["story_1", "story_0"])

    def test_a_damaged_cache_entry_does_not_hide_the_library_or_trigger_network_reads(self):
        key = self.seed_story()
        other = {**self.story, "id": "other"}
        self.seed("lookup", "publisher", "match", {"event": other, "status": "event"})
        overflow = '{"summary":{"id":"' + self.story["id"] + '","sourceCount":1e9999}}'
        for payload in ("{", "[]", "{}", overflow):
            with self.subTest(payload=payload):
                with closing(self.cache.connect()) as db, db:
                    db.execute("UPDATE responses SET payload = ? WHERE key = ?", (payload, key))
                self.assertEqual([row["id"] for row in self.read("cache")["data"]["entries"]], ["other"])
                self.assertEqual(self.tool("cache", key=key)["error"]["kind"], "cache_invalid")
                result = self.read("story", story_id=self.story["id"], policy="cache_only")
                self.assertEqual(result["error"]["kind"], "cache_invalid")
                self.assertEqual(result["reads"], [])

    def test_wire_tool_counts_one_report_republished_by_five_outlets(self):
        slug = self.story["slug"]
        url = cache_client.SITE_BASE + "/article/" + slug
        articles = [{
            "url": f"https://publisher-{index}.example/copy",
            "sourceInfo": {"id": f"outlet-{index}", "name": f"Outlet {index}"},
            "wireStoryId": "same-wire",
            "title": "A shared wire report",
        } for index in range(5)]
        duplicate = {**articles[0], "url": "https://www.publisher-0.example/another-edition", "sourceInfo": {}}
        untagged = {"url": "https://other.example/story", "sourceInfo": {"id": "other"}}
        self.seed("story-publishers", slug, url, {
            "id": self.story["id"], "sources": [*articles, duplicate, untagged],
        })
        args = {"story_id": self.story["id"], "url": url, "policy": "cache_only"}
        tool = self.tool("wire_reports", **args)
        self.assertEqual(tool["command"], "wire_reports")
        self.assertEqual(tool["reads"][0]["origin"], "cache")
        data = tool["data"]
        self.assertEqual(data["sharedReportCount"], 1)
        self.assertEqual(data["wireReports"][0]["outletCount"], 5)
        self.assertEqual(data["wireReports"][0]["articleCount"], 6)
        self.assertEqual(data["unclassifiedArticleCount"], 1)
        self.assertIn("one underlying report", data["countingNote"])
        self.assertEqual(self.read("paywalls", **args)["data"]["wireReports"], data["wireReports"])
        error = self.tool("wire_reports", **{**args, "story_id": "different"})["error"]
        self.assertEqual(error["kind"], "no_match")

    def test_cache_misses_and_input_failures_are_actionable(self):
        self.assertEqual(self.read("cache")["data"]["entries"], [])
        self.assertEqual(self.read("story", story_id="missing", policy="cache_only")["error"]["kind"], "cache_miss")
        self.assertEqual(self.read("snapshot", key="story:" + "0" * 24)["error"]["kind"], "cache_miss")
        self.assertEqual(self.read("lookup", url="file:///etc/hosts")["error"]["kind"], "invalid_input")
        self.assertEqual(self.read("search", query="x", limit=True)["error"]["kind"], "invalid_input")
        self.assertEqual(self.read("unknown")["error"]["kind"], "invalid_input")

    def test_cached_article_lookup_and_expansion_share_the_publisher_entry(self):
        self.seed_story()
        url = self.story["sources"][0]["url"]
        cache_key = self.seed("lookup", url, cache_client.LOOKUP_BASE +
                              "/search?url=https%3A%2F%2Fpublisher.example%2Fbudget",
                              {"status": "event", "event": {**self.story, "sourceCount": 21}})
        result = self.tool("lookup", url=url, policy="cache_only")
        self.assertEqual(result["data"]["event"]["sourceCount"], 21)
        coverage = self.read("story", story_id=self.story["id"], more_sources=True, policy="cache_only")
        self.assertEqual(coverage["data"]["sourceCount"], 14)
        self.assertEqual(coverage["data"]["expandedCoverage"]["sourceCount"], 21)
        self.assertEqual([read["kind"] for read in coverage["reads"]], ["story", "lookup"])
        saved = self.read("cache")["data"]["entries"]
        self.assertEqual([item["cache"]["key"] for item in saved], [cache_key])
        self.assertEqual(self.read("snapshot", key=cache_key)["data"]["sourceCount"], 21)

    def test_partial_feed_preserves_ids_and_cached_detail_misses(self):
        interest_id = "parliament"
        base = cache_client.API_BASE + f"/public/interest/{interest_id}"
        self.seed_story()
        self.seed("interest", interest_id, base, {"interest": {"id": interest_id, "name": "Parliament"}})
        self.seed("feed", "Parliament", base + "/events?limit=5", {"eventIds": [self.story["id"], "uncached"]})
        feed = self.read("feed", interest_id=interest_id, policy="cache_only")
        self.assertEqual(feed["data"]["events"]["eventIds"], [self.story["id"], "uncached"])
        self.assertEqual(feed["data"]["stories"][0]["title"], self.story["title"])
        self.assertEqual(feed["data"]["stories"][1]["error"]["kind"], "cache_miss")
        self.assertEqual(self.read("feed", interest_id=interest_id, place="US")["error"]["kind"], "invalid_input")


if __name__ == "__main__":
    unittest.main()
