import importlib.util,unittest
from pathlib import Path
SOURCE=Path(__file__).resolve().parents[1]/'app/integrations/factory_shadowbot_chatgpt.py'
spec=importlib.util.spec_from_file_location('tail_ack_handler',SOURCE);H=importlib.util.module_from_spec(spec);spec.loader.exec_module(H)
class RetainedTailTests(unittest.TestCase):
 def setUp(self):
  self.request={'instruction':'exact approved prompt','chatgpt_url':'https://chatgpt.com/c/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'}
  self.baseline={'url':self.request['chatgpt_url'],'turn_keys':['hotel','bath','other','quota','adopted'],'matches':[],'duplicate_turn_keys':False}
 def history(self,keys,new='new'):
  return {'url':self.request['chatgpt_url'],'turn_keys':keys,'matches':[{'turn_key':new,'prompt_exact_count':1,'instruction_normalized':self.request['instruction']}],'duplicate_turn_keys':False}
 def test_virtualized_prefix_retains_nonempty_suffix_and_unique_new_prompt(self):
  self.assertEqual(H._retry_new_ack(self.baseline,self.history(['quota','adopted','new']),self.request),'new')
 def test_single_last_anchor_and_full_baseline_are_both_supported(self):
  for keys in (['adopted','new'],self.baseline['turn_keys']+['new']):self.assertEqual(H._retry_new_ack(self.baseline,self.history(keys),self.request),'new')
 def test_missing_anchor_gaps_reorder_or_old_baseline_after_anchor_fail_closed(self):
  for keys in (['quota','new'],['other','adopted','new'],['adopted','quota','new'],['quota','other','adopted','new'],['unknown','adopted','new']):
   with self.subTest(keys=keys),self.assertRaises(ValueError):H._retry_new_ack(self.baseline,self.history(keys),self.request)
 def test_original_turn_duplicate_fresh_prompts_and_ambiguous_text_rejected(self):
  old=H.APPROVED_RETRY_ORIGINAL_TURN
  with self.assertRaises(ValueError):H._retry_new_ack(self.baseline,self.history(['adopted',old],old),self.request)
  h=self.history(['adopted','new','second']);h['matches'].append({'turn_key':'second','prompt_exact_count':1,'instruction_normalized':self.request['instruction']})
  with self.assertRaises(ValueError):H._retry_new_ack(self.baseline,h,self.request)
  h=self.history(['adopted','new']);h['matches'][0]['prompt_exact_count']=2
  with self.assertRaises(ValueError):H._retry_new_ack(self.baseline,h,self.request)
if __name__=='__main__':unittest.main()
