from django.urls import reverse
from model_bakery import baker

from care.emr.models.questionnaire import (
    Questionnaire,
    QuestionnaireFacilityOrganization,
    QuestionnaireResponseTemplate,
)
from care.security.authorization import AuthorizationController
from care.security.permissions.questionnaire import QuestionnairePermissions
from care.utils.tests.base import CareAPITestBase


class QuestionnaireInheritanceTests(CareAPITestBase):
    """Lower orgs see questionnaires owned by higher orgs; siblings never leak."""

    def setUp(self):
        super().setUp()
        self.admin = self.create_super_user()
        self.facility = self.create_facility(user=self.admin)
        self.root = self.facility.default_internal_organization
        self.dept = self.create_facility_organization(
            facility=self.facility, parent=self.root, org_type="dept", name="Eye"
        )
        self.unit = self.create_facility_organization(
            facility=self.facility, parent=self.dept, org_type="team", name="Retina"
        )
        self.sibling = self.create_facility_organization(
            facility=self.facility, parent=self.root, org_type="dept", name="Cardio"
        )
        # Departments created through the API are top-level, not under the root org.
        self.top = self.create_facility_organization(
            facility=self.facility, parent=None, org_type="dept", name="Top-level"
        )
        self.role = self.create_role_with_permissions(
            [QuestionnairePermissions.can_read_questionnaire.name]
        )
        self.users = {}
        for name, org in (
            ("dept", self.dept),
            ("unit", self.unit),
            ("sibling", self.sibling),
            ("top", self.top),
        ):
            user = self.create_user()
            self.attach_role_facility_organization_user(org, user, self.role)
            self.users[name] = user

    def make(self, **kwargs):
        questionnaire = baker.make(
            Questionnaire,
            **(
                {
                    "facility": self.facility,
                    "subject_type": "encounter",
                    "status": "active",
                    "questions": [],
                    "created_by": self.admin,
                    "updated_by": self.admin,
                }
                | kwargs
            ),
        )
        questionnaire.sync_facility_org_cache()
        return questionnaire

    def visible_to(self, questionnaire):
        qs = Questionnaire.objects.filter(id=questionnaire.id)
        return {
            name
            for name, user in self.users.items()
            if AuthorizationController.call("get_filtered_questionnaires", qs, user)
            .filter(id=questionnaire.id)
            .exists()
        }

    def can_retrieve(self, name, questionnaire):
        user = self.users[name]
        if questionnaire.auth_context == "facility_organization":
            return AuthorizationController.call(
                "can_access_facility_organization_questionnaire",
                user,
                questionnaire.facility_organization,
                read_only=True,
            )
        return AuthorizationController.call(
            "can_access_facility_questionnaire",
            user,
            self.facility,
            questionnaire,
            read_only=True,
        )

    def assert_visible(self, questionnaire, names):
        self.assertEqual(self.visible_to(questionnaire), names)
        for name in self.users:
            self.assertEqual(
                self.can_retrieve(name, questionnaire), name in names, name
            )

    def test_department_questionnaire_visible_to_its_units(self):
        q = self.make(
            auth_context="facility_organization", facility_organization=self.dept
        )
        self.assert_visible(q, {"dept", "unit"})

    def test_root_owned_questionnaire_is_institute_wide(self):
        q = self.make(
            auth_context="facility_organization", facility_organization=self.root
        )
        self.assert_visible(q, {"dept", "unit", "sibling", "top"})

    def test_list_and_retrieve_over_http(self):
        q = self.make(
            auth_context="facility_organization", facility_organization=self.dept
        )
        detail = reverse("questionnaire-detail", kwargs={"external_id": q.external_id})
        for name, allowed in (("unit", True), ("sibling", False)):
            self.client.force_authenticate(self.users[name])
            listed = self.client.get(
                reverse("questionnaire-list"), {"facility": self.facility.external_id}
            )
            self.assertEqual(listed.status_code, 200, listed.data)
            ids = {r["id"] for r in listed.data["results"]}
            self.assertEqual(str(q.external_id) in ids, allowed, name)
            got = self.client.get(detail)
            self.assertEqual(got.status_code, 200 if allowed else 403, name)

    def test_unit_questionnaire_visible_to_its_department(self):
        q = self.make(
            auth_context="facility_organization", facility_organization=self.unit
        )
        self.assert_visible(q, {"dept", "unit"})

    def test_facility_questionnaire_without_orgs_is_facility_wide(self):
        q = self.make(auth_context="facility")
        self.assert_visible(q, {"dept", "unit", "sibling", "top"})

    def test_facility_questionnaire_shared_with_dept_reaches_its_units_only(self):
        q = self.make(auth_context="facility")
        QuestionnaireFacilityOrganization.objects.create(
            questionnaire=q, organization=self.dept
        )
        q.sync_facility_org_cache()
        self.assert_visible(q, {"dept", "unit"})

    def test_saved_templates_inherit_from_ancestor_orgs(self):
        template = baker.make(
            QuestionnaireResponseTemplate,
            facility=self.facility,
            facility_organizations=[self.dept.id],
            users=[],
            created_by=self.admin,
        )
        url = reverse("questionnaire_response_template-list")
        for name, expected in (
            ("unit", True),
            ("dept", True),
            ("sibling", False),
            ("top", False),
        ):
            self.client.force_authenticate(self.users[name])
            ids = {r["id"] for r in self.client.get(url).data.get("results", [])}
            self.assertEqual(str(template.external_id) in ids, expected, name)

    def test_saved_template_names_its_questionnaire_by_id(self):
        # Two doctors' personal forms share a slug: a slug is unique per creator only.
        mine = self.make(slug="op-note", auth_context="user", created_by=self.admin)
        self.make(slug="op-note", auth_context="user", created_by=self.users["dept"])
        url = reverse("questionnaire_response_template-list")
        self.client.force_authenticate(self.admin)

        def save(key):
            return self.client.post(
                url,
                {
                    "name": "Usual",
                    "template_data": {"questionnaire": []},
                    "questionnaire": key,
                    "facility": str(self.facility.external_id),
                    "users": [self.admin.username],
                    "facility_organizations": [],
                },
                format="json",
            )

        self.assertEqual(save("op-note").status_code, 400)  # ambiguous, not a 500
        res = save(str(mine.external_id))
        self.assertEqual(res.status_code, 200, res.content)
        listed = self.client.get(url, {"questionnaire": str(mine.external_id)})
        self.assertEqual([r["id"] for r in listed.data["results"]], [res.data["id"]])

    def test_list_filters_by_owning_department(self):
        dept_form = self.make(
            auth_context="facility_organization", facility_organization=self.dept
        )
        self.make(auth_context="facility_organization", facility_organization=self.unit)
        self.client.force_authenticate(self.admin)
        res = self.client.get(
            reverse("questionnaire-list"),
            {"facility_organization": str(self.dept.external_id)},
        )
        self.assertEqual(
            [r["id"] for r in res.data["results"]], [str(dept_form.external_id)]
        )
