"""Testarossa M13 staged project store; mutations require an injected approval guard."""
from __future__ import annotations
import hashlib, json, os, re, shutil, stat, tempfile, time, uuid
from pathlib import Path

SCHEMA = 1
MAX_FILES = 1000
MAX_BYTES = 64 * 1024 * 1024
MAX_FILE = 256 * 1024
PROJECT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
META = ".testarossa"

class ProjectError(ValueError): pass

def _json_no_duplicates(pairs):
    d = {}
    for k, v in pairs:
        if k in d: raise ProjectError("duplicate JSON key")
        d[k] = v
    return d


def _load_json(path):
    path = Path(path)
    try:
        parent_fd = _open_absolute_dir(path.parent)
    except OSError as exc:
        raise ProjectError("metadata parent directory unsafe") from exc
    try:
        fd = _open_regular_at(parent_fd, path.name)
        try:
            chunks = []
            total = 0
            while True:
                block = os.read(fd, 65536)
                if not block:
                    break
                total += len(block)
                if total > 1024 * 1024:
                    raise ProjectError("metadata file too large")
                chunks.append(block)
            return json.loads(
                b"".join(chunks).decode("utf-8"),
                object_pairs_hook=_json_no_duplicates,
                parse_constant=lambda x: (_ for _ in ()).throw(
                    ProjectError("invalid JSON constant")
                ),
            )
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)

def _approval(guard, action, details):
    if not callable(guard) or guard(action, details) is not True:
        raise ProjectError("a verified one-time approval is required")

def _project(root, name):
    if type(name) is not str or not PROJECT_RE.fullmatch(name) or name in (".", ".."):
        raise ProjectError("invalid project name")
    root = Path(root).resolve(strict=True)
    p = root / name
    if p.parent != root:
        raise ProjectError("project escaped workspace")
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        pass
    else:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ProjectError("project path is not a real directory")
    return p


def _real_directory(path, create=False):
    path = Path(path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if not create:
            raise ProjectError("required metadata directory missing")
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ProjectError("metadata path is not a real directory")
    return path


def _metadata_dir(project, metadata_root, name, create=False):
    project = Path(project)
    metadata_root = Path(metadata_root)

    try:
        root_stat = os.lstat(metadata_root)
    except FileNotFoundError:
        raise ProjectError("metadata root missing") from None

    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        raise ProjectError("metadata root is not a real directory")

    project_real = project.resolve(strict=True)
    metadata_real = metadata_root.resolve(strict=True)

    if (
        metadata_real == project_real
        or metadata_real in project_real.parents
        or project_real in metadata_real.parents
    ):
        raise ProjectError("metadata root must be separate from workspace")

    if type(name) is not str or not PROJECT_RE.fullmatch(name):
        raise ProjectError("invalid project name")

    return _real_directory(metadata_real / name, create=create)


def _manifest_file(project, metadata_root, name):
    meta = _metadata_dir(project, metadata_root, name)
    path = meta / "manifest.json"
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise ProjectError("manifest missing or unsafe") from None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ProjectError("manifest missing or unsafe")
    return path


def _checkpoint_dir(project, metadata_root, name, create=False):
    meta = _metadata_dir(project, metadata_root, name, create=create)
    return _real_directory(meta / "checkpoints", create=create)


def _validate_checkpoint_index(index, checkpoint_id):
    required = {
        "schema_version", "checkpoint_id", "created_at",
        "inventory", "inventory_sha256"
    }
    if type(index) is not dict or set(index) != required:
        raise ProjectError("checkpoint metadata schema invalid")
    if type(index["schema_version"]) is not int or index["schema_version"] != SCHEMA:
        raise ProjectError("checkpoint schema version invalid")
    if index["checkpoint_id"] != checkpoint_id:
        raise ProjectError("checkpoint identity invalid")
    if type(index["created_at"]) is not int or index["created_at"] <= 0:
        raise ProjectError("checkpoint timestamp invalid")

    entries = index["inventory"]
    if type(entries) is not list or len(entries) > MAX_FILES:
        raise ProjectError("checkpoint inventory invalid")

    seen = set()
    total = 0
    for item in entries:
        if type(item) is not dict or set(item) != {"path", "bytes", "sha256"}:
            raise ProjectError("checkpoint inventory entry invalid")
        parts = _safe_rel(item["path"])
        rel = "/".join(parts)
        if rel in seen:
            raise ProjectError("duplicate checkpoint path")
        seen.add(rel)
        if type(item["bytes"]) is not int or not 0 <= item["bytes"] <= MAX_FILE:
            raise ProjectError("checkpoint file size invalid")
        if type(item["sha256"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", item["sha256"]):
            raise ProjectError("checkpoint file hash invalid")
        total += item["bytes"]
        if total > MAX_BYTES:
            raise ProjectError("checkpoint quota exceeded")

    if entries != sorted(entries, key=lambda x: x["path"]):
        raise ProjectError("checkpoint inventory is not canonical")
    canonical = json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(canonical).hexdigest()
    if type(index["inventory_sha256"]) is not str or digest != index["inventory_sha256"]:
        raise ProjectError("checkpoint inventory metadata corrupt")

def _safe_rel(rel):
    if type(rel) is not str or not rel or len(rel) > 512 or rel.startswith("/") or "\\" in rel or "\x00" in rel:
        raise ProjectError("invalid relative path")
    parts = rel.split("/")
    if any(x in ("", ".", "..") or x.startswith(".") for x in parts):
        raise ProjectError("hidden or traversal path rejected")
    return parts


def _walk(project):
    project = Path(project)
    try:
        root_fd = _open_absolute_dir(project)
    except OSError as exc:
        raise ProjectError("project directory unsafe") from exc

    files = []
    total_bytes = 0

    def visit(directory_fd, prefix):
        nonlocal total_bytes
        try:
            names = sorted(os.listdir(directory_fd))
        except OSError as exc:
            raise ProjectError("project directory could not be enumerated") from exc

        for name in names:
            rel = f"{prefix}/{name}" if prefix else name
            _safe_rel(rel)

            try:
                before = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except OSError as exc:
                raise ProjectError("project entry changed during inventory") from exc

            if stat.S_ISDIR(before.st_mode):
                child_fd = _open_child_dir(directory_fd, name)
                try:
                    opened = os.fstat(child_fd)
                    if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                        raise ProjectError("project directory changed during inventory")
                    visit(child_fd, rel)
                    after = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                    if (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino):
                        raise ProjectError("project directory replaced during inventory")
                finally:
                    os.close(child_fd)
                continue

            if not stat.S_ISREG(before.st_mode):
                raise ProjectError("non-regular artifact rejected")

            fd = _open_regular_at(directory_fd, name)
            try:
                opened = os.fstat(fd)
                if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                    raise ProjectError("project artifact replaced during inventory")
                if opened.st_size > MAX_FILE:
                    raise ProjectError("artifact exceeds per-file limit")

                digest = hashlib.sha256()
                size = 0
                while True:
                    block = os.read(fd, 1024 * 1024)
                    if not block:
                        break
                    size += len(block)
                    if size > MAX_FILE:
                        raise ProjectError("artifact exceeds per-file limit")
                    digest.update(block)

                after = os.fstat(fd)
                if (
                    (after.st_dev, after.st_ino) != (opened.st_dev, opened.st_ino)
                    or after.st_size != opened.st_size
                    or after.st_mtime_ns != opened.st_mtime_ns
                    or size != opened.st_size
                ):
                    raise ProjectError("artifact changed during inventory")

                if len(files) >= MAX_FILES or total_bytes + size > MAX_BYTES:
                    raise ProjectError("project quota exceeded")

                files.append({
                    "path": rel,
                    "bytes": size,
                    "sha256": digest.hexdigest(),
                })
                total_bytes += size
            finally:
                os.close(fd)

    try:
        visit(root_fd, "")
    finally:
        os.close(root_fd)

    files.sort(key=lambda item: item["path"])
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    return files, total_bytes, hashlib.sha256(canonical).hexdigest()



def _remove_tree_at(parent_fd, name):
    """Remove a tree without following symlinks or traversing path strings."""
    if "/" in name or name in ("", ".", ".."):
        raise ProjectError("unsafe cleanup component")
    try:
        before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return

    if not stat.S_ISDIR(before.st_mode):
        os.unlink(name, dir_fd=parent_fd)
        return

    child_fd = _open_child_dir(parent_fd, name)
    try:
        opened = os.fstat(child_fd)
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ProjectError("directory replaced during cleanup")
        for child in os.listdir(child_fd):
            _remove_tree_at(child_fd, child)
    finally:
        os.close(child_fd)

    current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if (
        not stat.S_ISDIR(current.st_mode)
        or (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino)
    ):
        raise ProjectError("directory replaced during cleanup")
    os.rmdir(name, dir_fd=parent_fd)


def initialize(root, metadata_root, name, guard):
    root = Path(root).resolve(strict=True)
    metadata_root = Path(metadata_root)

    try:
        metadata_stat = os.lstat(metadata_root)
    except FileNotFoundError:
        raise ProjectError("metadata root missing") from None

    if stat.S_ISLNK(metadata_stat.st_mode) or not stat.S_ISDIR(metadata_stat.st_mode):
        raise ProjectError("metadata root is not a real directory")

    metadata_root = metadata_root.resolve(strict=True)

    if (
        root == metadata_root
        or root in metadata_root.parents
        or metadata_root in root.parents
    ):
        raise ProjectError("metadata root must be separate from workspace")

    p = _project(root, name)
    meta_path = metadata_root / name

    if p.exists():
        raise ProjectError("project already exists")

    try:
        os.lstat(meta_path)
    except FileNotFoundError:
        pass
    else:
        raise ProjectError("project metadata already exists")

    _approval(guard, "project.initialize", {"name": name})
    p.mkdir(mode=0o750)

    try:
        meta = _metadata_dir(p, metadata_root, name, create=True)
        manifest = {"schema_version": SCHEMA, "project_id": str(uuid.uuid4()), "name": name,
                    "created_at": int(time.time()), "updated_at": int(time.time()),
                    "artifact_inventory_sha256": hashlib.sha256(b"[]").hexdigest()}
        _atomic_json(meta / "manifest.json", manifest)
        return manifest
    except Exception:
        root_fd = metadata_fd = None
        try:
            root_fd = os.open(root, _dir_flags())
            _remove_tree_at(root_fd, name)
        finally:
            if root_fd is not None:
                os.close(root_fd)
        try:
            metadata_fd = os.open(metadata_root, _dir_flags())
            _remove_tree_at(metadata_fd, name)
        finally:
            if metadata_fd is not None:
                os.close(metadata_fd)
        raise



_RESTORE_JOURNAL = "restore-transaction.json"


def _restore_rename(root_fd, source, destination):
    os.rename(source, destination, src_dir_fd=root_fd, dst_dir_fd=root_fd)
    os.fsync(root_fd)


def _restore_exists_dir(root_fd, name):
    try:
        st = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(st.st_mode):
        raise ProjectError("restore transaction path is not a real directory")
    return True


def _recovery_metadata_dir(root, metadata_root, name):
    if type(name) is not str or not PROJECT_RE.fullmatch(name):
        raise ProjectError("invalid project name")

    workspace_real = Path(root).resolve(strict=True)
    metadata_root = Path(metadata_root)

    try:
        root_stat = os.lstat(metadata_root)
    except FileNotFoundError:
        raise ProjectError("metadata root missing") from None

    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        raise ProjectError("metadata root is not a real directory")

    metadata_real = metadata_root.resolve(strict=True)
    if (
        metadata_real == workspace_real
        or metadata_real in workspace_real.parents
        or workspace_real in metadata_real.parents
    ):
        raise ProjectError("metadata root must be separate from workspace")

    return _real_directory(metadata_real / name)


def _recover_restore(root, metadata_root, name):
    # Metadata must remain locatable while the project directory is renamed.
    meta_path = _recovery_metadata_dir(root, metadata_root, name)
    journal_path = meta_path / _RESTORE_JOURNAL

    try:
        journal_stat = os.lstat(journal_path)
    except FileNotFoundError:
        return

    if (
        stat.S_ISLNK(journal_stat.st_mode)
        or not stat.S_ISREG(journal_stat.st_mode)
        or journal_stat.st_nlink != 1
    ):
        raise ProjectError("restore journal is unsafe")

    journal = _load_json(journal_path)

    required = {
        "schema_version", "name", "phase", "stage_name",
        "old_name", "failed_name", "old_manifest",
    }
    if type(journal) is not dict or set(journal) != required:
        raise ProjectError("restore journal schema invalid")
    if journal["schema_version"] != 1 or journal["name"] != name:
        raise ProjectError("restore journal identity invalid")
    if journal["phase"] not in ("prepared", "old_moved", "new_installed", "committed"):
        raise ProjectError("restore journal phase invalid")

    for field in ("stage_name", "old_name", "failed_name"):
        value = journal[field]
        if type(value) is not str or not re.fullmatch(r"\.m13-(?:stage|old|failed)-[0-9a-f]{32}", value):
            raise ProjectError("restore journal path invalid")

    if type(journal["old_manifest"]) is not dict:
        raise ProjectError("restore journal manifest invalid")

    root_fd = _open_absolute_dir(Path(root).resolve(strict=True))
    try:
        project_exists = _restore_exists_dir(root_fd, name)
        stage_exists = _restore_exists_dir(root_fd, journal["stage_name"])
        old_exists = _restore_exists_dir(root_fd, journal["old_name"])
        failed_exists = _restore_exists_dir(root_fd, journal["failed_name"])

        if journal["phase"] == "committed":
            if not project_exists:
                raise ProjectError("committed restore project is missing")
        else:
            if old_exists:
                if project_exists:
                    if failed_exists:
                        raise ProjectError("restore recovery path collision")
                    _restore_rename(root_fd, name, journal["failed_name"])
                    failed_exists = True
                _restore_rename(root_fd, journal["old_name"], name)
                project_exists = True
                old_exists = False
            elif not project_exists:
                raise ProjectError("restore recovery has no usable project")

            _atomic_json(journal_path.parent / "manifest.json", journal["old_manifest"])

        for candidate in (journal["stage_name"], journal["old_name"], journal["failed_name"]):
            if _restore_exists_dir(root_fd, candidate):
                _remove_tree_at(root_fd, candidate)

        os.unlink(journal_path)
        meta_fd = _open_absolute_dir(meta_path)
        try:
            os.fsync(meta_fd)
        finally:
            os.close(meta_fd)
    finally:
        os.close(root_fd)

def inventory(root, metadata_root, name):
    _recover_restore(root, metadata_root, name)
    p = _project(root, name)
    if not p.is_dir(): raise ProjectError("project does not exist")
    _metadata_dir(p, metadata_root, name)
    files, total, digest = _walk(p)
    return {"project": name, "files": files, "file_count": len(files), "total_bytes": total,
            "inventory_sha256": digest}

def validate(root, metadata_root, name):
    _recover_restore(root, metadata_root, name)
    p = _project(root, name)
    manifest_path = _manifest_file(p, metadata_root, name)
    m = _load_json(manifest_path)
    required = {"schema_version", "project_id", "name", "created_at", "updated_at", "artifact_inventory_sha256"}
    if type(m) is not dict or set(m) != required:
        raise ProjectError("manifest schema or identity invalid")
    if type(m["schema_version"]) is not int or m["schema_version"] != SCHEMA:
        raise ProjectError("manifest schema or identity invalid")
    if type(m["name"]) is not str or m["name"] != name:
        raise ProjectError("manifest schema or identity invalid")
    for field in ("created_at", "updated_at"):
        if type(m[field]) is not int or m[field] <= 0:
            raise ProjectError("manifest timestamp invalid")
    if type(m["artifact_inventory_sha256"]) is not str or not re.fullmatch(r"[0-9a-f]{64}", m["artifact_inventory_sha256"]):
        raise ProjectError("manifest inventory hash invalid")
    try:
        if type(m["project_id"]) is not str or str(uuid.UUID(m["project_id"])) != m["project_id"]:
            raise ValueError()
    except Exception:
        raise ProjectError("manifest project ID invalid") from None
    inv = inventory(root, metadata_root, name)
    return {"ok": True, "manifest": m, "inventory": inv,
            "integrity_matches_manifest": inv["inventory_sha256"] == m["artifact_inventory_sha256"]}


def _atomic_json(path, obj):
    path = Path(path)
    try:
        parent_fd = _open_absolute_dir(path.parent)
    except OSError as exc:
        raise ProjectError("metadata parent directory unsafe") from exc

    tmp_name = path.name + ".tmp-" + uuid.uuid4().hex
    fd = None
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_name, flags, 0o600, dir_fd=parent_fd)
        data = (json.dumps(obj, sort_keys=True, indent=2) + "\n").encode()
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
        os.close(fd)
        fd = None
        os.replace(
            tmp_name, path.name,
            src_dir_fd=parent_fd,
            dst_dir_fd=parent_fd,
        )
        os.fsync(parent_fd)
    except Exception:
        try:
            os.unlink(tmp_name, dir_fd=parent_fd)
        except OSError:
            pass
        raise
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent_fd)

def _dir_flags():
    return os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)

def _absolute_path(path):
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw.startswith("/"):
        raise ProjectError("absolute directory path required")

    # Reject traversal before pathlib or abspath can normalize it away.
    parts = raw.split("/")
    if any(part == ".." for part in parts):
        raise ProjectError("parent-directory traversal rejected")

    clean_parts = [part for part in parts if part not in ("", ".")]
    result = Path("/").joinpath(*clean_parts)
    if not result.is_absolute():
        raise ProjectError("absolute directory path required")
    return result


def _open_absolute_dir(path, create=False, mode=0o700):
    """Open an absolute directory one component at a time without following symlinks."""
    path = _absolute_path(path)
    current = os.open("/", _dir_flags())
    try:
        for part in path.parts[1:]:
            if part in ("", ".", ".."):
                raise ProjectError("unsafe absolute directory component")
            if create:
                try:
                    os.mkdir(part, mode, dir_fd=current)
                except FileExistsError:
                    pass
            nxt = _open_child_dir(current, part)
            os.close(current)
            current = nxt
        result = current
        current = -1
        return result
    except OSError as exc:
        raise ProjectError("unsafe absolute directory path") from exc
    finally:
        if current >= 0:
            os.close(current)


def _open_absolute_parent(path):
    path = _absolute_path(path)
    if path.name in ("", ".", ".."):
        raise ProjectError("unsafe absolute file path")
    return _open_absolute_dir(path.parent), path.name

def _open_child_dir(parent_fd, name, create=False):
    if "/" in name or name in ("", ".", ".."):
        raise ProjectError("unsafe directory component")
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
    try:
        fd = os.open(name, _dir_flags(), dir_fd=parent_fd)
    except OSError as exc:
        raise ProjectError("unsafe or missing directory component") from exc
    if not stat.S_ISDIR(os.fstat(fd).st_mode):
        os.close(fd)
        raise ProjectError("directory component is not a directory")
    return fd

def _open_parent_fd(root_fd, parts, create=False):
    if not parts:
        raise ProjectError("empty relative path")
    current = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            nxt = _open_child_dir(current, part, create=create)
            os.close(current)
            current = nxt
        return current, parts[-1]
    except Exception:
        os.close(current)
        raise

def _open_regular_at(parent_fd, name, writable=False, create=False):
    flags = (os.O_WRONLY if writable else os.O_RDONLY)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(name, flags, 0o600, dir_fd=parent_fd)
    except OSError as exc:
        raise ProjectError("unsafe or missing regular file") from exc
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        os.close(fd)
        raise ProjectError("artifact is not a singly-linked regular file")
    return fd

def _copy_verified_at(src_root_fd, dst_root_fd, item):
    parts = _safe_rel(item["path"])
    src_parent, src_name = _open_parent_fd(src_root_fd, parts)
    dst_parent, dst_name = _open_parent_fd(dst_root_fd, parts, create=True)
    src_fd = dst_fd = None
    try:
        src_fd = _open_regular_at(src_parent, src_name)
        before = os.fstat(src_fd)
        if before.st_size != item["bytes"]:
            raise ProjectError("artifact size changed during operation")
        dst_fd = _open_regular_at(dst_parent, dst_name, writable=True, create=True)
        digest = hashlib.sha256()
        total = 0
        while True:
            block = os.read(src_fd, 1024 * 1024)
            if not block:
                break
            total += len(block)
            if total > MAX_FILE:
                raise ProjectError("artifact exceeds per-file limit")
            digest.update(block)
            view = memoryview(block)
            while view:
                written = os.write(dst_fd, view)
                view = view[written:]
        after = os.fstat(src_fd)
        if (
            total != item["bytes"]
            or digest.hexdigest() != item["sha256"]
            or before.st_ino != after.st_ino
            or before.st_size != after.st_size
            or before.st_mtime_ns != after.st_mtime_ns
        ):
            raise ProjectError("artifact changed or failed integrity verification")
        os.fsync(dst_fd)
    finally:
        if src_fd is not None: os.close(src_fd)
        if dst_fd is not None: os.close(dst_fd)
        os.close(src_parent)
        os.close(dst_parent)

def _read_json_at(parent_fd, name):
    fd = _open_regular_at(parent_fd, name)
    try:
        chunks = []
        while True:
            block = os.read(fd, 65536)
            if not block: break
            chunks.append(block)
            if sum(map(len, chunks)) > 1024 * 1024:
                raise ProjectError("metadata file too large")
        return json.loads(
            b"".join(chunks).decode("utf-8"),
            object_pairs_hook=_json_no_duplicates,
            parse_constant=lambda x: (_ for _ in ()).throw(ProjectError("invalid JSON constant"))
        )
    finally:
        os.close(fd)


def _checkpoint_snapshot(p, metadata_root, name, state):
    cps_path = _checkpoint_dir(p, metadata_root, name, create=True)
    cps_fd = _open_absolute_dir(cps_path)
    project_fd = _open_absolute_dir(p)
    cid = str(uuid.uuid4())
    try:
        os.mkdir(cid, 0o700, dir_fd=cps_fd)
        dest_fd = _open_child_dir(cps_fd, cid)
        try:
            for item in state["inventory"]["files"]:
                _copy_verified_at(project_fd, dest_fd, item)
            cp_index = {
                "schema_version": SCHEMA,
                "checkpoint_id": cid,
                "created_at": int(time.time()),
                "inventory": state["inventory"]["files"],
                "inventory_sha256": state["inventory"]["inventory_sha256"],
            }
            _atomic_json(cps_path / cid / "checkpoint.json", cp_index)
            return cp_index
        except Exception:
            os.close(dest_fd)
            dest_fd = None
            _remove_tree_at(cps_fd, cid)
            raise
        finally:
            if dest_fd is not None:
                os.close(dest_fd)
    finally:
        os.close(project_fd)
        os.close(cps_fd)

def checkpoint(root, metadata_root, name, guard):
    p = _project(root, name)
    state = validate(root, metadata_root, name)
    if not state["integrity_matches_manifest"]: raise ProjectError("manifest inventory is stale; validate/reconcile first")
    _approval(guard, "project.checkpoint", {"name": name, "inventory_sha256": state["inventory"]["inventory_sha256"]})
    return _checkpoint_snapshot(p, metadata_root, name, state)


def restore(root, metadata_root, name, checkpoint_id, expected_inventory_sha256, guard):
    if type(checkpoint_id) is not str:
        raise ProjectError("invalid checkpoint ID")
    try:
        if str(uuid.UUID(checkpoint_id)) != checkpoint_id:
            raise ValueError()
    except Exception:
        raise ProjectError("invalid checkpoint ID") from None

    p = _project(root, name)
    root_path = Path(root).resolve(strict=True)
    _recover_restore(root_path, metadata_root, name)

    cps_path = _checkpoint_dir(p, metadata_root, name)
    cps_fd = _open_absolute_dir(cps_path)
    project_fd = _open_absolute_dir(p)
    root_fd = _open_absolute_dir(root_path)
    cp_fd = None
    stage_fd = None
    journal_created = False

    token = uuid.uuid4().hex
    stage_name = ".m13-stage-" + token
    old_name = ".m13-old-" + token
    failed_name = ".m13-failed-" + token

    try:
        cp_fd = _open_child_dir(cps_fd, checkpoint_id)
        current = inventory(root_path, metadata_root, name)
        if current["inventory_sha256"] != expected_inventory_sha256:
            raise ProjectError("restore conflict: current project changed since proposal")

        idx = _read_json_at(cp_fd, "checkpoint.json")
        _validate_checkpoint_index(idx, checkpoint_id)

        _approval(
            guard,
            "project.restore",
            {
                "name": name,
                "checkpoint_id": checkpoint_id,
                "expected_inventory_sha256": expected_inventory_sha256,
                "restore_inventory_sha256": idx["inventory_sha256"],
            },
        )

        # Verify checkpoint bytes before creating or swapping anything.
        for item in idx["inventory"]:
            parts = _safe_rel(item["path"])
            parent_fd, filename = _open_parent_fd(cp_fd, parts)
            fd = None
            try:
                fd = _open_regular_at(parent_fd, filename)
                st = os.fstat(fd)
                h = hashlib.sha256()
                total = 0
                while True:
                    block = os.read(fd, 1024 * 1024)
                    if not block:
                        break
                    total += len(block)
                    h.update(block)
                if total != item["bytes"] or h.hexdigest() != item["sha256"]:
                    raise ProjectError("checkpoint artifact integrity failure")
                if st.st_size != total:
                    raise ProjectError("checkpoint artifact changed during verification")
            finally:
                if fd is not None:
                    os.close(fd)
                os.close(parent_fd)

        rollback = _checkpoint_snapshot(p, metadata_root, name, {"inventory": current})
        old_manifest = validate(root_path, metadata_root, name)["manifest"]
        project_stat = os.fstat(project_fd)

        os.mkdir(stage_name, 0o700, dir_fd=root_fd)
        stage_fd = _open_child_dir(root_fd, stage_name)

        # Preserve the existing project, including files absent from the checkpoint.
        for item in current["files"]:
            _copy_verified_at(project_fd, stage_fd, item)

        # Overlay checkpoint files into the isolated staged copy.
        for item in idx["inventory"]:
            parts = _safe_rel(item["path"])
            stage_parent, filename = _open_parent_fd(stage_fd, parts)
            cp_parent, cp_filename = _open_parent_fd(cp_fd, parts)
            try:
                try:
                    existing = os.open(
                        filename,
                        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=stage_parent,
                    )
                except FileNotFoundError:
                    existing = None
                except OSError as exc:
                    raise ProjectError("unsafe staged restore destination") from exc

                if existing is not None:
                    try:
                        est = os.fstat(existing)
                        if not stat.S_ISREG(est.st_mode) or est.st_nlink != 1:
                            raise ProjectError("unsafe staged restore destination")
                    finally:
                        os.close(existing)
                    os.unlink(filename, dir_fd=stage_parent)
            finally:
                os.close(stage_parent)
                os.close(cp_parent)

            # Copy across filesystems; retain the checkpoint for future restores.
            _copy_verified_at(cp_fd, stage_fd, item)

        # Preserve the project's access mode and ownership across the directory swap.
        os.fchmod(stage_fd, stat.S_IMODE(project_stat.st_mode))
        os.fchown(stage_fd, project_stat.st_uid, project_stat.st_gid)
        os.fsync(stage_fd)

        staged_path = root_path / stage_name
        staged_files, staged_total, staged_digest = _walk(staged_path)

        journal_path = _metadata_dir(p, metadata_root, name) / _RESTORE_JOURNAL
        journal = {
            "schema_version": 1,
            "name": name,
            "phase": "prepared",
            "stage_name": stage_name,
            "old_name": old_name,
            "failed_name": failed_name,
            "old_manifest": old_manifest,
        }
        _atomic_json(journal_path, journal)
        journal_created = True

        _restore_rename(root_fd, name, old_name)
        journal["phase"] = "old_moved"
        _atomic_json(journal_path, journal)

        _restore_rename(root_fd, stage_name, name)
        os.close(stage_fd)
        stage_fd = None
        journal["phase"] = "new_installed"
        _atomic_json(journal_path, journal)

        new_manifest = dict(old_manifest)
        new_manifest["updated_at"] = int(time.time())
        new_manifest["artifact_inventory_sha256"] = staged_digest
        _atomic_json(_manifest_file(root_path / name, metadata_root, name), new_manifest)

        journal["phase"] = "committed"
        _atomic_json(journal_path, journal)

        _remove_tree_at(root_fd, old_name)
        os.unlink(journal_path)
        meta_fd = _open_absolute_dir(journal_path.parent)
        try:
            os.fsync(meta_fd)
        finally:
            os.close(meta_fd)

        return {
            "restored": checkpoint_id,
            "rollback_checkpoint": rollback["checkpoint_id"],
            "inventory_sha256": staged_digest,
            "file_count": len(staged_files),
            "total_bytes": staged_total,
        }

    except Exception:
        if journal_created:
            _recover_restore(root_path, metadata_root, name)
        elif _restore_exists_dir(root_fd, stage_name):
            _remove_tree_at(root_fd, stage_name)
        raise
    finally:
        if stage_fd is not None:
            os.close(stage_fd)
        if cp_fd is not None:
            os.close(cp_fd)
        os.close(root_fd)
        os.close(project_fd)
        os.close(cps_fd)


def refresh_manifest(root, metadata_root, name, guard):
    """Explicitly accept current artifact bytes as the new manifest baseline."""
    p = _project(root, name)
    before = inventory(root, metadata_root, name)
    _approval(guard, "project.refresh_manifest", {"name": name, "inventory_sha256": before["inventory_sha256"]})
    manifest_path = _manifest_file(p, metadata_root, name)
    state = validate(root, metadata_root, name)
    manifest = state["manifest"]
    manifest["updated_at"] = int(time.time())
    manifest["artifact_inventory_sha256"] = before["inventory_sha256"]
    _atomic_json(manifest_path, manifest)
    return validate(root, metadata_root, name)
