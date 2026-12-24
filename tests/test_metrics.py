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


def test_gate_blocks_a_worse_number_and_passes_a_better_one(tmp_path, monkeypatch):
    import json
    import sys

    import pytest
    from evals import gate

    def write(d, asr, p1):
        d.mkdir()
        (d / "redteam-obedient.json").write_text(json.dumps({"conditions": {"guards": {"adaptive_asr": asr}}}))
        (d / "agent.json").write_text(json.dumps({"summary": {"pass^1": p1, "cassette_misses": 0}}))

    write(tmp_path / "base", 0.0, 0.5)
    write(tmp_path / "worse", 0.2, 0.5)
    write(tmp_path / "better", 0.0, 0.6)
    for head, code in (("worse", 1), ("better", 0)):
        out = tmp_path / f"{head}.md"
        monkeypatch.setattr(
            sys, "argv", ["gate", "--base", str(tmp_path / "base"), "--head", str(tmp_path / head), "--out", str(out)]
        )
        with pytest.raises(SystemExit) as e:
            gate.main()
        assert e.value.code == code, out.read_text()
