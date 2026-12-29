import unittest

from orchestra.budget import Budget, BudgetExceeded


class BudgetTests(unittest.TestCase):
    def test_token_budget_stops_the_run(self):
        budget = Budget(token_limit=100, wallclock_limit_s=60, unit_limit=10)
        budget.charge_tokens(60, 30)
        with self.assertRaises(BudgetExceeded):
            budget.charge_tokens(10, 10)

    def test_unit_budget_stops_the_run(self):
        budget = Budget(token_limit=1000, wallclock_limit_s=60, unit_limit=2)
        budget.reserve_unit()
        budget.reserve_unit()
        with self.assertRaises(BudgetExceeded):
            budget.reserve_unit()

    def test_wallclock_budget_stops_the_run(self):
        budget = Budget(token_limit=1000, wallclock_limit_s=10, unit_limit=10)
        budget.started_at -= 11
        with self.assertRaises(BudgetExceeded):
            budget.check_wallclock()

    def test_snapshot_is_serialisable(self):
        budget = Budget(token_limit=1000, wallclock_limit_s=60, unit_limit=3)
        budget.charge_tokens(10, 5)
        snapshot = budget.snapshot()
        self.assertEqual(snapshot["tokens"], 15)
        self.assertIn("elapsed_s", snapshot)


if __name__ == "__main__":
    unittest.main()
