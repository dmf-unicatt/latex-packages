#!/usr/bin/env python3
"""Remove unnecessary numbering from LaTeX display-math environments."""

from __future__ import annotations

import argparse
import dataclasses
import pathlib
import re
import sys
from collections.abc import Iterable

NUMBERED_ENVIRONMENTS = (
    "equation",
    "align",
    "alignat",
    "gather",
    "multline",
    "flalign",
)

VERBATIM_ENVIRONMENTS = (
    "verbatim",
    "verbatim*",
    "Verbatim",
    "Verbatim*",
    "lstlisting",
    "minted",
    "pycell",
    "comment",
    "filecontents",
    "filecontents*",
)

REFERENCE_COMMANDS = (
    "ref",
    "eqref",
    "pageref",
    "autoref",
    "vref",
    "Vref",
    "cref",
    "Cref",
    "cpageref",
    "Cpageref",
    "namecref",
    "nameCref",
    "lcnamecref",
    "labelcref",
)

REFERENCE_RE = re.compile(
    r"\\(?:"
    + "|".join(re.escape(command) for command in REFERENCE_COMMANDS)
    + r")"
    r"\*?\s*\{([^{}]+)\}"
)
HYPERREF_RE = re.compile(r"\\hyperref\s*\[([^\[\]]+)\]")
LABEL_RE = re.compile(r"\\label\s*\{([^{}]+)\}")
BEGIN_RE = re.compile(
    r"\\begin\s*\{(" + "|".join(NUMBERED_ENVIRONMENTS) + r")\}"
)
END_TEMPLATE = r"\\end\s*\{%s\}"
TAG_RE = re.compile(r"\\tag\*?\s*\{")


@dataclasses.dataclass(frozen=True)
class TexFile:
    """Contents of one LaTeX source file."""

    path: pathlib.Path
    text: str
    masked_text: str


@dataclasses.dataclass(frozen=True)
class DisplayChange:
    """One display-math rewrite."""

    path: pathlib.Path
    line: int
    environment: str
    unnumbered: bool
    removed_labels: tuple[str, ...]


@dataclasses.dataclass(frozen=True)
class RewriteResult:
    """Rewritten text and diagnostics for one file."""

    path: pathlib.Path
    text: str
    changes: tuple[DisplayChange, ...]


@dataclasses.dataclass(frozen=True)
class TextEdit:
    """Replacement of one half-open source interval."""

    start: int
    end: int
    replacement: str
    change: DisplayChange


def discover_tex_files(paths: Iterable[str]) -> list[pathlib.Path]:
    """
    Discover ``.tex`` files below the requested paths.

    Parameters
    ----------
    paths : Iterable[str]
        Files or directories supplied on the command line.

    Returns
    -------
    list[pathlib.Path]
        Sorted, duplicate-free list of LaTeX source files.

    Raises
    ------
    FileNotFoundError
        If one of the requested paths does not exist.
    ValueError
        If an explicitly requested file is not a ``.tex`` file.
    """
    tex_files: set[pathlib.Path] = set()

    for raw_path in paths:
        path = pathlib.Path(raw_path)
        if not path.exists():
            raise FileNotFoundError(f"Path does not exist: {path}")

        if path.is_file():
            if path.suffix != ".tex":
                raise ValueError(f"Expected a .tex file: {path}")
            tex_files.add(path)
            continue

        tex_files.update(
            candidate
            for candidate in path.rglob("*.tex")
            if candidate.is_file()
        )

    return sorted(tex_files)


def mask_comments(text: str) -> str:
    """
    Replace LaTeX comments with spaces while preserving character offsets.

    An unescaped ``%`` starts a comment. The newline terminating the comment is
    retained so that source offsets and line numbers remain unchanged.

    Parameters
    ----------
    text : str
        Original LaTeX source.

    Returns
    -------
    str
        Text with comment characters replaced by spaces.
    """
    chars = list(text)
    index = 0

    while index < len(chars):
        if chars[index] != "%":
            index += 1
            continue

        backslashes = 0
        previous = index - 1
        while previous >= 0 and chars[previous] == "\\":
            backslashes += 1
            previous -= 1

        if backslashes % 2 == 1:
            index += 1
            continue

        while index < len(chars) and chars[index] not in "\r\n":
            chars[index] = " "
            index += 1

    return "".join(chars)


def mask_range(chars: list[str], start: int, end: int) -> None:
    """Mask one source interval while retaining line-ending characters."""
    for index in range(start, end):
        if chars[index] not in "\r\n":
            chars[index] = " "


def mask_ignored_regions(text: str) -> str:
    """
    Mask comments and common verbatim-like LaTeX regions.

    The returned string has exactly the same length as ``text``. This lets the
    parser use offsets from the masked source directly on the original source.
    """
    chars = list(mask_comments(text))
    masked = "".join(chars)
    environments = "|".join(re.escape(env) for env in VERBATIM_ENVIRONMENTS)
    begin_re = re.compile(r"\\begin\s*\{(" + environments + r")\}")
    search_position = 0

    while True:
        begin_match = begin_re.search(masked, search_position)
        if begin_match is None:
            break

        environment = begin_match.group(1)
        end_re = re.compile(r"\\end\s*\{" + re.escape(environment) + r"\}")
        end_match = end_re.search(masked, begin_match.end())
        if end_match is None:
            mask_range(chars, begin_match.start(), len(chars))
            masked = "".join(chars)
            break

        mask_range(chars, begin_match.start(), end_match.end())
        masked = "".join(chars)
        search_position = end_match.end()

    verb_re = re.compile(r"\\verb\*?")
    search_position = 0
    while True:
        verb_match = verb_re.search(masked, search_position)
        if verb_match is None:
            break

        delimiter_index = verb_match.end()
        if (
            delimiter_index >= len(masked)
            or masked[delimiter_index] in " \t\r\n"
        ):
            search_position = verb_match.end()
            continue

        delimiter = masked[delimiter_index]
        closing_index = masked.find(delimiter, delimiter_index + 1)
        if closing_index == -1:
            search_position = delimiter_index + 1
            continue

        mask_range(chars, verb_match.start(), closing_index + 1)
        masked = "".join(chars)
        search_position = closing_index + 1

    return masked


def read_tex_file(path: pathlib.Path) -> TexFile:
    """Read one UTF-8 LaTeX file without newline conversion."""
    text = path.read_bytes().decode("utf-8")
    return TexFile(path=path, text=text, masked_text=mask_ignored_regions(text))


def collect_referenced_labels(files: Iterable[TexFile]) -> set[str]:
    r"""
    Collect labels referenced by common LaTeX reference commands.

    Comma-separated arguments, as used by ``\\cref{eq:a,eq:b}``, are split into
    individual labels. ``\\hyperref[label]{...}`` is also recognized.
    """
    referenced: set[str] = set()

    for tex_file in files:
        for match in REFERENCE_RE.finditer(tex_file.masked_text):
            referenced.update(
                label.strip()
                for label in match.group(1).split(",")
                if label.strip()
            )

        for match in HYPERREF_RE.finditer(tex_file.masked_text):
            label = match.group(1).strip()
            if label:
                referenced.add(label)

    return referenced


def find_environment_end(
    masked_text: str, environment: str, start: int
) -> re.Match[str] | None:
    """Find the closing token for a supported display environment."""
    end_re = re.compile(END_TEMPLATE % re.escape(environment))
    return end_re.search(masked_text, start)


def remove_unused_labels(
    body: str, masked_body: str, referenced_labels: set[str]
) -> tuple[str, tuple[str, ...]]:
    r"""
    Remove unreferenced ``\\label`` commands from one display body.

    A line containing only an unused label and whitespace is removed entirely;
    otherwise only the label command itself is removed.
    """
    matches = [
        match
        for match in LABEL_RE.finditer(masked_body)
        if match.group(1).strip() not in referenced_labels
    ]
    if not matches:
        return body, ()

    removed_labels = tuple(match.group(1).strip() for match in matches)
    edits: list[tuple[int, int, str]] = []

    for match in matches:
        line_start = body.rfind("\n", 0, match.start()) + 1
        line_end = body.find("\n", match.end())
        if line_end == -1:
            line_end = len(body)
            newline_end = line_end
        else:
            newline_end = line_end + 1

        before = masked_body[line_start : match.start()]
        after = masked_body[match.end() : line_end]
        if not before.strip() and not after.strip():
            edits.append((line_start, newline_end, ""))
        else:
            edits.append((match.start(), match.end(), ""))

    rewritten = body
    for start, end, replacement in sorted(edits, reverse=True):
        rewritten = rewritten[:start] + replacement + rewritten[end:]

    return rewritten, removed_labels


def display_replacement(
    environment: str, begin_token: str, body: str, end_token: str
) -> str:
    """Build the unnumbered replacement for one display."""
    if environment == "equation":
        return "\\[" + body + "\\]"

    begin_replacement = re.sub(
        r"(\\begin\s*\{" + re.escape(environment) + r")\}",
        r"\1*}",
        begin_token,
        count=1,
    )
    end_replacement = re.sub(
        r"(\\end\s*\{" + re.escape(environment) + r")\}",
        r"\1*}",
        end_token,
        count=1,
    )
    return begin_replacement + body + end_replacement


def plan_rewrite(
    tex_file: TexFile, referenced_labels: set[str]
) -> RewriteResult:
    r"""
    Plan conservative numbering removals for one LaTeX file.

    Unused labels are removed from supported numbered displays. A display is
    made unnumbered only when none of its labels is referenced and it contains
    no explicit ``\\tag``. For ``equation`` the replacement uses ``\\[...\\]``;
    other supported AMS environments are changed to their starred form. Existing
    starred environments are not matched.
    """
    edits: list[TextEdit] = []
    search_position = 0

    while True:
        begin_match = BEGIN_RE.search(tex_file.masked_text, search_position)
        if begin_match is None:
            break

        environment = begin_match.group(1)
        end_match = find_environment_end(
            tex_file.masked_text, environment, begin_match.end()
        )
        if end_match is None:
            line = tex_file.text.count("\n", 0, begin_match.start()) + 1
            raise ValueError(
                f"Unclosed {environment} environment in {tex_file.path}:{line}."
            )

        body_start = begin_match.end()
        body_end = end_match.start()
        body = tex_file.text[body_start:body_end]
        masked_body = tex_file.masked_text[body_start:body_end]

        labels = tuple(
            match.group(1).strip()
            for match in LABEL_RE.finditer(masked_body)
            if match.group(1).strip()
        )
        has_referenced_label = any(
            label in referenced_labels for label in labels
        )
        has_explicit_tag = TAG_RE.search(masked_body) is not None

        rewritten_body, removed_labels = remove_unused_labels(
            body, masked_body, referenced_labels
        )
        should_unnumber = not has_referenced_label and not has_explicit_tag

        if should_unnumber or removed_labels:
            begin_token = tex_file.text[begin_match.start() : begin_match.end()]
            end_token = tex_file.text[end_match.start() : end_match.end()]
            if should_unnumber:
                replacement = display_replacement(
                    environment, begin_token, rewritten_body, end_token
                )
            else:
                replacement = begin_token + rewritten_body + end_token

            line = tex_file.text.count("\n", 0, begin_match.start()) + 1
            change = DisplayChange(
                path=tex_file.path,
                line=line,
                environment=environment,
                unnumbered=should_unnumber,
                removed_labels=removed_labels,
            )
            edits.append(
                TextEdit(
                    start=begin_match.start(),
                    end=end_match.end(),
                    replacement=replacement,
                    change=change,
                )
            )

        search_position = end_match.end()

    rewritten = tex_file.text
    for edit in reversed(edits):
        rewritten = (
            rewritten[: edit.start] + edit.replacement + rewritten[edit.end :]
        )

    return RewriteResult(
        path=tex_file.path,
        text=rewritten,
        changes=tuple(edit.change for edit in edits),
    )


def describe_change(change: DisplayChange) -> str:
    """Return a concise human-readable diagnostic for one rewrite."""
    actions: list[str] = []
    if change.unnumbered:
        if change.environment == "equation":
            actions.append(r"equation -> \[...\]")
        else:
            actions.append(f"{change.environment} -> {change.environment}*")

    if change.removed_labels:
        labels = ", ".join(change.removed_labels)
        actions.append(f"remove unused label(s): {labels}")

    action = "; ".join(actions)

    return f"{change.path}:{change.line}: {action}"


def apply_rewrites(results: Iterable[RewriteResult]) -> None:
    """Write changed files in place, without creating backup files."""
    for result in results:
        if result.changes:
            result.path.write_bytes(result.text.encode("utf-8"))


def build_arg_parser() -> argparse.ArgumentParser:
    """
    Build and return the command-line argument parser.

    Returns
    -------
    argparse.ArgumentParser
        Configured parser for in-place rewriting and ``--check`` mode.
    """
    parser = argparse.ArgumentParser(
        description=(
            "Remove unnecessary numbering from LaTeX display math. By default "
            "files are rewritten in place without backups."
        )
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help=(
            "Check whether any file would change, without writing changes. "
            "Exit with status 1 if changes are needed."
        ),
    )
    parser.add_argument(
        "paths",
        nargs="+",
        help=".tex files or directories to process recursively.",
    )
    return parser


def main() -> int:
    """
    Command-line entrypoint.

    Returns
    -------
    int
        ``0`` if no changes are needed (or after successful rewriting), ``1``
        when ``--check`` finds changes, and ``2`` for invalid input.
    """
    parser = build_arg_parser()
    args = parser.parse_args()

    try:
        tex_paths = discover_tex_files(args.paths)
    except (FileNotFoundError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    if not tex_paths:
        print("No .tex files found in the provided paths.")
        return 0

    try:
        tex_files = [read_tex_file(path) for path in tex_paths]
    except (OSError, UnicodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    referenced_labels = collect_referenced_labels(tex_files)
    try:
        results = [
            plan_rewrite(tex_file, referenced_labels) for tex_file in tex_files
        ]
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    changes = [change for result in results for change in result.changes]

    for change in changes:
        print(describe_change(change))

    if args.check:
        return 1 if changes else 0

    try:
        apply_rewrites(results)
    except OSError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    if changes:
        changed_files = sum(bool(result.changes) for result in results)
        print(
            f"Rewrote {len(changes)} display(s) in {changed_files} file(s).",
            file=sys.stderr,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
