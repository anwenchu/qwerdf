import unittest

from video_flow.take_choice import prefer_matching


class ChoiceTests(unittest.TestCase):
    def test_clear_model_match_only(self):
        project = dict(video_model='standard',video_resolution='1080p')
        def pair(model='standard',resolution='1080p',state='candidate'):
            return dict(state=state),dict(provider=dict(model=model,resolution=resolution))
        a,b=pair('lite','720p'),pair()
        self.assertEqual(prefer_matching([a,b],project),[b])
        selected=pair('lite','720p',state='selected')
        self.assertEqual(prefer_matching([selected,b],project),[selected])
        approved = (b[0], dict(b[1],status='approved'))
        self.assertEqual(prefer_matching([selected,approved],project),[selected])
        for unresolved in ([b,pair()],[a,pair('lite')],[b,({'state':'candidate'}, {})]):
            self.assertEqual(prefer_matching(unresolved,project),unresolved)
