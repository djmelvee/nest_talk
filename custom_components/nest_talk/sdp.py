"""SDP helpers for the differences between browsers and Google's cameras."""

import re

_EMPTY_FOUNDATION = re.compile(r"^a=candidate:[ \t]+", re.MULTILINE)


def fix_answer(sdp: str) -> str:
    """Give every candidate a foundation.

    Google leaves it out ("a=candidate: 1 udp ..."), and browsers then ignore
    or reject the candidate.
    """
    count = 0

    def number(_: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f"a=candidate:{count} "

    return _EMPTY_FOUNDATION.sub(number, sdp)


def wants_to_talk(offer: str) -> bool:
    """Return if the browser offers to send audio.

    Home Assistant only offers this once the user turned on the microphone.
    """
    in_audio = False
    for line in offer.splitlines():
        if line.startswith("m="):
            in_audio = line.startswith("m=audio")
        elif in_audio and line in ("a=sendrecv", "a=sendonly"):
            return True
    return False


def add_candidates(offer: str, candidates: list[tuple[int, str]]) -> str:
    """Add ICE candidates, given as (media index, candidate), to an offer."""
    head, *media = re.split(r"(?=^m=)", offer, flags=re.MULTILINE)
    for index, candidate in candidates:
        if 0 <= index < len(media) and candidate:
            media[index] = f"{media[index].rstrip()}\r\na={candidate}\r\n"
    return head + "".join(media)
