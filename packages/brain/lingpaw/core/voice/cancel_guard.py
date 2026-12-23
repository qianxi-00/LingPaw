"""Speech may stop a task, but can never authorize one."""

import math
import re
from typing import Literal

_STOP = re.compile(r"停一下|别点了|停下来|取消任务|别动了|停止操作|\b(?:stop now|cancel task)\b")
_NEGATED = re.compile(
    r"先别停|不用取消|不是让你停|别取消|不要停|别停|不要取消|不用停|"
    r"\b(?:don't|do not) (?:stop|cancel)\b"
)


class VoiceCancelGuard:
    @staticmethod
    def should_cancel(text: str, speech_duration_ms: float) -> bool:
        if not math.isfinite(speech_duration_ms) or speech_duration_ms < 250.0:
            return False
        normalized = " ".join(text.casefold().replace("’", "'").split())
        return not _NEGATED.search(normalized) and bool(_STOP.search(normalized))

    @staticmethod
    def is_voice_confirmation_allowed() -> Literal[False]:
        return False
