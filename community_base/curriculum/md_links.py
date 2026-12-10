"""Rewrite intra-content markdown links to platform URLs.

During sync, authors write course unit links in their natural relative form:

    [Setup](02-setup.md)
    [README](README.md)
    [Other module](../03-other-module/01-foo.md)

The platform serves these units at canonical URLs without the ``.md`` extension.
Without rewriting, every internal link 404s.

This module provides :func:`rewrite_md_links`, which scans a markdown body for
``[label](path.md)`` style links (including optional ``#anchor`` fragments) and
rewrites them to absolute platform URLs using the supplied unit-slug lookup.

Workshop pages get parallel helpers, :func:`rewrite_workshop_md_links` and
:func:`rewrite_cross_workshop_md_links`, operating on flat workshop folders.

Resolution rules:

- Sibling ``02-setup.md`` -> ``/courses/<course>/<module>/<unit-slug>``
- ``README.md`` (sibling) -> the module's overview page
  ``/courses/<course>/<module>``. The sync registers it under the sentinel slug
  ``__module_overview__`` in the unit lookup.
- Cross-module same-course ``../03-other-module/01-foo.md``
  -> ``/courses/<course>/<other-module-slug>/<unit-slug>``.
- Cross-module directory link ``../03-other-module/`` (when the directory
  resolves to a known module in ``unit_lookup``)
  -> ``/courses/<course>/<other-module-slug>``.
- Cross-course links (more than one ``..`` segment from a top-level module, or a
  leading ``/``) are out of scope: left untouched, logged as a warning.
- External ``http(s)://`` links: untouched.
- Anchor-only links (``#section``): untouched.
- Links inside fenced code blocks (`` ``` `` or ``~~~``): untouched.
- Unresolvable ``.md`` link (filename not in the supplied lookup):
  link text is left intact, a warning is logged.
"""

from __future__ import annotations

import logging
import posixpath
import re
from collections.abc import Callable, Mapping
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "MODULE_OVERVIEW_SENTINEL",
    "rewrite_cross_workshop_md_links",
    "rewrite_md_links",
    "rewrite_workshop_md_links",
]

MODULE_OVERVIEW_SENTINEL = "__module_overview__"

# Match a markdown inline link: [label](target). We deliberately do NOT match
# images (``![alt](path)``) — those are handled by image rewriters.
_MD_LINK_RE = re.compile(
    r"(?<!\!)"  # not an image
    r"\[(?P<label>[^\]]*)\]"  # [label]
    r"\((?P<target>[^)\s]+)"  # (target — no spaces, no closing paren
    r'(?P<title>\s+"[^"]*")?'  # optional "title"
    r"\)"
)

_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(?P<marker>`{3,}|~{3,})")


def _fenced_code_ranges(body: str) -> list[tuple[int, int]]:
    """Return ``(start, end)`` character offsets of fenced code blocks."""
    ranges: list[tuple[int, int]] = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_start = 0
    offset = 0
    for line in body.splitlines(keepends=True):
        if not in_fence:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                marker = match.group("marker")
                # CommonMark: backtick info strings cannot contain backticks.
                rest = line[match.end() :]
                if marker[0] != "`" or "`" not in rest:
                    in_fence = True
                    fence_char = marker[0]
                    fence_len = len(marker)
                    fence_start = offset
        else:
            stripped = line.lstrip(" \t")
            if stripped.startswith(fence_char * fence_len):
                tail = stripped.lstrip(fence_char).strip()
                if not tail:
                    ranges.append((fence_start, offset + len(line)))
                    in_fence = False
        offset += len(line)
    if in_fence:
        ranges.append((fence_start, len(body)))
    return ranges


def _sub_outside_fences(
    body: str,
    replace_fn: Callable[[re.Match[str]], str],
) -> str:
    """Apply ``_MD_LINK_RE.sub`` only to matches outside fenced code blocks."""
    fenced = _fenced_code_ranges(body)
    if not fenced:
        return _MD_LINK_RE.sub(replace_fn, body)

    def _guarded(match: re.Match[str]) -> str:
        pos = match.start()
        for start, end in fenced:
            if start <= pos < end:
                return match.group(0)
            if pos < start:
                break
        return replace_fn(match)

    return _MD_LINK_RE.sub(_guarded, body)


def _is_external(target: str) -> bool:
    """Return True for absolute URLs we should never rewrite."""
    lower = target.lower()
    return lower.startswith(
        ("http://", "https://", "mailto:", "tel:", "ftp://")
    ) or lower.startswith("//")


def rewrite_md_links(
    body: str,
    course_slug: str,
    module_slug: str,
    unit_lookup: Mapping[str, Mapping[str, Any]] | None,
    source_path: str | None = None,
    sync_errors: list[dict[str, str]] | None = None,
    parent_module_slug: str | None = None,
) -> str:
    """Rewrite intra-content ``.md`` links in ``body`` to platform URLs.

    ``unit_lookup`` is a nested tree mapping:
    ``{top_level_slug: {'dir_name': str, 'files': {filename: unit_slug},
    'children': {submodule_slug: {'dir_name': str, 'files': {...}}}}}``
    so links can resolve across flat modules and across submodules (including
    across a different parent module).

    Args:
        body: Raw markdown text.
        course_slug: The slug of the course that owns this body.
        module_slug: The slug of the module that owns this body — the
            submodule's own slug when the body's unit lives in a submodule,
            or the top-level module's slug for a two-level (or top-level-leaf)
            module.
        unit_lookup: The nested lookup described above.
        source_path: Repo-relative path of the file being rewritten, used only
            for log/warning messages.
        sync_errors: Optional list to append warning records to. Each record
            has shape ``{'file': source_path, 'error': '...'}``.
        parent_module_slug: ``None`` for a two-level course or a top-level leaf
            module. The parent module's slug when the body's unit lives in a
            submodule.

    Returns:
        The body with internal ``.md`` links replaced.
    """
    if not body or not course_slug:
        return body

    def _warn(message: str) -> None:
        logger.warning(message)
        if sync_errors is not None:
            sync_errors.append(
                {
                    "file": source_path or "",
                    "error": message,
                }
            )

    def _resolve_dir_slug(
        dir_name: str, tree: Mapping[str, Mapping[str, Any]] | None
    ) -> str | None:
        return _module_dir_to_slug(dir_name, tree)

    def _files_for(top_slug: str, sub_slug: str | None) -> Mapping[str, str]:
        top_entry = (unit_lookup or {}).get(top_slug) or {}
        if sub_slug is None:
            return top_entry.get("files", {})
        return (top_entry.get("children", {}).get(sub_slug) or {}).get("files", {})

    def _build_url(top_slug: str, sub_slug: str | None, unit_slug: str, fragment: str) -> str:
        segments = [top_slug]
        if sub_slug is not None:
            segments.append(sub_slug)
        if unit_slug != MODULE_OVERVIEW_SENTINEL:
            segments.append(unit_slug)
        path = "/".join(segments)
        return f"/courses/{course_slug}/{path}{fragment}"

    def _resolve_module_dir_link(path_part: str, fragment: str) -> str | None:
        """Resolve a trailing-slash relative link to a known module directory."""
        if not path_part.endswith("/") or path_part.startswith("/"):
            return None
        normalised = posixpath.normpath(path_part)
        parts = normalised.split("/")
        up_count = 0
        for part in parts:
            if part == "..":
                up_count += 1
            else:
                break
        remaining = parts[up_count:]
        in_submodule = parent_module_slug is not None

        if up_count == 1 and len(remaining) == 1 and not in_submodule:
            target_top = _resolve_dir_slug(remaining[0], unit_lookup)
            if target_top is not None:
                return _build_url(target_top, None, MODULE_OVERVIEW_SENTINEL, fragment)
        elif up_count == 1 and len(remaining) == 1 and in_submodule:
            parent_entry = (unit_lookup or {}).get(parent_module_slug or "") or {}
            target_sub = _resolve_dir_slug(remaining[0], parent_entry.get("children", {}))
            if target_sub is not None and parent_module_slug is not None:
                return _build_url(
                    parent_module_slug, target_sub, MODULE_OVERVIEW_SENTINEL, fragment
                )
        elif up_count == 2 and len(remaining) == 2 and in_submodule:
            target_top = _resolve_dir_slug(remaining[0], unit_lookup)
            if target_top is not None:
                target_entry = (unit_lookup or {}).get(target_top) or {}
                target_sub = _resolve_dir_slug(remaining[1], target_entry.get("children", {}))
                if target_sub is not None:
                    return _build_url(target_top, target_sub, MODULE_OVERVIEW_SENTINEL, fragment)
        return None

    def _resolve(target: str) -> str | None:
        """Return rewritten URL, or None to leave the original untouched."""
        if not target or target.startswith("#") or _is_external(target):
            return None

        if "#" in target:
            path_part, _, fragment = target.partition("#")
            fragment = "#" + fragment
        else:
            path_part = target
            fragment = ""

        # Support relative links to known module directories (e.g. ../02-module/).
        if not path_part.lower().endswith(".md"):
            return _resolve_module_dir_link(path_part, fragment)

        if path_part.startswith("/"):
            _warn(
                f'Cannot rewrite absolute-within-repo link "{target}" '
                f"in {source_path or '(unknown file)'}: not supported."
            )
            return None

        normalised = posixpath.normpath(path_part)
        parts = normalised.split("/")

        up_count = 0
        for part in parts:
            if part == "..":
                up_count += 1
            else:
                break
        remaining = parts[up_count:]

        in_submodule = parent_module_slug is not None
        target_top_slug: str | None
        target_sub_slug: str | None

        if up_count == 0 and len(remaining) == 1:
            target_top_slug = parent_module_slug if in_submodule else module_slug
            target_sub_slug = module_slug if in_submodule else None
            filename = remaining[0]
        elif up_count == 1 and len(remaining) == 2 and in_submodule:
            target_dir, filename = remaining
            target_top_slug = parent_module_slug
            parent_entry = (unit_lookup or {}).get(parent_module_slug or "") or {}
            target_sub_slug = _resolve_dir_slug(target_dir, parent_entry.get("children", {}))
            if target_sub_slug is None:
                _warn(
                    f'Could not resolve submodule "{target_dir}" under parent '
                    f'"{parent_module_slug}" for link "{target}" in '
                    f"{source_path or '(unknown file)'}."
                )
                return None
        elif up_count == 1 and len(remaining) == 2 and not in_submodule:
            target_dir, filename = remaining
            target_top_slug = _resolve_dir_slug(target_dir, unit_lookup)
            target_sub_slug = None
            if target_top_slug is None:
                _warn(
                    f'Could not resolve module "{target_dir}" for link '
                    f'"{target}" in {source_path or "(unknown file)"}.'
                )
                return None
        elif up_count == 2 and len(remaining) == 3 and in_submodule:
            top_dir, sub_dir, filename = remaining
            target_top_slug = _resolve_dir_slug(top_dir, unit_lookup)
            if target_top_slug is None:
                _warn(
                    f'Could not resolve module "{top_dir}" for link '
                    f'"{target}" in {source_path or "(unknown file)"}.'
                )
                return None
            target_entry = (unit_lookup or {}).get(target_top_slug) or {}
            target_sub_slug = _resolve_dir_slug(sub_dir, target_entry.get("children", {}))
            if target_sub_slug is None:
                _warn(
                    f'Could not resolve submodule "{sub_dir}" under module '
                    f'"{target_top_slug}" for link "{target}" in '
                    f"{source_path or '(unknown file)'}."
                )
                return None
        elif up_count >= 2:
            _warn(
                f'Cross-course or out-of-tree link "{target}" in '
                f"{source_path or '(unknown file)'} left as-is."
            )
            return None
        else:
            _warn(
                f'Cannot resolve nested link "{target}" in '
                f"{source_path or '(unknown file)'}: unsupported depth."
            )
            return None

        if target_top_slug is None:
            return None

        target_module_units = _files_for(target_top_slug, target_sub_slug)
        unit_slug = target_module_units.get(filename)
        if unit_slug is None:
            for known_filename, known_slug in target_module_units.items():
                if known_filename.lower() == filename.lower():
                    unit_slug = known_slug
                    break

        if unit_slug is None:
            target_label = (
                f"{target_top_slug}/{target_sub_slug}"
                if target_sub_slug is not None
                else target_top_slug
            )
            _warn(
                f'Unresolvable .md link "{target}" in '
                f"{source_path or '(unknown file)'}: "
                f'no unit found for filename "{filename}" in module '
                f'"{target_label}".'
            )
            return None

        return _build_url(target_top_slug, target_sub_slug, unit_slug, fragment)

    def _replace(match: re.Match[str]) -> str:
        target = match.group("target")
        title = match.group("title") or ""
        rewritten = _resolve(target)
        if rewritten is None:
            return match.group(0)
        label = match.group("label")
        return f"[{label}]({rewritten}{title})"

    return _sub_outside_fences(body, _replace)


def rewrite_workshop_md_links(
    body: str,
    workshop_slug: str,
    page_lookup: Mapping[str, Mapping[str, Any]] | None,
    source_path: str | None = None,
    sync_errors: list[dict[str, str]] | None = None,
    cross_workshop_lookup: Mapping[str, Mapping[str, Any]] | None = None,
    workshop_url_key: str | None = None,
) -> str:
    """Rewrite intra-workshop ``.md`` links in ``body`` to platform URLs.

    Workshops live in flat folders (``YYYY-MM-DD-<slug>/<NN-page>.md``), so
    valid intra-workshop links are sibling references only. Each sibling
    ``.md`` filename resolves to ``/workshops/<workshop_url_key>/<page_slug>``.
    When the visible link text equals the bare filename (case-insensitive), the
    rewriter substitutes the target page's title.
    """
    if not body or not workshop_slug:
        return body

    lookup = page_lookup or {}
    suppress_cross_workshop_warning = cross_workshop_lookup is not None

    def _warn(message: str) -> None:
        logger.warning(message)
        if sync_errors is not None:
            sync_errors.append(
                {
                    "file": source_path or "",
                    "error": message,
                }
            )

    case_insensitive_index = {name.lower(): name for name in lookup}

    def _lookup_filename(filename: str) -> str | None:
        if filename in lookup:
            return filename
        return case_insensitive_index.get(filename.lower())

    def _resolve(target: str) -> tuple[Mapping[str, Any], str, str] | None:
        if not target or target.startswith("#") or _is_external(target):
            return None

        if "#" in target:
            path_part, _, fragment = target.partition("#")
            fragment = "#" + fragment
        else:
            path_part = target
            fragment = ""

        if not path_part.lower().endswith(".md"):
            return None

        if path_part.startswith("./"):
            path_part = path_part[2:]

        if path_part.startswith("/") or "/" in path_part or path_part.startswith(".."):
            if not suppress_cross_workshop_warning:
                _warn(
                    f'Cross-workshop or out-of-tree link "{target}" in '
                    f"{source_path or '(unknown file)'} left as-is."
                )
            return None

        canonical = _lookup_filename(path_part)
        if canonical is None:
            _warn(
                f'Unresolvable .md link "{target}" in '
                f"{source_path or '(unknown file)'}: "
                f'no page found for filename "{path_part}" in workshop '
                f'"{workshop_slug}".'
            )
            return None

        return lookup[canonical], fragment, canonical

    def _replace(match: re.Match[str]) -> str:
        target = match.group("target")
        resolved = _resolve(target)
        if resolved is None:
            return match.group(0)
        page_meta, fragment, canonical = resolved
        path_key = workshop_url_key or workshop_slug
        url = page_meta.get("url") or f"/workshops/{path_key}/{page_meta['slug']}"
        title = match.group("title") or ""
        label = match.group("label")

        if label.strip().lower() == canonical.lower():
            label = page_meta.get("title") or label

        return f"[{label}]({url}{fragment}{title})"

    return _sub_outside_fences(body, _replace)


_CROSS_WORKSHOP_RELATIVE_RE = re.compile(
    r"^\.\./"
    r"(?P<folder>[^/#?]+)"
    r"(?:/(?P<sub>[^#?]*))?"
    r"(?P<frag>#[^?]*)?$"
)


def _build_github_url_re(workshops_repo_name: str) -> re.Pattern[str]:
    """Build a regex matching a GitHub tree/blob URL inside a workshops repo."""
    repo = re.escape(workshops_repo_name)
    return re.compile(
        rf"^https?://github\.com/{repo}/(?:tree|blob)/"
        r"(?P<branch>[^/]+)/"
        r"(?P<year>[^/]+)/"
        r"(?P<folder>[^/#?]+)"
        r"(?:/(?P<sub>[^#?]*))?"
        r"(?P<frag>#[^?]*)?$"
    )


def rewrite_cross_workshop_md_links(
    body: str,
    cross_workshop_lookup: Mapping[str, Mapping[str, Any]] | None,
    workshops_repo_name: str,
    source_path: str | None = None,
    sync_errors: list[dict[str, str]] | None = None,
) -> str:
    """Rewrite cross-workshop ``.md`` links to ``/workshops/<slug>`` URLs.

    Supports both relative parent-dir links (``../<folder>/...``) and absolute
    GitHub tree/blob URLs into ``workshops_repo_name``.
    """
    if not body:
        return body

    lookup = cross_workshop_lookup or {}

    def _warn(message: str) -> None:
        logger.warning(message)
        if sync_errors is not None:
            sync_errors.append(
                {
                    "file": source_path or "",
                    "error": message,
                }
            )

    github_url_re = _build_github_url_re(workshops_repo_name) if workshops_repo_name else None

    def _resolve_to_url(folder: str, sub: str, frag: str) -> str | None:
        target = lookup.get(folder)
        if target is None:
            _warn(
                f'Cross-workshop link "{folder}" in '
                f"{source_path or '(unknown file)'}: target folder "
                f'"{folder}" not found in synced workshops.'
            )
            return None

        sub = (sub or "").strip()
        if sub.startswith("./"):
            sub = sub[2:]
        if sub.endswith("/"):
            sub = sub[:-1]

        target_key = target.get("url_key") or target["slug"]
        landing_url = target.get("url") or f"/workshops/{target_key}"

        if not sub:
            return f"{landing_url}{frag}"

        if "/" in sub or not sub.lower().endswith(".md"):
            return None

        if sub.upper() == "README.MD":
            return f"{landing_url}{frag}"

        pages = target.get("pages") or {}
        page = pages.get(sub)
        if page is None:
            for known_filename, meta in pages.items():
                if known_filename.lower() == sub.lower():
                    page = meta
                    break

        if page is None:
            _warn(
                f'Cross-workshop sub-page link "{sub}" in '
                f'{source_path or "(unknown file)"}: page "{sub}" not '
                f'found in target workshop "{folder}".'
            )
            return None

        return f"/workshops/{target_key}/{page['slug']}{frag}"

    def _replace(match: re.Match[str]) -> str:
        target = match.group("target")
        title = match.group("title") or ""
        label = match.group("label")

        m = _CROSS_WORKSHOP_RELATIVE_RE.match(target)
        if m:
            folder = m.group("folder")
            if folder == "..":
                return match.group(0)
            sub = m.group("sub") or ""
            frag = m.group("frag") or ""
            url = _resolve_to_url(folder, sub, frag)
            if url is None:
                return match.group(0)
            return f"[{label}]({url}{title})"

        if github_url_re is not None:
            m = github_url_re.match(target)
            if m:
                folder = m.group("folder")
                sub = m.group("sub") or ""
                frag = m.group("frag") or ""
                url = _resolve_to_url(folder, sub, frag)
                if url is None:
                    return match.group(0)
                return f"[{label}]({url}{title})"

        return match.group(0)

    return _sub_outside_fences(body, _replace)


def _module_dir_to_slug(
    module_dir_name: str, tree: Mapping[str, Mapping[str, Any]] | None
) -> str | None:
    """Map a repo module directory name (e.g. "03-other-module") to its slug.

    Matches, in order:
    - the directory name recorded against a known entry;
    - a direct match against a known slug;
    - a numeric-prefix-stripped match (``03-other-module`` -> ``other-module``).
    """
    if not tree:
        return None
    for slug, entry in tree.items():
        if isinstance(entry, Mapping) and entry.get("dir_name") == module_dir_name:
            return slug
    if module_dir_name in tree:
        return module_dir_name
    stripped = re.sub(r"^\d+-", "", module_dir_name)
    if stripped in tree:
        return stripped
    for slug, entry in tree.items():
        if isinstance(entry, Mapping) and entry.get("dir_name") == stripped:
            return slug
    return None
