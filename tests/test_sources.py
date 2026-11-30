import json
import shutil
import subprocess

from conftest import FIXTURES

from kg.config import Settings
from kg.pipeline import ParseCache, parse_repo
from kg.sources.ado import AdoRepo
from kg.sources.repos import GitMirror, LocalRepo, file_kind


def test_file_kind():
    assert file_kind("src/main/java/A.java") == "java"
    assert file_kind("web/src/App.jsx") == "tsx"
    assert file_kind("web/src/util.js") == "tsx"
    assert file_kind("web/src/util.ts") == "ts"
    assert file_kind("web/node_modules/x/index.js") is None
    assert file_kind("web/src/types.d.ts") is None
    assert file_kind("svc/target/generated-sources/A.java") is None
    assert file_kind("svc/src/main/resources/application-prod.yml") == "spring_config"
    assert file_kind("svc/src/main/resources/logback.xml") is None


def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_git_mirror_reads_default_branch(tmp_path):
    work = tmp_path / "work"
    shutil.copytree(FIXTURES / "order-service", work)
    _git("init", "-q", "-b", "main", cwd=work)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "add", ".", cwd=work)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init", cwd=work)
    bare = tmp_path / "mirrors" / "order-service"
    _git("clone", "-q", "--bare", str(work), str(bare), cwd=tmp_path)
    (bare / GitMirror.META).write_text('{"name": "order-service", "default_branch": "main"}')

    [m] = GitMirror.open_all(tmp_path / "mirrors")
    files = {f.path for f in m.files()}
    assert "src/main/java/com/acme/order/api/OrderController.java" in files and "pom.xml" in files
    local = LocalRepo(FIXTURES / "order-service")
    assert files == {f.path for f in local.files()}
    # identical content -> the git mirror parse equals the folder parse
    cache = ParseCache(None)
    a, stats_a = parse_repo(m, cache)
    b, _ = parse_repo(local, ParseCache(None))
    assert stats_a["failed"] == 0
    assert {f.path: f.data for f in a.files} == {f.path: f.data for f in b.files}
    # second run is served from cache
    _, stats_again = parse_repo(m, cache)
    assert stats_again["parsed"] == 0 and stats_again["cached"] == stats_a["files"]


def test_repo_allowed():
    s = Settings(repo_include="", repo_exclude="(-scope$|^vek$)")
    assert s.repo_allowed("order-service") and s.repo_allowed("vekil")
    assert not s.repo_allowed("payment-scope") and not s.repo_allowed("vek")
    s = Settings(repo_include="^order-", repo_exclude="-archive$")
    assert s.repo_allowed("order-api") and not s.repo_allowed("billing") and not s.repo_allowed("order-archive")


def _mirror_dir(root, name, repo_id):
    d = root / name
    (d / "objects").mkdir(parents=True)
    pack = d / "objects" / "pack.idx"
    pack.write_text("x")
    pack.chmod(0o444)  # git writes packs read-only; removal must still work on Windows
    (d / GitMirror.META).write_text(json.dumps({"name": name, "default_branch": "main", "id": repo_id}))


def test_sync_dirs_renames_and_prunes(tmp_path):
    root = tmp_path / "mirrors"
    _mirror_dir(root, "old-name", "ID-1")      # renamed in ADO (id case differs, as ADO GUIDs may)
    _mirror_dir(root, "deleted-repo", "id-2")  # gone from ADO
    _mirror_dir(root, "same", "id-3")          # unchanged
    _mirror_dir(root, "dup-old", "id-4")       # renamed, and the new mirror was already fetched
    _mirror_dir(root, "dup-new", "id-4")
    repos = [AdoRepo("id-1", "new-name", "u", "main"), AdoRepo("id-3", "same", "u", "main"),
             AdoRepo("id-4", "dup-new", "u", "main")]
    GitMirror.sync_dirs(root, repos)
    assert sorted(p.name for p in root.iterdir()) == ["dup-new", "new-name", "same"]
    assert (root / "new-name" / "objects" / "pack.idx").exists()
