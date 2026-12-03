"""Files and Markdown beside a manifest, and what they are not allowed to put on a page.

Prose reaches the public site from two places a pull request controls: the files under
standards/<id>/content/ and the `notes:` field of a manifest. Review should catch a hostile one,
but these checks make the safe outcome structural, as test_untrusted_manifest_fields.py does for
the manifest's URL fields.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fakes import MANIFEST, workspace

from cairn.cli import EXIT_INCOMPLETE, main
from cairn.config import site_dir
from cairn.manifest import ManifestError, load_all, load_standard
from cairn.render import render_site

# --- symbolic links under standards/ (#51) -----------------------------------------------------

SECRET = "placeholder-token-for-tests"


def _secret(tmp_path: Path) -> Path:
    """A file outside the workspace holding a credential, standing in for /proc/self/environ.

    Shaped so that reading it as YAML fails, because PyYAML's error quotes the offending line:
    a manifest that is a link to it leaks the secret through the refusal message alone.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "environ"
    target.write_text(f"GITHUB_TOKEN: {SECRET}: x\n", encoding="utf-8")
    return target


def _link_overview(demo: Path, secret: Path) -> None:
    (demo / "content").mkdir()
    (demo / "content" / "overview.md").symlink_to(secret)


def _link_release_notes(demo: Path, secret: Path) -> None:
    (demo / "content").mkdir()
    (demo / "content" / "1.0.0.md").symlink_to(secret)


def _link_content_folder(demo: Path, secret: Path) -> None:
    (secret.parent / "overview.md").write_text(secret.read_text(encoding="utf-8"), encoding="utf-8")
    (demo / "content").symlink_to(secret.parent, target_is_directory=True)


def _link_manifest(demo: Path, secret: Path) -> None:
    (demo / "standard.yaml").unlink()
    (demo / "standard.yaml").symlink_to(secret)


def _link_standard_folder(demo: Path, secret: Path) -> None:
    elsewhere = secret.parent / "demo"
    elsewhere.mkdir()
    (elsewhere / "standard.yaml").write_text(MANIFEST, encoding="utf-8")
    (elsewhere / "content").mkdir()
    (elsewhere / "content" / "overview.md").symlink_to(secret)
    (demo / "standard.yaml").unlink()
    demo.rmdir()
    demo.symlink_to(elsewhere, target_is_directory=True)


def _link_dangling(demo: Path, secret: Path) -> None:
    (demo / "content").mkdir()
    (demo / "content" / "overview.md").symlink_to(secret.parent / "not-there-yet")


def _link_outside_any_standard(demo: Path, secret: Path) -> None:
    (demo.parent / "README.md").symlink_to(secret)


LINKS = {
    "content/overview.md": _link_overview,
    "content/<version>.md": _link_release_notes,
    "content folder": _link_content_folder,
    "standard.yaml": _link_manifest,
    "standard folder": _link_standard_folder,
    "dangling link": _link_dangling,
    "file beside the standards": _link_outside_any_standard,
}


def _linked_workspace(tmp_path: Path, case: str) -> Path:
    root = workspace(tmp_path / "ws")
    LINKS[case](root / "standards" / "demo", _secret(tmp_path))
    return root


@pytest.mark.parametrize("case", LINKS)
def test_validate_refuses_a_symbolic_link_anywhere_under_standards(tmp_path, case):
    """Regression for #51: git and Docker's COPY keep a link as a link, and every reader of these
    files follows it, so a merged link to /proc/self/environ published the syncer's environment.
    Each case is a different place to put one; all of them must be refused, by name."""
    root = _linked_workspace(tmp_path, case)

    with pytest.raises(ManifestError, match="symbolic links are refused") as caught:
        load_all(root)

    print(f"{case} refused with:\n{caught.value}")
    assert "standards" in str(caught.value), "the refusal does not say where the link is"
    assert SECRET not in str(caught.value), "the refusal quoted what the link points at"


def test_a_linked_manifest_is_refused_before_it_is_read(tmp_path, capsys):
    """The order matters as much as the refusal. A manifest that is a link to a secret, read and
    then rejected as invalid YAML, prints the line it failed on, and the CI log of a pull request
    is public. `cairn validate` must refuse the link without ever opening it."""
    root = _linked_workspace(tmp_path, "standard.yaml")

    code = main(["validate", "--root", str(root)])

    out = capsys.readouterr()
    print(f"exit {code}\nstdout:\n{out.out}\nstderr:\n{out.err}")
    assert code == EXIT_INCOMPLETE
    assert "symbolic links are refused" in out.err
    assert SECRET not in out.out + out.err


def test_load_standard_refuses_a_link_in_its_own_folder(tmp_path):
    """load_standard is the public way to validate one folder, so it carries the same refusal as
    load_all rather than relying on its caller to have walked the tree first."""
    root = _linked_workspace(tmp_path, "content/overview.md")
    with pytest.raises(ManifestError, match="symbolic links are refused") as caught:
        load_standard(root / "standards" / "demo", root=root)
    print(caught.value)


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list a directory whatever its mode")
def test_a_folder_the_check_cannot_list_is_refused_not_skipped(tmp_path):
    """os.walk skips a directory it cannot list unless told otherwise, and a directory nobody
    looked inside is one whose links nobody checked. That must fail, not pass by omission."""
    root = workspace(tmp_path / "ws")
    hidden = root / "standards" / "demo" / "content"
    hidden.mkdir()
    hidden.chmod(0)
    try:
        with pytest.raises(ManifestError, match="cannot be listed") as caught:
            load_all(root)
    finally:
        hidden.chmod(0o755)
    print(caught.value)


def test_regular_files_under_standards_still_validate(tmp_path):
    root = workspace(tmp_path / "ws")
    content = root / "standards" / "demo" / "content"
    content.mkdir()
    (content / "overview.md").write_text("# Demo\n\nPlain prose.\n", encoding="utf-8")
    assert [s.id for s in load_all(root)] == ["demo"]


# The render's own refusal, for links that appear after validation ran. Each case links one
# prose file, renders, and names the page it would have reached.
RENDERED_LINKS = {
    "content/overview.md": (_link_overview, "index.html"),
    "content/<version>.md": (_link_release_notes, "v1.0.0/index.html"),
    "content folder": (_link_content_folder, "index.html"),
}


@pytest.mark.parametrize("case", RENDERED_LINKS)
def test_the_render_refuses_linked_prose_it_is_handed(tmp_path, case):
    """Regression for #51 at the point of publication: `_read_content` checked `is_file()` and
    called `read_text()`, and both follow links. The render reads prose well after validation
    and is the step that publishes it, so it refuses the link itself, falls back as it does for
    unreadable prose, and counts the page as degraded so the run reports CONTENT UNREADABLE."""
    link, page = RENDERED_LINKS[case]
    root = workspace(tmp_path / "ws")
    standards = load_all(root)
    link(root / "standards" / "demo", _secret(tmp_path))

    lines: list[str] = []
    degraded = render_site(standards, root, log=lines.append)

    html = (site_dir(root) / "demo" / page).read_text(encoding="utf-8")
    warnings = [line for line in lines if "[WARN]" in line]
    print(f"{case}: degraded={degraded}\n" + "\n".join(warnings))
    assert SECRET not in html, f"the linked file's contents reached /demo/{page}"
    assert degraded == 1
    assert len(warnings) == 1 and "refused" in warnings[0], warnings
    if page == "index.html":
        assert "<p>A demo standard.</p>" in html, "the page did not fall back to its summary"


def test_the_render_still_publishes_ordinary_prose(tmp_path):
    root = workspace(tmp_path / "ws")
    content = root / "standards" / "demo" / "content"
    content.mkdir()
    (content / "overview.md").write_text("Plain *prose* here.\n", encoding="utf-8")
    (content / "1.0.0.md").write_text("Notes for the release.\n", encoding="utf-8")

    degraded = render_site(load_all(root), root, log=lambda *a: None)

    assert degraded == 0
    assert "<em>prose</em>" in (site_dir(root) / "demo" / "index.html").read_text(encoding="utf-8")
    assert "Notes for the release." in (site_dir(root) / "demo" / "v1.0.0" / "index.html").read_text(encoding="utf-8")
