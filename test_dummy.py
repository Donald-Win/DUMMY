"""
Unit tests for DUMMY. Run with:

    python3 -m unittest test_dummy -v

Covers: tag parsing, candidate selection (same-major and next-major),
registry routing, changelog URLs, settings defaults, webhook, retry logic,
dismissals, the check flow, downgrade refusal, config sync, and the drift
logic in get_monitored_containers.
"""

import os
import sys
import types
import tempfile
import unittest
from unittest.mock import MagicMock, ANY, patch


def _require(name, make_stub):
    """Import a dependency, or install a stub when it is not installed."""
    try:
        __import__(name)
    except ImportError:
        sys.modules[name] = make_stub()


def _docker_stub():
    errors = types.ModuleType("docker.errors")
    errors.NotFound = type("NotFound", (Exception,), {})
    mod = types.ModuleType("docker")
    mod.errors = errors
    mod.from_env = MagicMock()
    sys.modules["docker.errors"] = errors
    return mod


def _requests_stub():
    exc = types.ModuleType("requests.exceptions")
    exc.ConnectionError = ConnectionError
    exc.Timeout = TimeoutError
    mod = types.ModuleType("requests")
    mod.Session = MagicMock
    mod.exceptions = exc
    sys.modules["requests.exceptions"] = exc
    return mod


_require("docker", _docker_stub)
_require("yaml", lambda: MagicMock())
_require("flask", lambda: MagicMock())
_require("werkzeug", lambda: MagicMock())
sys.modules.setdefault("werkzeug.exceptions", MagicMock())
_require("requests", _requests_stub)

os.environ.setdefault("DB_PATH", os.path.join(tempfile.gettempdir(), "dummy_test.db"))
os.environ.setdefault("ENV_FILE_PATH", os.path.join(tempfile.gettempdir(), "dummy_test.env"))

with patch("threading.Thread"):
    import app as dummy


def _fake_container(name, image_ref, labels, status="running"):
    c = MagicMock()
    c.name = name            # MagicMock(name=...) is reserved, so set it here
    c.status = status
    c.attrs = {"Config": {"Image": image_ref, "Labels": labels}}
    return c


# ===========================================================================
# Tag parsing
# ===========================================================================
class TestIsStableTag(unittest.TestCase):

    def test_simple_semver(self):
        for tag in ("1.2.3", "v1.2.3", "V1.2.3", "3.4.6"):
            with self.subTest(tag=tag):
                self.assertTrue(dummy.is_stable_tag(tag))

    def test_version_prefix(self):
        for tag in ("version-4.0.16.2944", "version-1.2"):
            with self.subTest(tag=tag):
                self.assertTrue(dummy.is_stable_tag(tag))

    def test_plex_style_hash_suffix(self):
        self.assertTrue(dummy.is_stable_tag("1.43.0.10492-121068a07"))

    def test_qbittorrent_build_suffix(self):
        self.assertTrue(dummy.is_stable_tag("5.1.4-2"))

    def test_major_only(self):
        self.assertTrue(dummy.is_stable_tag("v2"))

    def test_four_part(self):
        self.assertTrue(dummy.is_stable_tag("6.0.4.10291"))

    def test_ci_and_branch_tags_rejected(self):
        for tag in ("pr-1633", "PR-1633", "feature-xyz", "feat-something",
                    "nightly", "edge", "dev", "staging", "canary",
                    "preview", "build-123", "sha-abc", "rc1"):
            with self.subTest(tag=tag):
                self.assertFalse(dummy.is_stable_tag(tag))

    def test_arch_and_linuxserver_suffixes_rejected(self):
        for tag in ("1.2.3-arm64", "1.2.3-amd64", "1.2.3-armv7", "6.0.4.10291-ls293"):
            with self.subTest(tag=tag):
                self.assertFalse(dummy.is_stable_tag(tag))

    def test_hardware_variants_rejected(self):
        # Immich ships an RKNN build of ML; it must never look like a release
        for tag in ("v4.0.0-rknn", "v4.0.0-cuda", "1.2.3-openvino", "1.2.3-alpine", "1.2.3-develop"):
            with self.subTest(tag=tag):
                self.assertFalse(dummy.is_stable_tag(tag))

    def test_plain_words_rejected(self):
        for tag in ("latest", "main", "master", "develop", "stable"):
            with self.subTest(tag=tag):
                self.assertFalse(dummy.is_stable_tag(tag))

    def test_beta_and_rc_rejected_by_default(self):
        for tag in ("v3.0.0-beta.1", "v3.0.0-alpha", "v3.0.0-rc.1"):
            with self.subTest(tag=tag):
                self.assertFalse(dummy.is_stable_tag(tag))

    def test_prerelease_mode_allows_rc_and_beta(self):
        with patch.object(dummy, "ALLOW_PRERELEASE", True):
            self.assertTrue(dummy.is_stable_tag("v2.0.0-rc1"))
            self.assertTrue(dummy.is_stable_tag("v3.0.0-beta.1"))

    def test_prerelease_mode_still_rejects_pr(self):
        with patch.object(dummy, "ALLOW_PRERELEASE", True):
            self.assertFalse(dummy.is_stable_tag("pr-1633"))


# ===========================================================================
# Version comparison
# ===========================================================================
class TestVersionComparison(unittest.TestCase):

    def test_newer_patch_minor_major(self):
        self.assertTrue(dummy.is_newer("1.2.3", "1.2.4"))
        self.assertTrue(dummy.is_newer("1.2.3", "1.3.0"))
        self.assertTrue(dummy.is_newer("1.9.9", "2.0.0"))

    def test_not_newer_same_or_older(self):
        self.assertFalse(dummy.is_newer("1.2.3", "1.2.3"))
        self.assertFalse(dummy.is_newer("2.0.0", "1.9.9"))

    def test_prefixes_ignored(self):
        self.assertTrue(dummy.is_newer("v2.5.6", "2.5.7"))
        self.assertTrue(dummy.is_newer("version-4.0.16.2944", "version-4.0.17.0"))

    def test_four_part(self):
        self.assertTrue(dummy.is_newer("6.0.4.10291", "6.0.4.10292"))

    def test_numbered_build_is_newer_than_plain(self):
        self.assertTrue(dummy.is_newer("5.3.1", "5.3.1-2"))

    def test_unrelated_strings_do_not_crash(self):
        self.assertFalse(dummy.is_newer("abc", "xyz"))
        self.assertFalse(dummy.is_newer("latest", "1.0.0"))


# ===========================================================================
# Candidate selection (same-major and next-major)
# ===========================================================================
class TestFindCandidates(unittest.TestCase):

    def test_same_major_newest_chosen(self):
        tags = ["2.37.2", "2.39.0", "2.39.1", "2.38.0"]
        self.assertEqual(dummy.find_candidates(tags, "2.37.2"), ("2.39.1", None))

    def test_next_major_returned_separately(self):
        tags = ["2.39.0", "2.39.1", "3.0.0-beta.1", "3.0.0"]
        self.assertEqual(dummy.find_candidates(tags, "2.39.0"), ("2.39.1", "3.0.0"))

    def test_only_closest_higher_major_offered(self):
        tags = ["2.39.0", "3.1.0", "4.0.0"]
        self.assertEqual(dummy.find_candidates(tags, "2.39.0"), (None, "3.1.0"))

    def test_dismissed_tag_does_not_hide_series(self):
        tags = ["2.39.0", "2.39.1", "2.39.2", "3.0.0"]
        same, _ = dummy.find_candidates(tags, "2.39.0", {"2.39.2"})
        self.assertEqual(same, "2.39.1")

    def test_dismissed_major_hides_only_that_tag(self):
        tags = ["2.39.0", "3.0.0", "3.0.1"]
        same, major = dummy.find_candidates(tags, "2.39.0", {"3.0.0"})
        self.assertIsNone(same)
        self.assertEqual(major, "3.0.1")

    def test_registry_order_does_not_matter(self):
        # String sorting puts 10.0.0 before 9.1.0; comparison must not
        tags = ["10.0.0", "9.1.0", "9.0.5"]
        self.assertEqual(dummy.find_candidates(tags, "9.0.0"), ("9.1.0", "10.0.0"))

    def test_variant_never_chosen_over_plain_release(self):
        tags = ["4.0.0-rknn", "4.0.0"]
        self.assertEqual(dummy.find_candidates(tags, "3.4.3"), (None, "4.0.0"))

    def test_floating_major_alias_is_not_a_release(self):
        # "v3" is a moving alias for the newest v3 build, not a version
        self.assertEqual(dummy.find_candidates(["2.39.0", "v3"], "2.39.0"), (None, None))
        self.assertEqual(dummy.find_candidates(["2.39.0", "v3", "3.0.1"], "2.39.0"), (None, "3.0.1"))

    def test_nothing_newer(self):
        self.assertEqual(dummy.find_candidates(["2.37.2"], "2.39.0"), (None, None))

    def test_unparseable_current_returns_nothing(self):
        self.assertEqual(dummy.find_candidates(["1.0.0"], "latest"), (None, None))

    def test_empty_list(self):
        self.assertEqual(dummy.find_candidates([], "1.0.0"), (None, None))


# ===========================================================================
# Registry routing (get_registry_tags dispatch)
# ===========================================================================
class TestGetRegistryTagsDispatch(unittest.TestCase):

    def test_ghcr_uses_registry_api(self):
        with patch.object(dummy, "_fetch_ghcr_registry_tags", return_value=["v2.0.0"]) as m, \
             patch.object(dummy, "_fetch_ghcr_packages_tags") as fallback:
            self.assertEqual(dummy.get_registry_tags("ghcr.io/myorg/myrepo"), ["v2.0.0"])
            m.assert_called_once_with("myorg", "myrepo")
            fallback.assert_not_called()

    def test_ghcr_falls_back_to_packages_api(self):
        with patch.object(dummy, "_fetch_ghcr_registry_tags", return_value=None), \
             patch.object(dummy, "_fetch_ghcr_packages_tags", return_value=["1.0.0"]) as fb:
            self.assertEqual(dummy.get_registry_tags("ghcr.io/myorg/myrepo"), ["1.0.0"])
            fb.assert_called_once_with("myorg", "myrepo")

    def test_lscr_routes_to_dockerhub_linuxserver(self):
        with patch.object(dummy, "_fetch_dockerhub_tags", return_value=["7.0.0"]) as m:
            dummy.get_registry_tags("lscr.io/linuxserver/radarr")
            m.assert_called_once_with("linuxserver", "radarr")

    def test_dockerhub_two_part(self):
        with patch.object(dummy, "_fetch_dockerhub_tags", return_value=None) as m:
            dummy.get_registry_tags("adguard/adguardhome")
            m.assert_called_once_with("adguard", "adguardhome")

    def test_dockerhub_with_prefix(self):
        with patch.object(dummy, "_fetch_dockerhub_tags", return_value=None) as m:
            dummy.get_registry_tags("docker.io/adguard/adguardhome")
            m.assert_called_once_with("adguard", "adguardhome")

    def test_single_part_is_library_image(self):
        with patch.object(dummy, "_fetch_dockerhub_tags", return_value=None) as m:
            dummy.get_registry_tags("nginx")
            m.assert_called_once_with("library", "nginx")

    def test_empty_image_returns_none(self):
        with patch.object(dummy, "_fetch_dockerhub_tags", return_value=None):
            self.assertIsNone(dummy.get_registry_tags(""))


# ===========================================================================
# Changelog URL generation
# ===========================================================================
class TestChangelogURLs(unittest.TestCase):

    def test_linuxserver_has_docker_prefix(self):
        self.assertIn("docker-radarr", dummy.get_changelog("lscr.io/linuxserver/radarr"))

    def test_linuxserver_sonarr(self):
        self.assertIn("docker-sonarr", dummy.get_changelog("lscr.io/linuxserver/sonarr"))

    def test_immich(self):
        self.assertIn("immich-app/immich", dummy.get_changelog("ghcr.io/immich-app/immich-server"))

    def test_label_override(self):
        self.assertEqual(dummy.get_changelog("anything", label_override="https://custom.example.com"),
                         "https://custom.example.com")

    def test_unknown_image_returns_none(self):
        self.assertIsNone(dummy.get_changelog("my-private-registry.io/myapp"))


# ===========================================================================
# Settings
# ===========================================================================
class TestGetAllSettings(unittest.TestCase):

    def test_returns_env_defaults_when_no_db_overrides(self):
        with patch.object(dummy, "CHECK_INTERVAL", 21600), \
             patch.object(dummy, "ALLOW_PRERELEASE", False), \
             patch.object(dummy, "AUTO_UPDATE", False), \
             patch.object(dummy, "HISTORY_LIMIT", 5), \
             patch.object(dummy, "_get_conn") as mock_get:
            mock_c = MagicMock()
            mock_c.execute.return_value = []
            mock_get.return_value = mock_c
            cfg = dummy.get_all_settings()
            self.assertEqual(cfg["check_interval"], 21600)
            self.assertFalse(cfg["allow_prerelease"])
            self.assertFalse(cfg["auto_update"])
            self.assertEqual(cfg["history_limit"], 5)


# ===========================================================================
# Webhook
# ===========================================================================
class TestSendWebhook(unittest.TestCase):

    def test_no_op_when_url_empty(self):
        with patch.object(dummy, "WEBHOOK_URL", ""), \
             patch.object(dummy._session, "post") as mock_post:
            dummy.send_webhook("test_event", {"foo": "bar"})
            mock_post.assert_not_called()

    def test_posts_json_with_event(self):
        resp = MagicMock(status_code=200)
        with patch.object(dummy, "WEBHOOK_URL", "http://hooks.example.com/test"), \
             patch.object(dummy._session, "post", return_value=resp) as mock_post:
            dummy.send_webhook("update_success", {"container": "radarr"})
            _, kwargs = mock_post.call_args
            self.assertEqual(kwargs["json"]["event"], "update_success")
            self.assertEqual(kwargs["json"]["container"], "radarr")

    def test_logs_warning_on_4xx(self):
        resp = MagicMock(status_code=403)
        with patch.object(dummy, "WEBHOOK_URL", "http://hooks.example.com/test"), \
             patch.object(dummy._session, "post", return_value=resp):
            with self.assertLogs("dummy", level="WARNING"):
                dummy.send_webhook("test", {})


# ===========================================================================
# _req_get retry logic
# ===========================================================================
class TestReqGet(unittest.TestCase):

    def test_returns_response_on_200(self):
        resp = MagicMock(status_code=200)
        with patch.object(dummy._session, "get", return_value=resp) as m:
            self.assertEqual(dummy._req_get("http://example.com"), resp)
            self.assertEqual(m.call_count, 1)

    def test_retries_on_500(self):
        ok = MagicMock(status_code=200)
        err = MagicMock(status_code=500)
        with patch.object(dummy._session, "get", side_effect=[err, ok]) as m, \
             patch("time.sleep"):
            self.assertEqual(dummy._req_get("http://example.com", max_attempts=2), ok)
            self.assertEqual(m.call_count, 2)

    def test_returns_none_after_exhausting_retries(self):
        err = dummy.req.exceptions.ConnectionError("boom")
        with patch.object(dummy._session, "get", side_effect=err), patch("time.sleep"):
            self.assertIsNone(dummy._req_get("http://example.com", max_attempts=2))

    def test_respects_retry_after_on_429(self):
        rate = MagicMock(status_code=429, headers={"Retry-After": "2"})
        ok = MagicMock(status_code=200)
        with patch.object(dummy._session, "get", side_effect=[rate, ok]), \
             patch("time.sleep") as sleep:
            dummy._req_get("http://example.com", max_attempts=2)
            sleep.assert_called_once_with(2)


# ===========================================================================
# Dismissals
# ===========================================================================
class TestDismissals(unittest.TestCase):

    def test_get_dismissed_tags(self):
        conn = MagicMock()
        conn.execute.return_value = [("v3.0.0",), ("v2.0.1",)]
        with patch.object(dummy, "_get_conn", return_value=conn):
            self.assertEqual(dummy.get_dismissed_tags("abs"), {"v3.0.0", "v2.0.1"})

    def test_get_dismissed_tags_empty_on_db_error(self):
        conn = MagicMock()
        conn.execute.side_effect = Exception("locked")
        with patch.object(dummy, "_get_conn", return_value=conn):
            self.assertEqual(dummy.get_dismissed_tags("abs"), set())


# ===========================================================================
# Check flow (_check_one_container)
# ===========================================================================
class TestCheckOneContainer(unittest.TestCase):

    def setUp(self):
        self.mocks = {}
        defaults = {
            "get_dismissed_tags": dict(return_value=set()),
            "store_candidates": {},
            "record_check": {},
            "was_major_notified": dict(return_value=False),
            "mark_major_notified": {},
            "notify": {},
            "send_webhook": {},
        }
        for name, kw in defaults.items():
            p = patch.object(dummy, name, **kw)
            self.mocks[name] = p.start()
            self.addCleanup(p.stop)

    def _item(self, **overrides):
        item = {
            "container": "audiobookshelf",
            "image": "ghcr.io/advplyr/audiobookshelf",
            "current_tag": "2.39.0",
            "running_tag": "2.39.0",
            "status": "running",
            "pinned": False,
        }
        item.update(overrides)
        return item

    def _registry(self, tags):
        return patch.object(dummy, "get_registry_tags", return_value=tags)

    def test_same_major_update_returned(self):
        with self._registry(["2.39.0", "2.39.1"]):
            result = dummy._check_one_container(self._item())
        self.assertEqual(result, ("audiobookshelf", "2.39.0", "2.39.1"))
        self.mocks["store_candidates"].assert_called_once_with(
            "audiobookshelf", "2.39.1", None, ANY)
        self.mocks["notify"].assert_not_called()

    def test_major_notifies_once_and_is_never_returned(self):
        with self._registry(["2.39.0", "3.0.0"]):
            result = dummy._check_one_container(self._item())
        self.assertIsNone(result)
        self.mocks["notify"].assert_called_once()
        self.mocks["mark_major_notified"].assert_called_once_with("audiobookshelf", "3.0.0")

    def test_major_already_notified_is_not_repeated(self):
        self.mocks["was_major_notified"].return_value = True
        with self._registry(["2.39.0", "3.0.0"]):
            dummy._check_one_container(self._item())
        self.mocks["notify"].assert_not_called()

    def test_registry_failure_records_error_and_keeps_stored_result(self):
        with self._registry(None):
            result = dummy._check_one_container(self._item())
        self.assertIsNone(result)
        self.mocks["record_check"].assert_called_once()
        self.assertEqual(self.mocks["record_check"].call_args.kwargs["error"], "registry unreachable")
        self.mocks["store_candidates"].assert_not_called()

    def test_candidate_older_than_running_is_dropped(self):
        # Config is behind: registry offers 2.39.0 but 2.39.1 is already running
        item = self._item(current_tag="2.38.0", running_tag="2.39.1")
        with self._registry(["2.38.0", "2.39.0"]):
            result = dummy._check_one_container(item)
        self.assertIsNone(result)
        self.mocks["store_candidates"].assert_called_once_with(
            "audiobookshelf", None, None, ANY)


# ===========================================================================
# Downgrade refusal and rollback
# ===========================================================================
class TestUpdateGuards(unittest.TestCase):

    def _client_for(self, image_ref, labels):
        client = MagicMock()
        client.containers.get.return_value = _fake_container("radarr", image_ref, labels)
        return client

    def test_downgrade_is_refused(self):
        client = self._client_for("lscr.io/linuxserver/radarr:7.0.0", {"dummy.enable": "true"})
        with patch.object(dummy, "get_docker_client", return_value=client):
            result = dummy.update_service("radarr", "6.0.0")
        self.assertFalse(result["success"])
        self.assertIn("downgrade", result["error"].lower())

    def test_rollback_passes_allow_downgrade(self):
        client = self._client_for("lscr.io/linuxserver/radarr:7.0.0", {"dummy.enable": "true"})
        with patch.object(dummy, "get_docker_client", return_value=client), \
             patch.object(dummy, "get_history", return_value=[]), \
             patch.object(dummy, "update_service", return_value={"success": True}) as upd:
            dummy.rollback_service("radarr", "6.0.0")
        _, kwargs = upd.call_args
        self.assertTrue(kwargs["allow_downgrade"])
        self.assertEqual(kwargs["history_status"], "rolled_back")


# ===========================================================================
# Config sync (set .env to the running version; never touch the container)
# ===========================================================================
class TestSyncConfig(unittest.TestCase):

    def _run(self, env_value, running="7.0.0"):
        labels = {"dummy.enable": "true", "dummy.env_var": "RADARR_VER"}
        client = MagicMock()
        client.containers.get.return_value = _fake_container(
            "radarr", f"lscr.io/linuxserver/radarr:{running}", labels)
        with patch.object(dummy, "get_docker_client", return_value=client), \
             patch.object(dummy, "read_env_cached", return_value={"RADARR_VER": env_value}), \
             patch.object(dummy, "write_env_var", return_value=True) as write:
            result = dummy.sync_config_to_running("radarr")
        return result, write

    def test_config_older_than_running_is_synced_up(self):
        result, write = self._run("6.0.0")
        self.assertTrue(result["success"])
        write.assert_called_once_with("RADARR_VER", "7.0.0")

    def test_config_newer_than_running_is_not_synced(self):
        result, write = self._run("8.0.0")
        self.assertFalse(result["success"])
        write.assert_not_called()

    def test_already_matching_is_noop(self):
        result, write = self._run("7.0.0")
        self.assertTrue(result["success"])
        write.assert_not_called()


# ===========================================================================
# Drift and pin logic (get_monitored_containers)
# ===========================================================================
class TestMonitoredContainerLogic(unittest.TestCase):

    def _monitored(self, running, env_value, data, labels_extra=None):
        labels = {"dummy.enable": "true", "dummy.env_var": "ABS_VER"}
        labels.update(labels_extra or {})
        container = _fake_container("audiobookshelf",
                                    f"ghcr.io/advplyr/audiobookshelf:{running}", labels)
        client = MagicMock()
        client.containers.list.return_value = [container]
        base = {"available_tag": None, "major_tag": None, "dismissed_tags": set(),
                "dismissed": [], "history": [], "last_attempt": "",
                "last_success": "", "last_error": ""}
        base.update(data)
        with patch.object(dummy, "get_docker_client", return_value=client), \
             patch.object(dummy, "read_env_cached", return_value={"ABS_VER": env_value}), \
             patch.object(dummy, "_fetch_container_data_bulk",
                          return_value={"audiobookshelf": base}):
            items = dummy.get_monitored_containers()
        self.assertEqual(len(items), 1)
        return items[0]

    def test_config_ahead_same_major_offered_as_update(self):
        item = self._monitored("2.38.0", "2.39.0", {})
        self.assertEqual(item["available_tag"], "2.39.0")
        self.assertTrue(item["has_update"])

    def test_config_ahead_major_goes_to_major_slot(self):
        item = self._monitored("2.39.0", "3.0.0", {})
        self.assertEqual(item["major_tag"], "3.0.0")
        self.assertFalse(item["has_update"])

    def test_config_behind_offers_sync_not_downgrade(self):
        # Container runs 2.39.0, .env says 2.37.2, and a stale registry
        # candidate of 2.37.3 is still stored. Neither may be offered as an update.
        item = self._monitored("2.39.0", "2.37.2", {"available_tag": "2.37.3"})
        self.assertFalse(item["has_update"])
        self.assertIsNone(item["available_tag"])
        self.assertEqual(item["sync_tag"], "2.39.0")

    def test_dismissed_major_is_hidden(self):
        item = self._monitored("2.39.0", "2.39.0",
                               {"major_tag": "3.0.0", "dismissed_tags": {"3.0.0"}})
        self.assertIsNone(item["major_tag"])

    def test_pinned_container_gets_no_updates(self):
        item = self._monitored("2.38.0", "2.38.0",
                               {"available_tag": "2.39.1", "major_tag": "3.0.0"},
                               labels_extra={"dummy.pin": "true"})
        self.assertIsNone(item["available_tag"])
        self.assertIsNone(item["major_tag"])
        self.assertFalse(item["has_update"])


# ===========================================================================
# Auth helper
# ===========================================================================
class TestBasicAuth(unittest.TestCase):

    def _request_with(self, user, password):
        import base64
        token = base64.b64encode(f"{user}:{password}".encode()).decode()
        req = MagicMock()
        req.headers = {"Authorization": f"Basic {token}"}
        return patch.object(dummy, "request", req)

    def test_correct_credentials_pass(self):
        with patch.object(dummy, "BASIC_AUTH_USER", "ducky"), \
             patch.object(dummy, "BASIC_AUTH_PASS", "s3cret"), \
             self._request_with("ducky", "s3cret"):
            self.assertTrue(dummy._basic_auth_ok())

    def test_wrong_password_fails(self):
        with patch.object(dummy, "BASIC_AUTH_USER", "ducky"), \
             patch.object(dummy, "BASIC_AUTH_PASS", "s3cret"), \
             self._request_with("ducky", "nope"):
            self.assertFalse(dummy._basic_auth_ok())


if __name__ == "__main__":
    unittest.main()
