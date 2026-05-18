"""
Phase detection for PPK2 power profiles.

Segments a current trace into phases (BOOT, RADIO_TX, RADIO_RX, IDLE, SLEEP)
based on threshold crossings with hysteresis.
"""

from dataclasses import dataclass

SAMPLE_RATE = 100_000  # PPK2 samples at 100 kHz
DOWNSAMPLE_FACTOR = 100  # 100kHz -> 1kHz for phase detection


@dataclass
class Phase:
    name: str
    start_idx: int  # index in downsampled signal
    end_idx: int
    avg_uA: float
    min_uA: float
    max_uA: float

    @property
    def duration_s(self) -> float:
        return (self.end_idx - self.start_idx) / (SAMPLE_RATE / DOWNSAMPLE_FACTOR)

    def format(self) -> str:
        avg = self.avg_uA
        if avg >= 1000:
            return f"{self.name:12s} — {self.duration_s:.2f}s  @ {avg / 1000:.2f}mA avg"
        return f"{self.name:12s} — {self.duration_s:.2f}s  @ {avg:.0f}uA avg"


@dataclass
class Thresholds:
    burst_uA: float = 10_000.0  # 10 mA — above this is radio TX
    active_uA: float = 2_000.0  # 2 mA — above this is active
    sleep_uA: float = 1_000.0  # 1 mA — below this is sleep
    sleep_stable_ms: float = 500.0  # sleep must be stable this long
    hysteresis_pct: float = 10.0  # prevents oscillation at boundaries


def downsample(samples_uA: list[float], factor: int = DOWNSAMPLE_FACTOR) -> list[float]:
    """Average-downsample from 100kHz to 1kHz."""
    result = []
    for i in range(0, len(samples_uA) - factor + 1, factor):
        chunk = samples_uA[i:i + factor]
        result.append(sum(chunk) / len(chunk))
    return result


def _classify_segment(level: int, idx: int, prev_phase_name: str | None) -> str:
    # Levels: 0=sleep, 1=idle, 2=active, 3=burst
    if idx == 0:
        return "BOOT"
    if level == 3:
        return "RADIO_TX"
    if level == 2:
        if prev_phase_name == "RADIO_TX":
            return "RADIO_RX"
        return "IDLE"
    if level == 1:
        return "IDLE"
    return "SLEEP"


def detect_phases(
    samples_uA: list[float],
    thresholds: Thresholds | None = None,
) -> list[Phase]:
    """
    Segment a current trace into phases.

    Takes raw 100kHz samples in microamps, downsamples to 1kHz,
    then classifies contiguous regions by threshold crossings.
    """
    if not samples_uA:
        return []

    th = thresholds or Thresholds()
    ds = downsample(samples_uA)
    if not ds:
        return []

    # Hysteresis offsets: use higher threshold to enter, lower to exit
    hyst_factor = th.hysteresis_pct / 100.0
    burst_enter = th.burst_uA
    burst_exit = th.burst_uA * (1 - hyst_factor)
    active_enter = th.active_uA
    active_exit = th.active_uA * (1 - hyst_factor)
    sleep_enter = th.sleep_uA
    sleep_exit = th.sleep_uA * (1 + hyst_factor)

    # Determine current level for each downsampled point
    # Levels: 0=sleep, 1=idle, 2=active, 3=burst
    levels = []
    current_level = 0
    for val in ds:
        if current_level == 0:  # in sleep
            if val > burst_enter:
                current_level = 3
            elif val > active_enter:
                current_level = 2
            elif val > sleep_exit:
                current_level = 1
        elif current_level == 1:  # in idle (between sleep and active)
            if val > burst_enter:
                current_level = 3
            elif val > active_enter:
                current_level = 2
            elif val < sleep_enter:
                current_level = 0
        elif current_level == 2:  # in active
            if val > burst_enter:
                current_level = 3
            elif val < sleep_enter:
                current_level = 0
            elif val < active_exit:
                current_level = 1
        else:  # current_level == 3, in burst
            if val < sleep_enter:
                current_level = 0
            elif val < active_exit:
                current_level = 1
            elif val < burst_exit:
                current_level = 2
        levels.append(current_level)

    # Segment into contiguous regions of the same level
    segments = []  # (start_idx, end_idx, level)
    seg_start = 0
    for i in range(1, len(levels)):
        if levels[i] != levels[seg_start]:
            segments.append((seg_start, i, levels[seg_start]))
            seg_start = i
    segments.append((seg_start, len(levels), levels[seg_start]))

    # Classify each segment
    phases = []
    prev_name = None
    for seg_idx, (start, end, level) in enumerate(segments):
        seg_data = ds[start:end]
        avg = sum(seg_data) / len(seg_data)
        name = _classify_segment(level, seg_idx, prev_name)
        phases.append(Phase(
            name=name,
            start_idx=start,
            end_idx=end,
            avg_uA=avg,
            min_uA=min(seg_data),
            max_uA=max(seg_data),
        ))
        prev_name = name

    return phases


def check_sleep_stable(
    samples_uA: list[float],
    thresholds: Thresholds | None = None,
) -> bool:
    """
    Check if the tail of the sample buffer shows stable sleep.
    Used during capture to decide when to stop.
    """
    th = thresholds or Thresholds()
    stable_samples = int(th.sleep_stable_ms / 1000.0 * SAMPLE_RATE)
    if len(samples_uA) < stable_samples:
        return False

    tail = samples_uA[-stable_samples:]
    avg = sum(tail) / len(tail)
    if avg > th.sleep_uA:
        return False

    # Check coefficient of variation < 10%
    if avg == 0:
        return True
    variance = sum((x - avg) ** 2 for x in tail) / len(tail)
    cv = (variance ** 0.5) / avg
    return cv < 0.10
