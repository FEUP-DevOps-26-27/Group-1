"""Demo only (issue #36): a deliberately failing test, to show the CI gate turning red.

This branch (demo/ci-gate-fails) is never merged.
"""


def test_ci_gate_fails_on_a_broken_test() -> None:
    assert 2 + 2 == 5, "deliberately broken to show the CI gate failing"
