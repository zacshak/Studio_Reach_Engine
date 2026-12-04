import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import Mock, patch
from PIL import Image

from media_readiness import validate_export, SPRITE_NAME
import media_store
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'Claude_Lead_Discovery_Engine'))
import approval_export


class MediaReadinessTest(unittest.TestCase):
    def test_only_confirmed_missing_image_errors_are_deferred_and_retry_clears_marker(self):
        with tempfile.TemporaryDirectory() as root:
            exporter = approval_export.ApprovalExporter(base_dir=root, retry_delays=())
            lead = {'name':'Synthetic','screenshots':[{'path_thumbnail':'https://example.test/image.jpg'}]}
            marker = os.path.join(root,'Synthetic_1','.media-unavailable.json')
            with patch.object(approval_export,'_scrape_status',return_value='seeded'), \
                 patch.object(approval_export.pipeline,'read_lead',return_value=lead):
                for code in (404, 410, 503):
                    with patch.object(exporter,'_download',side_effect=urllib.error.HTTPError('url',code,'error',{},None)):
                        self.assertFalse(exporter._export_one(1))
                    self.assertEqual(os.path.isfile(marker),code in (404,410))
                    self.assertFalse(os.path.exists(os.path.join(root,'Synthetic_1','.complete')))
            exporter.close()

    def _jpeg(self):
        image = io.BytesIO(); Image.new('RGB',(4,4)).save(image,format='JPEG')
        return image.getvalue()

    def _lead(self):
        return {'name':'Synthetic','screenshots':json.dumps([{'path_thumbnail':'https://example.test/a.jpg'}])}

    def test_dropped_connection_is_retried_at_close_and_the_lead_is_staged(self):
        # Every per-image attempt in the first pass drops (as the nightly run's SSL EOF
        # did); the end-of-run retry pass then succeeds, so no error is reported.
        drop = urllib.error.URLError(ConnectionResetError('EOF occurred in violation of protocol'))
        calls = [drop]*5 + [io.BytesIO(self._jpeg())]
        with tempfile.TemporaryDirectory() as root:
            exporter = approval_export.ApprovalExporter(base_dir=root, retry_delays=(0, 0))
            with patch.object(approval_export,'_scrape_status',return_value='seeded'), \
                 patch.object(approval_export.pipeline,'read_lead',return_value=self._lead()), \
                 patch.object(approval_export.time,'sleep'), \
                 patch.object(approval_export.urllib.request,'urlopen',side_effect=calls) as opened:
                exporter.submit(1)
                exported, errors = exporter.close()
            self.assertEqual((exported, errors), (1, []))
            self.assertEqual(opened.call_count, 6)
            validate_export(os.path.join(root,'Synthetic_1'))

    def test_missing_image_is_not_retried_and_persistent_drops_still_fail(self):
        with tempfile.TemporaryDirectory() as root:
            for side_effect, transient in ((urllib.error.HTTPError('url',404,'gone',{},None), False),
                                           (urllib.error.URLError(TimeoutError('timed out')), True)):
                exporter = approval_export.ApprovalExporter(base_dir=root, retry_delays=(0, 0))
                with patch.object(approval_export,'_scrape_status',return_value='seeded'), \
                     patch.object(approval_export.pipeline,'read_lead',return_value=self._lead()), \
                     patch.object(approval_export.time,'sleep'), \
                     patch.object(approval_export.urllib.request,'urlopen',side_effect=side_effect) as opened:
                    exporter.submit(1)
                    exported, errors = exporter.close()
                self.assertEqual(exported, 0)
                self.assertEqual([appid for appid, _ in errors], [1])  # reported once, not per pass
                self.assertEqual(opened.call_count, 15 if transient else 5)

    def test_brackets_in_game_name_do_not_hide_source_images(self):
        with tempfile.TemporaryDirectory() as root:
            folder=os.path.join(root,'[The Archive]_1'); os.mkdir(folder)
            Image.new('RGB',(4,4)).save(os.path.join(folder,'screenshot_00.jpg'))
            self.assertTrue(approval_export.build_sheet(folder))
            self.assertTrue(os.path.isfile(os.path.join(folder,SPRITE_NAME)))

    def test_resync_publishes_manifest_last_and_preserves_cloud_draft(self):
        with tempfile.TemporaryDirectory() as folder:
            open(os.path.join(folder,'.complete'),'w').close()
            with open(os.path.join(folder,'1.json'),'w') as file: json.dump({},file)
            for name in ['screenshot_00.jpg',SPRITE_NAME]: Image.new('RGB',(4,4)).save(os.path.join(folder,name))
            writes=[]
            class Client:
                def get_object(self,**kwargs):
                    return {'Body':io.BytesIO(json.dumps({'mail':'Saved cloud draft','mail_template':3,'draft_submission':{'revision':'keep'}}).encode()),'ETag':'old'}
                def put_object(self,**kwargs): writes.append(kwargs)
            media_store.upload_dir(folder,1,{'name':'Synthetic'},Client())
            self.assertTrue(writes[-1]['Key'].endswith('/manifest.json'))
            self.assertEqual(json.loads(writes[-1]['Body'])['mail'],'Saved cloud draft')
            self.assertEqual(json.loads(writes[-1]['Body'])['draft_submission'],{'revision':'keep'})
            self.assertEqual(writes[-1]['IfMatch'],'old')

    def test_partial_folder_is_never_uploaded(self):
        with tempfile.TemporaryDirectory() as folder:
            Image.new('RGB',(4,4)).save(os.path.join(folder,'screenshot_00.jpg'))
            client = Mock()
            with self.assertRaisesRegex(ValueError,'completion marker'):
                media_store.upload_dir(folder,1,{},client)
            client.put_object.assert_not_called()

    def test_marker_alone_does_not_make_export_valid(self):
        with tempfile.TemporaryDirectory() as folder:
            open(os.path.join(folder,'.complete'),'w').close()
            with self.assertRaisesRegex(ValueError,'sprite sheet missing'): validate_export(folder)
            Image.new('RGB',(4,4)).save(os.path.join(folder,SPRITE_NAME))
            with open(os.path.join(folder,'screenshot_00.jpg'),'wb') as file: file.write(b'broken')
            with self.assertRaises(OSError): validate_export(folder)

    def test_zero_screenshots_never_marks_complete(self):
        with tempfile.TemporaryDirectory() as root:
            exporter = approval_export.ApprovalExporter(base_dir=root)
            with patch.object(approval_export,'_scrape_status',return_value='seeded'), patch.object(approval_export.pipeline,'read_lead',return_value={'name':'Synthetic','screenshots':'[]'}):
                self.assertFalse(exporter._export_one(1))
            exporter.close()
            self.assertFalse(os.path.exists(os.path.join(root,'Synthetic_1','.complete')))

    def test_stale_marker_and_corrupt_download_are_repaired_atomically(self):
        with tempfile.TemporaryDirectory() as root:
            folder = os.path.join(root,'Synthetic_1'); os.mkdir(folder)
            open(os.path.join(folder,'.complete'),'w').close()
            path = os.path.join(folder,'screenshot_00.jpg')
            with open(path,'wb') as file: file.write(b'partial old download')
            image = io.BytesIO(); Image.new('RGB',(4,4)).save(image,format='JPEG')
            exporter = approval_export.ApprovalExporter(base_dir=root)
            with patch.object(approval_export,'_scrape_status',return_value='seeded'), patch.object(approval_export.pipeline,'read_lead',return_value={'name':'Synthetic','screenshots':json.dumps([{'path_thumbnail':'https://example.test/a.jpg'}])}), patch.object(approval_export.urllib.request,'urlopen',return_value=io.BytesIO(image.getvalue())):
                self.assertTrue(exporter._export_one(1))
            exporter.close()
            validate_export(folder)
            self.assertFalse(os.path.exists(path+'.part'))


if __name__ == '__main__': unittest.main()
