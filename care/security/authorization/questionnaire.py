from django.db.models import Exists, OuterRef, Q

from care.emr.models.organization import (
    FacilityOrganization,
    FacilityOrganizationUser,
    OrganizationUser,
)
from care.emr.models.questionnaire import QuestionnaireFacilityOrganization
from care.security.authorization.base import (
    AuthorizationController,
    AuthorizationHandler,
)
from care.security.permissions.questionnaire import QuestionnairePermissions


class QuestionnaireAccess(AuthorizationHandler):
    def can_access_facility_questionnaire(
        self, user, facility, questionnaire, read_only
    ):
        """
        Permission to access a questionnaire for a specific facility
        """
        if read_only:
            return self.get_filtered_questionnaires(
                type(questionnaire).objects.filter(id=questionnaire.id), user
            ).exists()
        permission = [QuestionnairePermissions.can_write_questionnaire.name]
        return self.check_permission_in_facility_organization(
            permission, user, facility=facility, root=True
        )

    def can_access_facility_organization_questionnaire(
        self, user, facility_organization, read_only
    ):
        """
        Permission to access a questionnaire for a specific facility
        """
        chain = [*facility_organization.parent_cache, facility_organization.id]
        if read_only:
            if user.is_superuser:
                return True
            member_orgs, scope, _ = self._questionnaire_read_scope(user)
            # Members of the owner org, its ancestors and its descendants.
            return facility_organization.id in scope or bool(set(chain) & member_orgs)
        return self.check_permission_in_facility_organization(
            [QuestionnairePermissions.can_write_questionnaire.name],
            user,
            facility=facility_organization.facility,
            orgs=chain,
        )

    def can_access_user_questionnaire_in_faciltiy(self, user, facility, read_only):
        """
        Permission to write a questionnaire for a specific facility as a user
        """
        if read_only:
            permission = [QuestionnairePermissions.can_read_questionnaire.name]
        else:
            permission = [QuestionnairePermissions.can_write_questionnaire.name]
        return self.check_permission_in_facility_organization(
            permission,
            user,
            facility=facility,
        )

    def can_read_questionnaire(self, user, org=None):
        return self.check_permission_in_organization(
            [QuestionnairePermissions.can_read_questionnaire.name], user, org
        )

    def can_write_questionnaire(self, user, org=None):
        if org:
            org = [org]
        return self.check_permission_in_organization(
            [QuestionnairePermissions.can_write_questionnaire.name], user, org
        )

    def can_write_questionnaire_obj(self, user, questionnaire):
        return self.check_permission_in_organization(
            [QuestionnairePermissions.can_write_questionnaire.name],
            user,
            questionnaire.organization_cache,
        )

    def can_submit_questionnaire_obj(self, user, questionnaire):
        return self.check_permission_in_organization(
            [QuestionnairePermissions.can_submit_questionnaire.name],
            user,
            questionnaire.organization_cache,
        )

    def _questionnaire_read_scope(self, user):
        """
        The facility orgs where the user can read questionnaires; those orgs plus
        their ancestors and their facilities' root orgs; and those facilities. A
        questionnaire owned by (or shared with) an org in the second set is visible,
        so a unit sees its department's and the facility's questionnaires. Sibling
        orgs share an ancestor but never see each other's. Root orgs are added
        explicitly because departments are often top-level, not under the root.
        """
        roles = self.get_role_from_permissions(
            [QuestionnairePermissions.can_read_questionnaire.name]
        )
        member_orgs, scope, facilities = set(), set(), set()
        for org_id, parents, facility_id in FacilityOrganizationUser.objects.filter(
            user=user, role_id__in=roles
        ).values_list(
            "organization_id", "organization__parent_cache", "organization__facility_id"
        ):
            member_orgs.add(org_id)
            scope.update([org_id, *(parents or [])])
            facilities.add(facility_id)
        scope.update(
            FacilityOrganization.objects.filter(
                org_type="root", facility_id__in=facilities
            ).values_list("id", flat=True)
        )
        return member_orgs, scope, facilities

    def get_filtered_questionnaires(self, qs, user):
        if user.is_superuser:
            return qs
        roles = self.get_role_from_permissions(
            [QuestionnairePermissions.can_read_questionnaire.name]
        )
        organization_ids = list(
            OrganizationUser.objects.filter(user=user, role_id__in=roles).values_list(
                "organization_id", flat=True
            )
        )
        member_orgs, scope, facilities = self._questionnaire_read_scope(user)
        shared_orgs = QuestionnaireFacilityOrganization.objects.filter(
            questionnaire=OuterRef("pk")
        )
        return qs.filter(
            Q(organization_cache__overlap=organization_ids)
            # Owner org, or an org it is shared with, is the user's org or below it.
            | Q(internal_organization_cache__overlap=list(member_orgs))
            # Owner org is the user's org or above it.
            | Q(facility_organization_id__in=scope)
            | Exists(shared_orgs.filter(organization_id__in=scope))
            # A facility questionnaire shared with no org is facility-wide.
            | (
                Q(auth_context="facility", facility_id__in=facilities)
                & ~Exists(shared_orgs)
            )
            | Q(auth_context="user", created_by=user)
        )


AuthorizationController.register_internal_controller(QuestionnaireAccess)
