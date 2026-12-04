from contextvars import ContextVar

from django.conf import settings
from django.db import transaction
from django.db.models.signals import post_save
from drf_spectacular.utils import extend_schema
from pydantic import BaseModel, Field
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from care.emr.api.viewsets.base import emr_exception_handler
from care.emr.models.questionnaire import FormSubmission, QuestionnaireResponse
from care.emr.resources.form_submission.spec import FormSubmissionStatusChoices
from care.emr.utils.batch_requests import execute_batch_requests

# Responses created by the batch being run, so one submission's note and the records
# its structured sections created (diagnoses, prescriptions...) can be linked together.
_batch_responses: ContextVar[list | None] = ContextVar("batch_responses", default=None)


def _collect_batch_response(sender, instance, created, raw=False, **kwargs):
    collected = _batch_responses.get()
    if created and not raw and collected is not None:
        collected.append(instance.pk)


post_save.connect(
    _collect_batch_response,
    sender=QuestionnaireResponse,
    dispatch_uid="care_batch_collect_responses",
)


def link_submission(response_pks):
    """
    Link a batch's responses to one FormSubmission, so marking the note entered in error
    can offer its structured records too. Only when the batch made exactly one note:
    a multi-form batch can't say which note a structured record belongs to.
    """
    responses = list(QuestionnaireResponse.objects.filter(pk__in=response_pks))
    notes = [r for r in responses if r.questionnaire_id]
    if len(notes) != 1 or len(responses) < 2:  # noqa: PLR2004
        return
    note = notes[0]
    submission = note.form_submission or FormSubmission.objects.create(
        questionnaire_id=note.questionnaire_id,
        patient_id=note.patient_id,
        encounter_id=note.encounter_id,
        status=FormSubmissionStatusChoices.submitted.value,
        created_by=note.created_by,
        updated_by=note.created_by,
    )
    # update() skips save signals: these rows were just written by this batch.
    QuestionnaireResponse.objects.filter(
        pk__in=response_pks,
        patient_id=note.patient_id,
        form_submission__isnull=True,
    ).update(form_submission=submission)


class Request(BaseModel):
    url: str
    method: str
    body: dict = {}
    reference_id: str


class BatchRequest(BaseModel):
    requests: list[Request] = Field(
        ..., min_length=1, max_length=settings.MAX_REQUESTS_PER_BATCH_REQUEST
    )


class HandledError(Exception):
    pass


class UnHandledError(Exception):
    pass


class BatchRequestView(GenericViewSet):
    def get_exception_handler(self):
        return emr_exception_handler

    @extend_schema(
        request=BatchRequest,
    )
    def create(self, request, *args, **kwargs):
        requests = BatchRequest(**request.data)
        errored = False
        loop = 0
        collected = []
        token = _batch_responses.set(collected)
        try:
            with transaction.atomic():
                responses = execute_batch_requests(request, requests)
                structured_responses = []
                for response in responses:
                    if response["status_code"] > 299:  # noqa PLR2004
                        errored = True
                    if response["status_code"] >= 500:  # noqa PLR2004
                        structured_responses.append(
                            {
                                "reference_id": requests.requests[loop].reference_id,
                                "status_code": response["status_code"],
                            }
                        )
                        raise UnHandledError
                    structured_responses.append(
                        {
                            "reference_id": requests.requests[loop].reference_id,
                            "data": response["data"],
                            "status_code": response["status_code"],
                        }
                    )
                    loop += 1
                if errored:
                    raise HandledError
                link_submission(collected)
        except HandledError:
            return Response({"results": structured_responses}, status=400)
        except UnHandledError:
            return Response({"results": structured_responses}, status=500)
        finally:
            _batch_responses.reset(token)
        return Response({"results": structured_responses})
