"""Tests for standalone case_id PolicyEnvironment and Trained-RTC evaluator wiring."""
import unittest

from unittest import mock

from integration.kitchen.vla.environment import ExpertPreparationFailed, PolicyEnvironment
from integration.kitchen.vla.eval_trained_rtc import CASE_SOURCES, SUITES, resolve_prompt_kwargs, resolve_source


class TestTrainedRTCEvalSupport(unittest.TestCase):
    def test_expert_preparation_failure_not_masked_by_close(self):
        with mock.patch.object(
            PolicyEnvironment,
            "_expert_preparation",
            side_effect=ExpertPreparationFailed("unpreparable seed"),
        ):
            with self.assertRaises(ExpertPreparationFailed):
                PolicyEnvironment("kitchen_expert_v3:R3:burger", render=False, initial_seed=200003)
    def test_standalone_case_id_settle_environment(self):
        env = PolicyEnvironment("kitchen_expert_v3:D08:apple:burger", render=False, initial_seed=200000)
        try:
            self.assertEqual(env.case_id, "kitchen_expert_v3:D08:apple:burger")
            self.assertEqual(env.scene_seed, 200000)
            self.assertEqual(env.preparation["mode"], "initial_settle")
            self.assertEqual(
                env.prompt,
                "Place the apple directly on the serving tray. Then, heat the hamburger and place it on the serving tray. Finally, deliver the serving tray to the user with both arms.",
            )
            obs = env.observation()
            self.assertEqual(len(obs["state"]), 16)
        finally:
            env.close()

    def test_standalone_case_id_expert_prepare_environment(self):
        env = PolicyEnvironment("kitchen_expert_v3:R3:burger", render=False, initial_seed=200000)
        try:
            self.assertEqual(env.case_id, "kitchen_expert_v3:R3:burger")
            self.assertEqual(env.preparation["mode"], "expert_prepare")
            self.assertEqual(env.prompt, "Open the microwave door.")
        finally:
            env.close()

    def test_suites_cover_all_16_cases(self):
        self.assertEqual(len(SUITES["all_16"][1]), 16)
        for cid in SUITES["all_16"][1]:
            self.assertIn(cid, CASE_SOURCES)
            self.assertEqual(resolve_source(cid, None), cid)

    def test_counterfactual_suite_covers_all_six_objects_and_prompt_modes(self):
        from integration.kitchen.tasks.catalog import known_cases
        from integration.kitchen.tasks.execution import preparation_is_initial_settle
        cases_by_id = {c["case_id"]: c for c in known_cases("kitchen_expert_v3")}
        cf_ids = SUITES["counterfactual_12"][1]
        self.assertEqual(len(cf_ids), 12)
        seen_objects = set()
        for cid in cf_ids:
            case = cases_by_id[cid]
            # Every counterfactual case must be settle-only so a fixed seed yields identical initial scenes.
            self.assertTrue(preparation_is_initial_settle(case), cid)
            if case.get("fruit"):
                seen_objects.add(case["fruit"])
            if case.get("meal"):
                seen_objects.add(case["meal"])
        self.assertEqual(seen_objects, {"apple", "pear", "banana", "tomato", "burger", "hotdog"})
        self.assertEqual(resolve_prompt_kwargs("kitchen_expert_v3:D01:apple", "canonical"), {})
        seq = resolve_prompt_kwargs("kitchen_expert_v3:D01:apple", "sequenced")
        self.assertTrue(seq["prompt"].startswith("First, "))
        stg = resolve_prompt_kwargs("kitchen_expert_v3:D01:apple", "staged")
        self.assertEqual(len(stg["stage_prompts"]), 2)


if __name__ == "__main__":
    unittest.main()
