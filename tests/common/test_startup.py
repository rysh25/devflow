import copy
import unittest

from devflow_core.common.errors import DevFlowError
from devflow_core.common.operations import public_command
from devflow_core.common.startup import apply_startup, parse_start
from devflow_core.workflows import WORKFLOWS


class StartupTests(unittest.TestCase):
    def config(self):
        return WORKFLOWS["plan"].load_config(())

    def test_boundary_and_unicode_whitespace_preserve_plan_body(self):
        raw = '--reviewer claude opus high --reviewer codex gpt-6.1-sol xhigh --   REVIEW-42 を計画して  \n'
        parsed = parse_start(raw)
        self.assertEqual(parsed.body, 'REVIEW-42 を計画して  \n')
        self.assertEqual(parsed.reviewers, (("claude", "opus", "high"), ("codex", "gpt-6.1-sol", "xhigh")))
        self.assertEqual(parse_start('--\u3000依頼  ').body, '依頼  ')
        self.assertEqual(parse_start('  本文 -- は本文  ').body, '本文 -- は本文  ')

    def test_typos_help_abbreviation_missing_separator_are_errors(self):
        for raw in ('--reviwer claude opus high -- request', '--rev claude opus high -- request',
                    '--help -- request', '--reviewer claude opus high request', '--reviewer claude -- request'):
            with self.subTest(raw=raw), self.assertRaises(DevFlowError):
                parse_start(raw)

    def test_no_reviewer_keeps_effective_config(self):
        config = self.config()
        self.assertIs(apply_startup(config, parse_start('request')), config)
        self.assertIs(apply_startup(config, parse_start('-- request')), config)

    def test_full_replacement_and_final_effective_candidates(self):
        config = self.config()
        config["reviewers"][0]["command"] = ['custom-codex', '--profile', 'trusted']
        config["reviewers"][0]["timeout_seconds"] = 99
        parsed = parse_start('--reviewer claude opus high --reviewer codex new-model high --reviewer claude sonnet low -- request')
        result = apply_startup(config, parsed)
        self.assertEqual([r['id'] for r in result['reviewers']], ['claude', 'codex', 'claude-2'])
        self.assertEqual(result['reviewers'][1]['command'], config['reviewers'][0]['command'])
        self.assertEqual(result['reviewers'][1]['timeout_seconds'], 99)
        self.assertEqual(result['reviewers'][0]['command'], ['claude'])
        self.assertEqual(result['reviewers'][0]['timeout_seconds'], 1800)
        self.assertEqual(len(config['reviewers']), 2)

    def test_same_kind_candidates_must_have_equal_command_and_timeout(self):
        config = self.config()
        config['reviewers'].append({**copy.deepcopy(config['reviewers'][0]), 'id': 'second'})
        parsed = parse_start('--reviewer codex m high --reviewer claude opus high -- request')
        self.assertEqual(apply_startup(config, parsed)['reviewers'][0]['command'], ['codex'])
        config['reviewers'][-1]['timeout_seconds'] += 1
        with self.assertRaisesRegex(DevFlowError, 'ambiguous'):
            apply_startup(config, parsed)

    def test_supported_kinds_still_apply(self):
        with self.assertRaisesRegex(DevFlowError, 'Unsupported reviewer kind'):
            apply_startup(self.config(), parse_start('--reviewer unknown m high --reviewer codex m high -- request'))
        # One reviewer, or reviewers of a single kind, are accepted.
        one = apply_startup(self.config(), parse_start('--reviewer claude opus high -- request'))
        self.assertEqual([r['id'] for r in one['reviewers']], ['claude'])
        same = apply_startup(self.config(), parse_start('--reviewer claude opus high --reviewer claude sonnet low -- request'))
        self.assertEqual([r['id'] for r in same['reviewers']], ['claude', 'claude-2'])

    def test_review_rounds_option_is_parsed_in_any_order(self):
        for raw in ('--review-rounds 4 -- 依頼  ', '--review-rounds 4 --reviewer codex m high -- 依頼  ',
                    '--reviewer codex m high --review-rounds 4 -- 依頼  '):
            with self.subTest(raw=raw):
                parsed = parse_start(raw)
                self.assertEqual((parsed.review_rounds, parsed.body), (4, '依頼  '))
        self.assertIsNone(parse_start('--reviewer codex m high -- request').review_rounds)
        for value in ('1', '9', '10', '99'):
            self.assertEqual(parse_start(f'--review-rounds {value} -- request').review_rounds, int(value))

    def test_invalid_review_rounds_are_errors(self):
        for raw in ('--review-rounds 0 -- r', '--review-rounds 100 -- r', '--review-rounds 04 -- r',
                    '--review-rounds +4 -- r', '--review-rounds 4.0 -- r', '--review-rounds \uff14 -- r',
                    '--review-rounds -- r', '--review-rounds x -- r', '--review-rounds 2 --review-rounds 3 -- r',
                    '--review-round 4 -- r', '--rounds 4 -- r'):
            with self.subTest(raw=raw), self.assertRaises(DevFlowError):
                parse_start(raw)

    def test_review_rounds_option_sets_the_rounds_and_is_checked_against_the_reviewers(self):
        config = self.config()
        original = copy.deepcopy(config)
        result = apply_startup(config, parse_start('--review-rounds 1 --reviewer codex m high -- request'))
        self.assertEqual((result['review_rounds'], [r['id'] for r in result['reviewers']]), (1, ['codex']))
        self.assertEqual(apply_startup(config, parse_start('--review-rounds 9 -- request'))['review_rounds'], 9)
        self.assertEqual(config, original)
        # The default two reviewers fit 49 rounds (98 reviews) but not 50.
        self.assertEqual(apply_startup(config, parse_start('--review-rounds 49 -- request'))['review_rounds'], 49)
        with self.assertRaisesRegex(DevFlowError, 'must be at most 99'):
            apply_startup(config, parse_start('--review-rounds 50 -- request'))

    def test_replacement_reviewers_keep_the_end_stage_reviewers(self):
        config = self.config()
        every = {**copy.deepcopy(config['reviewers'][0]), 'id': 'main', 'command': ['codex-every']}
        end = {**copy.deepcopy(config['reviewers'][0]), 'id': 'codex', 'command': ['codex-final'], 'when': 'end'}
        config['reviewers'] = [every, end]
        result = apply_startup(config, parse_start('--reviewer codex m high --reviewer claude opus high -- request'))
        # --reviewer replaces the every-round reviewers only; the replacement takes the every-round
        # reviewer's command, its ID skips the end-stage one's, and the end stage stays as it was.
        self.assertEqual([(r['id'], r['command'], r.get('when', 'every_round')) for r in result['reviewers']],
                         [('codex-2', ['codex-every'], 'every_round'), ('claude', ['claude'], 'every_round'),
                          ('codex', ['codex-final'], 'end')])
        self.assertEqual(result['reviewers'][-1], end)
        # The end stage counts toward the ceiling: 98 rounds of one reviewer and one end review fit.
        self.assertEqual(apply_startup(config, parse_start('--review-rounds 98 -- request'))['review_rounds'], 98)
        with self.assertRaisesRegex(DevFlowError, 'must be at most 99'):
            apply_startup(config, parse_start('--review-rounds 99 -- request'))

    def test_interview_auto_option_is_parsed_in_any_order_and_overrides_the_setting(self):
        for raw in ('--interview-auto recommended -- 依頼', '--interview-auto recommended --review-rounds 4 -- 依頼',
                    '--reviewer codex m high --interview-auto recommended -- 依頼'):
            with self.subTest(raw=raw):
                parsed = parse_start(raw)
                self.assertEqual((parsed.interview_auto, parsed.body), ('recommended', '依頼'))
        self.assertIsNone(parse_start('--review-rounds 4 -- request').interview_auto)
        config = self.config()
        self.assertEqual(config['interview_auto'], 'ask')
        result = apply_startup(config, parse_start('--interview-auto recommended -- request'))
        self.assertEqual((result['interview_auto'], config['interview_auto']), ('recommended', 'ask'))
        result = apply_startup({**config, 'interview_auto': 'recommended'}, parse_start('--interview-auto ask -- request'))
        self.assertEqual(result['interview_auto'], 'ask')

    def test_invalid_interview_auto_options_are_errors(self):
        for raw in ('--interview-auto auto -- r', '--interview-auto -- r', '--interview-auto Recommended -- r',
                    '--interview-auto ask --interview-auto ask -- r', '--interview recommended -- r'):
            with self.subTest(raw=raw), self.assertRaises(DevFlowError):
                parse_start(raw)

    def test_interview_auto_is_a_plan_option(self):
        # A flow command starts a Plan run, so its callers pass "plan"; Implement has no interview.
        self.assertEqual(parse_start('--interview-auto ask -- r', 'plan').interview_auto, 'ask')
        # Also with the value or the -- missing, a wrong value or the "=" form: the Plan-only error first.
        for raw in ('--interview-auto recommended -- plan.md', '--interview-auto -- plan.md',
                    '--interview-auto auto -- plan.md', '--interview-auto=ask -- plan.md',
                    '--interview-auto recommended feature.md'):
            with self.subTest(raw=raw), self.assertRaisesRegex(
                    DevFlowError, 'applies only to /devflow:plan and /devflow:flow'):
                parse_start(raw, 'implement')
        with self.assertRaisesRegex(DevFlowError, 'expected one argument'):
            parse_start('--interview-auto -- request', 'plan')
        self.assertEqual(parse_start('--review-rounds 4 -- plan.md', 'implement').review_rounds, 4)

    def test_host_operation_detection_is_explicit_and_retains_tail(self):
        for host, prefix in (('claude', '/'), ('codex', '$')):
            for operation in ('plan', 'implement', 'status', 'resume', 'doctor'):
                self.assertEqual(public_command(prefix+'devflow:'+operation+'\u3000arg  ', host), (operation, 'arg  '))
        self.assertEqual(public_command('説明: $devflow:status', 'codex'), (None, ''))
