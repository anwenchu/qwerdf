"""Expired price evidence must be refreshed or block a retake."""
import unittest
from datetime import datetime,timezone
from decimal import Decimal
from unittest.mock import patch

from video_flow import pricing


class PricingFreshnessTests(unittest.TestCase):
    def test_fractional_image_count_is_rejected_before_price_fetch(self):
        with patch.object(pricing,'VERIFIED_AT','2000-01-01'),patch.object(pricing,'_live',None), \
             patch.object(pricing,'fetch_official') as fetch:
            for count in (.5,.9,1.1,True):
                with self.subTest(count=count),self.assertRaises(ValueError):
                    pricing.quote('grok-imagine-video-1.5-lite','480p',5,count)
            fetch.assert_not_called()

    def test_expired_snapshot_uses_new_official_price_and_records_date(self):
        live={'rates':{'grok-imagine-video-1.5-lite':{'480p':Decimal('0.04')}},
              'image_rates':{'grok-imagine-video-1.5-lite':Decimal('0.01')},
              'verified_at':datetime.now(timezone.utc).date().isoformat()}
        with patch.object(pricing,'VERIFIED_AT','2000-01-01'),patch.object(pricing,'_live',None), \
             patch.object(pricing,'fetch_official',return_value=live) as fetch:
            result=pricing.quote('grok-imagine-video-1.5-lite','480p',5,1)
            self.assertEqual(Decimal(result['amount']),Decimal('0.21'))
            self.assertEqual(result['verified_at'],live['verified_at']);self.assertEqual(result['source'],pricing.SOURCE)
            fetch.assert_called_once()

    def test_expired_snapshot_never_falls_back_after_official_failure(self):
        with patch.object(pricing,'VERIFIED_AT','2000-01-01'),patch.object(pricing,'_live',None), \
             patch.object(pricing,'fetch_official',side_effect=ValueError('价格待核实')):
            with self.assertRaisesRegex(ValueError,'价格待核实'):
                pricing.quote('grok-imagine-video-1.5-lite','480p',5,1)

    def test_one_missing_model_does_not_block_available_model(self):
        from unittest.mock import MagicMock
        html=(' <table><tr><td>grok-imagine-video-1.5-lite</td><td>$0.01 / img</td>'
              '<td>480p</td><td>$0.02 / sec</td></tr>'
              '<tr><td>720p</td><td>$0.03 / sec</td></tr>'
              '<tr><td>1080p</td><td>$0.14 / sec</td></tr></table>').encode()
        response=MagicMock();response.__enter__.return_value.read.return_value=html
        opener=MagicMock();opener.open.return_value=response
        with patch.object(pricing,'VERIFIED_AT','2000-01-01'),patch.object(pricing,'_live',None), \
             patch.object(pricing.urllib.request,'build_opener',return_value=opener):
            self.assertEqual(Decimal(pricing.quote('grok-imagine-video-1.5-lite','480p',5,1)['amount']),Decimal('0.11'))
            with self.assertRaisesRegex(ValueError,'价格待核实'):
                pricing.quote('grok-imagine-video-1.5','480p',5,1)
            # A failed refresh for another model does not invalidate the good one.
            self.assertEqual(Decimal(pricing.quote('grok-imagine-video-1.5-lite','480p',5,1)['amount']),Decimal('0.11'))


if __name__=='__main__':unittest.main()
