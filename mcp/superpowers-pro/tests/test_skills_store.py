from concurrent.futures import ThreadPoolExecutor
import io
import tarfile
import time
import unittest

import httpx

import skills_store


def _make_tarball(
    entries: dict[str, bytes | str],
    root: str = "obra-superpowers-abc1234",
    symlinks: dict[str, str] | None = None,
    raw_entries: dict[str, bytes | str] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        if root:
            root_info = tarfile.TarInfo(name=f"{root}/")
            root_info.type = tarfile.DIRTYPE
            tar.addfile(root_info)

        for rel_path, content in entries.items():
            payload = content.encode("utf-8") if isinstance(content, str) else content
            member_name = f"{root}/{rel_path}" if root else rel_path
            info = tarfile.TarInfo(name=member_name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))

        for rel_path, target in (symlinks or {}).items():
            member_name = f"{root}/{rel_path}" if root else rel_path
            info = tarfile.TarInfo(name=member_name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tar.addfile(info)

        for member_name, content in (raw_entries or {}).items():
            payload = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(name=member_name)
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))

    return buf.getvalue()


class FakeClock:
    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


SAMPLE_SKILL_MD = """---
name: brainstorming
description: Explore requirements and design before implementation.
---
# Brainstorming

Use this skill before writing code.
"""


class SkillsStoreTests(unittest.TestCase):
    def test_validate_upstream_config_accepts_defaults_and_rejects_invalid_inputs(self):
        cfg = skills_store.validate_upstream_config(
            skills_store.DEFAULT_UPSTREAM_REPO,
            skills_store.DEFAULT_UPSTREAM_REF,
            skills_store.DEFAULT_REFRESH_INTERVAL_SECONDS,
            skills_store.DEFAULT_MIN_REFRESH_INTERVAL_SECONDS,
        )
        self.assertEqual(cfg.repo, "obra/superpowers")
        self.assertEqual(cfg.ref, "main")
        self.assertEqual(cfg.refresh_interval_seconds, 86400)
        self.assertEqual(cfg.min_refresh_interval_seconds, 60)
        self.assertIsNone(cfg.github_token)

        cfg_with_token = skills_store.validate_upstream_config(
            "example-org/skills.repo",
            "release/v1.2.3",
            120,
            0,
            github_token="  example-token-placeholder  ",
        )
        self.assertEqual(cfg_with_token.repo, "example-org/skills.repo")
        self.assertEqual(cfg_with_token.ref, "release/v1.2.3")
        self.assertEqual(cfg_with_token.github_token, "example-token-placeholder")

        for bad_repo in ("", "obra", "obra/a/b", "obra/..", "obra/.", "../repo", "obra/repo;id"):
            with self.subTest(bad_repo=bad_repo):
                with self.assertRaises(ValueError):
                    skills_store.validate_upstream_config(bad_repo, "main", 86400, 60)

        for bad_ref in ("", "../main", "/main", "main/", "main;id", "a//b", "main\\x", "main.lock", "feature.lock/topic"):
            with self.subTest(bad_ref=bad_ref):
                with self.assertRaises(ValueError):
                    skills_store.validate_upstream_config("obra/superpowers", bad_ref, 86400, 60)

        for bad_interval in (59, 0, -10):
            with self.subTest(bad_interval=bad_interval):
                with self.assertRaises(ValueError):
                    skills_store.validate_upstream_config(
                        "obra/superpowers", "main", bad_interval, 60
                    )

        with self.assertRaises(ValueError):
            skills_store.validate_upstream_config("obra/superpowers", "main", 86400, -1)

    def test_parse_skill_tarball_extracts_frontmatter_supporting_files_and_commit(self):
        tarball = _make_tarball(
            {
                "README.md": "# Repo readme\n",
                "hooks/hooks.json": '{"hooks": []}',
                "skills/brainstorming/SKILL.md": SAMPLE_SKILL_MD,
                "skills/brainstorming/builder-check-prompt.md": "Check builder output.",
                "skills/brainstorming/scripts/start-server.sh": "#!/bin/sh\necho ok\n",
            },
            root="obra-superpowers-abc1234",
        )

        snapshot = skills_store.parse_skill_tarball(
            tarball,
            repo="obra/superpowers",
            ref="main",
            etag='"etag-1"',
            fetched_at=1000.0,
        )

        self.assertEqual(snapshot.repo, "obra/superpowers")
        self.assertEqual(snapshot.ref, "main")
        self.assertEqual(snapshot.commit, "abc1234")
        self.assertEqual(snapshot.etag, '"etag-1"')
        self.assertEqual(snapshot.fetched_at, 1000.0)
        self.assertEqual(list(snapshot.skills.keys()), ["brainstorming"])

        record = snapshot.skills["brainstorming"]
        self.assertEqual(record.name, "brainstorming")
        self.assertEqual(record.directory, "brainstorming")
        self.assertEqual(
            record.description,
            "Explore requirements and design before implementation.",
        )
        self.assertEqual(record.skill_md, SAMPLE_SKILL_MD)
        self.assertEqual(
            record.supporting_files,
            ("builder-check-prompt.md", "scripts/start-server.sh"),
        )
        self.assertEqual(record.files["SKILL.md"], SAMPLE_SKILL_MD)
        self.assertEqual(record.files["builder-check-prompt.md"], "Check builder output.")
        self.assertEqual(
            record.files["scripts/start-server.sh"], "#!/bin/sh\necho ok\n"
        )

    def test_parse_skill_tarball_handles_missing_or_malformed_frontmatter(self):
        tarball = _make_tarball(
            {
                "skills/no-frontmatter/SKILL.md": "# No Frontmatter\n\nPlain body fallback description.\nSecond line.\n",
                "skills/bad-yaml/SKILL.md": "---\nname: [unclosed\n---\n# Heading\n\nRecovered body line.\n",
            },
            root="obra-superpowers-def5678",
        )

        snapshot = skills_store.parse_skill_tarball(
            tarball,
            repo="obra/superpowers",
            ref="main",
            etag=None,
            fetched_at=2000.0,
        )

        self.assertIn("no-frontmatter", snapshot.skills)
        self.assertEqual(snapshot.skills["no-frontmatter"].name, "no-frontmatter")
        self.assertEqual(
            snapshot.skills["no-frontmatter"].description,
            "Plain body fallback description.",
        )

        self.assertIn("bad-yaml", snapshot.skills)
        self.assertEqual(snapshot.skills["bad-yaml"].name, "bad-yaml")
        self.assertEqual(
            snapshot.skills["bad-yaml"].description,
            "Recovered body line.",
        )

    def test_parse_skill_tarball_skips_symlinks_traversal_and_binary_files_and_enforces_size_caps(self):
        tarball = _make_tarball(
            {
                "skills/brainstorming/SKILL.md": SAMPLE_SKILL_MD,
                "skills/brainstorming/diagram.png": b"\x89PNG\r\n\x1a\n\xff\xfe\x00\x01",
                "skills/brainstorming/notes.md": "Safe UTF-8 notes.",
            },
            root="obra-superpowers-abc1234",
            symlinks={"skills/brainstorming/link.md": "../../etc/passwd"},
            raw_entries={
                "skills/../etc/passwd": "root:x:0:0::/root:/bin/sh",
                "obra-superpowers-abc1234/skills/../etc/shadow": "secret",
            },
        )

        snapshot = skills_store.parse_skill_tarball(
            tarball,
            repo="obra/superpowers",
            ref="main",
            etag=None,
            fetched_at=3000.0,
        )
        record = snapshot.skills["brainstorming"]
        self.assertEqual(record.supporting_files, ("notes.md",))
        self.assertNotIn("diagram.png", record.files)
        self.assertNotIn("link.md", record.files)

        oversized_skill = _make_tarball(
            {"skills/big/SKILL.md": "a" * 200},
            root="obra-superpowers-abc1234",
        )
        with self.assertRaises(ValueError):
            skills_store.parse_skill_tarball(
                oversized_skill,
                repo="obra/superpowers",
                ref="main",
                etag=None,
                fetched_at=3000.0,
                max_file_bytes=100,
            )

        oversized_total = _make_tarball(
            {
                "skills/one/SKILL.md": "a" * 60,
                "skills/one/extra.md": "b" * 60,
            },
            root="obra-superpowers-abc1234",
        )
        with self.assertRaises(ValueError):
            skills_store.parse_skill_tarball(
                oversized_total,
                repo="obra/superpowers",
                ref="main",
                etag=None,
                fetched_at=3000.0,
                max_file_bytes=100,
                max_total_bytes=100,
            )

        too_many_files = _make_tarball(
            {
                "skills/one/SKILL.md": "a",
                "skills/one/a.md": "b",
                "skills/one/b.md": "c",
            },
            root="obra-superpowers-abc1234",
        )
        with self.assertRaises(ValueError):
            skills_store.parse_skill_tarball(
                too_many_files,
                repo="obra/superpowers",
                ref="main",
                etag=None,
                fetched_at=3000.0,
                max_files=2,
            )

    def test_validate_relative_skill_path_rejects_traversal_and_special_chars(self):
        self.assertEqual(
            skills_store.validate_relative_skill_path("scripts/start-server.sh"),
            "scripts/start-server.sh",
        )
        self.assertEqual(
            skills_store.validate_relative_skill_path("./builder-check-prompt.md"),
            "builder-check-prompt.md",
        )

        for bad_path in (
            "",
            "   ",
            "/etc/passwd",
            "../secret",
            "a/../b",
            "a\\b",
            "a\x00b",
            ".",
            "./",
            "./../secret",
            "a/./b",
            "a//b",
            "scripts/",
        ):
            with self.subTest(bad_path=bad_path):
                with self.assertRaises(ValueError):
                    skills_store.validate_relative_skill_path(bad_path)

    def test_catalog_serves_from_memory_for_24h_and_handles_304_not_modified(self):
        clock = FakeClock(1_000_000.0)
        tarball = _make_tarball(
            {
                "skills/brainstorming/SKILL.md": SAMPLE_SKILL_MD,
                "skills/brainstorming/scripts/start-server.sh": "echo hi\n",
                "skills/tdd-dir/SKILL.md": "---\nname: test-driven-development\ndescription: Write tests first.\n---\n# TDD\n",
            },
            root="obra-superpowers-abc1234",
        )
        seen_requests: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append(request)
            self.assertEqual(
                str(request.url),
                "https://api.github.com/repos/obra/superpowers/tarball/main",
            )
            self.assertEqual(request.headers.get("user-agent"), "superpowers-pro")
            if request.headers.get("if-none-match") == '"etag-1"':
                return httpx.Response(304, headers={"ETag": '"etag-1"'})
            return httpx.Response(200, content=tarball, headers={"ETag": '"etag-1"'})

        cfg = skills_store.validate_upstream_config("obra/superpowers", "main", 86400, 60)
        catalog = skills_store.SkillCatalog(
            cfg,
            transport=httpx.MockTransport(handler),
            clock=clock,
        )

        snap1, stale1 = catalog.get_snapshot()
        self.assertFalse(stale1)
        self.assertEqual(len(seen_requests), 1)
        self.assertEqual(snap1.commit, "abc1234")
        self.assertEqual(snap1.fetched_at, 1_000_000.0)

        clock.advance(86399)
        snap2, stale2 = catalog.get_snapshot()
        self.assertFalse(stale2)
        self.assertEqual(len(seen_requests), 1)
        self.assertIs(snap2, snap1)

        content, rec, _, stale_file = catalog.get_skill_file(
            "brainstorming", "scripts/start-server.sh"
        )
        self.assertEqual(content, "echo hi\n")
        self.assertEqual(rec.name, "brainstorming")
        self.assertFalse(stale_file)
        self.assertEqual(len(seen_requests), 1)

        with self.assertRaises(ValueError):
            catalog.get_skill("nonexistent")
        with self.assertRaises(ValueError):
            catalog.get_skill_file("brainstorming", "missing.md")

        # Lookup by directory name fallback when frontmatter name differs
        tdd_rec, _, _ = catalog.get_skill("tdd-dir")
        self.assertEqual(tdd_rec.name, "test-driven-development")
        self.assertEqual(tdd_rec.directory, "tdd-dir")

        clock.advance(1)  # now t + 86400
        snap3, stale3 = catalog.get_snapshot()
        self.assertFalse(stale3)
        self.assertEqual(len(seen_requests), 2)
        self.assertEqual(seen_requests[1].headers.get("if-none-match"), '"etag-1"')
        self.assertEqual(snap3.fetched_at, 1_086_400.0)
        self.assertEqual(snap3.commit, "abc1234")

    def test_catalog_serves_stale_snapshot_with_error_backoff_after_24h_expiry(self):
        clock = FakeClock(2_000_000.0)
        tarball_v1 = _make_tarball(
            {"skills/brainstorming/SKILL.md": SAMPLE_SKILL_MD},
            root="obra-superpowers-1111111",
        )
        tarball_v2 = _make_tarball(
            {"skills/brainstorming/SKILL.md": SAMPLE_SKILL_MD.replace("before writing code", "always")},
            root="obra-superpowers-2222222",
        )
        mode = {"response": "v1"}
        calls = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            if mode["response"] == "v1":
                return httpx.Response(200, content=tarball_v1, headers={"ETag": '"v1"'})
            if mode["response"] == "503":
                return httpx.Response(503, text="Service Unavailable")
            return httpx.Response(200, content=tarball_v2, headers={"ETag": '"v2"'})

        cfg = skills_store.validate_upstream_config("obra/superpowers", "main", 86400, 60)
        catalog = skills_store.SkillCatalog(
            cfg,
            transport=httpx.MockTransport(handler),
            clock=clock,
        )

        snap1, stale1 = catalog.get_snapshot()
        self.assertFalse(stale1)
        self.assertEqual(snap1.commit, "1111111")
        self.assertEqual(calls["count"], 1)

        clock.advance(86400)
        mode["response"] = "503"
        snap2, stale2 = catalog.get_snapshot()
        self.assertTrue(stale2)
        self.assertEqual(snap2.commit, "1111111")
        self.assertEqual(calls["count"], 2)

        clock.advance(10)
        snap3, stale3 = catalog.get_snapshot()
        self.assertTrue(stale3)
        self.assertEqual(snap3.commit, "1111111")
        self.assertEqual(calls["count"], 2)  # still in 300s backoff

        clock.advance(291)  # 301s after error
        mode["response"] = "v2"
        snap4, stale4 = catalog.get_snapshot()
        self.assertFalse(stale4)
        self.assertEqual(snap4.commit, "2222222")
        self.assertEqual(calls["count"], 3)

    def test_parse_skill_tarball_rejects_oversized_decompressed_non_skill_member(self):
        # A tiny compressed file outside skills/ must still trip the decompressed stream cap.
        tarball = _make_tarball(
            {
                "skills/brainstorming/SKILL.md": SAMPLE_SKILL_MD,
                "docs/padding.bin": b"\x00" * (2 * 1024 * 1024),
            }
        )
        self.assertLess(len(tarball), 32 * 1024)
        with self.assertRaisesRegex(ValueError, "maximum decompressed size"):
            skills_store.parse_skill_tarball(
                tarball,
                repo="obra/superpowers",
                ref="main",
                etag=None,
                fetched_at=1_000.0,
                max_decompressed_bytes=512 * 1024,
            )

    def test_catalog_coalesces_concurrent_fetches_onto_single_upstream_request(self):
        tarball = _make_tarball(
            {"skills/brainstorming/SKILL.md": SAMPLE_SKILL_MD},
            root="obra-superpowers-abc1234",
        )
        calls = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            time.sleep(0.05)
            return httpx.Response(200, content=tarball, headers={"ETag": '"etag-c"'})

        cfg = skills_store.validate_upstream_config("obra/superpowers", "main", 86400, 60)
        catalog = skills_store.SkillCatalog(
            cfg,
            transport=httpx.MockTransport(handler),
        )

        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(catalog.get_snapshot) for _ in range(8)]
            results = [f.result() for f in futures]

        self.assertEqual(calls["count"], 1)
        first_snap = results[0][0]
        for snap, stale in results:
            self.assertFalse(stale)
            self.assertIs(snap, first_snap)

    def test_catalog_manual_refresh_enforces_cooldown_and_redacts_token_on_error(self):
        secret = "ghp_secret_test_value_1234567890"
        clock = FakeClock(3_000_000.0)
        tarball = _make_tarball(
            {"skills/brainstorming/SKILL.md": SAMPLE_SKILL_MD},
            root="obra-superpowers-abc1234",
        )
        state = {"fail": False, "calls": 0, "redirect_auth": None}

        def handler(request: httpx.Request) -> httpx.Response:
            state["calls"] += 1
            if state["fail"]:
                raise httpx.ConnectError(f"upstream failed with token {secret}")
            if request.url.host == "api.github.com":
                self.assertEqual(request.headers.get("authorization"), f"Bearer {secret}")
                return httpx.Response(
                    302,
                    headers={"Location": "https://codeload.github.com/obra/superpowers/legacy.tar.gz/main"},
                )
            state["redirect_auth"] = request.headers.get("authorization")
            return httpx.Response(200, content=tarball, headers={"ETag": '"etag-r"'})

        cfg = skills_store.validate_upstream_config(
            "obra/superpowers", "main", 86400, 60, github_token=secret
        )
        catalog = skills_store.SkillCatalog(
            cfg,
            transport=httpx.MockTransport(handler),
            clock=clock,
        )

        snap = catalog.warm_up()
        self.assertIsNotNone(snap)
        self.assertIsNone(state["redirect_auth"])
        initial_calls = state["calls"]

        # Within 60s cooldown -> skipped with 0 network calls
        clock.advance(10)
        skipped = catalog.refresh()
        self.assertFalse(skipped.refreshed)
        self.assertFalse(skipped.changed)
        self.assertTrue(skipped.skipped)
        self.assertFalse(skipped.serving_stale)
        self.assertEqual(skipped.retry_after_seconds, 50)
        self.assertEqual(state["calls"], initial_calls)

        # Past cooldown, error contains secret -> redacted in RefreshResult.error
        clock.advance(51)
        state["fail"] = True
        failed = catalog.refresh()
        self.assertFalse(failed.refreshed)
        self.assertFalse(failed.changed)
        self.assertFalse(failed.skipped)
        self.assertFalse(failed.serving_stale)
        self.assertIsNotNone(failed.error)
        self.assertNotIn(secret, failed.error)

        # Cold-start RuntimeError must also redact token, and warm_up returns None
        cold_catalog = skills_store.SkillCatalog(
            cfg,
            transport=httpx.MockTransport(handler),
            clock=clock,
        )
        with self.assertRaises(RuntimeError) as ctx:
            cold_catalog.get_snapshot()
        self.assertNotIn(secret, str(ctx.exception))
        with self.assertLogs("skills_store", level="WARNING") as logs:
            self.assertIsNone(cold_catalog.warm_up())
        self.assertFalse(any(secret in line for line in logs.output))

    def test_catalog_oversized_tarball_stream_is_aborted_and_preserves_prior_snapshot(self):
        clock = FakeClock(4_000_000.0)
        valid_tarball = _make_tarball(
            {"skills/brainstorming/SKILL.md": SAMPLE_SKILL_MD},
            root="obra-superpowers-abc1234",
        )
        chunks_yielded = {"count": 0}

        class OversizedStream(httpx.SyncByteStream):
            def __iter__(self):
                for _ in range(50):
                    chunks_yielded["count"] += 1
                    yield b"x" * 1024

        mode = {"oversized": True}

        def handler(request: httpx.Request) -> httpx.Response:
            if mode["oversized"]:
                return httpx.Response(200, stream=OversizedStream())
            return httpx.Response(200, content=valid_tarball, headers={"ETag": '"ok"'})

        cfg = skills_store.validate_upstream_config("obra/superpowers", "main", 86400, 60)

        # Cold start raises and aborts stream early
        cold_catalog = skills_store.SkillCatalog(
            cfg,
            transport=httpx.MockTransport(handler),
            clock=clock,
            max_tarball_bytes=4096,
        )
        with self.assertRaises(RuntimeError):
            cold_catalog.get_snapshot()
        self.assertLess(chunks_yielded["count"], 50)

        # Warm catalog preserves prior snapshot with stale=True on oversized refresh
        mode["oversized"] = False
        warm_catalog = skills_store.SkillCatalog(
            cfg,
            transport=httpx.MockTransport(handler),
            clock=clock,
            max_tarball_bytes=max(len(valid_tarball) + 512, 4096),
        )
        snap1, stale1 = warm_catalog.get_snapshot()
        self.assertFalse(stale1)
        self.assertEqual(snap1.commit, "abc1234")

        clock.advance(61)
        mode["oversized"] = True
        chunks_yielded["count"] = 0
        res = warm_catalog.refresh()
        self.assertFalse(res.refreshed)
        self.assertFalse(res.serving_stale)
        self.assertEqual(res.snapshot.commit, "abc1234")
        self.assertIsNotNone(res.error)
        self.assertLess(chunks_yielded["count"], 50)

        # Also verify expired get_snapshot returns stale prior snapshot
        clock.advance(86400)
        snap2, stale2 = warm_catalog.get_snapshot()
        self.assertTrue(stale2)
        self.assertEqual(snap2.commit, "abc1234")

    def test_failed_manual_refresh_on_unexpired_snapshot_does_not_poison_stale_flag(self):
        clock = FakeClock(5_000_000.0)
        tarball_v1 = _make_tarball(
            {"skills/brainstorming/SKILL.md": SAMPLE_SKILL_MD},
            root="obra-superpowers-1111111",
        )
        tarball_v2 = _make_tarball(
            {"skills/brainstorming/SKILL.md": SAMPLE_SKILL_MD + "\nUpdated.\n"},
            root="obra-superpowers-2222222",
        )
        mode = {"response": "v1"}
        calls = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            if mode["response"] == "v1":
                return httpx.Response(200, content=tarball_v1, headers={"ETag": '"v1"'})
            if mode["response"] == "503":
                return httpx.Response(503, text="Service Unavailable")
            return httpx.Response(200, content=tarball_v2, headers={"ETag": '"v2"'})

        cfg = skills_store.validate_upstream_config("obra/superpowers", "main", 86400, 60)
        catalog = skills_store.SkillCatalog(
            cfg,
            transport=httpx.MockTransport(handler),
            clock=clock,
        )

        snap1, stale1 = catalog.get_snapshot()
        self.assertFalse(stale1)
        self.assertEqual(snap1.commit, "1111111")
        self.assertEqual(calls["count"], 1)

        # Manual refresh fails while snapshot is still unexpired (200s before 24h TTL)
        clock.advance(86200)
        mode["response"] = "503"
        failed = catalog.refresh()
        self.assertFalse(failed.refreshed)
        self.assertFalse(failed.serving_stale)
        self.assertIsNotNone(failed.error)
        self.assertIs(failed.snapshot, snap1)
        self.assertEqual(calls["count"], 2)

        # Subsequent get_snapshot() within the 24h TTL must NOT be poisoned with stale=True
        clock.advance(1)
        snap2, stale2 = catalog.get_snapshot()
        self.assertIs(snap2, snap1)
        self.assertFalse(stale2)
        self.assertEqual(calls["count"], 2)

        # Once 24h TTL expires while still in 300s error backoff, serves stale without retrying
        clock.advance(199)  # t = 86400 (200s after error)
        snap3, stale3 = catalog.get_snapshot()
        self.assertIs(snap3, snap1)
        self.assertTrue(stale3)
        self.assertEqual(calls["count"], 2)

        # Once 300s backoff passes after expiry, retries upstream and recovers cleanly
        clock.advance(101)  # t = 86501 (301s after error)
        mode["response"] = "v2"
        snap4, stale4 = catalog.get_snapshot()
        self.assertFalse(stale4)
        self.assertEqual(snap4.commit, "2222222")
        self.assertEqual(calls["count"], 3)

    def test_parse_skill_tarball_rejects_oversized_decompressed_non_skill_member(self):
        # A tiny compressed file outside skills/ must still trip the decompressed stream cap.
        tarball = _make_tarball(
            {
                "skills/brainstorming/SKILL.md": SAMPLE_SKILL_MD,
                "docs/padding.bin": b"\x00" * (2 * 1024 * 1024),
            }
        )
        self.assertLess(len(tarball), 32 * 1024)
        with self.assertRaisesRegex(ValueError, "maximum decompressed size"):
            skills_store.parse_skill_tarball(
                tarball,
                repo="obra/superpowers",
                ref="main",
                etag=None,
                fetched_at=1_000.0,
                max_decompressed_bytes=512 * 1024,
            )


if __name__ == "__main__":
    unittest.main()
