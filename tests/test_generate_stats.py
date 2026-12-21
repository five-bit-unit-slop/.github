import importlib.util
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('stats', Path(__file__).parents[1] / '.github/scripts/generate_stats.py')
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)

class StatsTests(unittest.TestCase):
    def setUp(self):
        s.REPOS.clear()
        s.REPO_META.clear()
        s.COMMIT_REFS.clear()
        s.COMMIT_MSGS.clear()

    def test_commit_changes_rebases_with_generated_output_winning(self):
        with patch.object(s.subprocess, 'run') as run:
            run.side_effect = [None, None, None, SimpleNamespace(returncode=1), None, None, None]
            s.commit_changes()

        pull = next(call.args[0] for call in run.call_args_list if call.args[0][:2] == ('git', 'pull'))
        self.assertIn('-X', pull)
        self.assertIn('theirs', pull)

    def test_discover_only_public_org_repos_and_language(self):
        def fake(path, **kwargs):
            if path.startswith('/orgs/'):
                return [dict(name='new', private=False, owner={'login': s.ORG}, description='A repo', size=1),
                        dict(name='secret', private=True, owner={'login': s.ORG}),
                        dict(name='foreign', private=False, owner={'login': 'other'})]
            return {'Python': 100}
        with patch.object(s, 'fetch', side_effect=fake):
            self.assertEqual(s.discover_repos(), ['new'])
            self.assertEqual(s.REPO_META['new']['language'], 'Python')

    def test_discover_skips_dot_github_and_flags_archived(self):
        def fake(path, **kwargs):
            if path.startswith('/orgs/'):
                return [dict(name='.github', private=False, owner={'login': s.ORG}, size=1),
                        dict(name='old', private=False, archived=True, owner={'login': s.ORG}, size=1)]
            return {}
        with patch.object(s, 'fetch', side_effect=fake):
            self.assertEqual(s.discover_repos(), ['old'])
        self.assertTrue(s.REPO_META['old']['archived'])

    def test_lines_ignore_theme_and_previous_filename_and_count_today(self):
        now = datetime.now(timezone.utc)
        s.COMMIT_REFS['TKinter-application'] = [('abc', 'alex', now)]
        files = [dict(filename='main.py', additions=5, deletions=2),
                 dict(filename='azure.tcl', additions=30, deletions=0),
                 dict(filename='theme/light.tcl', additions=200, deletions=0),
                 dict(filename='elsewhere.tcl', previous_filename='theme/dark.tcl', additions=9, deletions=1)]
        with patch.object(s, 'fetch', return_value={'files': files}):
            total, daily = s.get_line_stats('TKinter-application')
        self.assertEqual(total['alex'], {'added': 5, 'deleted': 2})
        self.assertEqual(daily['alex'], total['alex'])
        self.assertFalse(s.excluded_file('another-repo', 'azure.tcl'))

    def test_commit_file_pagination(self):
        s.COMMIT_REFS['repo'] = [('abc', 'alex', datetime.now(timezone.utc))]
        pages = [{'files': [dict(filename=f'{i}.py', additions=1, deletions=0) for i in range(100)]},
                 {'files': [dict(filename='end.py', additions=2, deletions=1)]}]
        with patch.object(s, 'fetch', side_effect=pages):
            total, _ = s.get_line_stats('repo')
        self.assertEqual(total['alex'], {'added': 102, 'deleted': 1})

    def test_daily_leaderboard_replaces_old_section(self):
        s.REPOS[:] = ['new']
        now = datetime.now(timezone.utc)
        ctx = s.analyse({'new': [('alex', now), ('alex', now), ('sam', now)]}, {},
                        {'new': {'alex': {'added': 7, 'deleted': 3}}})
        md = s.build_readme(ctx, 'test')
        self.assertIn('## Daily leaderboard', md)
        self.assertIn('| 1 | alex | 2 | 7 | 3 |', md)
        self.assertNotIn('More charts: when we commit', md)
        self.assertIn('`new`', md)

    def _ctx(self):
        s.REPOS[:] = ['new']
        s.REPO_META['new'] = {'language': 'Python', 'desc': 'A repo'}
        now = datetime.now(timezone.utc)
        s.COMMIT_REFS['new'] = [('abcdef1234567', 'alex', now), ('1234567abcdef', 'sam', now)]
        s.COMMIT_MSGS[('new', 'abcdef1234567')] = 'fix </script><b>x</b>'
        raw = {'new': [('alex', now), ('sam', now)]}
        return s.analyse(raw, {'new': {'alex': {'added': 7, 'deleted': 3}}}, {})

    def test_dashboard_data_and_script_safety(self):
        ctx = self._ctx()
        data = s.build_data(ctx)
        self.assertEqual([p['login'] for p in data['people']], ['alex', 'sam'])
        self.assertEqual(len(data['commits']), 2)
        self.assertEqual(data['lines'], {'0': {'0': [7, 3]}})
        html = s.build_dashboard(data)
        blob = re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S).group(1)
        self.assertNotIn('</script', blob)  # commit messages can never break out of the data tag
        self.assertEqual(json.loads(blob)['commits'][0][4].count('script'), 1)

    def test_dashboard_url_and_readme_links(self):
        ctx = self._ctx()
        with patch.dict('os.environ', {'GITHUB_REPOSITORY': 'Org/.github', 'DASHBOARD_URL': ''}):
            self.assertEqual(s.dashboard_url(), 'https://org.github.io/.github/')
            md = s.build_readme(ctx, 'rev')
        self.assertIn('https://org.github.io/.github/', md)
        self.assertIn('<details>', md)
        self.assertIn('<b>alex</b>', md)

    def test_non_login_author_is_not_linked(self):
        s.REPOS[:] = ['new']
        now = datetime.now(timezone.utc)
        ctx = s.analyse({'new': [('Jane Doe', now)]}, {}, {})
        md = s.build_readme(ctx, 'rev')
        self.assertNotIn('github.com/Jane Doe', md)

    def test_svgs_use_smil_not_css_keyframes(self):
        ctx = self._ctx()
        import xml.dom.minidom
        for svg in (s.svg_banner(ctx), s.svg_stats(ctx), s.svg_leaderboard(ctx, {}), s.svg_activity(ctx),
                    s.svg_calendar(ctx), s.svg_repos(ctx), s.svg_daily_podium(ctx, {})):
            xml.dom.minidom.parseString(svg)  # well-formed
            self.assertNotIn('@keyframes', svg)
            self.assertNotIn('animation-delay', svg)
        self.assertIn('<animate', s.svg_banner(ctx))
        self.assertIn('animateTransform', s.svg_banner(ctx))

    def test_cloudflare_palette(self):
        self.assertEqual(s.C['accent'], '#F6821F')
        self.assertEqual(s.C['accent2'], '#FBAD41')
        self.assertEqual(s.C['line'], '#404041')

if __name__ == '__main__':
    unittest.main()
