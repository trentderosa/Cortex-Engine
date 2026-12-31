"""The files the local agent may touch: confinement, secrets, reading, searching, and applying approved changes."""
import os
import subprocess
from pathlib import Path

import pytest

from cortex_engine.core import local_workspace as lw
from cortex_engine.core.local_workspace import Workspace, WorkspaceError, resolve_root

SECRET = "TOP-SECRET-VALUE"
posix_only = pytest.mark.skipif(os.name == "nt", reason="needs symlinks and POSIX paths")


@pytest.fixture
def folder(tmp_path):
    """A project next to files that must stay out of reach."""
    root = (tmp_path / "project").resolve()
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n\n\nprint(add(1, 2))\n")
    (root / "README.md").write_text("# Demo\nAdds numbers.\n")
    (tmp_path / "outside.txt").write_text(SECRET)
    (tmp_path / "project-evil").mkdir()  # shares the folder's name as a prefix
    (tmp_path / "project-evil" / "x.txt").write_text(SECRET)
    return root


@pytest.fixture
def ws(folder):
    return Workspace(str(folder))


def everything(ws):
    """Each way to use a path."""
    return [
        ws.list_files,
        ws.read_file,
        lambda path: ws.search_files("a", path),
        lambda path: ws.propose_edit(path, "a", "b", "r"),
        lambda path: ws.propose_new_file(path, "x", "r"),
    ]


@pytest.mark.parametrize(
    "path",
    [
        "..", "../outside.txt", "src/../../outside.txt", "./src/./../../outside.txt", "../project-evil/x.txt", "/etc/passwd", "/",
        "src/../../project/../outside.txt", "//etc/passwd", "../../../../../../../../etc/passwd", "missing/../../outside.txt",
    ],
)  # fmt: skip
def test_no_path_leads_out_of_the_folder(ws, path):
    for use in everything(ws):
        with pytest.raises(WorkspaceError, match="outside the project folder"):
            use(path)


@pytest.mark.parametrize("path", ["  ", "a\x00b", "a\nb", None, 5, "..\\outside.txt" if os.name != "nt" else "C:x"])
def test_malformed_paths_are_refused(ws, path):
    for use in everything(ws):
        with pytest.raises(WorkspaceError):
            use(path)


@posix_only
def test_a_path_that_is_too_long_is_refused_and_not_a_crash(ws):
    for use in (lambda path: ws.list_files(path=path), lambda path: ws.search_files("x", path=path), lambda path: ws.read_file(path)):
        with pytest.raises(WorkspaceError, match="too long"):
            use("a" * 300)


@posix_only
def test_links_out_of_the_folder_are_refused_and_not_listed(ws, folder, tmp_path):
    (folder / "file_link").symlink_to(tmp_path / "outside.txt")
    (folder / "dir_link").symlink_to(tmp_path)
    (folder / "chain").symlink_to(folder / "dir_link")
    (folder / "dangling").symlink_to(tmp_path / "not-yet")
    (folder / "loop").symlink_to(folder / "loop")
    for path in ("file_link", "dir_link", "dir_link/outside.txt", "chain/outside.txt", "dangling", "dir_link/new.txt", "dir_link/project-evil/x.txt"):
        for use in everything(ws):
            with pytest.raises(WorkspaceError, match="outside the project folder"):
                use(path)
    for use in everything(ws):
        with pytest.raises(WorkspaceError):
            use("loop")
    assert "link" not in ws.list_files()[0] and "outside" not in ws.list_files()[0]
    assert SECRET not in ws.search_files(SECRET[:6])[0]
    assert not (tmp_path / "not-yet").exists()


@posix_only
def test_a_link_inside_the_folder_works_and_shows_the_real_file(ws, folder):
    (folder / "alias.py").symlink_to(folder / "src" / "app.py")
    assert ws.read_file("alias.py")[0].startswith("src/app.py, lines")
    assert ws.propose_edit("alias.py", "a - b", "a + b", "r").path == "src/app.py"


SENSITIVE = [
    ".env", ".ENV", ".env.local", ".env.production", ".env.example", ".env~", ".env-old", ".envrc", "prod.env", "id_rsa", "id_rsa.pub",
    "ID_RSA", "id_ed25519", "server.pem", "server.PEM", "server.pem.bak", "tls.key", "credentials", "credentials.json", "Credentials.yml",
    "aws-credentials.json", ".git/config", ".git/hooks/pre-commit", ".GIT/config", "sub/.git/config", ".ssh/config", ".aws/config", ".netrc",
    ".npmrc", "client_secret_1.json", "keystore.p12", ".zsh_history", "auth.json", "id_r\u017fa", "tls.\u212aey",
]  # fmt: skip


@pytest.mark.parametrize("name", SENSITIVE)
def test_sensitive_files_can_not_be_read_searched_listed_or_written(ws, folder, name):
    file = folder / "deep" / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(SECRET)
    for path in (f"deep/{name}", f"src/../deep/{name}", str(file)):
        for use in everything(ws):
            with pytest.raises(WorkspaceError, match="may hold secrets"):
                use(path)
    assert SECRET not in ws.search_files(SECRET[:6])[0]
    assert Path(name).name not in ws.list_files()[0].replace("project", "")
    assert file.read_text() == SECRET


@posix_only
def test_a_link_can_not_disguise_a_sensitive_file(ws, folder):
    (folder / ".env").write_text(SECRET)
    (folder / "notes.txt").symlink_to(folder / ".env")
    (folder / "tls.key").symlink_to(folder / "README.md")
    for path in ("notes.txt", "tls.key"):
        for use in everything(ws):
            with pytest.raises(WorkspaceError, match="may hold secrets"):
                use(path)


@pytest.mark.parametrize("name", [".gitignore", ".github/workflows/ci.yml", "environment.py", "keyboard.py", "monkey.txt", "src/env.py", "credential_form.py"])
def test_ordinary_files_with_similar_names_are_not_blocked(ws, name):
    assert ws.propose_new_file(name, "x\n", "r").path == name


# -- which folder may be attached -------------------------------------------------------------------


@posix_only
@pytest.mark.parametrize(
    "path",
    ["", "relative/path", "/", "~", "~/", "/etc", "/usr/local", "/nope/missing", "~/.ssh", "~/.config/x", "~/..", "~/Library/Preferences", "~nobody-here/x", "a\x00b"],
)
def test_broad_system_and_private_folders_can_not_be_attached(tmp_path, monkeypatch, path):
    home = tmp_path / "users" / "me"
    for name in (".ssh", ".config/x", "Library/Preferences"):
        (home / name).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    with pytest.raises(WorkspaceError):
        resolve_root(path)


@posix_only
@pytest.mark.parametrize("spell", [lambda p: str(p).upper(), lambda p: str(p).lower(), lambda p: "/.vol/{0.st_dev}/{0.st_ino}".format(p.stat())])
def test_another_spelling_of_a_private_folder_can_not_be_attached(tmp_path, monkeypatch, spell):
    """macOS opens /users/me as /Users/me, and also by number, but the text of such a path matches no rule."""
    home = (tmp_path / "Users" / "Me").resolve()
    for name in (".config/gh", "Library/Keychains", "Code/App"):
        (home / name).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    if not Path(spell(home)).exists():
        pytest.skip("this system has no other spelling of the path")
    for private in (home, home.parent, home / ".config" / "gh", home / "Library" / "Keychains"):
        with pytest.raises(WorkspaceError):
            resolve_root(spell(private))
    if ".vol" not in spell(home):
        assert str(resolve_root(spell(home / "Code" / "App"))) == str(home / "Code" / "App")


@posix_only
def test_project_folders_can_be_attached_and_links_are_resolved(tmp_path, monkeypatch):
    home = (tmp_path / "users" / "me").resolve()
    monkeypatch.setenv("HOME", str(home))
    for name in ("code/app", "Library/CloudStorage/OneDrive-Personal/App"):
        (home / name).mkdir(parents=True)
        assert resolve_root(f"~/{name}") == home / name
    (home / "short").symlink_to(home / "code" / "app")
    assert resolve_root("~/short") == home / "code" / "app"
    (home / "all").symlink_to(home)
    with pytest.raises(WorkspaceError, match="too broad"):
        resolve_root("~/all")
    (home / "file").write_text("x")
    with pytest.raises(WorkspaceError, match="is a file"):
        resolve_root("~/file")


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_attaching_a_named_pipe_does_not_hang(tmp_path):
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(WorkspaceError):
        resolve_root(str(tmp_path / "pipe"))


@posix_only
def test_a_folder_that_is_later_replaced_by_a_link_is_refused(folder, tmp_path):
    folder.rename(tmp_path / "moved")
    with pytest.raises(WorkspaceError, match="doesn't exist"):
        Workspace(str(folder))
    folder.symlink_to(tmp_path / "project-evil")
    with pytest.raises(WorkspaceError, match="replaced by a link"):
        Workspace(str(folder))


# -- reading ----------------------------------------------------------------------------------------


def test_list_files_skips_generated_folders_and_says_when_it_is_cut(ws, folder, monkeypatch):
    for name in ("node_modules", ".git", ".venv", "__pycache__", "dist", "build"):
        (folder / name).mkdir()
        (folder / name / "inner.txt").write_text("needle")
    assert ws.list_files() == ("README.md\nsrc/\n  app.py", "3 items")
    assert ws.list_files("") == ws.list_files()
    assert ws.list_files("src")[0] == "Inside src/:\napp.py"
    assert "needle" not in ws.search_files("needle")[0].split("'")[0]
    monkeypatch.setattr(lw, "MAX_LISTED", 2)
    text, summary = ws.list_files()
    assert text.startswith("README.md\nsrc/ ...\n[") and "[Only the first 2 are shown" in text and summary == "2+ items"
    with pytest.raises(WorkspaceError, match="is a file"):
        ws.list_files("README.md")
    with pytest.raises(WorkspaceError, match="doesn't exist"):
        ws.list_files("nope")


def test_one_call_maps_a_project_down_to_the_wanted_depth(ws, folder):
    (folder / "src/core/deep/deeper").mkdir(parents=True)
    for name in ("src/core/a.py", "src/core/deep/b.py", "src/core/deep/deeper/c.py", "src/core/.env"):
        (folder / name).write_text("x")
    text, summary = ws.list_files()
    assert text.split("\n")[:6] == ["README.md", "src/", "  app.py", "  core/", "    a.py", "    deep/ ..."]
    assert "were not opened" in text and "b.py" not in text and ".env" not in text and summary == "6 items"
    assert ws.list_files(recursive=False)[0].startswith("README.md\nsrc/ ...\n[")
    assert "        c.py" in ws.list_files(max_depth=99)[0] and "not opened" not in ws.list_files(max_depth=99)[0]
    assert ws.list_files("src/core/deep")[0] == "Inside src/core/deep/:\nb.py\ndeeper/\n  c.py"
    with pytest.raises(WorkspaceError, match="1 or more"):
        ws.list_files(max_depth=0)


def test_a_folder_full_of_files_does_not_push_out_the_others(ws, folder, monkeypatch):
    (folder / "data").mkdir()
    for number in range(60):
        (folder / "data" / f"{number:02}.csv").write_text("x")
    text, summary = ws.list_files()
    assert "  [and 10 more files." in text and "src/\n  app.py" in text and summary == "54+ items"
    assert ws.list_files("data", recursive=False)[1] == "60 items"
    with monkeypatch.context() as patch:
        patch.setattr(lw, "MAX_LISTED", 3)
        assert ws.list_files()[0].startswith("README.md\ndata/ ...\nsrc/ ...\n[")  # not as if they were empty
    monkeypatch.setattr(lw, "MAX_SCANNED", 10)
    text, summary = ws.list_files()
    assert "some of it is missing" in text and summary.endswith("+ items")


def test_read_file_numbers_lines_and_pages(ws, folder):
    text, summary = ws.read_file("src/app.py", 1, 2)
    assert text == "src/app.py, lines 1-2 of 5:\n1\tdef add(a, b):\n2\t    return a - b\n[There is more. Continue with start_line=3.]"
    assert summary == "lines 1–2 of 5"
    assert "There is more" not in ws.read_file("src/app.py", 3, 999)[0]
    (folder / "empty.txt").write_text("")
    assert ws.read_file("empty.txt")[0] == "empty.txt is empty."
    for start, end, problem in ((0, 5, "1 or more"), (5, 2, "before"), (6, 9, "only 5 lines")):
        with pytest.raises(WorkspaceError, match=problem):
            ws.read_file("src/app.py", start, end)


def test_reading_is_limited(ws, folder):
    (folder / "long.txt").write_text("x" * 5000 + "\n" + "y\n" * 3000)
    first = ws.read_file("long.txt", 1, 3000)[0]
    assert "[line cut]" in first and "Continue with start_line=1001" in first
    (folder / "wide.txt").write_text(("z" * 900 + "\n") * 100)
    assert len(ws.read_file("wide.txt")[0]) <= lw.MAX_READ_CHARS + 200
    (folder / "huge.txt").write_text("a" * (lw.MAX_FILE_BYTES + 1))
    (folder / "photo.png").write_bytes(b"\x89PNG\x00\x01")
    (folder / "latin.txt").write_bytes("caf\xe9".encode("latin-1"))
    for name, problem in (("huge.txt", "too large"), ("photo.png", "not a UTF-8"), ("latin.txt", "not a UTF-8"), ("src", "is a folder"), ("nope", "doesn't exist")):
        with pytest.raises(WorkspaceError, match=problem):
            ws.read_file(name)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_named_pipe_does_not_hang(ws, folder):
    os.mkfifo(folder / "pipe")
    with pytest.raises(WorkspaceError, match="not a regular file"):
        ws.read_file("pipe")
    ws.search_files("x")


def test_search_ignores_case_and_gives_places(ws, monkeypatch):
    assert ws.search_files("ADD(") == ("src/app.py:1: def add(a, b):\nsrc/app.py:5: print(add(1, 2))", "2 matches")
    assert ws.search_files("APP.py", "") == ("src/app.py (the file's name)", "1 matches")
    assert ws.search_files("add", "README.md")[0] == "README.md:2: Adds numbers."
    assert ws.search_files("a.*b")[0].startswith("No line or file name contains 'a.*b'")  # not a pattern
    monkeypatch.setattr(lw, "MAX_MATCHES", 1)
    assert "Only the first 1 matches" in ws.search_files("add")[0]
    for query in ("", " ", "a\nb"):
        with pytest.raises(WorkspaceError):
            ws.search_files(query)


def test_a_search_stops_in_time_and_says_so(ws, monkeypatch):
    monkeypatch.setattr(lw, "SEARCH_SECONDS", -1)
    assert "took too long" in ws.search_files("add")[0]


# -- changes ----------------------------------------------------------------------------------------


def git_accepts(folder, diff):
    return subprocess.run(["git", "apply", "--check", "-"], input=diff.encode(), cwd=folder, capture_output=True).returncode == 0


def test_an_edit_is_only_written_by_apply(ws, folder):
    file = folder / "src" / "app.py"
    file.chmod(0o755)
    before = file.read_bytes()
    change = ws.propose_edit("src/app.py", "return a - b", "return a + b", "fix")
    assert file.read_bytes() == before and git_accepts(folder, change.diff)
    assert "-    return a - b\n+    return a + b\n" in change.diff
    ws.apply(change)
    assert file.read_bytes() == before.replace(b"a - b", b"a + b")
    assert file.stat().st_mode & 0o777 == 0o755 or os.name == "nt"
    assert sorted(p.name for p in file.parent.iterdir()) == ["app.py"]  # no temporary file is left
    with pytest.raises(WorkspaceError, match="has changed since"):
        ws.apply(change)


@pytest.mark.parametrize(
    "before, old, new",
    [("a\nb", "b", "c"), ("a\nb\n", "b\n", "b"), ("a\n", "a\n", ""), ("x\x0cy\nz\n", "z", "w"), ("é\u2028ü\nq\n", "q", "r"), ("one", "one", "one\ntwo\n")],
)
def test_diffs_are_valid_for_unusual_text(ws, folder, before, old, new):
    (folder / "my file.txt").write_text(before, encoding="utf-8", newline="")
    change = ws.propose_edit("my file.txt", old, new, "r")
    assert git_accepts(folder, change.diff), change.diff
    ws.apply(change)
    assert (folder / "my file.txt").read_text(encoding="utf-8").replace("\r\n", "\n") == before.replace(old, new)


def test_windows_line_ends_are_kept(ws, folder):
    (folder / "w.txt").write_bytes(b"one\r\ntwo\r\nthree\r\n")
    ws.apply(ws.propose_edit("w.txt", "one\ntwo", "1\n2\n2b", "r"))
    assert (folder / "w.txt").read_bytes() == b"1\r\n2\r\n2b\r\nthree\r\n"


def test_an_edit_must_match_exactly_one_place(ws, folder):
    (folder / "twice.txt").write_text("aXa\naaa\n")
    for path, old, new, problem in (
        ("src/app.py", "return a * b", "x", "not found"),
        ("src/app.py", "", "x", "empty"),
        ("src/app.py", "a - b", "a - b", "nothing would change"),
        ("twice.txt", "aa", "b", "more than once"),  # overlapping
        ("missing.py", "a", "b", "doesn't exist"),
        ("src/app.py", "a - b", "x" * (lw.MAX_CHANGE_CHARS + 1), "too large"),
    ):
        with pytest.raises(WorkspaceError, match=problem):
            ws.propose_edit(path, old, new, "r")


def test_an_edit_still_applies_when_another_part_of_the_file_changed(ws, folder):
    file = folder / "src" / "app.py"
    change = ws.propose_edit("src/app.py", "return a - b", "return a + b", "fix")
    file.write_text("# new first line\n" + file.read_text())
    ws.apply(change)
    assert file.read_text().startswith("# new first line\ndef add(a, b):\n    return a + b\n")


@pytest.mark.parametrize("now", ["def add(a, b):\n    return b\n", "return a - b\nreturn a - b\n"])
def test_a_conflicting_edit_writes_nothing(ws, folder, now):
    file = folder / "src" / "app.py"
    change = ws.propose_edit("src/app.py", "return a - b", "return a + b", "fix")
    file.write_text(now)
    with pytest.raises(WorkspaceError, match="has changed since"):
        ws.apply(change)
    assert file.read_text() == now


def test_a_new_file_and_its_folders_are_created_only_by_apply(ws, folder):
    change = ws.propose_new_file("a/b/new.py", "x = 1\n", "r")
    assert not (folder / "a").exists() and git_accepts(folder, change.diff)
    ws.apply(change)
    assert (folder / "a" / "b" / "new.py").read_text() == "x = 1\n"
    with pytest.raises(WorkspaceError, match="already exists"):
        ws.apply(change)
    ws.apply(ws.propose_new_file("a/__init__.py", "", "r"))
    assert (folder / "a" / "__init__.py").read_bytes() == b""
    for path, problem in (("README.md", "already exists"), ("src", "already exists"), ("README.md/x", "is a file"), (".", "already exists")):
        with pytest.raises(WorkspaceError, match=problem):
            ws.propose_new_file(path, "x", "r")


def test_a_file_made_meanwhile_is_not_overwritten(ws, folder):
    change = ws.propose_new_file("notes.txt", "mine", "r")
    (folder / "notes.txt").write_text("yours")
    with pytest.raises(WorkspaceError, match="already exists"):
        ws.apply(change)
    assert (folder / "notes.txt").read_text() == "yours"


def test_restore_puts_back_exact_bytes_mode_and_folders(ws, folder):
    path = folder / "src" / "app.py"
    path.write_bytes("a = 1\r\nb = 'é'".encode())
    path.chmod(0o755)
    before = path.read_bytes()
    change = ws.prepare(ws.propose_edit("src/app.py", "a = 1", "a = 2", "r"))
    ws.write(change)
    ws.restore(change.path, change.before, lw.text_fingerprint(change.after), change.folders)
    assert path.read_bytes() == before and (os.name == "nt" or path.stat().st_mode & 0o777 == 0o755)

    new = ws.prepare(ws.propose_new_file("a/b/new.py", "x", "r"))
    assert new.folders == ["a/b", "a"]
    ws.write(new)
    (folder / "a" / "yours.txt").write_text("y")
    ws.restore(new.path, None, lw.text_fingerprint("x"), new.folders)
    assert sorted(p.name for p in (folder / "a").iterdir()) == ["yours.txt"]  # only what was made and is empty goes


def test_an_edit_can_not_make_a_file_too_large_to_undo(ws, folder, monkeypatch):
    monkeypatch.setattr(lw, "MAX_FILE_BYTES", 100)
    change = ws.propose_edit("src/app.py", "return a - b", "return a + b", "r")
    (folder / "src" / "app.py").write_text("return a - b" + "#" * 88)  # full
    ws.prepare(change)
    big = lw.Change("edit", "src/app.py", "return a - b", "return a + b + c", "r", "")
    with pytest.raises(WorkspaceError, match="too large"):
        ws.prepare(big)


def test_a_file_system_error_while_checking_is_explained(ws, monkeypatch):
    change = ws.propose_new_file("n.py", "x", "r")

    def deny(*_):
        raise PermissionError

    monkeypatch.setattr(Workspace, "_check_new", deny)
    with pytest.raises(WorkspaceError, match="could not be checked"):
        ws.prepare(change)


def test_an_edit_made_between_checking_and_writing_is_kept(ws, folder):
    change = ws.prepare(ws.propose_edit("src/app.py", "return a - b", "return a + b", "r"))
    (folder / "src" / "app.py").write_text("yours")
    with pytest.raises(WorkspaceError, match="changed at this moment"):
        ws.write(change)
    assert (folder / "src" / "app.py").read_text() == "yours"


@posix_only
def test_undo_does_not_follow_a_link_made_later(ws, folder, tmp_path):
    change = ws.prepare(ws.propose_edit("src/app.py", "return a - b", "return a + b", "r"))
    ws.write(change)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "app.py").write_text(change.after)
    (folder / "src").rename(folder / "old")
    (folder / "src").symlink_to(victim)
    with pytest.raises(WorkspaceError, match="outside the project folder"):
        ws.restore(change.path, change.before, lw.text_fingerprint(change.after), [])
    assert (victim / "app.py").read_text() == change.after


@posix_only
def test_links_made_after_the_proposal_do_not_redirect_the_write(ws, folder, tmp_path):
    edit = ws.propose_edit("src/app.py", "return a - b", "return a + b", "fix")
    new = ws.propose_new_file("out/new.txt", "x", "r")
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "app.py").write_text("return a - b")
    (folder / "src").rename(folder / "old")
    (folder / "src").symlink_to(victim)
    (folder / "out").symlink_to(victim)
    for change in (edit, new):
        with pytest.raises(WorkspaceError, match="outside the project folder"):
            ws.apply(change)
    (folder / "src").unlink()
    (folder / "src").symlink_to(folder / "old")  # inside, but not the file that was shown
    with pytest.raises(WorkspaceError, match="leads to another file"):
        ws.apply(edit)
    assert sorted(p.name for p in victim.iterdir()) == ["app.py"] and (victim / "app.py").read_text() == "return a - b"


@posix_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores permissions")
def test_a_failed_write_leaves_the_file_alone(ws, folder):
    change = ws.propose_edit("src/app.py", "return a - b", "return a + b", "fix")
    before = (folder / "src" / "app.py").read_bytes()
    (folder / "src").chmod(0o555)
    try:
        with pytest.raises(WorkspaceError, match="could not be written"):
            ws.apply(change)
    finally:
        (folder / "src").chmod(0o755)
    assert (folder / "src" / "app.py").read_bytes() == before
