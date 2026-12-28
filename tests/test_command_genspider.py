from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from scrapy.commands.genspider import extract_domain, verify_url_scheme
from tests.utils.bases.commands import TestProjectBase
from tests.utils.cmdline import call, proc, write_recording_editor


def find_in_file(filename: Path, regex: str) -> re.Match[str] | None:
    """Find first pattern occurrence in file"""
    pattern = re.compile(regex)
    with filename.open("r", encoding="utf-8") as f:
        for line in f:
            match = pattern.search(line)
            if match is not None:
                return match
    return None


class TestGenspiderCommand(TestProjectBase):
    def test_arguments(self, proj_path: Path) -> None:
        spider = proj_path / self.project_name / "spiders" / "test_name.py"
        # only pass one argument. spider script shouldn't be created
        assert call("genspider", "test_name", cwd=proj_path) == 2
        assert not spider.exists()
        # pass two arguments <name> <domain>. spider script should be created
        assert call("genspider", "test_name", "test.com", cwd=proj_path) == 0
        assert spider.exists()

    @pytest.mark.parametrize(
        "tplname",
        [
            "basic",
            "crawl",
            "xmlfeed",
            "csvfeed",
        ],
    )
    def test_template(self, tplname: str, proj_path: Path) -> None:
        args = [f"--template={tplname}"] if tplname else []
        spname = "test_spider"
        spmodule = f"{self.project_name}.spiders.{spname}"
        spfile = proj_path / self.project_name / "spiders" / f"{spname}.py"
        _, out, _ = proc("genspider", spname, "test.com", *args, cwd=proj_path)
        assert (
            f"Created spider {spname!r} using template {tplname!r} in module:\n  {spmodule}"
            in out
        )
        assert spfile.exists()
        modify_time_before = spfile.stat().st_mtime
        _, out, _ = proc("genspider", spname, "test.com", *args, cwd=proj_path)
        assert f"Spider {spname!r} already exists in module" in out
        modify_time_after = spfile.stat().st_mtime
        assert modify_time_after == modify_time_before

    @pytest.mark.parametrize("suffix", ["", ".tmpl"])
    def test_custom_template_path(self, suffix: str, proj_path: Path) -> None:
        template = proj_path / "custom.tmpl"
        template.write_text(
            'import scrapy\n\n\nclass $classname(scrapy.Spider):\n    name = "$name"\n',
            encoding="utf-8",
        )
        spname = "test_spider"
        spfile = proj_path / self.project_name / "spiders" / f"{spname}.py"
        assert (
            call(
                "genspider",
                "-t",
                str(template)[: -len(".tmpl")] if suffix == "" else str(template),
                spname,
                "test.com",
                cwd=proj_path,
            )
            == 0
        )
        assert spfile.exists()
        assert "class TestSpiderSpider(scrapy.Spider):" in spfile.read_text(
            encoding="utf-8"
        )

    def test_list(self, proj_path: Path) -> None:
        assert call("genspider", "--list", cwd=proj_path) == 0

    def test_dump(self, proj_path: Path) -> None:
        assert call("genspider", "--dump=basic", cwd=proj_path) == 0
        assert call("genspider", "-d", "basic", cwd=proj_path) == 0

    @pytest.mark.parametrize(
        "args",
        [("--dump=nonexistent",), ("-t", "nonexistent", "test_name", "test.com")],
    )
    def test_unknown_template(self, args: tuple[str, ...], proj_path: Path) -> None:
        returncode, out, err = proc("genspider", *args, cwd=proj_path)
        assert returncode == 0, err
        assert "Unable to find template: nonexistent" in out
        assert not (proj_path / self.project_name / "spiders" / "test_name.py").exists()

    def test_name_not_starting_with_a_letter(self, proj_path: Path) -> None:
        """The module name, unlike the spider name, is prefixed with a letter."""
        _, out, err = proc("genspider", "1st_spider", "test.com", cwd=proj_path)
        assert "Created spider '1st_spider'" in out, err
        spider = proj_path / self.project_name / "spiders" / "a1st_spider.py"
        assert spider.exists()
        assert find_in_file(spider, r'name\s*=\s*"1st_spider"') is not None

    @pytest.mark.skipif(
        sys.platform == "win32", reason="requires a POSIX shell editor script"
    )
    def test_edit(self, proj_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        spider = proj_path / self.project_name / "spiders" / "example2.py"
        edited = proj_path / "edited.txt"
        editor = proj_path / "fake-editor.sh"
        write_recording_editor(editor)
        # The extra argument exercises shlex-splitting of the EDITOR value.
        monkeypatch.setenv("EDITOR", f"{editor} {edited}")

        returncode, _, err = proc(
            "genspider", "--edit", "example2", "example2.com", cwd=proj_path
        )

        assert returncode == 0, err
        assert "ModuleNotFoundError" not in err
        assert spider.exists()
        assert (proj_path / edited.read_text(encoding="utf-8")).resolve() == (
            spider.resolve()
        )

    def test_same_name_as_project(self, proj_path: Path) -> None:
        _, out, err = proc("genspider", self.project_name, "test.com", cwd=proj_path)
        assert "Cannot create a spider with the same name as your project" in out, err
        assert not (
            proj_path / self.project_name / "spiders" / f"{self.project_name}.py"
        ).exists()

    @pytest.mark.parametrize("force", [True, False])
    def test_same_filename_as_existing_spider(
        self, force: bool, proj_path: Path
    ) -> None:
        file_name = "example"
        file_path = proj_path / self.project_name / "spiders" / f"{file_name}.py"
        assert call("genspider", file_name, "example.com", cwd=proj_path) == 0
        assert file_path.exists()

        # change name of spider but not its file name
        with file_path.open("r+", encoding="utf-8") as spider_file:
            file_data = spider_file.read()
            file_data = file_data.replace('name = "example"', 'name = "renamed"')
            spider_file.seek(0)
            spider_file.write(file_data)
            spider_file.truncate()
        modify_time_before = file_path.stat().st_mtime
        file_contents_before = file_data

        if force:
            _, out, _ = proc(
                "genspider", "--force", file_name, "example.com", cwd=proj_path
            )
            assert (
                f"Created spider {file_name!r} using template 'basic' in module" in out
            )
            modify_time_after = file_path.stat().st_mtime
            assert modify_time_after != modify_time_before
            file_contents_after = file_path.read_text(encoding="utf-8")
            assert file_contents_after != file_contents_before
        else:
            _, out, _ = proc("genspider", file_name, "example.com", cwd=proj_path)
            assert f"{file_path.resolve()} already exists" in out
            modify_time_after = file_path.stat().st_mtime
            assert modify_time_after == modify_time_before
            file_contents_after = file_path.read_text(encoding="utf-8")
            assert file_contents_after == file_contents_before

    @pytest.mark.parametrize(
        ("url", "domain"),
        [
            ("test.com", "test.com"),
            ("https://test.com", "test.com"),
        ],
    )
    def test_url(self, url: str, domain: str, proj_path: Path) -> None:
        assert call("genspider", "--force", "test_name", url, cwd=proj_path) == 0
        spider = proj_path / self.project_name / "spiders" / "test_name.py"
        m = find_in_file(spider, r"allowed_domains\s*=\s*\[['\"](.+)['\"]\]")
        assert m is not None
        assert m.group(1) == domain
        m = find_in_file(spider, r"start_urls\s*=\s*\[['\"](.+)['\"]\]")
        assert m is not None
        assert m.group(1) == f"https://{domain}"

    @pytest.mark.parametrize(
        ("url", "expected_domain", "expected_start_url"),
        [
            ("localhost:8080", "localhost", "https://localhost:8080"),
            ("example.com:8080", "example.com", "https://example.com:8080"),
            ("example.com:8080/foo", "example.com", "https://example.com:8080/foo"),
            ("//example.com", "example.com", "https://example.com"),
            ("//example.com:8080/foo", "example.com", "https://example.com:8080/foo"),
            ("http://localhost:8080", "localhost", "http://localhost:8080"),
        ],
    )
    def test_url_host_port_and_protocol_relative(
        self,
        url: str,
        expected_domain: str,
        expected_start_url: str,
        proj_path: Path,
    ) -> None:
        assert call("genspider", "--force", "test_name", url, cwd=proj_path) == 0
        spider = proj_path / self.project_name / "spiders" / "test_name.py"
        m = find_in_file(spider, r"allowed_domains\s*=\s*\[['\"](.+)['\"]\]")
        assert m is not None
        assert m.group(1) == expected_domain
        m = find_in_file(spider, r"start_urls\s*=\s*\[['\"](.+)['\"]\]")
        assert m is not None
        assert m.group(1) == expected_start_url

    @pytest.mark.parametrize(
        ("url", "expected", "template"),
        [
            # basic
            ("https://test.com", "https://test.com", "basic"),
            ("http://test.com", "http://test.com", "basic"),
            ("http://test.com/other/path", "http://test.com/other/path", "basic"),
            ("test.com/other/path", "https://test.com/other/path", "basic"),
            # crawl
            ("https://test.com", "https://test.com", "crawl"),
            ("http://test.com", "http://test.com", "crawl"),
            ("http://test.com/other/path", "http://test.com/other/path", "crawl"),
            ("test.com/other/path", "https://test.com/other/path", "crawl"),
            ("test.com", "https://test.com", "crawl"),
            # xmlfeed
            ("https://test.com/feed.xml", "https://test.com/feed.xml", "xmlfeed"),
            ("http://test.com/feed.xml", "http://test.com/feed.xml", "xmlfeed"),
            ("test.com/feed.xml", "https://test.com/feed.xml", "xmlfeed"),
            # csvfeed
            ("https://test.com/feed.csv", "https://test.com/feed.csv", "csvfeed"),
            ("http://test.com/feed.xml", "http://test.com/feed.xml", "csvfeed"),
            ("test.com/feed.csv", "https://test.com/feed.csv", "csvfeed"),
        ],
    )
    def test_template_start_urls(
        self, url: str, expected: str, template: str, proj_path: Path
    ) -> None:
        assert (
            call(
                "genspider", "-t", template, "--force", "test_name", url, cwd=proj_path
            )
            == 0
        )
        spider = proj_path / self.project_name / "spiders" / "test_name.py"
        m = find_in_file(spider, r"start_urls\s*=\s*\[['\"](.+)['\"]\]")
        assert m is not None
        assert m.group(1) == expected


class TestGenspiderStandaloneCommand:
    def test_generate_standalone_spider(self, tmp_path: Path) -> None:
        call("genspider", "example", "example.com", cwd=tmp_path)
        assert Path(tmp_path, "example.py").exists()

    @pytest.mark.skipif(
        sys.platform == "win32", reason="requires a POSIX shell editor script"
    )
    def test_edit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        spider = tmp_path / "example.py"
        edited = tmp_path / "edited.txt"
        editor = tmp_path / "fake-editor.sh"
        write_recording_editor(editor)
        monkeypatch.setenv("EDITOR", f"{editor} {edited}")

        returncode, _, err = proc(
            "genspider", "--edit", "example", "example.com", cwd=tmp_path
        )

        assert returncode == 0, err
        assert spider.exists()
        assert (tmp_path / edited.read_text(encoding="utf-8")).resolve() == (
            spider.resolve()
        )

    @pytest.mark.parametrize("force", [True, False])
    def test_same_name_as_existing_file(self, force: bool, tmp_path: Path) -> None:
        file_name = "example"
        file_path = Path(tmp_path, file_name + ".py")
        _, out, _ = proc("genspider", file_name, "example.com", cwd=tmp_path)
        assert f"Created spider {file_name!r} using template 'basic' " in out
        assert file_path.exists()
        modify_time_before = file_path.stat().st_mtime
        file_contents_before = file_path.read_text(encoding="utf-8")

        if force:
            # use different template to ensure contents were changed
            _, out, _ = proc(
                "genspider",
                "--force",
                "-t",
                "crawl",
                file_name,
                "example.com",
                cwd=tmp_path,
            )
            assert f"Created spider {file_name!r} using template 'crawl' " in out
            modify_time_after = file_path.stat().st_mtime
            assert modify_time_after != modify_time_before
            file_contents_after = file_path.read_text(encoding="utf-8")
            assert file_contents_after != file_contents_before
        else:
            _, out, _ = proc("genspider", file_name, "example.com", cwd=tmp_path)
            assert (
                f"{Path(tmp_path, file_name + '.py').resolve()} already exists" in out
            )
            modify_time_after = file_path.stat().st_mtime
            assert modify_time_after == modify_time_before
            file_contents_after = file_path.read_text(encoding="utf-8")
            assert file_contents_after == file_contents_before


@pytest.mark.parametrize(
    ("url", "expected_url", "expected_domain"),
    [
        ("test.com", "https://test.com", "test.com"),
        ("test.com/path", "https://test.com/path", "test.com"),
        ("https://test.com", "https://test.com", "test.com"),
        ("http://test.com:8080/path", "http://test.com:8080/path", "test.com"),
        ("localhost:8080", "https://localhost:8080", "localhost"),
        ("example.com:8080", "https://example.com:8080", "example.com"),
        ("example.com:8080/foo?a=1", "https://example.com:8080/foo?a=1", "example.com"),
        ("//example.com", "https://example.com", "example.com"),
        ("//example.com:8080/foo", "https://example.com:8080/foo", "example.com"),
        ("[::1]:8080", "https://[::1]:8080", "::1"),
        ("//[::1]:8080", "https://[::1]:8080", "::1"),
    ],
)
def test_verify_url_scheme_and_extract_domain(
    url: str, expected_url: str, expected_domain: str
) -> None:
    verified = verify_url_scheme(url)
    assert verified == expected_url
    assert extract_domain(verified) == expected_domain
