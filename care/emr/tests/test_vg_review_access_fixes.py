"""Codex review findings 1 and 14 (AIIMS-RPC-AI/ohc_plans#13): drafts and personal forms
must not be readable outside the caller's scope."""

from uuid import uuid4

from django.urls import reverse
from model_bakery import baker

from care.emr.models.questionnaire import FormSubmission, Questionnaire
from care.security.permissions.encounter import EncounterPermissions
from care.security.permissions.patient import PatientPermissions
from care.security.permissions.questionnaire import QuestionnairePermissions
from care.utils.tests.base import CareAPITestBase


class PatientDraftListScopeTests(CareAPITestBase):
    """Finding 1: listing a patient's drafts must not return other encounters' drafts."""

    def setUp(self):
        super().setUp()
        self.user = self.create_user()
        self.client.force_authenticate(self.user)
        self.patient = self.create_patient()
        facility = self.create_facility(user=self.user)
        self.department = self.create_facility_organization(facility=facility)
        role = self.create_role_with_permissions(
            [
                PatientPermissions.can_submit_patient_questionnaire.name,
                EncounterPermissions.can_submit_encounter_questionnaire.name,
            ]
        )
        self.attach_role_facility_organization_user(self.department, self.user, role)
        self.own_encounter = self.create_encounter(
            patient=self.patient, facility=facility, organization=self.department
        )
        # The same patient seen in another facility, where the user has no role.
        other_facility = self.create_facility(user=self.create_user())
        self.other_encounter = self.create_encounter(
            patient=self.patient,
            facility=other_facility,
            organization=self.create_facility_organization(facility=other_facility),
        )
        self.questionnaire = baker.make(Questionnaire, slug=f"q-{uuid4()}")

    def draft(self, encounter=None):
        return baker.make(
            FormSubmission,
            questionnaire=self.questionnaire,
            patient=self.patient,
            encounter=encounter,
            status="draft",
            response_dump={"answer": "synthetic"},
        )

    def test_patient_list_hides_drafts_of_encounters_the_user_cannot_access(self):
        visible = {self.draft(), self.draft(self.own_encounter)}
        self.draft(self.other_encounter)
        response = self.client.get(
            reverse("form_submission-list"), {"patient": self.patient.external_id}
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            {r["id"] for r in response.json()["results"]},
            {str(d.external_id) for d in visible},
        )

    def test_superuser_still_sees_every_draft(self):
        self.draft(self.other_encounter)
        self.client.force_authenticate(self.create_super_user())
        response = self.client.get(
            reverse("form_submission-list"), {"patient": self.patient.external_id}
        )
        self.assertEqual(len(response.json()["results"]), 1)


class PersonalQuestionnaireRetrieveTests(CareAPITestBase):
    """Finding 14: a personal form is readable by its creator only."""

    def setUp(self):
        super().setUp()
        admin = self.create_super_user()
        self.facility = self.create_facility(user=admin)
        self.owner = self.create_user()
        self.colleague = self.create_user()
        role = self.create_role_with_permissions(
            [
                QuestionnairePermissions.can_write_questionnaire.name,
                QuestionnairePermissions.can_read_questionnaire.name,
            ]
        )
        for user in (self.owner, self.colleague):
            self.attach_role_facility_organization_user(
                self.facility.default_internal_organization, user, role
            )
        self.client.force_authenticate(self.owner)
        response = self.client.post(
            reverse("questionnaire-list"),
            {
                "auth_context": "user",
                "facility": str(self.facility.external_id),
                "slug": f"personal-{uuid4()}",
                "title": "My OPD template",
                "status": "draft",
                "subject_type": "encounter",
                "questions": [
                    {
                        "id": str(uuid4()),
                        "link_id": "n",
                        "text": "Notes",
                        "type": "text",
                    }
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.url = reverse(
            "questionnaire-detail", kwargs={"external_id": response.data["id"]}
        )

    def test_owner_can_read_it(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_colleague_in_the_same_facility_cannot(self):
        self.client.force_authenticate(self.colleague)
        self.assertEqual(self.client.get(self.url).status_code, 403)


NOTE_ID = str(uuid4())


class SubmitScopeTests(CareAPITestBase):
    """Finding 7: a form can be submitted only by those who may open it, so a form owned
    by an investigators organisation (the clinical-trial SAE report) is theirs alone."""

    def setUp(self):
        super().setUp()
        facility = self.create_facility(user=self.create_super_user())
        self.facility = facility
        self.clinic = self.create_facility_organization(facility=facility)
        self.trials = self.create_facility_organization(facility=facility)
        role = self.create_role_with_permissions(
            [
                QuestionnairePermissions.can_read_questionnaire.name,
                EncounterPermissions.can_submit_encounter_questionnaire.name,
            ]
        )
        self.clinician = self.create_user()
        self.investigator = self.create_user()
        for user in (self.clinician, self.investigator):
            self.attach_role_facility_organization_user(self.clinic, user, role)
        self.attach_role_facility_organization_user(
            self.trials, self.investigator, role
        )
        self.patient = self.create_patient()
        self.encounter = self.create_encounter(
            patient=self.patient, facility=facility, organization=self.clinic
        )

    def form(self, **scope):
        return baker.make(
            Questionnaire,
            slug=f"q-{uuid4()}",
            status="active",
            subject_type="encounter",
            facility=self.facility,
            questions=[
                {"id": NOTE_ID, "link_id": "n", "text": "Notes", "type": "text"}
            ],
            **scope,
        )

    def submit(self, user, questionnaire):
        self.client.force_authenticate(user)
        return self.client.post(
            reverse(
                "questionnaire-submit",
                kwargs={"external_id": questionnaire.external_id},
            ),
            {
                "resource_id": str(self.encounter.external_id),
                "encounter": str(self.encounter.external_id),
                "patient": str(self.patient.external_id),
                "results": [
                    {"question_id": NOTE_ID, "values": [{"value": "Synthetic"}]}
                ],
            },
            format="json",
        )

    def trials_form(self):
        return self.form(
            auth_context="facility_organization", facility_organization=self.trials
        )

    def test_clinician_outside_the_owner_org_cannot_submit(self):
        self.assertEqual(
            self.submit(self.clinician, self.trials_form()).status_code, 403
        )

    def test_investigator_can_submit(self):
        response = self.submit(self.investigator, self.trials_form())
        self.assertEqual(response.status_code, 200, response.data)

    def test_facility_wide_form_still_open_to_clinicians(self):
        response = self.submit(self.clinician, self.form(auth_context="facility"))
        self.assertEqual(response.status_code, 200, response.data)
