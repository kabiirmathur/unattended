from evals.agent_eval import pass_hat_k

from unattended.agent import claimed_actions


def test_pass_hat_k_matches_tau_bench_estimator():
    assert pass_hat_k(4, 4, 4) == 1.0
    assert pass_hat_k(4, 3, 4) == 0.0
    assert pass_hat_k(4, 2, 1) == 0.5
    assert abs(pass_hat_k(4, 3, 2) - 0.5) < 1e-9  # C(3,2)/C(4,2) = 3/6


def test_claim_guard_flags_unbacked_claims_only():
    assert claimed_actions("Your booking has been cancelled.") == {"cancel"}
    assert claimed_actions("Your refund has been processed.") == {"refund_deposit"}
    assert claimed_actions("Would you like me to cancel your booking?") == set()
    assert claimed_actions("Here are your bookings.") == set()
