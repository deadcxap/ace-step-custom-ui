"""Exercise release routing without creating Git refs or contacting registries."""

import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import publish


class PublicationTests(unittest.TestCase):
    def test_branch_tags_are_distinct_and_do_not_enter_release_namespace(self):
        names = ["ui", "vibe/audio-editor", "branch-vibe.audio-editor", "vibe.audio-editor", "dev",
                 "branch-dev", "latest", "v0.1.0", "ветка/звук", "x" * 190, "x" * 189 + "y"]
        tags = [publish.branch_tag(name) for name in names]
        self.assertEqual(tags[:2], ["ui", "branch-vibe.audio-editor"])
        self.assertEqual(tags[4], "branch-dev")
        self.assertEqual(len(tags), len(set(tags)))
        self.assertTrue(all(publish.DOCKER_TAG.fullmatch(tag) for tag in tags))
        self.assertTrue(all(tag not in {"dev", "latest"} and not publish.version(tag) for tag in tags))

    def test_notes_use_the_previous_stable_or_same_feature(self):
        tags = ["v0.2.0", "v0.10.0", "v0.11.0", "v01.0.0", "feature/ui/mixer/1", "feature/ui/mixer/10"]
        self.assertEqual(publish.previous_tag("v0.11.0", tags), "v0.10.0")
        self.assertEqual(publish.previous_tag("feature/ui/mixer/11", tags), "feature/ui/mixer/10")
        self.assertEqual(publish.previous_tag("feature/other/1", tags), "v0.11.0")
        self.assertIsNone(publish.previous_tag("v0.1.0", tags))

    def test_release_and_branch_pushes(self):
        image = "ghcr.io/test/panel"
        for ref_type, ref, published, head, expected, mark_latest in [
            ("tag", "v0.1.0", "", "", ["v0.1.0", "latest"], True),
            ("tag", "v0.10.0", "v0.2.0", "", ["v0.10.0", "latest"], True),
            ("tag", "v0.1.0", "v0.2.0", "", ["v0.1.0"], False),
            ("tag", "feature/ui/mixer/1", "", "", ["dev"], True),
            ("tag", "feature/other/1", "31", "", [], False),
            ("branch", "vibe/test", "", "abc", ["branch-vibe.test"], None),
            ("branch", "vibe/test", "", "def", [], None),
            ("branch", "Main", "", "abc", ["Main"], None),
            ("branch", "main", "", "abc", [], None),
        ]:
            env = {"GITHUB_REF_TYPE": ref_type, "GITHUB_REF_NAME": ref, "GITHUB_REF": f"refs/{ref_type}s/{ref}",
                   "IMAGE": "ghcr.io/Test/Panel", "GITHUB_ACTOR": "test",
                   "GITHUB_SERVER_URL": "https://example.test", "GITHUB_REPOSITORY": "test/panel",
                   "GITHUB_RUN_NUMBER": "30", "GH_TOKEN": "test"}
            with (self.subTest(ref=ref, published=published, head=head), patch.dict(os.environ, env),
                  patch.object(publish.subprocess, "run") as run, patch.object(publish, "release") as release,
                  patch.object(publish, "current_label", return_value=published),
                  patch.object(publish, "pull_image", return_value=False),
                  patch.object(publish, "is_current_push", return_value=ref_type == "tag" or head == "abc"),
                  patch.object(publish, "output", return_value="abc")):
                publish.main()
                builds = [call.args[0] for call in run.call_args_list if call.args[0][:2] == ["docker", "build"]]
                if ref != "main":
                    self.assertEqual(len(builds), 1)
                    args = builds[0]
                    self.assertEqual([arg for flag, arg in zip(args, args[1:]) if flag == "--build-arg"],
                                     [f"PANEL_BUILD_VERSION={ref}", "PANEL_BUILD_COMMIT=abc"])
                pushed = [call.args[0][2] for call in run.call_args_list if call.args[0][:2] == ["docker", "push"]]
                self.assertEqual(pushed, [f"{image}:{tag}" for tag in expected])
                if ref_type == "branch":
                    release.assert_not_called()
                else:
                    release.assert_called_once_with(ref, mark_latest)

    def test_missing_alias_and_registry_errors(self):
        image = "ghcr.io/test/panel:dev"
        for error in ["manifest unknown", f"failed to resolve reference: {image}: not found"]:
            with patch.object(publish.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stderr=error)):
                self.assertEqual(publish.current_label(image, publish.RUN_LABEL), "")
        with (patch.object(publish.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stderr="denied")),
              patch.object(publish, "package_missing", return_value=False)):
            with self.assertRaises(RuntimeError):
                publish.current_label(image, publish.RUN_LABEL)
        with (patch.object(publish.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, stderr="denied")),
              patch.object(publish, "package_missing", return_value=True)):
            self.assertFalse(publish.pull_image(image))

    def test_release_includes_direct_commits_and_requires_existing_tag(self):
        for tag, required in [("v0.1.0", "--latest=true"), ("feature/ui/mixer/1", "--prerelease")]:
            def gh(args, **kwargs):
                if args[2] == "view":
                    return subprocess.CompletedProcess(args, 1)
                self.assertEqual(args[:4], ["gh", "release", "create", tag])
                self.assertIn(required, args)
                self.assertIn("--verify-tag", args)
                self.assertIn("- Fix the preview (abc1234)", Path(args[args.index("--notes-file") + 1]).read_text())
                return subprocess.CompletedProcess(args, 0)

            with (self.subTest(tag=tag), patch.object(publish, "output", side_effect=["", "- Fix the preview (abc1234)"]),
                  patch.object(publish.subprocess, "run", side_effect=gh)):
                publish.release(tag, True)

    def test_remote_commit_of_lightweight_and_annotated_tags(self):
        ref = "refs/tags/v0.1.0"
        for lines in [f"abc\t{ref}", f"tag-object\t{ref}\nabc\t{ref}^{{}}"]:
            with patch.object(publish, "output", return_value=lines):
                self.assertTrue(publish.is_current_push(ref, "abc"))
                self.assertFalse(publish.is_current_push(ref, "old"))
        with patch.object(publish, "output", return_value=""):
            self.assertFalse(publish.is_current_push(ref, "abc"))

    def test_repair_partial_release_from_original_numbered_image(self):
        env = {"GITHUB_REF_TYPE": "tag", "GITHUB_REF_NAME": "v0.1.0", "GITHUB_REF": "refs/tags/v0.1.0",
               "IMAGE": "ghcr.io/test/panel", "GITHUB_ACTOR": "test", "GH_TOKEN": "test"}
        with (patch.dict(os.environ, env), patch.object(publish, "output", return_value="abc"),
              patch.object(publish, "is_current_push", return_value=True), patch.object(publish, "pull_image", return_value=True),
              patch.object(publish, "image_label", return_value="abc"), patch.object(publish, "current_label", return_value=""),
              patch.object(publish, "release") as release, patch.object(publish.subprocess, "run") as run):
            publish.main()
            release.assert_called_once_with("v0.1.0", True)
            commands = [call.args[0] for call in run.call_args_list]
            self.assertFalse(any(cmd[:2] == ["docker", "build"] for cmd in commands))
            self.assertEqual([cmd[-1] for cmd in commands if cmd[:2] == ["docker", "push"]], ["ghcr.io/test/panel:latest"])
