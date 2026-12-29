"""What it takes for ruamel to add to a YAML file and leave the rest as it was."""

from __future__ import annotations

import copy
import re
from collections import Counter
from collections.abc import Iterator, MutableMapping, MutableSequence
from contextlib import contextmanager
from typing import Any

from ruamel.yaml.comments import Comment, CommentedMap, CommentedSeq, Format, Tag
from ruamel.yaml.constructor import RoundTripConstructor
from ruamel.yaml.emitter import RoundTripEmitter
from ruamel.yaml.error import CommentMark
from ruamel.yaml.mergevalue import merge_attrib
from ruamel.yaml.nodes import SequenceNode
from ruamel.yaml.representer import RoundTripRepresenter
from ruamel.yaml.tokens import CommentToken

# The keys, and the indexes in a list, that lead to something in a document.
Place = tuple[str, ...]

NULL = (False, "None", None)  # What `contents` has for it.


class Constructor(RoundTripConstructor):
    """ruamel's, but it keeps the comments in a list with a tag, and above a `<<`."""

    def construct_unknown(self, node: Any) -> Iterator[Any]:
        if not isinstance(node, SequenceNode):
            yield from super().construct_unknown(node)
            return
        for block in self.construct_yaml_seq(node):
            block.yaml_set_ctag(node.ctag)
            yield block

    def flatten_mapping(self, node: Any) -> Any:
        key = _merge_key(node)
        merge = super().flatten_mapping(node)
        merge.comment = key and key.comment
        return merge


Constructor.add_constructor(None, Constructor.construct_unknown)


class Representer(RoundTripRepresenter):
    """ruamel's, but it has the comments above a `<<` written that were kept."""

    def represent_mapping(self, tag: Any, mapping: Any, flow_style: Any = None) -> Any:
        node = super().represent_mapping(tag, mapping, flow_style)
        if key := _merge_key(node):
            key.comment = getattr(mapping, merge_attrib).comment
        return node


class Emitter(RoundTripEmitter):
    """ruamel's, but it can do with a comment that has nothing left in it."""

    def write_comment(self, comment: Any, pre: bool = False) -> None:
        if comment.value:
            super().write_comment(comment, pre)


def _merge_key(node: Any) -> Any:
    """The `<<` in what is to become a mapping, or is to be written as one."""
    keys = (key for key, _ in node.value)
    return next((key for key in keys if key.tag == "tag:yaml.org,2002:merge"), None)


def keep_start(document: CommentedMap, text: str) -> None:
    """Have what is above the content written, too: a `---`, and comments above that.

    ruamel has the comments below it, unless there is no content at all.
    """
    comments = r"(?:[ \t]*(?:#.*)?\n)*"
    marker = r"---[ \t]*(?:#.*)?\n"
    text = text if text.endswith("\n") else text + "\n"
    start = re.fullmatch(f"{comments}(?:{marker}{comments})?", text)
    if start := start or re.match(comments + marker, text):
        _, below = document.ca.comment or (None, None)
        above = CommentToken(start.group(), CommentMark(0))
        document.ca.comment = [None, [above, *(below or ())]]


def contents(
    node: Any, place: Place = (), within: tuple[Any, ...] = ()
) -> Iterator[tuple[Place, tuple[Any, ...]]]:
    """What is at each place in a document, to compare it with another."""
    if any(node is outer for outer in within):
        return  # An anchor that is used inside itself.
    tag = getattr(getattr(node, "tag", None), "value", None)
    if isinstance(node, (MutableMapping, MutableSequence)):
        yield place, (isinstance(node, MutableMapping), tag)
        for key, child in _children(node):
            yield from contents(child, (*place, str(key)), (*within, node))
    else:
        yield place, (isinstance(node, str), str(node), tag)


def blocks(node: Any, seen: set[int] | None = None) -> Iterator[Any]:
    """Each mapping and sequence once, in the order in which they are written."""
    seen = set() if seen is None else seen
    if _is_block(node) and id(node) not in seen:
        seen.add(id(node))
        yield node
        for _, child in _children(node):
            yield from blocks(child, seen)


def places(block: Any, seen: set[int] | None = None) -> Iterator[tuple[Any, ...]]:
    """All that is in a block, however deep, in the order in which it is written.

    Each comes with the block that it is in, and its key there. What is there more
    than once is written in full at the first of its places, the others are aliases.
    What a mapping merges is at its `<<`.
    """
    seen = set() if seen is None else seen
    seen.add(id(block))
    children = [(block, key, child) for key, child in _children(block)]
    if merge := getattr(block, merge_attrib, None):
        merged = [(block, "<<", each) for each in merge]
        children[merge.merge_pos : merge.merge_pos] = merged
    for place in children:
        yield place
        _, key, child = place
        if key != "<<" and _is_block(child) and id(child) not in seen:
            yield from places(child, seen)


def _is_block(node: Any) -> bool:
    return isinstance(node, (CommentedMap, CommentedSeq))


def _children(block: Any) -> list[tuple[Any, Any]]:
    if isinstance(block, MutableMapping):
        return list(block.items())
    return list(enumerate(block))


def keep_anchors(document: CommentedMap) -> None:
    """Have the anchors written that nothing uses, too."""
    merged = (child for _, key, child in places(document) if key == "<<")
    for block in (*blocks(document), *merged):
        if _has_anchor(block):
            block.anchor.always_dump = True


def forget_writing(document: CommentedMap) -> None:
    """Have all comments written, however often the document has been already.

    ruamel marks them as written, and forgets to take that back for those between a
    key and its value. It then leaves them out, and with them the end of that line.
    """
    for block in blocks(document):
        for comments in block.ca.items.values():
            for part in comments or ():
                for comment in part if isinstance(part, list) else ():
                    # The one on the line of a `|` or `>` is a plain string.
                    if isinstance(comment, CommentToken):
                        comment.reset()


def indentation(document: CommentedMap) -> dict[str, int]:
    """How a file is indented, going by most of it; it is written all in one style.

    ruamel leaves comments in the column where they were. In another style, those
    below a `|` or `>` text can become part of it.
    """
    mappings: Counter[int] = Counter()
    sequences: Counter[tuple[int, int]] = Counter()
    for block in blocks(document):
        if not isinstance(block, CommentedMap):
            continue
        for key, (line, outer, start_line, start) in (block.lc.data or {}).items():
            child = block.get(key)
            aliased = start_line < line  # It starts at its anchor, further up.
            if aliased or not _is_nested(child) or not child.lc.data:
                continue
            # An alias has the line and the column of its anchor, too.
            inside = [at[1] for at in child.lc.data.values() if at[0] >= start_line]
            if not inside:
                continue
            inner = inside[0]
            if isinstance(child, CommentedMap):
                if inner > outer:
                    mappings[inner - outer] += len(child)
            # Its start is the first dash, unless it has an anchor or a tag, on the
            # line above. `inner` is right after the dash if the first item is empty.
            elif start_line > line and outer <= start < inner - 1:
                sequences[inner - outer, start - outer] += len(child)
    mapping = mappings.most_common(1)[0][0] if mappings else 2
    sequence, offset = (
        sequences.most_common(1)[0][0] if sequences else (mapping + 2, mapping)
    )
    return {"mapping": mapping, "sequence": sequence, "offset": offset}


def _is_nested(node: Any) -> bool:
    """Is it a mapping or a sequence on lines of its own?"""
    return _is_block(node) and len(node) > 0 and not node.fa.flow_style()


@contextmanager
def adding_to(document: CommentedMap, parent: Any, key: Any) -> Iterator[None]:
    """Leave the comments below what is at `key` right above what they are about.

    To ruamel they belong to the last thing in there, so that what is added after it
    would come below them. Those that start further in than the key do stay with it.
    """
    below = _cut_below(document, parent, key)
    yield
    if below:
        comment, _ = _comment_after(document, *_end(document, parent, key))
        comment.value += below


def own_block(document: CommentedMap, parent: CommentedMap, key: str) -> Any:
    """What is at `key`, which becomes a copy if an anchor or a merge shares it."""
    shared = parent[key]
    if sum(child is shared for _, _, child in places(document)) > 1:
        elsewhere = _is_elsewhere(document, parent, key)
        parent[key] = _copy(shared)
        if key in parent.ca.items:
            # Comments between the key and the block are the original's own, too.
            parent.ca.items[key] = copy.deepcopy(parent.ca.items[key])
        _cut_below(document, parent, key)
        # One of the two is in a new place now. The other has the comments as well.
        moved = parent[key] if elsewhere else shared
        if _place(document, moved)[0].fa.flow_style():
            _drop_comments(document, moved)
    return parent[key]


def _drop_comments(document: CommentedMap, block: Any) -> None:
    """Take them away from what has come into `{...}`, where they break the line."""
    for parent, key, child in places(document):
        if child is block and key in parent.ca.items:
            # Those of the key itself come first.
            start = 2 if isinstance(parent, CommentedMap) else 0
            parent.ca.items[key][start:] = [None] * (4 - start)
    # What has an anchor in there is written in the place where it was.
    anchored = {id(child) for _, _, child in places(block) if _has_anchor(child)}
    for each in blocks(block, anchored):
        setattr(each, Comment.attrib, Comment())
        if merge := getattr(each, merge_attrib, None):
            merge.comment = None


def _copy(block: Any) -> Any:
    """A copy without the anchor. What has one in there is still the same, though."""
    own = type(block)()
    if isinstance(block, CommentedMap):
        items = list(block.non_merged_items())
        for key, child in items:
            own[key] = _copy_inside(child)
        if merge := getattr(block, merge_attrib, None):
            merge = copy.copy(merge)
            merge.value = [_copy_inside(each) for each in merge]
            merge.sequence = _copy_inside(merge.sequence)
            own.add_yaml_merge(merge)
    else:
        items = list(enumerate(block))
        own.extend(_copy_inside(child) for _, child in items)
    for name in (Comment.attrib, Format.attrib, Tag.attrib):
        if hasattr(block, name):
            setattr(own, name, copy.deepcopy(getattr(block, name)))
    for key, child in items:
        if _has_anchor(child) and key in block.ca.items:
            # To ruamel these belong to it, and are the same wherever it is used.
            own.ca.items[key] = block.ca.items[key]
    return own


def _copy_inside(node: Any) -> Any:
    if _has_anchor(node):
        return node
    if _is_block(node):
        return _copy(node)
    return copy.deepcopy(node)


def _cut_below(document: CommentedMap, parent: Any, key: Any) -> str:
    """Take away the lines below what is at `key` that are about what comes next."""
    end = _end(document, parent, key)
    if end is None or not _is_commented(*end):
        return ""
    comment, first = _comment_after(document, *end)
    lines = comment.value.splitlines(keepends=True)
    column = _column(parent, key)
    start = first
    while start < len(lines) and (
        not lines[start].strip()
        or len(lines[start]) - len(lines[start].lstrip()) > column
    ):
        start += 1
    while start > first and not lines[start - 1].strip():
        start -= 1
    comment.value = "".join(lines[:start])
    return "".join(lines[start:])


def _end(document: CommentedMap, parent: Any, key: Any) -> tuple[Any, Any] | None:
    """The innermost block at the end of what is at `key`, and the last key in it.

    None if a mapping ends in an alias or a merge: what is below those is above what
    comes next to ruamel already.
    """
    while not _is_elsewhere(document, parent, key):
        child = parent[key]
        if not _is_nested(child):
            return parent, key
        parent, key = child, len(child) - 1
        if isinstance(child, CommentedMap):
            own = [name for name, _ in child.non_merged_items()]
            merge = getattr(child, merge_attrib, None)
            if merge and merge.merge_pos >= len(own):
                return None
            key = own[-1]
    return (parent, key) if isinstance(parent, CommentedSeq) else None


def _is_elsewhere(document: CommentedMap, parent: Any, key: Any) -> bool:
    """Is there only an alias at `key`, or did a merge bring it?"""
    node = parent[key]
    if not (_is_block(node) or _has_anchor(node)):
        return False
    first_parent, first_key, _ = _place(document, node)
    return first_parent is not parent or first_key != key


def _place(document: CommentedMap, node: Any) -> tuple[Any, ...]:
    """Where something is written in full, as `places` has it."""
    return next(place for place in places(document) if place[2] is node)


def _has_anchor(node: Any) -> bool:
    return getattr(getattr(node, "anchor", None), "value", None) is not None


def _column(parent: CommentedMap, key: Any) -> int:
    """The column of a key, or where its block starts if a merge brought it."""
    positions = parent.lc.data or {}
    return positions[key][1] if key in positions else parent.lc.col or 0


def _is_commented(block: Any, key: Any) -> bool:
    """Does a comment come after what is at `key`?"""
    comments = block.ca.items.get(key) or [None] * 4
    if isinstance(block, CommentedMap):
        return comments[2] is not None
    return comments[0] is not None or bool(block.ca.end)


def _comment_after(document: CommentedMap, block: Any, key: Any) -> tuple[Any, int]:
    """The comment after what is at `key`, and its first line that is below that."""
    index = 2 if isinstance(block, CommentedMap) else 0
    if index == 0 and (block.ca.end or _is_elsewhere(document, block, key)):
        # Below an alias, and a dash with nothing after it, each line has its own.
        lines = (" " * each.start_mark.column + each.value for each in block.ca.end)
        block.ca.end[:] = [CommentToken("".join(lines), CommentMark(0))]
        return block.ca.end[0], 0
    is_text = getattr(block[key], "style", None) in ("|", ">")
    comments = block.ca.items.setdefault(key, [None, None, None, None])
    if comments[index] is None:
        comments[index] = CommentToken("" if is_text else "\n", CommentMark(0))
    comment = comments[index]
    if is_text:
        comment.value = " " * comment.start_mark.column + comment.value
        comment.start_mark = CommentMark(0)
    return comment, 0 if is_text else 1
