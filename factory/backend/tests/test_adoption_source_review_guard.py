"""A verified adoption resolves only its exact background unknown for source review."""
import copy
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException

from app.integrations.source_review import SourceWatermarkReview
from test_runtime_adoption_canonical import CanonicalRuntimeAdoptionTests


class AdoptionSourceReviewGuardTests(CanonicalRuntimeAdoptionTests):
    def check_guard(self, state):
        collector = SimpleNamespace(_verified_source_origin=Mock(side_effect=RuntimeError('SOURCE_GUARD_PASSED')))
        reviewer = SourceWatermarkReview(SimpleNamespace(state=lambda: state), SimpleNamespace(storage_root=self.root), collector, vidbee=object())
        return reviewer._evidence('task-1', allow_active=True)

    def test_verified_original_unknown_passes_guard(self):
        with self.assertRaisesRegex(RuntimeError, 'SOURCE_GUARD_PASSED'):
            self.check_guard(self.state)

    def test_other_unknown_and_unconsumed_or_changed_proof_remain_blocked(self):
        cases=[]
        extra=copy.deepcopy(self.state);extra['runs'].append(dict(extra['runs'][0],id='other-unknown'));cases.append(extra)
        pending=copy.deepcopy(self.state);pending['tasks'][0]['context']['production']['existing_background_adoption']['status']='PENDING_CAPTURE';cases.append(pending)
        changed=copy.deepcopy(self.state);changed['reviews'][0]['status']='rejected';cases.append(changed)
        foreign=copy.deepcopy(self.state);foreign['runs'][0]['id']='different-run';cases.append(foreign)
        for index,state in enumerate(cases):
            with self.subTest(index=index),self.assertRaises(HTTPException) as caught:
                self.check_guard(state)
            self.assertIn('UNKNOWN_EXTERNAL_REQUEST', caught.exception.detail)
