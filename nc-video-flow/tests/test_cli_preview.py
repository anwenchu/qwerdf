import sys
import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from video_flow import cli


class PreviewCliTests(unittest.TestCase):
    def test_visual_check_uses_read_only_observation_endpoint(self):
        output=io.StringIO()
        expected={'current_version':True,'inputs_match':True,'binding_state':'different'}
        with patch.object(sys,'argv',['cli','--port','7777','visual-check','p123','obs123']), \
             patch('video_flow.cli.call',return_value=expected) as call,redirect_stdout(output):
            cli.main()
        call.assert_called_once_with('/projects/p123/visual-observations/obs123/check',port=7777)
        self.assertEqual(json.loads(output.getvalue()),expected)

    def test_frame_evidence_uses_read_only_segment_endpoint(self):
        output=io.StringIO();expected={'evidence_current':False,'reason':'missing'}
        with patch.object(sys,'argv',['cli','--port','7777','frame-evidence','p123','s123']), \
             patch('video_flow.cli.call',return_value=expected) as call,redirect_stdout(output):
            cli.main()
        call.assert_called_once_with('/projects/p123/segments/s123/frame-evidence',port=7777)
        self.assertEqual(json.loads(output.getvalue()),expected)

    def test_render_failure_keeps_created_identifiers_visible(self):
        calls=[]
        def fake(path,body,port):
            calls.append((path,body))
            if len(calls)==1:return {'id':'j-original'}
            raise SystemExit('预览镜头顺序仍不一致')
        with patch.object(sys,'argv',['cli','preview','p1','--request-key','same-key']),patch('video_flow.cli.call',side_effect=fake):
            with self.assertRaises(SystemExit) as error:cli.main()
        message=str(error.exception)
        self.assertIn('预览镜头顺序仍不一致',message)
        self.assertIn('j-original',message)
        self.assertIn('same-key',message)
        self.assertIn('先核对任务状态',message)
        self.assertEqual(calls[0][1]['request_key'],'same-key')

    def test_unknown_render_result_keeps_generated_request_key(self):
        def fake(path,body,port):
            if path.endswith('/jobs'):return {'id':'j-created'}
            raise SystemExit('本地请求结果不明；请先核对项目状态，不要重复提交')
        with patch.object(sys,'argv',['cli','preview','p1']),patch('video_flow.cli.call',side_effect=fake), \
             patch('video_flow.cli.uuid.uuid4') as identifier:
            identifier.return_value.hex='synthetic'
            with self.assertRaises(SystemExit) as error:cli.main()
        self.assertIn('j-created',str(error.exception))
        self.assertIn('preview-synthetic',str(error.exception))
        self.assertIn('结果不明',str(error.exception))


if __name__=='__main__':unittest.main()
