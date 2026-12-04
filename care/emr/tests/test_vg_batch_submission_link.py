from django.test import TestCase, override_settings
from django.urls import path, reverse
from model_bakery import baker
from rest_framework.response import Response
from rest_framework.test import APIClient
from rest_framework.views import APIView

from care.emr.api.viewsets.batch_request import BatchRequestView
from care.emr.models.questionnaire import (
    FormSubmission,
    Questionnaire,
    QuestionnaireResponse,
)
from care.utils.tests.base import CareAPITestBase


class CreateResponseStep(APIView):
    """Stands in for the note submit and the structured upserts of one fill-page batch."""

    authentication_classes = ()
    permission_classes = ()

    def post(self, request):
        patient = CurrentPatient.current
        kind = request.data["kind"]
        QuestionnaireResponse.objects.create(
            subject_id=patient.external_id,
            patient=patient,
            questionnaire_id=request.data.get("questionnaire")
            if kind == "note"
            else None,
            structured_response_type=None if kind == "note" else "diagnosis",
            form_submission_id=request.data.get("form_submission"),
        )
        return Response({}, status=request.data.get("status_code", 200))


class CurrentPatient:
    """The test's patient, set per test (the step view is shared)."""

    current = None


urlpatterns = [
    path(
        "batch-link-tests/",
        BatchRequestView.as_view({"post": "create"}),
        name="link-batch",
    ),
    path("batch-link-tests/step/", CreateResponseStep.as_view(), name="link-step"),
]


@override_settings(ROOT_URLCONF=__name__)
class BatchSubmissionLinkTests(TestCase):
    def setUp(self):
        self.user = baker.make("users.User", is_superuser=True)
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)
        CurrentPatient.current = baker.make("emr.Patient")
        self.questionnaire = baker.make(Questionnaire)

    def step(self, kind, **body):
        if kind == "note":
            body.setdefault("questionnaire", self.questionnaire.pk)
        return {
            "url": reverse("link-step"),
            "method": "POST",
            "reference_id": f"{kind}-{len(body)}",
            "body": {"kind": kind, **body},
        }

    def batch(self, *steps):
        return self.client.post(
            reverse("link-batch"), {"requests": list(steps)}, format="json"
        )

    def links(self):
        return list(
            QuestionnaireResponse.objects.order_by("id").values_list(
                "form_submission_id", flat=True
            )
        )

    def test_note_and_its_structured_records_share_one_submission(self):
        self.assertEqual(
            self.batch(
                self.step("structured"), self.step("structured"), self.step("note")
            ).status_code,
            200,
        )
        links = self.links()
        self.assertEqual(len(set(links)), 1)
        submission = FormSubmission.objects.get(pk=links[0])
        self.assertEqual(submission.status, "submitted")
        self.assertEqual(submission.questionnaire_id, self.questionnaire.pk)

    def test_continued_draft_is_reused(self):
        draft = baker.make(
            FormSubmission,
            questionnaire=self.questionnaire,
            patient=CurrentPatient.current,
            status="draft",
        )
        self.batch(self.step("structured"), self.step("note", form_submission=draft.pk))
        self.assertEqual(self.links(), [draft.pk, draft.pk])
        self.assertEqual(FormSubmission.objects.count(), 1)

    def test_nothing_linked_without_exactly_one_note(self):
        self.batch(self.step("structured"), self.step("structured"))
        other = baker.make(Questionnaire)
        self.batch(
            self.step("structured"),
            self.step("note"),
            self.step("note", questionnaire=other.pk),
        )
        self.batch(self.step("note"))
        self.assertEqual(set(self.links()), {None})
        self.assertFalse(FormSubmission.objects.exists())

    def test_failed_batch_links_nothing(self):
        self.assertEqual(
            self.batch(
                self.step("structured"), self.step("note", status_code=400)
            ).status_code,
            400,
        )
        self.assertFalse(FormSubmission.objects.exists())

    def test_responses_outside_a_batch_are_not_collected(self):
        self.batch(self.step("structured"), self.step("note"))
        baker.make(
            QuestionnaireResponse,
            patient=CurrentPatient.current,
            subject_id=CurrentPatient.current.external_id,
        )
        self.assertEqual(self.links()[-1], None)


class SubmissionReadAndStatusTests(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.user = self.create_super_user()
        self.client.force_authenticate(user=self.user)
        self.patient = self.create_patient()
        questionnaire = baker.make(Questionnaire)
        self.submission = baker.make(
            FormSubmission,
            questionnaire=questionnaire,
            patient=self.patient,
            status="submitted",
        )
        common = {
            "subject_id": self.patient.external_id,
            "patient": self.patient,
            "form_submission": self.submission,
            "created_by": self.user,
            "updated_by": self.user,
        }
        self.note = QuestionnaireResponse.objects.create(
            questionnaire=questionnaire, **common
        )
        self.sibling = QuestionnaireResponse.objects.create(
            structured_response_type="diagnosis", **common
        )

    def url(self, response=None):
        kwargs = {"patient_external_id": self.patient.external_id}
        if response:
            kwargs["external_id"] = response.external_id
            return reverse("questionnaire-response-detail", kwargs=kwargs)
        return reverse("questionnaire-response-list", kwargs=kwargs)

    def test_list_filters_and_exposes_the_submission(self):
        data = self.client.get(
            self.url(), {"form_submission": self.submission.external_id}
        ).json()
        self.assertEqual(
            {r["id"] for r in data["results"]},
            {str(self.note.external_id), str(self.sibling.external_id)},
        )
        self.assertEqual(
            {r["form_submission"] for r in data["results"]},
            {str(self.submission.external_id)},
        )

    def test_marking_the_note_leaves_its_records_alone(self):
        # Amend marks the original note too; voiding its records is the clinician's explicit choice.
        self.assertEqual(
            self.client.put(
                self.url(self.note), {"status": "entered_in_error"}, format="json"
            ).status_code,
            200,
        )
        self.sibling.refresh_from_db()
        self.assertEqual(self.sibling.status, "completed")
