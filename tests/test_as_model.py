import math

from src.as_model import fill_intensity, optimal_total_spread, reservation_price


def test_reservation_price_decreases_with_long_inventory():
    assert reservation_price(s=100.0, q=3, gamma=0.1, sigma=2.0, t_remaining=1.0) == 98.8


def test_optimal_spread_matches_closed_form():
    value = optimal_total_spread(gamma=0.1, sigma=2.0, k=1.5, t_remaining=1.0)
    expected = 0.1 * 4.0 + 20.0 * math.log(1.0 + 0.1 / 1.5)
    assert value == expected


def test_fill_intensity_decays_with_distance():
    near = fill_intensity(delta=0.1, A=140.0, k=1.5)
    far = fill_intensity(delta=1.0, A=140.0, k=1.5)
    assert near > far > 0
