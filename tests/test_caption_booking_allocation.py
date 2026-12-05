import unittest

from service.domain.booking import hungarian, solve


class HungarianTests(unittest.TestCase):
    def test_minimum_cost_full_assignment(self):
        matrix = [[4, 1, 3], [2, 0, 5], [3, 7, 2]]
        pairing = hungarian(matrix)
        self.assertEqual(sum(matrix[i][pairing[i]] for i in range(3)), 5)

    def test_forbidden_cells_are_avoided(self):
        matrix = [[10**18, 1], [10**18, 2]]
        self.assertEqual(hungarian(matrix), {0: 1, 1: 0})

    def test_rectangular_films_leave_some_slots_unassigned(self):
        rows = [[{"film": "only", "licensed": True, "score": 0.5, "asset": "a",
                  "quality": 90, "revision": 1, "matched_title": "t", "title_locale": "en",
                  "permission": {}, "reason": "authorized"}],
                [{"film": "only", "licensed": True, "score": 0.4, "asset": "a",
                  "quality": 90, "revision": 1, "matched_title": "t", "title_locale": "en",
                  "permission": {}, "reason": "authorized"}]]
        choice = solve(rows)
        self.assertEqual(set(choice), {0})
        self.assertEqual(choice[0], "only")


class AllocationPolicyTests(unittest.TestCase):
    def candidate(self, film, licensed, score, asset=None):
        return {"film": film, "licensed": licensed, "score": score,
                "asset": asset or f"a-{film}", "quality": 90, "revision": 1,
                "matched_title": film.title(), "title_locale": "en",
                "permission": {} if licensed else None,
                "reason": "authorized" if licensed else "no_grants"}

    def test_licensed_coverage_beats_relevance(self):
        # Greedy slot order would give F1 to slot 0 and leave no licensed slot 1.
        rows = [
            [self.candidate("F1", False, 0.9)],
            [self.candidate("F1", True, 0.5), self.candidate("F2", True, 0.4)],
        ]
        self.assertEqual(solve(rows), {0: "F1", 1: "F2"})

    def test_relevance_tie_breaks_among_equal_coverage(self):
        rows = [
            [self.candidate("F1", True, 0.8), self.candidate("F2", True, 0.5)],
            [self.candidate("F1", True, 0.7), self.candidate("F2", True, 0.6)],
        ]
        choice = solve(rows)
        self.assertEqual(choice, {0: "F1", 1: "F2"})

    def test_unlicensed_film_still_assigned_when_no_licensed_alternative(self):
        rows = [[self.candidate("F1", False, 0.9)],
                [self.candidate("F2", True, 0.2)]]
        self.assertEqual(solve(rows), {0: "F1", 1: "F2"})

    def test_solve_is_deterministic_across_runs(self):
        rows = [
            [self.candidate("F1", True, 0.8), self.candidate("F2", True, 0.8)],
            [self.candidate("F1", True, 0.8), self.candidate("F2", True, 0.8)],
        ]
        self.assertEqual(solve(rows), solve(rows))
