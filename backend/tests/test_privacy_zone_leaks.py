"""The shifted privacy zone must not let an observer of masked tracks work out the home position.

An observer who sees where tracks are cut (third-party routing/elevation services, screenshots,
shared GPX files) can fit the zone's centre and radius for each activity. These tests check the
two ways that used to narrow the home position down from what the secret shift allows.
"""

from __future__ import annotations

from app.services.geo import haversine_m, resolve_privacy_zone

HOME = (60.0, 10.0)
BASE_RADIUS_M = 300.0
SALTS = [f"fixed-test-salt-{n}" for n in range(8)]


def test_smallest_radius_over_many_activities_does_not_reveal_the_shift():
    shifts: list[float] = []
    floors: list[float] = []
    for salt in SALTS:
        zones = [
            resolve_privacy_zone([HOME], BASE_RADIUS_M, seed_id=f"activity:{n}", salt=salt)
            for n in range(400)
        ]
        (centre,), _ = zones[0]
        shifts.append(haversine_m(HOME[0], HOME[1], centre[0], centre[1]))
        floors.append(min(radius for _, radius in zones))

    # The salts give clearly different secret shifts ...
    assert max(shifts) - min(shifts) > 20.0
    # ... but the smallest radius an observer can collect is the same for all of them,
    # so "smallest radius minus base radius" no longer measures the shift.
    assert max(floors) - min(floors) < 2.0
    # Home stays covered by at least the base radius.
    assert min(floors) >= BASE_RADIUS_M + max(shifts)


def test_changing_the_radius_does_not_let_home_be_solved_from_the_two_centres():
    r1, r2 = 300.0, 450.0
    for salt in SALTS:
        (c1,), _ = resolve_privacy_zone([HOME], r1, seed_id="activity:1", salt=salt)
        (c2,), _ = resolve_privacy_zone([HOME], r2, seed_id="activity:1", salt=salt)
        # If the shift kept its direction and scaled with the radius, home, c1 and c2 would lie
        # on one line and home = c1 - (c2 - c1) * r1 / (r2 - r1).
        k = r1 / (r2 - r1)
        guess = (c1[0] - (c2[0] - c1[0]) * k, c1[1] - (c2[1] - c1[1]) * k)
        assert haversine_m(HOME[0], HOME[1], guess[0], guess[1]) > 25.0, salt
