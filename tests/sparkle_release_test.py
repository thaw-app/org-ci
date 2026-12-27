import re
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

ACTION = Path(__file__).parent.parent / "actions/sparkle-release/action.yml"


def helpers():
    text = ACTION.read_text()
    start = text.index("        channel_of_tag() {")
    end = text.index("        release_line=", start)
    return "\n".join(line[8:] for line in text[start:end].splitlines())


def line_of(tag):
    result = subprocess.run(
        ["bash", "-c", helpers() + '\nline_of_tag "$1"', "bash", tag],
        capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


class ReleaseLineTest(unittest.TestCase):
    def test_tags_group_by_channel_and_major_version(self):
        cases = {
            "2.2.0-beta.2": "beta/2",
            "2.2.0-rc.1": "beta/2",
            "2.1.0": "stable/2",
            "v2.0.1": "stable/2",
            "3.0.0-beta.6": "beta/3",
            "3.0.0-alpha.13": "alpha/3",
            "3.0.0": "stable/3",
            "3.0.2-beta": "beta/3",
            "3.1.0-alpha": "alpha/3",
            "3.0.0-rc": "beta/3",
        }
        for tag, line in cases.items():
            with self.subTest(tag=tag):
                self.assertEqual(line_of(tag), line)

    def test_a_2x_beta_never_shares_a_line_with_3x_betas(self):
        # generate_appcast wrote nothing for 2.2.0-beta.2 when 3.0.0-beta.6's
        # higher build number came along as a prior archive.
        self.assertNotEqual(line_of("2.2.0-beta.2"), line_of("3.0.0-beta.6"))
        self.assertEqual(line_of("2.2.0-beta.2"), line_of("2.2.0-beta.1"))

    def test_both_filters_compare_whole_release_lines(self):
        # A filter that compared channels alone would let 3.x betas back into a 2.x run.
        text = ACTION.read_text()
        self.assertIn('[[ "$(line_of_tag "$prior_tag")" == "$release_line" ]]', text)
        self.assertIn('staged_line="$(line_of_tag "$staged_tag")"', text)
        self.assertNotRegex(text, r'channel_of_tag "\$(prior|staged)_tag"')

    def test_the_release_line_uses_the_tag_major_version(self):
        self.assertRegex(
            ACTION.read_text(),
            re.escape('release_line="${CHANNEL:-stable}/$(major_of_tag "$TAG")"'),
        )


def shell_function(name, first=None):
    """The action's source from the function `first` up to the call of `name`."""
    text = ACTION.read_text()
    start = text.index(f"        {first or name}() {{")
    end = text.index(f"        {name}\n", start)
    return "\n".join(line[8:] for line in text[start:end].splitlines())


# Accepts a signature only when it is the first 16 hex digits of the file's SHA-256.
FAKE_SIGN_UPDATE = """#!/bin/bash
[[ "$1" == --verify && "$2" == --ed-key-file ]] || exit 2
[[ "$5" == "$(shasum -a 256 < "$4" | cut -c1-16)" ]]
"""

APPCAST = """<?xml version="1.0" standalone="yes"?>
<rss xmlns:sparkle="http://www.andymatuschak.org/xml-namespaces/sparkle" version="2.0">
  <channel>
    <item>
      <title>1.0</title>
      <description><![CDATA[<p>Notes for 1.0</p>]]></description>
      <enclosure url="https://github.com/o/r/releases/download/1.0/App_1.0.zip" sparkle:edSignature="{good}"/>
      <sparkle:deltas>
        <enclosure url="https://github.com/o/r/releases/download/1.0/App2-1.delta" sparkle:edSignature="{good}"/>
      </sparkle:deltas>
    </item>
    <item>
      <title>0.9</title>
      <enclosure url="https://github.com/o/r/releases/download/0.9/App_0.9.zip" sparkle:edSignature="0000000000000000"/>
    </item>
  </channel>
</rss>
"""


class PriorArchiveTest(unittest.TestCase):
    def test_a_prior_zip_stays_only_with_its_appcast_signature_and_keeps_its_notes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archives, pages, tools = root / "archives", root / "pages", root / "bin"
            for path in (archives, pages, tools):
                path.mkdir()
            for name in ("App_2.0.zip", "App_1.0.zip", "App_0.9.zip", "App_0.8.zip"):
                (archives / name).write_bytes(name.encode())
            good = subprocess.run(
                ["shasum", "-a", "256", str(archives / "App_1.0.zip")],
                capture_output=True, text=True, check=True,
            ).stdout[:16]
            (pages / "appcast.xml").write_text(APPCAST.replace("{good}", good))
            sign_update = tools / "sign_update"
            sign_update.write_text(FAKE_SIGN_UPDATE)
            sign_update.chmod(0o755)

            result = subprocess.run(
                ["bash", "-c", shell_function("keep_signed_priors") + "\nkeep_signed_priors"],
                capture_output=True, text=True, check=True,
                env={
                    "PATH": "/usr/bin:/bin",
                    "SPARKLE_ARCHIVES": str(archives),
                    "SPARKLE_PAGES": str(pages),
                    "SPARKLE_BIN": str(tools),
                    "ZIP_PATH": str(root / "build" / "App_2.0.zip"),
                    "key_file": str(root / "key"),
                },
            )

            self.assertEqual(
                sorted(path.name for path in archives.iterdir()),
                ["App_1.0.html", "App_1.0.zip", "App_2.0.zip"],
                result.stdout,
            )
            self.assertEqual((archives / "App_1.0.html").read_text(), "<p>Notes for 1.0</p>\n")
            self.assertIn("Dropping App_0.9.zip", result.stdout)
            self.assertIn("Dropping App_0.8.zip", result.stdout)

    def test_a_count_of_zero_fetches_no_prior_zip(self):
        # The count was checked after a download, so 0 still fetched one ZIP.
        text = ACTION.read_text()
        loop = text[text.index('while IFS= read -r release_tag; do'):]
        self.assertLess(
            loop.index('[[ "$fetched" -ge "$PREVIOUS_COUNT" ]] && break'),
            loop.index('download_prior_zip "$release_tag"'),
        )


def step_script(name):
    text = ACTION.read_text()
    step = text.index(f"    - name: {name}\n")
    start = text.index("\n", text.index("      run: |", step)) + 1
    end = text.index("\n    - name:", start)
    return "\n".join(line[8:] for line in text[start:end].splitlines())


class PublishedZipTest(unittest.TestCase):
    def package(self, root, published):
        output = root / "output"
        output.touch()
        result = subprocess.run(
            ["bash", "-c", step_script("Package notarized ZIP")],
            cwd=root, capture_output=True, text=True,
            env={
                "PATH": "/usr/bin:/bin",
                "APP_NAME": "App.app",
                "TAG": "2.0-beta",
                "ASSET_PREFIX": "App",
                "EXPORT_PATH": str(root / "no-export"),
                "PUBLISHED_ZIP": str(published),
                "GITHUB_OUTPUT": str(output),
            },
        )
        return result, output.read_text()

    def test_a_published_zip_is_signed_byte_for_byte(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            published = root / "download" / "App_2.0-beta.zip"
            published.parent.mkdir()
            published.write_bytes(b"published")

            result, output = self.package(root, published)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "build/App_2.0-beta.zip").read_bytes(), b"published")
            self.assertIn("zip-path=build/App_2.0-beta.zip", output)

    def test_a_zip_with_another_name_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            published = root / "App_1.9.zip"
            published.write_bytes(b"older")

            result, _ = self.package(root, published)

            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((root / "build").exists())


class LoadAppcastTest(unittest.TestCase):
    def load(self, gh, feed_repo="o/updates"):
        """The step from the read of the feed to the guard that fetches prior ZIPs."""
        text = ACTION.read_text()
        start = text.index("        load_appcast() {")
        end = text.index("        download_prior_zip() {", start)
        guard = next(line for line in text[end:].splitlines() if "$appcast_loaded" in line)
        source = "\n".join(line[8:] for line in [*text[start:end].splitlines(), guard, "          echo prior ZIPs", "        fi"])
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "gh").write_text(f'#!/bin/bash\necho "$GH_TOKEN $*" >> "{root}/gh.log"\n{gh}\n')
            (root / "gh").chmod(0o755)
            result = subprocess.run(
                ["bash", "-c", "set -euo pipefail\n" + source], capture_output=True, text=True,
                env={
                    "PATH": f"{root}:/usr/bin:/bin", "RUNNER_TEMP": folder, "pages": folder,
                    "FEED_REPO": feed_repo, "CALLER_REPO": "o/r", "APPCAST_FILE": "appcast-arm64.xml",
                    "APPCAST_TITLE": "App", "GH_TOKEN": "own", "UPDATES_TOKEN": "updates",
                },
            )
            return result, (root / "appcast.xml").read_text(), (root / "gh.log").read_text()

    def test_an_existing_feed_is_read_with_the_token_of_its_repository(self):
        for repo, token in {"o/updates": "updates", "o/r": "own"}.items():
            with self.subTest(repo=repo):
                result, feed, log = self.load("echo '<rss>old</rss>'", repo)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(feed, "<rss>old</rss>\n")
                self.assertIn("prior ZIPs", result.stdout)
                self.assertTrue(log.startswith(f"{token} api "), log)
                self.assertIn(f"repos/{repo}/contents/appcast-arm64.xml?ref=gh-pages", log)

    def test_a_missing_feed_starts_empty(self):
        result, feed, _ = self.load("""echo '{"status":"404"}'; echo 'gh: Not Found (HTTP 404)' >&2; exit 1""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("<title>App</title>", feed)
        self.assertNotIn("404", feed)
        self.assertNotIn("prior ZIPs", result.stdout)

    def test_a_feed_that_cannot_be_read_stops_the_release(self):
        cases = {
            "a server error": "echo 'gh: Service Unavailable (HTTP 503)' >&2; exit 1",
            "no network": "echo 'error connecting to api.github.com' >&2; exit 1",
            "an empty answer": "exit 0",
        }
        for name, gh in cases.items():
            with self.subTest(name=name):
                result, feed, _ = self.load(gh)
                self.assertEqual(result.returncode, 1)
                self.assertIn("::error::Could not read appcast-arm64.xml from o/updates@gh-pages", result.stdout)
                self.assertNotIn("<rss", feed)


class DeltaMatchBinaryTest(unittest.TestCase):
    TOOL = "Contents/Resources/bin/tool"

    def tool(self, root, number):
        source, tool = root / "tool.c", root / f"tool-{number}"
        source.write_text(f"int main(void) {{ return {number}; }}\n")
        subprocess.run(["xcrun", "clang", "-o", str(tool), str(source)], check=True)
        return tool

    def archive(self, path, content):
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("My App [Beta].app/Contents/Info.plist", "")
            if content is not None:
                archive.writestr(f"My App [Beta].app/{self.TOOL}", content)

    def drop(self, root, binary=TOOL):
        script = "set -euo pipefail\n" + shell_function("drop_changed_priors", first="binary_uuids")
        return subprocess.run(
            ["bash", "-c", script + "\ndrop_changed_priors"], capture_output=True, text=True,
            env={
                "PATH": "/usr/bin:/bin",
                "RUNNER_TEMP": str(root),
                "SPARKLE_ARCHIVES": str(root / "archives"),
                "ZIP_PATH": str(root / "archives/App_3.0.zip"),
                "APP_NAME": "My App [Beta].app",
                "DELTA_MATCH_BINARY": binary,
            },
        )

    def test_only_a_prior_with_another_build_of_the_binary_is_dropped(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            archives = root / "archives"
            archives.mkdir()
            tool, older = self.tool(root, 1), self.tool(root, 2)
            self.archive(archives / "App_3.0.zip", tool.read_bytes())
            subprocess.run(["codesign", "-f", "-s", "-", "-i", "again", str(tool)], check=True, capture_output=True)
            self.archive(archives / "App_2.0.zip", tool.read_bytes())
            self.archive(archives / "App_1.0.zip", older.read_bytes())
            self.archive(archives / "App_0.9.zip", None)
            (archives / "App_1.0.html").touch()
            (archives / "App_2.0.html").touch()

            self.assertEqual(self.drop(root, binary="").returncode, 0)
            self.assertEqual(len(list(archives.glob("*.zip"))), 4)

            result = self.drop(root)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                sorted(path.name for path in archives.iterdir()),
                ["App_2.0.html", "App_2.0.zip", "App_3.0.zip"],
                result.stdout,
            )

    def test_a_path_the_new_app_does_not_have_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "archives").mkdir()
            self.archive(root / "archives/App_3.0.zip", None)

            result = self.drop(root)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("::error::", result.stdout)


class DeltaNameTest(unittest.TestCase):
    PREFIX = "https://github.com/o/r/releases/download/3.0/"

    def rename(self, root, asset_prefix, appcast):
        (root / "Mi Café3-2.delta").touch()
        (root / "appcast.xml").write_text(appcast)
        script = "set -euo pipefail\n" + shell_function("name_deltas_after_prefix")
        return subprocess.run(
            ["bash", "-c", script + "\nname_deltas_after_prefix"], capture_output=True, text=True,
            env={
                "PATH": "/usr/bin:/bin",
                "SPARKLE_ARCHIVES": str(root),
                "SPARKLE_PAGES": str(root),
                "APP_NAME": "Mi Café.app",
                "ASSET_PREFIX": asset_prefix,
                "download_prefix": self.PREFIX,
            },
        )

    def test_deltas_take_the_asset_prefix_and_older_links_stay(self):
        older = 'url="https://github.com/o/r/releases/download/2.0/Mi%20Caf%C3%A92-1.delta"'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result = self.rename(root, "App-arm64", f'<a url="{self.PREFIX}Mi%20Caf%C3%A93-2.delta"/><b {older}/>')

            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual([path.name for path in root.glob("*.delta")], ["App-arm64_3-2.delta"])
            self.assertEqual(
                (root / "appcast.xml").read_text(), f'<a url="{self.PREFIX}App-arm64_3-2.delta"/><b {older}/>',
            )

    def test_a_prefix_that_is_the_app_name_changes_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            result = self.rename(root, "Mi Café", "<a/>")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root / "Mi Café3-2.delta").exists())

    def test_a_delta_the_appcast_does_not_link_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertNotEqual(self.rename(Path(folder), "App-arm64", "<a/>").returncode, 0)


class AppcastFileTest(unittest.TestCase):
    def folders(self, name):
        text = step_script("Prepare archives and existing appcast")
        script = text[:text.index('rm -rf "$archives" "$pages"')] + 'echo "$archives $pages"'
        return subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True,
            env={"PATH": "/usr/bin:/bin", "RUNNER_TEMP": "/t", "APPCAST_FILE": name},
        )

    def test_the_default_feed_keeps_its_folders_and_another_gets_its_own(self):
        self.assertEqual(self.folders("appcast.xml").stdout, "/t/sparkle-archives /t/gh-pages\n")
        self.assertEqual(
            self.folders("appcast-arm64.xml").stdout,
            "/t/sparkle-archives-appcast-arm64 /t/gh-pages-appcast-arm64\n",
        )

    def test_a_name_that_is_not_a_plain_xml_file_is_refused(self):
        for name in ("", "feeds/appcast.xml", "../appcast.xml", "appcast.json"):
            with self.subTest(name=name):
                self.assertNotEqual(self.folders(name).returncode, 0)

    def test_every_remote_read_uses_the_name(self):
        script = step_script("Prepare archives and existing appcast")
        self.assertNotRegex(script, r"gh-pages:appcast\.xml|contents/appcast\.xml")


if __name__ == "__main__":
    unittest.main()
