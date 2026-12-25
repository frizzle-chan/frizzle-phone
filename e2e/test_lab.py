"""When may a scenario be repeated?"""

import pytest

from audio import AudioError
from lab import Lab, steady


class FakeLab(Lab):
    """A lab without containers, on a machine that stalls as the test says."""

    def __init__(self, *stalls: float) -> None:
        self.stalls = list(stalls)
        self.lost = 0.0
        self.tries = 0

    def try_(self) -> None:
        self.tries += 1
        self.lost += self.stalls.pop(0)

    def stalled(self) -> float:
        return self.lost

    def close_phones(self) -> None:
        pass

    def wait_idle(self, timeout: float = 5) -> None:
        pass


@steady
def broken(lab: Lab) -> None:
    assert isinstance(lab, FakeLab)
    lab.try_()
    raise AudioError("a hole")


@steady
def fails_once(lab: Lab) -> None:
    assert isinstance(lab, FakeLab)
    lab.try_()
    if lab.tries == 1:
        raise AudioError("a hole")


def test_failure_on_a_machine_that_kept_time_counts() -> None:
    lab = FakeLab(0)
    with pytest.raises(AudioError):
        broken(lab)
    assert lab.tries == 1


def test_failure_during_a_stall_is_tried_again() -> None:
    lab = FakeLab(0.1, 0)
    with pytest.warns(UserWarning, match="stalled for 100 ms; repeated: a hole"):
        fails_once(lab)
    assert lab.tries == 2


@pytest.mark.filterwarnings("ignore:machine stalled")
def test_broken_app_fails_even_if_the_machine_always_stalls() -> None:
    lab = FakeLab(0.1, 0.1, 0.1)
    with pytest.raises(AudioError):
        broken(lab)
    assert lab.tries == 3


def test_other_failures_count_at_once() -> None:
    lab = FakeLab(0.1)

    @steady
    def wrong_answer(lab: FakeLab) -> None:
        lab.try_()
        raise AssertionError("got 503")

    with pytest.raises(AssertionError, match="503"):
        wrong_answer(lab)
    assert lab.tries == 1
