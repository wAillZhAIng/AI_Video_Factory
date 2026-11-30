"""The catalogue describes a plan; it never grants retry permission."""
import copy
import importlib.util
import os
import unittest
from pathlib import Path

path=Path(os.environ.get('FACTORY_STAGED_REPAIR_CATALOG',str(Path(__file__).resolve().parents[1]/'app/integrations/background_repair.py')))
spec=importlib.util.spec_from_file_location('staged_explicit_catalog',path)
catalog=importlib.util.module_from_spec(spec);spec.loader.exec_module(catalog)

class ExplicitRetryCatalogueTests(unittest.TestCase):
    def test_explicit_new_submit_is_distinct_from_original_lookup_and_unknown_hold(self):
        plan={'action':'RETRY_EXPLICIT_BG10_ONCE','status':'READY_TO_REPAIR','error_code':'UNKNOWN_EXTERNAL_REQUEST','can_auto_repair':True}
        result=catalog.matched_repair(plan)
        self.assertEqual(result['known_bug_id'],'BG-RPA-EXPLICIT-RISK-ONCE')
        self.assertIn('独立提交一次',result['repair_strategy'])
        self.assertIn('结果未知不重发',result['repair_strategy'])
        self.assertNotEqual(result['known_bug_id'],catalog.matched_repair({'action':'RECOVER_BOUND_BACKGROUND','download_proof':{'lookup_only':True}})['known_bug_id'])

    def test_label_cannot_upgrade_unapproved_or_blocked_plan(self):
        for status in ('WAITING_MANUAL','BLOCKED','RUNNING'):
            plan={'action':'RETRY_EXPLICIT_BG10_ONCE','status':status,'can_auto_repair':False,'accepted':False}
            before=copy.deepcopy(plan);result=catalog.matched_repair(plan)
            self.assertEqual(plan,before)
            for key in ('status','can_auto_repair','accepted'):self.assertEqual(result[key],plan[key])

if __name__=='__main__':unittest.main()
