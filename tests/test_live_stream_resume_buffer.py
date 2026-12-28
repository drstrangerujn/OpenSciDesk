"""The live resume buffer stays exact, and cheap, for long streams."""

from __future__ import annotations

import copy
import json
import random

import pytest

from openai4s.server import ws_frames
from openai4s.server.gateway import WSHub

FRAME = "root"
_PIECES = ("a", "epoch 1 loss=0.1\n", "\n", '"\\', "\x00\x1f\x7f", "é", "漢字", "😀", "\u2028")


class _ReferenceHub(WSHub):
    """The same hub, with both shortcuts replaced by the full computation."""

    def _extend_live_chunk(self, buf, index, previous, chunk):
        self._replace_live_event(
            buf,
            index,
            {
                **previous,
                "chunk": self._merge_resume_chunk(previous.get("chunk", ""), chunk),
            },
        )

    @staticmethod
    def _drop_oldest_live_events(*_args):
        return False


def _capped(base: type[WSHub], **caps: int) -> WSHub:
    return type("CappedHub", (base,), caps)()


def _state(hub: WSHub) -> dict:
    return copy.deepcopy(hub._live)


def _random_events(rng: random.Random, count: int):
    cells: list[str] = []
    yield {"type": "text_reset"}
    for number in range(count):
        roll = rng.random()
        chunk = "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 6)))
        cell = rng.choice(cells) if cells else "none"
        if roll < 0.30:
            yield {"type": "text_chunk", "block_type": "text", "chunk": chunk}
        elif roll < 0.72 and cells:
            for _ in range(rng.randint(1, 6)):
                stream = rng.choice(("stdout", "stdout", "stdout", "stderr"))
                yield {
                    "type": "notebook_cell_chunk",
                    "producing_cell_id": cell,
                    "stream": stream,
                    "chunk": chunk,
                }
                if rng.random() < 0.9:
                    yield {
                        "type": "text_chunk",
                        "block_type": "tool",
                        "producing_cell_id": cell,
                        "chunk": chunk,
                    }
        elif roll < 0.80:
            # Reused ids on purpose: a Cell id can be started twice.
            cell = f"cell-{rng.randint(0, 5)}"
            cells.append(cell)
            yield {
                "type": "notebook_cell_start",
                "producing_cell_id": cell,
                "source": chunk * rng.randint(1, 12),
            }
        elif roll < 0.87 and cells:
            cells = [item for item in cells if item != cell]
            yield {"type": "notebook_cell_finished", "producing_cell_id": cell}
        elif roll < 0.93:
            yield {
                "type": "notebook_cell_draft",
                "draft_id": f"draft-{rng.randint(0, 1)}",
                "source": chunk,
            }
        elif roll < 0.97:
            yield {"type": "step", "detail": {"note": chunk * rng.randint(1, 60)}}
        elif roll < 0.985:
            yield {"type": "frame_update", "status": rng.choice(("done", "processing"))}
        else:
            yield {"type": "text_reset"}


@pytest.mark.parametrize("seed", range(40))
def test_buffer_matches_the_full_computation_after_every_event(seed):
    rng = random.Random(seed)
    caps = {
        "_BUFFER_CAP": rng.choice((1, 2, 3, 8, 25, 4000)),
        "_BUFFER_BYTE_CAP": rng.choice((300, 900, 4000, 8 << 20)),
        "_MAX_MERGED_CHUNK_CHARS": rng.choice((12, 60, 1_000_000)),
        "_MAX_RESUME_FIELD_CHARS": rng.choice((12, 60, 1_000_000)),
    }
    actual, expected = _capped(WSHub, **caps), _capped(_ReferenceHub, **caps)
    for event in _random_events(rng, 250):
        actual.broadcast(FRAME, dict(event))
        expected.broadcast(FRAME, dict(event))
        assert _state(actual) == _state(expected), (caps, event)
        buffer = actual._live.get(FRAME)
        if buffer:
            assert buffer["event_bytes"] == sum(buffer["event_sizes"])


@pytest.mark.parametrize("character", ["x", "\n", "漢", "\x00"])
@pytest.mark.parametrize("cap", ["_BUFFER_BYTE_CAP", "_MAX_MERGED_CHUNK_CHARS"])
@pytest.mark.parametrize("echoed", [True, False])
def test_output_growing_through_a_cap_matches_the_full_computation(
    cap, character, echoed
):
    kinds = [("notebook_cell_chunk", {"stream": "stdout"})]
    if echoed:
        kinds.append(("text_chunk", {"block_type": "tool"}))
    hubs = [_capped(base, **{cap: 700}) for base in (WSHub, _ReferenceHub)]
    for hub in hubs:
        hub.broadcast(FRAME, {"type": "text_reset"})
    for number in range(300):
        # Mostly small writes, with an occasional one that jumps past the cap.
        chunk = character * (90 if number % 7 == 6 else 7)
        for kind, extra in kinds:
            for hub in hubs:
                hub.broadcast(
                    FRAME,
                    {
                        "type": kind,
                        "producing_cell_id": "c",
                        "chunk": chunk,
                        **extra,
                    },
                )
            assert _state(hubs[0]) == _state(hubs[1])


def test_payload_length_is_the_inverse_of_the_frame_size():
    lengths = [*range(0, 300), *range(65_400, 65_700), 10**6, 8 << 20]
    for length in lengths:
        size = length + ws_frames.frame_header_size(length)
        assert ws_frames.payload_len_for_frame_size(size) == length


def _encoded_chars(monkeypatch, hub: WSHub, events) -> int:
    """Characters of chunk text the hub JSON-encodes while recording events."""

    from openai4s.server import gateway

    total = 0
    real = json.dumps

    def counting(value, *args, **kwargs):
        nonlocal total
        encoded = real(value, *args, **kwargs)
        total += len(encoded)
        return encoded

    with monkeypatch.context() as patch:
        patch.setattr(gateway.json, "dumps", counting)
        for event in events:
            hub.broadcast(FRAME, event)
    return total


def test_printed_lines_are_not_reencoded_with_all_earlier_output(monkeypatch):
    def output(lines):
        yield {"type": "text_reset"}
        yield {"type": "notebook_cell_start", "producing_cell_id": "c"}
        for number in range(lines):
            line = f"epoch {number:06d} loss=0.123456\n"
            yield {
                "type": "notebook_cell_chunk",
                "producing_cell_id": "c",
                "stream": "stdout",
                "chunk": line,
            }
            yield {
                "type": "text_chunk",
                "block_type": "tool",
                "producing_cell_id": "c",
                "chunk": line,
            }

    small = _encoded_chars(monkeypatch, WSHub(), output(200))
    large = _encoded_chars(monkeypatch, WSHub(), output(1600))
    # Eight times the output is about eight times the work, not sixty-four.
    assert large < small * 10


def test_a_full_window_is_not_rebuilt_for_every_further_token(monkeypatch):
    hub = WSHub()
    hub.broadcast(FRAME, {"type": "text_reset"})
    hub.broadcast(FRAME, {"type": "notebook_cell_start", "producing_cell_id": "c"})
    token = {"type": "text_chunk", "block_type": "text", "chunk": "word "}
    for _ in range(hub._BUFFER_CAP):
        hub.broadcast(FRAME, dict(token))
    window = hub._live[FRAME]["events"]
    assert len(window) == hub._BUFFER_CAP
    for _ in range(50):
        hub.broadcast(FRAME, dict(token))
    # Trimmed in place: the same list, still anchored, still at the cap.
    assert hub._live[FRAME]["events"] is window
    assert len(window) == hub._BUFFER_CAP
    assert [event["type"] for event in window[:3]] == [
        "text_reset",
        "notebook_cell_start",
        "text_chunk",
    ]
    assert window[-1]["seq"] - window[2]["seq"] == len(window) - 3
