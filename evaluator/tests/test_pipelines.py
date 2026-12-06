from pathlib import Path

from evaluator import pipelines


def test_remove_planted_result_files(tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("")
    submit = tmp_path / "submit"
    submit.mkdir()

    (submit / "file").write_text("<script>")
    (submit / "link").symlink_to(outside)
    (submit / "dir").mkdir()
    (submit / "dir" / "link").symlink_to(outside)
    for name in ("file", "link", "dir", "missing"):
        pipelines.remove_path(str(submit / name))

    assert list(submit.iterdir()) == []
    assert (outside / "keep").exists()
