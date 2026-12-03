"""Documents waiting on my approval: one definition (walk 2026-12-02, Z4).

The dashboard's count and the list it links to each kept a looser copy of the rule
than the approvals inbox, so the count read 2 beside a list of 1. Both now use
pending_approvals_for, which leaves out a request I raised myself.
"""
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType

from Tracker.models import ApprovalRequest, Approval_Type, Documents
from Tracker.services.core.approval import add_approver
from Tracker.tests.base import TenantTestCase


class DocumentsNeedsMyApprovalTests(TenantTestCase):
    def setUp(self):
        super().setUp()
        self.grant_tenant_permissions(self.user_a, self.tenant_a, ['view_documents', 'full_tenant_access'])
        self.authenticate_as(self.user_a, self.tenant_a)
        self.other = get_user_model().objects.create_user(
            username='other-z4', email='o@z4.test', password='x', tenant=self.tenant_a)
        self._n = 0

    def _request(self, requester, approver):
        self._n += 1
        doc = Documents.objects.create(tenant=self.tenant_a, file_name=f'WI-{self._n}.pdf',
                                       status='UNDER_REVIEW')
        ar = ApprovalRequest.objects.create(
            tenant=self.tenant_a, approval_number=f'APR-Z4-{self._n}',
            approval_type=Approval_Type.DOCUMENT_RELEASE, requested_by=requester,
            content_type=ContentType.objects.get_for_model(Documents), object_id=str(doc.pk))
        add_approver(ar, approver, is_required=True)
        return doc

    def test_the_count_and_the_list_agree_and_leave_out_my_own_request(self):
        mine_to_decide = self._request(self.other, self.user_a)
        self._request(self.user_a, self.user_a)       # my own request: not mine to decide
        stats = self.client.get('/api/Documents/stats/').json()
        listed = self.client.get('/api/Documents/', {'needs_my_approval': 'true'}).json()
        self.assertEqual([r['id'] for r in listed['results']], [str(mine_to_decide.pk)])
        self.assertEqual(stats['needs_my_approval'], 1)
