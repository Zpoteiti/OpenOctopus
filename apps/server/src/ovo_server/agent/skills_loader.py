"""Built-in read-only skills backend & ``@ovo`` self-management tools (Wave 5B Item 12).

- Mounts ``apps/server/src/ovo_server/skills/`` as a read-only route
  (``/ovo-skills/``) inside ``CompositeBackend``, loaded progressively via
  DeepAgents' official ``skills=["/ovo-skills/"]`` parameter (zero idle bloat,
  never copied into user workspaces).
- Re-exports ``build_self_management_tools`` and group constants from
  :mod:`ovo_server.agent.self_tools`.
"""

from __future__ import annotations

from pathlib import Path

from deepagents.backends.filesystem import FilesystemBackend
from deepagents.backends.protocol import (
    BackendProtocol,
    DeleteResult,
    EditResult,
    FileDownloadResponse,
    FileUploadResponse,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)

from ovo_server.agent.self_tools import (
    BUILTIN_SKILLS_DIR,
    DEFERRED_SELF_MGMT_TOOLS,
    SELF_MGMT_TOOL_GROUPS,
    build_self_management_tools,
    list_builtin_skill_names,
)

BUILTIN_SKILLS_ROUTE = "/ovo-skills/"
_READ_ONLY_ERROR = "read_only_builtin_skills"


class ReadOnlySkillsBackend(BackendProtocol):
    """Read-only wrapper over DeepAgents' ``FilesystemBackend`` for built-in skills."""

    def __init__(self, root_dir: Path | None = None) -> None:
        self._root_dir = root_dir or BUILTIN_SKILLS_DIR
        self._inner = FilesystemBackend(root_dir=self._root_dir, virtual_mode=True)

    # -- read ops ----------------------------------------------------------------

    def ls(self, path: str) -> LsResult:
        return self._inner.ls(path)

    async def als(self, path: str) -> LsResult:
        return await self._inner.als(path)

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        return self._inner.read(file_path, offset=offset, limit=limit)

    async def aread(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        return await self._inner.aread(file_path, offset=offset, limit=limit)

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        return self._inner.glob(pattern, path=path)

    async def aglob(self, pattern: str, path: str | None = None) -> GlobResult:
        return await self._inner.aglob(pattern, path=path)

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,  # noqa: A002 — protocol signature
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        return self._inner.grep(
            pattern, path=path, glob=glob, max_count=max_count, ignore_case=ignore_case
        )

    async def agrep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,  # noqa: A002 — protocol signature
        *,
        max_count: int | None = None,
        ignore_case: bool = False,
    ) -> GrepResult:
        return await self._inner.agrep(
            pattern, path=path, glob=glob, max_count=max_count, ignore_case=ignore_case
        )

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return self._inner.download_files(paths)

    async def adownload_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return await self._inner.adownload_files(paths)

    # -- write ops (strictly denied) ---------------------------------------------

    def write(self, file_path: str, content: str) -> WriteResult:
        return WriteResult(path=file_path, error=_READ_ONLY_ERROR)

    async def awrite(self, file_path: str, content: str) -> WriteResult:
        return WriteResult(path=file_path, error=_READ_ONLY_ERROR)

    def edit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        return EditResult(path=file_path, error=_READ_ONLY_ERROR, occurrences=0)

    async def aedit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        return EditResult(path=file_path, error=_READ_ONLY_ERROR, occurrences=0)

    def delete(self, file_path: str) -> DeleteResult:
        return DeleteResult(path=file_path, error=_READ_ONLY_ERROR)

    async def adelete(self, file_path: str) -> DeleteResult:
        return DeleteResult(path=file_path, error=_READ_ONLY_ERROR)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return [FileUploadResponse(path=p, error=_READ_ONLY_ERROR) for p, _ in files]

    async def aupload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return [FileUploadResponse(path=p, error=_READ_ONLY_ERROR) for p, _ in files]

__all__ = [
    "BUILTIN_SKILLS_DIR",
    "BUILTIN_SKILLS_ROUTE",
    "DEFERRED_SELF_MGMT_TOOLS",
    "SELF_MGMT_TOOL_GROUPS",
    "ReadOnlySkillsBackend",
    "build_self_management_tools",
    "list_builtin_skill_names",
]
