"""Training labels must use action rows and preserve the real semantic chain."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
from integration.kitchen.tasks.catalog import cases,chain,ATOMIC,HEAT
from integration.kitchen.tasks.language import (
    coarse_instruction,
    coarse_instruction_variants,
    instruction,
    instruction_variants,
    sequenced_coarse_instruction,
)
from integration.kitchen.data.annotations import build_annotations,validate_sidecar,digest


class LanguageAnnotationsTests(unittest.TestCase):
    def fixture(self):
        case=next(c for c in cases() if c['case_id']=='kitchen_expert_v3:D09:banana:hotdog')
        return {'schema':'kitchen_state_actions_v3','task':case,'start_tick':100,'end_tick':1120,
            'segments':[{'skill':s,'start_tick':a,'end_tick':b} for s,a,b in [
                ('L2',100,300),('R1',340,500),('R4',500,620),('R2',620,800),('B1',820,1100)]],
            'language_stages':[{'skill':s,'start_tick':a} for s,a in [('L2',100),(HEAT,320),('B1',820)]],
            'actions/tick':np.arange(100,1120,20)}

    def build(self,data):
        with patch('integration.kitchen.data.annotations.read_compact',return_value=data),\
             patch('integration.kitchen.data.annotations.digest',return_value='trajectory-hash'):
            return build_annotations('trajectory.h5')

    def test_all_100_cases_have_resolved_english_and_shared_atomic_prompts(self):
        for case in cases():
            coarse=coarse_instruction(case)
            self.assertNotIn('{',coarse)
            self.assertTrue(coarse.endswith('.'))
            if case['task'] in ATOMIC:self.assertEqual(coarse,instruction(case['task'],case))
            for skill in chain(case):
                text=instruction(skill,case)
                if skill in ATOMIC:
                    atomic=next(a for a in cases('atomic') if a['task']==skill and
                        (not a['fruit'] or a['fruit']==case['fruit']) and
                        (not a['meal'] or a['meal']==case['meal']))
                    self.assertEqual(text,instruction(skill,atomic))

    def test_heating_is_one_fine_stage_with_full_coverage(self):
        result=self.build(self.fixture())
        self.assertEqual(result['targets'],{'fruit':'banana','food':'hotdog'})
        self.assertEqual(result['num_steps'],51)
        self.assertEqual([(s['skill'],s['start_step'],s['end_step']) for s in result['fine_segments']],
                         [('L2',0,11),(HEAT,11,36),('B1',36,51)])
        self.assertEqual(result['fine_segments'][1]['instruction'],'Heat the hot dog and place it on the serving tray.')
        # Atomic timeline splits HEAT into exact primitive skills R1 -> R4 -> R2 and tiles [0, 51).
        self.assertEqual([(s['skill'],s['parent_skill'],s['start_step'],s['end_step']) for s in result['atomic_segments']],
                         [('L2','L2',0,11),('R1',HEAT,11,20),('R4',HEAT,20,26),('R2',HEAT,26,36),('B1','B1',36,51)])
        self.assertEqual(result['atomic_segments'][2]['instruction'],
                         'Heat the hot dog in the microwave, wait until it is ready, and open the door.')
        self.assertTrue(result['sequenced_coarse_instruction'].startswith('First, wash the banana'))
        self.assertIn('Current step: Heat the hot dog in the microwave',
                      result['atomic_segments'][2]['hierarchical_instruction'])
        self.assertEqual(result['atomic_segments'][-1]['remaining_instruction'],
                         'Deliver the serving tray to the user with both arms.')

    def test_controlled_paraphrases_and_prefix_disambiguation_across_catalog(self):
        for case in cases():
            seq = sequenced_coarse_instruction(case)
            variants = coarse_instruction_variants(case)
            self.assertEqual(variants[0], seq)
            self.assertGreaterEqual(len(variants), 4)
            for v in variants:
                self.assertNotIn('{', v)
                self.assertTrue(v.endswith('.'))
            if case['task'] in ATOMIC:
                self.assertEqual(seq, coarse_instruction(case))
            elif len(chain(case)) > 1:
                # Multi-stage coarse prompts must not start with the exact single-stage imperative prefix.
                first_fine = instruction(chain(case)[0], case)
                self.assertFalse(seq.startswith(first_fine[:-1]))
                self.assertTrue(seq.startswith('First, '))
            for skill in chain(case):
                sv = instruction_variants(skill, case)
                self.assertEqual(sv[0], instruction(skill, case))
                self.assertEqual(len(sv), 4)

    def test_midframe_action_is_a_real_training_row_not_a_physics_tick(self):
        data=self.fixture();data['actions/tick']=np.insert(data['actions/tick'],1,101)
        result=self.build(data)
        self.assertEqual(result['num_steps'],52)
        self.assertEqual([(s['start_step'],s['end_step']) for s in result['fine_segments']],[(0,12),(12,37),(37,52)])

    def test_historical_export_reconstructs_groups_without_touching_data(self):
        data=self.fixture();data.pop('language_stages');before=copy.deepcopy(data)
        result=self.build(data)
        self.assertEqual([(s['start_step'],s['end_step']) for s in result['fine_segments']],[(0,12),(12,36),(36,51)])
        self.assertEqual(data['segments'],before['segments'])
        np.testing.assert_array_equal(data['actions/tick'],before['actions/tick'])

    def test_late_overlapping_or_foreign_stages_are_rejected(self):
        for changes in [lambda d:d['language_stages'][1].update(start_tick=500),
                        lambda d:d['language_stages'][1].update(start_tick=100),
                        lambda d:d['language_stages'][1].update(skill='R4'),
                        lambda d:d['language_stages'][1].update(start_tick=321)]:
            data=self.fixture();changes(data)
            with self.assertRaises(ValueError):self.build(data)

    def test_hash_and_label_tampering_are_both_rejected(self):
        annotation=self.build(self.fixture())
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'annotations.json';path.write_text(json.dumps(annotation));expected=digest(path)
            with patch('integration.kitchen.data.annotations.build_annotations',return_value=annotation):
                validate_sidecar('trajectory.h5',path,expected)
                with self.assertRaisesRegex(ValueError,'hash mismatch'):validate_sidecar('trajectory.h5',path,'bad')
                changed=copy.deepcopy(annotation);changed['fine_segments'][0]['end_step']=12
                path.write_text(json.dumps(changed))
                with self.assertRaisesRegex(ValueError,'does not match'):validate_sidecar('trajectory.h5',path,digest(path))

    def test_remaining_instruction_variants_and_atomic_boost_quotas(self):
        from integration.kitchen.data.collect_dataset import instruction_samples
        annotation = self.build(self.fixture())
        for seg in annotation['fine_segments'] + annotation['atomic_segments']:
            self.assertEqual(seg['remaining_instruction_variants'][0], seg['remaining_instruction'])
            self.assertGreaterEqual(len(seg['remaining_instruction_variants']), 4)

        all_cases = cases('all')
        base_40 = instruction_samples(all_cases, 40, atomic_boost=False)
        boost_40 = instruction_samples(all_cases, 40, atomic_boost=True)
        boost_20 = instruction_samples(all_cases, 20, atomic_boost=True)
        self.assertEqual(sum(base_40.values()), 3927)
        self.assertEqual(sum(boost_40.values()), 4170)
        self.assertEqual(sum(boost_20.values()), 2085)
        for case in all_cases:
            if case['task'] == 'B1':
                self.assertEqual(boost_40[case['case_id']], 8)
            elif case['task'] == 'R3':
                self.assertEqual(boost_40[case['case_id']], 30)
            elif case['task'] in ('R1', 'R2', 'R4'):
                self.assertEqual(boost_40[case['case_id']], 60)
