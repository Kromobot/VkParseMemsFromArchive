from vk_meme_collector.domain import CandidateKind
from vk_meme_collector.similarity import FingerprintItem, group_similar_fingerprints


def test_near_image_hashes_are_grouped_without_grouping_distant_image() -> None:
    items = [
        FingerprintItem("a", CandidateKind.IMAGE, "0000000000000000"),
        FingerprintItem("b", CandidateKind.IMAGE, "0000000000000001"),
        FingerprintItem("c", CandidateKind.IMAGE, "ffffffffffffffff"),
    ]

    assert group_similar_fingerprints(items) == [["a", "b"]]


def test_video_group_requires_similar_duration_and_frames() -> None:
    items = [
        FingerprintItem("a", CandidateKind.VIDEO, "30.0:0000000000000000:1111111111111111:2222222222222222"),
        FingerprintItem("b", CandidateKind.VIDEO, "30.8:0000000000000001:1111111111111110:2222222222222223"),
        FingerprintItem("c", CandidateKind.VIDEO, "50.0:0000000000000001:1111111111111110:2222222222222223"),
    ]

    assert group_similar_fingerprints(items) == [["a", "b"]]
