from __future__ import annotations

import ast
import hashlib
from pathlib import Path

from auditor.contracts import CodeUnit


def _hash_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


BINARY_SNIFF_BYTES = 8000
# Longest first: the UTF-32 LE BOM starts with the UTF-16 LE one.
_TEXT_BOMS = (
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)


def extract_code_units(repo_name: str, file_path: Path) -> list[CodeUnit]:
    """The file's units, or none for a binary file (a NUL in its first 8,000 bytes, git's own test). A diff audit takes
    every new file whole: a new video was once sent as millions of characters of "code", which failed on every retry and
    left its whole merge unaudited, and new images were reviewed as text. A UTF-16/32 file with a BOM (a NUL beside
    every ASCII character, as some Windows editors save it) is text: it is decoded by its BOM, not skipped."""
    data = file_path.read_bytes()
    for bom, codec in _TEXT_BOMS:
        if data.startswith(bom):
            text = data[len(bom):].decode(codec, errors="replace")
            if "\x00" in text[:BINARY_SNIFF_BYTES]:  # a NUL character, not the encoding's padding: binary after all
                return []
            break
    else:
        if b"\x00" in data[:BINARY_SNIFF_BYTES]:
            return []
        text = data.decode("utf-8", errors="ignore")
    text = text.replace("\r\n", "\n").replace("\r", "\n")  # as read_text reads it
    return units_from_text(repo_name, file_path, text)


def units_from_text(repo_name: str, file_path: Path, text: str) -> list[CodeUnit]:
    """extract_code_units() on *text* as the content of *file_path*, which need not exist (a file read
    from a git object, such as the prompt gate's retention set at a pack's ``base_sha``)."""
    language = file_path.suffix.lstrip(".")
    if file_path.suffix == ".py":
        return _extract_python_units(repo_name, file_path, text)
    return [_whole_file_unit(repo_name, file_path, text, language)]


def _whole_file_unit(repo_name: str, file_path: Path, text: str, language: str) -> CodeUnit:
    line_count = text.count("\n") + 1
    unit_id = _hash_text(f"{repo_name}:{file_path}:module")
    return CodeUnit(
        id=unit_id,
        repo=repo_name,
        file_path=str(file_path),
        symbol=file_path.stem,
        kind="module",
        language=language,
        start_line=1,
        end_line=line_count,
        ast_features={"imports": []},
        raw_text=text,
        raw_text_hash=_hash_text(text),
    )


def _is_docstring(node: ast.stmt) -> bool:
    return (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str))


def _extract_python_units(repo_name: str, file_path: Path, text: str) -> list[CodeUnit]:
    # Line numbers must agree with the AST, which breaks lines only on \n, \r\n and \r
    # (str.splitlines() also breaks on form feeds, \x1c-\x1e, \x85, \u2028, \u2029).
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    source_lines = text.split("\n")
    line_count = len(source_lines)
    units: list[CodeUnit] = []
    try:
        tree = ast.parse(text, filename=str(file_path))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        # Unparsable (NUL bytes, absurd nesting): audit the file whole instead of failing.
        return [_whole_file_unit(repo_name, file_path, text, "python")]

    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
        if isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)

    residual: list[ast.stmt] = []
    for i, node in enumerate(tree.body):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            # Decorators (routes, auth, @dataclass) belong to the unit; node.lineno is
            # the def/class line, after them.
            start = min([node.lineno] + [d.lineno for d in node.decorator_list])
            end = getattr(node, "end_lineno", line_count)
            symbol = node.name
            snippet = "\n".join(source_lines[start - 1 : end])
            unit_id = _hash_text(f"{repo_name}:{file_path}:{symbol}:{start}:{end}")
            units.append(
                CodeUnit(
                    id=unit_id,
                    repo=repo_name,
                    file_path=str(file_path),
                    symbol=symbol,
                    kind="class" if isinstance(node, ast.ClassDef) else "function",
                    language="python",
                    start_line=start,
                    end_line=end,
                    ast_features={"imports": imports},
                    raw_text=snippet,
                    raw_text_hash=_hash_text(snippet),
                )
            )
        elif not isinstance(node, (ast.Import, ast.ImportFrom)) and not (i == 0 and _is_docstring(node)):
            residual.append(node)

    if not units:
        units.append(_whole_file_unit(repo_name, file_path, text, "python"))
    elif residual:
        # Module-level code outside any def/class (config, secrets, route registration,
        # import-time calls, __main__ blocks) is audited as one module unit.
        # The text skips the defs in between, so its lines are not contiguous in the file:
        # ast_features["segments"] keeps each run's source range (see source_line()). Statements
        # sharing a line (`a = 1; b = 2`) share one segment, so the line appears once.
        segments: list[list[int]] = []
        for n in residual:
            lo, hi = n.lineno, getattr(n, "end_lineno", None) or n.lineno
            if segments and lo <= segments[-1][1] + 1:
                segments[-1][1] = max(segments[-1][1], hi)
            else:
                segments.append([lo, hi])
        start, end = segments[0][0], segments[-1][1]
        snippet = "\n".join("\n".join(source_lines[lo - 1 : hi]) for lo, hi in segments)
        units.append(
            CodeUnit(
                id=_hash_text(f"{repo_name}:{file_path}:<module>:{start}:{end}"),
                repo=repo_name,
                file_path=str(file_path),
                symbol="<module>",
                kind="module",
                language="python",
                start_line=start,
                end_line=end,
                ast_features={"imports": imports, "segments": segments},
                raw_text=snippet,
                raw_text_hash=_hash_text(snippet),
            )
        )
    return units


def source_line(unit: CodeUnit, offset: int) -> int:
    """The file line of line *offset* (0-based) of ``unit.raw_text``. A module unit's text is
    stitched from separate runs of top-level code, so this walks its segments; other units are
    contiguous from start_line."""
    segments = unit.ast_features.get("segments") or ()
    for lo, hi in segments:
        if offset <= hi - lo:
            return lo + offset
        offset -= hi - lo + 1
    return segments[-1][1] if segments else unit.start_line + offset
