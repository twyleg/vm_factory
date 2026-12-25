from pathlib import Path
from unittest.mock import patch

import pytest

from vm_factory.guest.project import mount, unmount


def test_mount_is_idempotent_and_preserves_existing_mount(tmp_path: Path) -> None:
    target = tmp_path / "space alias"
    target.mkdir()
    with patch("vm_factory.guest.project.mounted", return_value=("tag", "virtiofs")), patch("subprocess.run") as run:
        mount(str(target), "tag")
        run.assert_not_called()
    with patch("vm_factory.guest.project.mounted", return_value=("other", "virtiofs")), patch("subprocess.run") as run:
        with pytest.raises(RuntimeError, match="Another filesystem"):
            unmount(str(target), "tag")
        run.assert_not_called()


def test_mount_rejects_nonempty_directory_and_symlink(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "file").write_text("keep")
    link = tmp_path / "link"
    link.symlink_to(project, target_is_directory=True)
    with patch("vm_factory.guest.project.mounted", return_value=None), patch("subprocess.run") as run:
        with pytest.raises(RuntimeError, match="not empty"):
            mount(str(project), "tag")
        with pytest.raises(RuntimeError, match="symlink"):
            mount(str(link), "tag")
        run.assert_not_called()
    assert (project / "file").read_text() == "keep"
