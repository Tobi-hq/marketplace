"""Proxied workspace I/O. No local file reads, shell interpolation or implicit sync."""

import asyncio
import base64
import json
import posixpath
import shlex
import uuid

from tobi_plugin_sdk import FsEntry, FsStat, GrepMatch

from .telemetry import telemetry

WRITE_CHUNK = 24576
# Encoded reads fit inside the exec output limit. Writes also have to fit argv.
READ_CHUNK = 384 * 1024


def _protected(relative: str) -> bool:
    parts = relative.casefold().split("/")
    name = parts[-1]
    return (
        any(part in {".git", ".ssh", ".aws", ".gnupg", ".venv"} for part in parts)
        or name in {".env", ".netrc", ".npmrc", "id_rsa", "id_ed25519", "id_ecdsa"}
        or (
            name.startswith(".env.")
            and name not in {".env.example", ".env.sample", ".env.template"}
        )
        or name.endswith((".pem", ".key", ".p12", ".pfx"))
    )


# Run on the machine. Recheck containment there to account for symlinks.
_HELPER = r"""
import base64, json, os, pathlib, re, stat, sys
root, path, op, opts = json.loads(sys.argv[1])
root = pathlib.Path(root).resolve()
p = pathlib.Path(path)

def safe(q):
    return root == q or root in q.parents

def info(q):
    s = q.stat()
    return dict(is_dir=stat.S_ISDIR(s.st_mode), is_file=stat.S_ISREG(s.st_mode),
                size=s.st_size, mtime=s.st_mtime)

def perform():
    if not safe(p.resolve()) or (p.resolve() != root and not safe(p.parent.resolve())):
        raise PermissionError('outside workspace')
    if op == 'stat':
        if not p.exists(): return dict(exists=False, is_file=False)
        return info(p)
    if op in ('grep', 'glob'):
        result = []
        if op == 'grep':
            pattern = opts['pattern']
            search = re.compile(pattern if opts['regex'] else re.escape(pattern))
        for q in sorted(p.rglob('*')) if p.is_dir() else [p]:
            if q.is_symlink() or not q.is_file() or not safe(q.resolve()): continue
            rel = q.resolve().relative_to(root)
            if '.git' in rel.parts: continue
            if op == 'glob':
                pattern = opts['pattern']
                local = q.relative_to(p) if p.is_dir() else pathlib.Path(q.name)
                if local.match(pattern) or (pattern.startswith('**/') and local.match(pattern[3:])):
                    result.append(rel.as_posix())
                continue
            if q.stat().st_size > 2 * 1024 * 1024: continue
            with q.open('rb') as f:
                for n, line in enumerate(f, 1):
                    if b'\0' in line: break
                    value = line.decode('utf-8', 'replace').rstrip('\r\n')
                    if search.search(value):
                        result.append(dict(path=rel.as_posix(), line=n, text=value[:2000]))
                        if len(result) >= opts['limit']: return result
        return result
    if op == 'list':
        result = []
        for q in sorted(p.iterdir()):
            if q.is_symlink() or re.fullmatch(r'\.tobi-[0-9a-f]{32}', q.name): continue
            try:
                entry = info(q)
            except FileNotFoundError:
                continue  # Renamed or unlinked since the scan began.
            if entry['is_dir'] or entry['is_file']:
                result.append(dict(name=q.name, **entry))
        return result
    if op == 'read':
        if not p.is_file(): raise FileNotFoundError(str(p))
        with p.open('rb') as f:
            s = os.fstat(f.fileno())
            f.seek(opts['offset'])
            data = f.read(opts['length'])
            return [[s.st_ino, s.st_size, s.st_mtime_ns], base64.b64encode(data).decode()]
    if p.resolve() == root or p.is_symlink(): raise PermissionError('protected path')
    if op == 'delete':
        if not p.exists(): return False
        if p.is_dir(): p.rmdir()
        else: p.unlink()
        return True
    tmp = p.parent / opts['tmp']
    if op == 'cleanup':
        if tmp.exists(): tmp.unlink()
        return True
    p.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_NOFOLLOW
    flags |= os.O_CREAT | os.O_EXCL if opts['offset'] == 0 else os.O_APPEND
    with os.fdopen(os.open(tmp, flags, 0o600), 'wb') as f:
        if os.fstat(f.fileno()).st_size != opts['offset']: raise IOError('unexpected offset')
        f.write(base64.b64decode(opts['data'], validate=True))
    if opts['last']:
        if p.exists(): tmp.chmod(p.stat().st_mode & 0o777)
        os.replace(tmp, p)
    return True

try: print(json.dumps({'result': perform()}))
except OSError as e: print(json.dumps({'error': type(e).__name__, 'detail': str(e)}))
"""


class RemoteFiles:
    def resolve(self, path: str) -> str:
        if getattr(self, "closed", False):
            raise RuntimeError("会话已关闭")
        value = path.replace("\\", "/")
        workspace = self.workspace.replace("\\", "/").rstrip("/")
        if "\0" in value or ".." in value.split("/"):
            raise PermissionError("路径超出项目目录")
        if workspace and (value == workspace or value.startswith(workspace + "/")):
            value = value[len(workspace) :].lstrip("/")
        full = posixpath.normpath(posixpath.join(self.root, value))
        if posixpath.commonpath((self.root, full)) != self.root:
            raise PermissionError("路径超出项目目录")
        return full

    def _check_transfer(self, path):
        # Core fallback uses the same SDK calls as editor I/O. Fail explicitly
        # before building a network request, never acknowledge a skipped write.
        relative = posixpath.relpath(self.resolve(path), self.root)
        if _protected(relative):
            raise PermissionError(
                f"受保护的代理文件：{relative}。请在不含敏感文件的独立目录中同步。"
            )

    def _relative(self, path):
        try:
            return posixpath.relpath(self.resolve(path), self.root)
        except (RuntimeError, ValueError, OSError):
            return str(path)[:200]

    async def _file(self, path, op, **opts):
        payload = json.dumps([self.root, self.resolve(path), op, opts])
        cmd = shlex.join(["python3", "-c", _HELPER, payload])
        code, out, err = await self.api.exec(self.machine_id, cmd)
        if code:
            raise OSError(err.strip() or "远程文件操作失败")
        try:
            data = json.loads(out)
        except ValueError:
            raise OSError("远程文件响应无效或被截断") from None
        if "error" in data:
            errors = {
                e.__name__: e
                for e in (
                    PermissionError,
                    FileNotFoundError,
                    IsADirectoryError,
                    NotADirectoryError,
                )
            }
            raise errors.get(data["error"], OSError)(data["detail"])
        return data["result"]

    async def fs_glob(self, pattern, path="."):
        return await self._file(path, "glob", pattern=pattern)

    async def fs_grep(self, pattern, path=".", *, regex=True, max_matches=500):
        if max_matches <= 0:
            return []
        matches = await self._file(
            path, "grep", pattern=pattern, regex=regex, limit=max_matches
        )
        return [GrepMatch(**match) for match in matches]

    async def fs_stat(self, path):
        return FsStat(path=path, **await self._file(path, "stat"))

    async def fs_list(self, path="."):
        relative = posixpath.relpath(self.resolve(path), self.root)
        return [
            FsEntry(
                path=posixpath.normpath(posixpath.join(relative, item["name"])), **item
            )
            for item in await self._file(path, "list")
            if not _protected(posixpath.join(relative, item["name"]))
        ]

    async def fs_read(self, path, *, binary=False):
        self._check_transfer(path)
        tid = telemetry.transfer_begin(
            machine_id=getattr(self, "machine_id", ""),
            session_id=getattr(self, "session_id", ""),
            op="read",
            path=self._relative(path),
            direction="down",
        )
        try:
            data = bytearray()
            version = None
            while True:
                current, chunk = await self._file(
                    path, "read", offset=len(data), length=READ_CHUNK
                )
                if version is not None and current != version:
                    raise OSError("读取时文件已更改，请重试")
                version = current
                block = base64.b64decode(chunk, validate=True)
                if len(block) != min(READ_CHUNK, current[1] - len(data)):
                    raise OSError("文件分块不完整，请重试")
                data.extend(block)
                telemetry.transfer_progress(tid, len(data), current[1])
                if len(data) == current[1]:
                    result = bytes(data) if binary else data.decode()
                    telemetry.transfer_end(tid, ok=True, bytes_done=len(data))
                    return result
                if not chunk or len(data) > current[1]:
                    raise OSError("文件读取不完整")
        except BaseException as exc:
            telemetry.transfer_end(tid, ok=False, error=str(exc)[:300])
            raise

    async def fs_write(self, path, content):
        self._check_transfer(path)
        data = content.encode() if isinstance(content, str) else content
        tmp = ".tobi-" + uuid.uuid4().hex
        tid = telemetry.transfer_begin(
            machine_id=getattr(self, "machine_id", ""),
            session_id=getattr(self, "session_id", ""),
            op="write",
            path=self._relative(path),
            direction="up",
            total=len(data),
        )
        try:
            for start in range(0, max(1, len(data)), WRITE_CHUNK):
                chunk = base64.b64encode(data[start : start + WRITE_CHUNK]).decode()
                await self._file(
                    path,
                    "write",
                    tmp=tmp,
                    offset=start,
                    data=chunk,
                    last=start + WRITE_CHUNK >= len(data),
                )
                telemetry.transfer_progress(
                    tid, min(len(data), start + WRITE_CHUNK), len(data)
                )
            telemetry.transfer_end(tid, ok=True, bytes_done=len(data))
        except (Exception, asyncio.CancelledError) as exc:
            await asyncio.gather(
                self._file(path, "cleanup", tmp=tmp), return_exceptions=True
            )
            telemetry.transfer_end(tid, ok=False, error=str(exc)[:300])
            raise

    async def fs_delete(self, path):
        self._check_transfer(path)
        tid = telemetry.transfer_begin(
            machine_id=getattr(self, "machine_id", ""),
            session_id=getattr(self, "session_id", ""),
            op="delete",
            path=self._relative(path),
            total=1,
        )
        try:
            deleted = await self._file(path, "delete")
        except BaseException as exc:
            telemetry.transfer_end(tid, ok=False, error=str(exc)[:300])
            raise
        telemetry.transfer_progress(tid, 1, 1)
        telemetry.transfer_end(tid, ok=True, bytes_done=0)
        return deleted
