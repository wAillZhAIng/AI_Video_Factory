"""One model/protocol/material combination cannot gain another inference budget.

Pure unit tests: no model, production API, or production database access.
"""
import copy
import unittest

from app.integrations import local_family_review as family


class QwenBoundaryCombinationTests(unittest.TestCase):
    def setUp(self):
        self.identity={'provider':'local','model':'qwen3-vl:8b-instruct-q4_K_M',
            'version':'70e58e37beb15464e19aa903dedb2cba828b89c0fb186f75ff2738c7347b96eb',
            'endpoint':'http://127.0.0.1:11434'}
        self.pixels={'source_sha256':'1'*64,'rgb_sha256':'2'*64,'alpha_sha256':'3'*64,
            'manifest_sha256':'4'*64,'policy_fingerprint':'5'*64,
            'parent_run_id':'parent-one','implementation_identity':'controller-one'}

    def key(self,identity=None,pixels=None):
        return family.qwen_protocol_combination_key(identity or self.identity,pixels or self.pixels)

    def test_budget_key_does_not_change_with_parent_run_controller_or_profile_comments(self):
        original=self.key(); changed={**self.pixels,'parent_run_id':'another-run',
            'implementation_identity':'new-controller','family_profile_comment':'different note'}
        self.assertEqual(original,self.key(pixels=changed));self.assertRegex(original,r'^[0-9a-f]{64}$')

    def test_loopback_alias_and_port_do_not_reset_same_model_protocol_budget(self):
        original=self.key()
        for endpoint in ('http://localhost:11434','http://127.0.0.1:11435','http://[::1]:11434'):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(original,self.key(identity={**self.identity,'endpoint':endpoint}))

    def test_budget_key_binds_source_rgb_alpha_manifest_and_crop_policy(self):
        original=self.key()
        for field in ('source_sha256','rgb_sha256','alpha_sha256','manifest_sha256','policy_fingerprint'):
            with self.subTest(field=field):
                self.assertNotEqual(original,self.key(pixels={**self.pixels,field:'f'*64}))

    def test_alias_cloud_unknown_digest_and_unpinned_model_are_not_admitted(self):
        for change in ({'model':'qwen3-vl:8b'}, {'provider':'cloud'}, {'version':''},
                       {'version':'f'*64}, {'model':'gemma3:12b-it-q4_K_M'}, {'endpoint':''},
                       {'endpoint':'http://example.com:11434'}):
            with self.subTest(change=change),self.assertRaises((ValueError,KeyError)):
                self.key(identity={**self.identity,**change})

    def test_invalid_or_absent_material_hash_never_forms_a_budget_key(self):
        for field in ('source_sha256','rgb_sha256','alpha_sha256','manifest_sha256','policy_fingerprint'):
            with self.subTest(field=field),self.assertRaises((ValueError,KeyError)):
                changed=copy.deepcopy(self.pixels);changed[field]='';self.key(pixels=changed)


if __name__=='__main__':unittest.main()
