import io
import json
import unittest
from unittest.mock import patch

from video_flow.model_availability import check


class ModelAvailabilityTests(unittest.TestCase):
    def test_filters_configured_models_and_accepts_aliases(self):
        body={'models':[{'id':'internal-1','aliases':['grok-imagine-video-1.5-lite']},
                        {'id':'grok-imagine-video-1.5','aliases':[]}]}
        response=io.BytesIO(json.dumps(body).encode())
        with patch('video_flow.model_availability.environment',return_value={'XAI_API_KEY':'fake-secret'}), \
             patch('video_flow.model_availability.urllib.request.build_opener') as build:
            build.return_value.open.return_value=response
            result=check()
        self.assertTrue(result['models']['grok-imagine-video-1.5-lite'])
        self.assertTrue(result['models']['grok-imagine-video-1.5'])
        self.assertNotIn('fake-secret',json.dumps(result))

    def test_missing_and_malformed_data_are_not_reported_as_unavailable_models(self):
        for body in ({'models':{}},{'models':[{'id':'x','aliases':'invalid'}]},
                     {'models':[{'aliases':[]}]},{'models':[{'id':'','aliases':[]}]}):
            with self.subTest(body=body),patch('video_flow.model_availability.environment',return_value={'XAI_API_KEY':'fake-secret'}), \
                 patch('video_flow.model_availability.urllib.request.build_opener') as build:
                build.return_value.open.return_value=io.BytesIO(json.dumps(body).encode())
                with self.assertRaisesRegex(ValueError,'无法读取或识别'):check()
        with patch('video_flow.model_availability.environment',return_value={}):
            with self.assertRaisesRegex(ValueError,'尚未配置'):check()


if __name__=='__main__':unittest.main()
