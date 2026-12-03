from datetime import timedelta
from types import SimpleNamespace

from django.urls import reverse
from model_bakery import baker

from care.emr.models.condition import Condition
from care.emr.models.procedure import Procedure
from care.emr.models.questionnaire import Questionnaire, QuestionnaireResponse
from care.emr.resources.questionnaire.utils import convert_to_observation_spec
from care.emr.resources.questionnaire_response.spec import (
    QuestionnaireSubmitResult,
    QuestionnaireSubmitResultValue,
)
from care.emr.resources.questionnaire_response_template.spec import (
    QuestionnaireResponseTemplateCreateSpec,
)
from care.utils.tests.base import CareAPITestBase
from care.utils.time_util import care_now


class StructuredEnteredInErrorCascadeTests(CareAPITestBase):
    def setUp(self):
        super().setUp()
        self.user = self.create_super_user()
        self.client.force_authenticate(user=self.user)
        self.patient = self.create_patient()
        facility = self.create_facility(user=self.user)
        self.encounter = self.create_encounter(
            patient=self.patient,
            facility=facility,
            organization=self.create_facility_organization(facility=facility),
        )

    def _mark_error(self, response):
        url = reverse(
            "questionnaire-response-detail",
            kwargs={
                "patient_external_id": self.patient.external_id,
                "external_id": response.external_id,
            },
        )
        return self.client.put(url, {"status": "entered_in_error"}, format="json")

    def _response(self, record_type, record, submit_type="CREATE"):
        return QuestionnaireResponse.objects.create(
            subject_id=self.patient.external_id,
            patient=self.patient,
            structured_responses={
                record_type: {"submit_type": submit_type, "id": str(record.external_id)}
            },
            structured_response_type=record_type,
            created_by=self.user,
            updated_by=self.user,
        )

    def test_create_response_cascades_to_condition(self):
        condition = baker.make(
            Condition, patient=self.patient, verification_status="confirmed"
        )
        other = baker.make(
            Condition, patient=self.patient, verification_status="confirmed"
        )
        response = self._response("diagnosis", condition)
        self.assertEqual(self._mark_error(response).status_code, 200)
        condition.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(condition.verification_status, "entered_in_error")
        self.assertEqual(other.verification_status, "confirmed")

    def test_create_response_cascades_to_procedure_status(self):
        procedure = baker.make(
            Procedure,
            patient=self.patient,
            encounter=self.encounter,
            status="completed",
        )
        response = self._response("procedure", procedure)
        self.assertEqual(self._mark_error(response).status_code, 200)
        procedure.refresh_from_db()
        self.assertEqual(procedure.status, "entered_in_error")

    def test_update_response_does_not_cascade(self):
        condition = baker.make(
            Condition, patient=self.patient, verification_status="confirmed"
        )
        response = self._response("symptom", condition, submit_type="UPDATE")
        self.assertEqual(self._mark_error(response).status_code, 200)
        condition.refresh_from_db()
        self.assertEqual(condition.verification_status, "confirmed")


class TemplateQuestionnaireSlugTests(CareAPITestBase):
    def test_slug_with_old_revision_resolves_to_latest(self):
        current = baker.make(Questionnaire, slug="dup-slug", latest_revision=None)
        baker.make(Questionnaire, slug="dup-slug", latest_revision=current)
        spec = QuestionnaireResponseTemplateCreateSpec.model_construct(
            questionnaire="dup-slug", facility=None, template_data={}
        )
        obj = SimpleNamespace(template_data={})
        # Calls only the questionnaire lookup path; superclass hook is a no-op here.
        spec.perform_extra_deserialization(is_update=False, obj=obj)
        self.assertEqual(obj.questionnaire, current)


class RepeatingObservationTests(CareAPITestBase):
    def test_repeating_question_keeps_every_answer_and_metadata(self):
        qid = "9358475e-b6f3-4a59-a88d-4b4e66222879"
        taken = care_now() - timedelta(days=1)
        question = {
            "id": qid,
            "type": "string",
            "code": {"system": "s", "code": "c", "display": "d"},
            "repeats": True,
        }
        result = QuestionnaireSubmitResult(
            question_id=qid,
            values=[
                QuestionnaireSubmitResultValue(value="a"),
                QuestionnaireSubmitResultValue(value="b"),
            ],
            body_site={"system": "s", "code": "bs", "display": "Arm"},
            method={"system": "s", "code": "m", "display": "Manual"},
            taken_at=taken,
        )
        observations = convert_to_observation_spec(
            {"questions": [question]}, {qid: result}
        )
        self.assertEqual([o["value"]["value"] for o in observations], ["a", "b"])
        self.assertEqual(len({o["id"] for o in observations}), 2)
        for o in observations:
            self.assertEqual(o["body_site"]["code"], "bs")
            self.assertEqual(o["method"]["code"], "m")
            self.assertEqual(o["effective_datetime"], taken)
