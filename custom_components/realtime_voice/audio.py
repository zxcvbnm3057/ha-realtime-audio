"""Streaming conversion of little-endian mono PCM16."""

from array import array
import sys


class Resampler:
    """Average source samples over each output sample's time interval."""

    def __init__(self, source_rate: int, target_rate: int) -> None:
        self.source_rate = source_rate
        self.target_rate = target_rate
        self.remaining = source_rate
        self.total = 0

    def convert(self, data: bytes) -> bytes:
        if self.source_rate == self.target_rate:
            return data
        samples = array("h")
        samples.frombytes(data)
        if sys.byteorder == "big":
            samples.byteswap()
        output = array("h")
        for sample in samples:
            width = self.target_rate
            while width >= self.remaining:
                self.total += sample * self.remaining
                output.append(self.total // self.source_rate)
                width -= self.remaining
                self.remaining = self.source_rate
                self.total = 0
            self.total += sample * width
            self.remaining -= width
        if sys.byteorder == "big":
            output.byteswap()
        return output.tobytes()
