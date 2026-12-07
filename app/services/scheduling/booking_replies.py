"""Patient replies grounded in backend booking records/results, with explicit demo scope."""

from app.core.clinic_config import ClinicConfig
from app.llm.client import ResponseLanguage
from app.schemas.booking import BookingOperation, RescheduleProposal
from app.services.scheduling.slot_offers import _slot_details


def operation_reply(
    operation: BookingOperation, clinic: ClinicConfig, language: ResponseLanguage
) -> str:
    if operation.cancellation_status != "none":
        return cancellation_result_reply(operation, clinic, language)
    if operation.pending_reschedule is not None:
        message = (
            "O novo horário ainda está em verificação. Peça para consultar o reagendamento"
            if language == "pt"
            else "The new time is still being verified. Ask to check the reschedule for"
        )
        return f"{message} {operation.reference}."
    details = _slot_details(operation.proposal.slot, clinic)
    if operation.status == "verified":
        heading = (
            "Agendamento confirmado e verificado na agenda de demonstração"
            if language == "pt"
            else "Booking confirmed and verified in the demo calendar"
        )
        footer = (
            "Este registro é apenas de demonstração, não um agendamento em uma clínica real. "
            "Para solicitar outra consulta separada, diga explicitamente que quer "
            "um novo agendamento."
            if language == "pt"
            else "This is a demo record, not an appointment at a real clinic. "
            "To request another separate appointment, explicitly ask for a new booking."
        )
    else:
        heading = (
            "O resultado da tentativa de agendamento ainda não foi verificado"
            if language == "pt"
            else "The booking attempt's outcome is still unverified"
        )
        footer = (
            "A tentativa pode ter criado um evento. Vou manter a mesma referência e não criar "
            "outro enquanto isso não for esclarecido. Peça para verificar novamente ou entre "
            f"em contato com a clínica: {clinic.phone}. Esta é uma demonstração."
            if language == "pt"
            else "The attempt may have created an event. I will keep the same reference "
            "and will not "
            "create another until this is resolved. Ask me to check again or contact the clinic: "
            f"{clinic.phone}. This is a demonstration."
        )
    label = "Referência" if language == "pt" else "Reference"
    return f"{heading}:\n\n{details}\n\n{label}: {operation.reference}\n\n{footer}"


def reschedule_summary_reply(
    booking: BookingOperation,
    proposal: RescheduleProposal,
    clinic: ClinicConfig,
    language: ResponseLanguage,
) -> str:
    question, before, after = (
        (
            "Você confirma o reagendamento desta consulta de demonstração?",
            "Horário atual",
            "Novo horário",
        )
        if language == "pt"
        else ("Do you confirm moving this demo booking?", "Current time", "New time")
    )
    return (
        f"{question}\n\n{booking.reference}\n\n"
        f"{before}: {_slot_details(booking.proposal.slot, clinic)}\n\n"
        f"{after}: {_slot_details(proposal.target, clinic)}"
    )


def reschedule_verified_reply(
    booking: BookingOperation, clinic: ClinicConfig, language: ResponseLanguage
) -> str:
    heading = "Reagendamento verificado." if language == "pt" else "Reschedule verified."
    return f"{heading}\n\n{_slot_details(booking.proposal.slot, clinic)}\n\n{booking.reference}"


def cancellation_summary_reply(
    operation: BookingOperation, clinic: ClinicConfig, language: ResponseLanguage
) -> str:
    question = (
        "Você confirma o cancelamento deste agendamento de demonstração?"
        if language == "pt"
        else "Do you confirm cancelling this demo booking?"
    )
    return (
        f"{question}\n\n{_slot_details(operation.proposal.slot, clinic)}\n\n{operation.reference}"
    )


def cancellation_result_reply(
    operation: BookingOperation, clinic: ClinicConfig, language: ResponseLanguage
) -> str:
    if operation.cancellation_status == "cancelled":
        message = "Cancelamento verificado." if language == "pt" else "Cancellation verified."
    else:
        message = (
            "Ainda não consegui verificar o cancelamento. Peça para consultar novamente."
            if language == "pt"
            else "I couldn’t verify the cancellation yet. Ask me to check again."
        )
    return f"{message}\n\n{_slot_details(operation.proposal.slot, clinic)}\n\n{operation.reference}"


def cancellation_rejected_reply(language: ResponseLanguage) -> str:
    return (
        "Não foi possível cancelar esse agendamento. Confira o evento na agenda de teste."
        if language == "pt"
        else "I couldn’t cancel that booking. Please check the event in the test calendar."
    )


def recovered_bookings_reply(
    bookings: list[BookingOperation],
    clinic: ClinicConfig,
    language: ResponseLanguage,
    *,
    missing_reference: str | None,
) -> str:
    if not bookings:
        return (
            "Não encontrei agendamentos de demonstração ativos."
            if language == "pt"
            else "I found no active demo bookings."
        )
    heading = (
        "Agendamentos de demonstração encontrados na agenda."
        if language == "pt"
        else "Demo bookings found on the test calendars."
    )
    if missing_reference is not None:
        heading = (
            f"Não encontrei um agendamento ativo único para {missing_reference}."
            if language == "pt"
            else f"I couldn’t find one active booking matching {missing_reference}."
        )
    pending = (
        "reagendamento em verificação" if language == "pt" else "reschedule pending verification"
    )
    details = "\n".join(
        f"- {item.reference} — "
        + (pending if item.pending_reschedule else _slot_details(item.proposal.slot, clinic))
        for item in bookings
    )
    footer = (
        "Para cancelar um agendamento, informe sua referência DEMO."
        if language == "pt"
        else "To cancel a booking, use its DEMO reference."
    )
    return f"{heading}\n\n{details}\n\n{footer}"


def failed_booking_reply(clinic: ClinicConfig, language: ResponseLanguage) -> str:
    return (
        "Não foi possível criar o agendamento de demonstração nesta tentativa. "
        "Nenhum novo evento foi criado. Para tentar novamente, escolha um horário e confirme "
        f"um novo resumo, ou entre em contato com a clínica: {clinic.phone}."
        if language == "pt"
        else "The demo booking could not be created in this attempt. No new event was created. "
        "To try again, select a slot and confirm a fresh summary, or contact the clinic: "
        f"{clinic.phone}."
    )


def stale_slot_reply(language: ResponseLanguage) -> str:
    return (
        "O horário aprovado deixou de estar disponível ou válido. Nenhum evento foi criado "
        "nesta tentativa. É necessário escolher e confirmar um novo horário."
        if language == "pt"
        else "The approved slot is no longer available or valid. No event was created in this "
        "attempt. Please select and confirm a new slot."
    )
