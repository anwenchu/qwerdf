from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from video_flow import engine, skill_text


class SkillTextTests(unittest.TestCase):
    def test_excerpts_are_limited_to_each_role_in_the_paired_engine(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(engine, 'ENGINE', Path(directory)):
            for role, suffix in [('producer', ''), ('writer', '-script'), ('director', '-director'),
                                 ('art', '-art'), ('post', '-post'), ('review', '-review')]:
                folder = Path(directory) / 'skills' / ('nc-drama' + suffix)
                folder.mkdir(parents=True)
                (folder / 'SKILL.md').write_text(
                    f'运行说明\n<!-- studio:{role} -->\n{role} 示范\n<!-- /studio:{role} -->\n操作命令',
                    encoding='utf-8')
                self.assertEqual(skill_text.brief(role), role + ' 示范')
            self.assertEqual(skill_text.brief('../nc-drama', '原引导'), '原引导')
            self.assertEqual(skill_text.brief('other'), '')
