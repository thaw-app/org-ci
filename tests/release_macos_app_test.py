import hashlib
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

WORKFLOW = Path(__file__).parent.parent / ".github/workflows/release-macos-app.yml"

# Stands in for every signing tool. ditto makes the app its archive would hold.
STUBS = {
    "ditto": 'mkdir -p "$4/App.app"',
    "codesign": "exit 0",
    "xcrun": "exit 0",
    "cosign": '[[ "$1" != sign-blob ]] || touch "$3"',
    "gh": 'echo "$*" >> "$GH_LOG"',
}


def step(name):
    text = WORKFLOW.read_text()
    start = text.index(f"      - name: {name}\n")
    end = text.find("\n      - name:", start + 1)
    return text[start:end if end > 0 else len(text)]


def script(name):
    body = step(name).split("        run: |\n", 1)[1]
    lines = body.splitlines()
    return "\n".join(line[10:] for line in lines if not line.startswith("      #"))


def outputs(text):
    """GITHUB_OUTPUT as a dict; a heredoc value becomes a list of lines."""
    found, lines = {}, iter(text.splitlines())
    for line in lines:
        if line.endswith("<<EOF"):
            found[line[:-5]] = list(iter(lambda: next(lines), "EOF"))
        else:
            key, value = line.split("=", 1)
            found[key] = value
    return found


class StepTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.gh_log = self.root / "gh.log"
        self.gh_log.touch()
        bin_folder = self.root / "bin"
        bin_folder.mkdir()
        for name, body in STUBS.items():
            (bin_folder / name).write_text(f"#!/bin/bash\n{body}\n")
            (bin_folder / name).chmod(0o755)

    def run_step(self, name, **env):
        output = self.root / "output"
        output.write_text("")
        result = subprocess.run(
            ["bash", "-c", script(name)], cwd=self.root, capture_output=True, text=True,
            env={
                "PATH": f"{self.root / 'bin'}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
                "RUNNER_TEMP": str(self.root),
                "GITHUB_OUTPUT": str(output),
                "GITHUB_REPOSITORY": "o/r",
                "GH_LOG": str(self.gh_log),
                "TAG": "1.0",
                "APP_NAME": "App.app",
                "DMG_NAME": "App.dmg",
                "SBOM_NAME": "App_1.0.cdx.json",
                "SBOM_PATH": "build/App_1.0.cdx.json",
                **env,
            },
        )
        return result, outputs(output.read_text())

    def build(self, folder, prefix):
        """Files a build leaves in its artifacts, and its outputs."""
        path = self.root / folder
        path.mkdir()
        digests = {}
        for name in (f"{prefix}.dmg", f"{prefix}_1.0.cdx.json"):
            (path / name).write_text(name)
            digests[name] = hashlib.sha256(name.encode()).hexdigest()
            (path / f"{name}.sha256").write_text(f"{digests[name]}  {name}\n")
            (path / f"{name}.intoto.jsonl").touch()
        dmg, sbom = digests
        return {
            "commit": "abc",
            "version": "1.0",
            "artifact-name": f"build-1.0-{prefix}",
            "provenance-artifact-name": f"build-1.0-{prefix}-provenance",
            "app-zip-name": "App.app.zip",
            "dmg-name": dmg,
            "dmg-digest": f"sha256:{digests[dmg]}",
            "dmg-bundle-name": f"{dmg}.intoto.jsonl",
            "sbom-name": sbom,
            "sbom-digest": f"sha256:{digests[sbom]}",
            "sbom-bundle-name": f"{sbom}.intoto.jsonl",
        }


class ReadVariantTest(StepTest):
    def read(self, build=None, **env):
        return self.run_step("Read the variant's build", **{
            "VARIANT_BUILD": json.dumps(build),
            "VARIANT_PREFIX": "App-arm64",
            "VARIANT_APPCAST_FILE": "appcast-arm64.xml",
            "ASSET_PREFIX": "App",
            "COMMIT": "abc",
            "SPARKLE": "true",
            "FEED": "o/updates@gh-pages",
            "FEED_READ": "o/updates@gh-pages",
            "APPCAST_ONLY": "false",
            **env,
        })

    def test_the_outputs_of_the_build_become_the_steps_own(self):
        build = self.build("build-variant", "App-arm64")
        result, found = self.read(build)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(found, {key: value for key, value in build.items() if key != "version"})

    def test_a_dry_run_has_no_provenance(self):
        build = self.build("build-variant", "App-arm64")
        for key in ("provenance-artifact-name", "dmg-bundle-name", "sbom-bundle-name"):
            del build[key]
        self.assertEqual(self.read(build)[0].returncode, 0)

    def test_an_appcast_only_run_has_no_build(self):
        self.assertEqual(self.read({}, APPCAST_ONLY="true")[0].returncode, 0)

    def test_a_build_that_cannot_share_the_release_is_refused(self):
        good = self.build("build-variant", "App-arm64")
        cases = {
            "another commit": ({**good, "commit": "def"}, {}),
            "the same DMG": ({**good, "dmg-name": "App.dmg"}, {}),
            "the same SBOM": ({**good, "sbom-name": "App_1.0.cdx.json"}, {}),
            "no digest": ({**good, "dmg-digest": ""}, {}),
            "a path": ({**good, "dmg-name": "../App.dmg"}, {}),
            "a second line": ({**good, "dmg-name": "a.dmg\ncommit=x"}, {}),
            "no build": ({}, {}),
            "no prefix": (good, {"VARIANT_PREFIX": ""}),
            "the same prefix": (good, {"VARIANT_PREFIX": "App"}),
            "the same prefix in another case": (good, {"VARIANT_PREFIX": "APP"}),
            "the same DMG in another case": ({**good, "dmg-name": "app.dmg"}, {}),
            "the main feed in another case": (good, {"VARIANT_APPCAST_FILE": "Appcast.xml"}),
            "a feed on another branch": (good, {"FEED": "o/updates@feeds"}),
            "a feed on a branch of another case": (good, {"FEED": "o/updates@GH-PAGES"}),
            "a feed in another repository": (good, {"FEED": "o/other@gh-pages"}),
            "no feed": (good, {"VARIANT_APPCAST_FILE": ""}),
            "the main feed": (good, {"VARIANT_APPCAST_FILE": "appcast.xml"}),
        }
        for name, (build, env) in cases.items():
            with self.subTest(name):
                result, _ = self.read(build, **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("::error::", result.stdout)

    def test_an_app_without_sparkle_needs_no_feed(self):
        build = self.build("build-variant", "App-arm64")
        self.assertEqual(self.read(build, SPARKLE="false", VARIANT_APPCAST_FILE="")[0].returncode, 0)


def build_env(build, prefix=""):
    names = {
        "APP_ZIP": "app-zip-name", "DMG_NAME": "dmg-name", "DMG_DIGEST": "dmg-digest", "SBOM_NAME": "sbom-name",
        "SBOM_DIGEST": "sbom-digest", "DMG_BUNDLE": "dmg-bundle-name", "SBOM_BUNDLE": "sbom-bundle-name",
    }
    return {prefix + name: build[key] if build else "" for name, key in names.items()}


class PublishTest(StepTest):
    def setUp(self):
        super().setUp()
        self.main = self.build("build", "App")

    def check(self, variant=None, **env):
        return self.run_step("Unpack and check the build", **{
            "VARIANT_PREFIX": "App-arm64" if variant else "",
            "DRY_RUN": "false",
            "SIGNER_WORKFLOW": "signer",
            **build_env(self.main), **build_env(variant, "VARIANT_"), **env,
        })[0]

    def test_one_build_is_checked_as_before(self):
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(self.gh_log.read_text().splitlines()), 2)

    def test_the_variant_gets_every_check_too(self):
        variant = self.build("build-variant", "App-arm64")
        result = self.check(variant)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue((self.root / "build-variant/Export/App.app").is_dir())
        self.assertIn(
            "attestation verify build-variant/App-arm64.dmg --bundle build-variant/App-arm64.dmg.intoto.jsonl",
            self.gh_log.read_text(),
        )

        self.assertNotEqual(self.check(variant, VARIANT_DMG_DIGEST="sha256:0").returncode, 0)
        self.assertNotEqual(self.check(variant, VARIANT_SBOM_BUNDLE="").returncode, 0)

    def assets(self, variant=None):
        signing = self.run_step("Sign installer DMG and SBOM (Sigstore)", **build_env(variant, "VARIANT_"))[0]
        self.assertEqual(signing.returncode, 0, signing.stderr)
        result, found = self.run_step(
            "Collect release assets", UPDATE_FILES="", **build_env(self.main), **build_env(variant, "VARIANT_"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return found["files"]

    def test_every_file_of_both_builds_goes_on_the_release(self):
        suffixes = ["", ".sigstore.json", ".sha256"]
        expected = [f"build/{name}{end}" for name in ("App.dmg", "App_1.0.cdx.json") for end in suffixes]
        expected += ["build/App.dmg.intoto.jsonl", "build/App_1.0.cdx.json.intoto.jsonl"]
        self.assertEqual(self.assets(), expected)

        variant = self.build("build-variant", "App-arm64")
        both = expected + [name.replace("build/App", "build-variant/App-arm64") for name in expected]
        self.assertEqual(self.assets(variant), both)

    def test_the_updates_release_gets_the_zip_and_deltas_of_each_feed(self):
        for folder, name in (("one", "App2-1.delta"), ("two", "App-arm64_2-1.delta")):
            (self.root / folder).mkdir()
            (self.root / folder / name).touch()
        main = {"ZIP_PATH": "build/App_1.0.zip", "DELTA_GLOB": f"{self.root}/one/*.delta"}
        none = {"VARIANT_ZIP_PATH": "", "VARIANT_DELTA_GLOB": ""}
        variant = {"VARIANT_ZIP_PATH": "build/App-arm64_1.0.zip", "VARIANT_DELTA_GLOB": f"{self.root}/two/*.delta"}

        expected = ["build/App_1.0.zip", f"{self.root}/one/App2-1.delta"]
        self.assertEqual(self.run_step("Collect update assets", **main, **none)[1]["files"], expected)
        self.assertEqual(
            self.run_step("Collect update assets", **main, **variant)[1]["files"],
            expected + ["build/App-arm64_1.0.zip", f"{self.root}/two/App-arm64_2-1.delta"],
        )


class DryRunTest(StepTest):
    def test_the_report_lists_the_variant(self):
        self.build("build", "App")
        (self.root / "build/App_1.0.cdx.json").write_text("{}")
        variant = self.build("build-variant", "App-arm64")
        (self.root / "feed.xml").touch()
        summary = self.root / "summary"
        env = {key: "" for key in re.findall(r"^          ([A-Z_]+): ", step("Dry run report"), re.M)}
        env.update(build_env(variant, "VARIANT_"), SPARKLE="true", GITHUB_STEP_SUMMARY=str(summary),
                   APPCAST_PATH="feed.xml", VARIANT_APPCAST_PATH="feed.xml")

        result, _ = self.run_step("Dry run report", **env)

        self.assertEqual(result.returncode, 0, result.stderr)
        text = summary.read_text()
        for name in ("App.dmg", "App-arm64.dmg", "App-arm64.dmg.sigstore.json", "App-arm64_1.0.cdx.json.sha256"):
            self.assertIn(f"| `{name}` |", text)
        self.assertNotIn("_missing_", text)
        self.assertIn("live variant feed", text)


if __name__ == "__main__":
    unittest.main()
