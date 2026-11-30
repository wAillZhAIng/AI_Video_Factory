import json,os,shutil,subprocess,unittest
from pathlib import Path
from app.integrations.factory_shadowbot_chatgpt import BIND_IMAGE
class LazyGalleryDOMTests(unittest.TestCase):
 def test_exact_lazy_gallery_and_ambiguous_history(self):
  node=os.environ.get('NODE_BINARY') or shutil.which('node')
  if not node:self.skipTest('Node runtime unavailable')
  result=subprocess.run([node,str(Path(__file__).with_name('test_lazy_gallery.cjs'))],input=json.dumps(BIND_IMAGE),text=True,capture_output=True,timeout=10)
  self.assertEqual(result.returncode,0,result.stderr);self.assertIn('PASS:',result.stdout)
