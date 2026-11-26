"""Conservative grouping of likely visual duplicates for manual review."""

from __future__ import annotations

from dataclasses import dataclass

from .domain import CandidateKind


@dataclass(frozen=True, slots=True)
class FingerprintItem:
    candidate_id: str
    kind: CandidateKind
    fingerprint: str


def _hash_distance(first: str, second: str) -> int:
    return (int(first, 16) ^ int(second, 16)).bit_count()


def _similar(first: FingerprintItem, second: FingerprintItem) -> bool:
    image_kinds = {CandidateKind.IMAGE, CandidateKind.ANIMATION}
    if first.kind in image_kinds and second.kind in image_kinds:
        try:
            return _hash_distance(first.fingerprint, second.fingerprint) <= 6
        except ValueError:
            return False
    if first.kind is CandidateKind.VIDEO and second.kind is CandidateKind.VIDEO:
        try:
            first_parts = first.fingerprint.split(":")
            second_parts = second.fingerprint.split(":")
            if len(first_parts) != 4 or len(second_parts) != 4:
                return False
            if abs(float(first_parts[0]) - float(second_parts[0])) > 2.0:
                return False
            close_frames = sum(
                _hash_distance(left, right) <= 8
                for left, right in zip(first_parts[1:], second_parts[1:], strict=True)
            )
            return close_frames >= 2
        except ValueError:
            return False
    return False


def group_similar_fingerprints(items: list[FingerprintItem]) -> list[list[str]]:
    parents = list(range(len(items)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parents[right_root] = left_root

    for left in range(len(items)):
        for right in range(left + 1, len(items)):
            if _similar(items[left], items[right]):
                union(left, right)
    grouped: dict[int, list[str]] = {}
    for index, item in enumerate(items):
        grouped.setdefault(find(index), []).append(item.candidate_id)
    result = [sorted(group) for group in grouped.values() if len(group) > 1]
    return sorted(result, key=lambda group: group[0])
