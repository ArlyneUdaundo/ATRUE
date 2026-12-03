"""Airline workflow (Section 9).

    passenger books a flight -> reservation agent verifies the flight and seat
    -> ticket is issued -> passenger flies -> simulated billing

The airline differs from the other establishments in that ticketing is its own
step: a reservation can be approved while no ticket exists yet, and "ticketed" is
a real, visible change the passenger is told about separately.

Seat availability is worked out from the classroom's own booking rows, because
that is the only seat record the project has - there is no live inventory system
behind this, and a ticket issued here is a simulated coursework artefact rather
than a valid travel document.
"""

from django.db import transaction as db_transaction

from atrue_core.services import log_activity
from establishments.models import Establishment
from notifications.models import Notification
from notifications.services import notify
from simulation import engine, workflows
from simulation.models import SimulationTransaction

from .models import Booking, Flight

#: Statuses that stop occupying a seat.
RELEASED_STATUSES = [Booking.Status.CANCELLED, Booking.Status.DECLINED]


class AirlineWorkflowError(workflows.WorkflowError):
    pass


def book_flight(*, passenger, establishment, flight, total_amount, trip_type='',
                return_date=None, seats=(), fare_class='ECONOMY', segment='',
                travel_document_type='', travel_document_number='', manager_remarks='',
                services=None, extra_baggage=0, extra_baggage_kg=0, session=None):
    """A passenger books a flight, optionally naming seats.

    ``seats`` are seat numbers as strings ("12A"); they are checked against the
    booking rows that already exist for this flight.
    """
    establishment = _as_airline(establishment)
    seats = [str(number).strip().upper() for number in seats if str(number).strip()]
    for seat_number in seats:
        _ensure_seat_available(flight, seat_number, excluding_booking=None)

    booking = Booking.objects.create(
        passenger=passenger, flight=flight, trip_type=trip_type,
        return_date=return_date, extra_baggage=extra_baggage,
        extra_baggage_kg=extra_baggage_kg,
        travel_document_type=travel_document_type,
        travel_document_number=travel_document_number,
        manager_remarks=manager_remarks, total_bill=workflows.money(total_amount))
    if services:
        booking.services.set(services)

    for order, seat_number in enumerate(seats, start=1):
        _assign_seat(booking, flight, seat_number, passenger, fare_class, segment, order)

    trx = workflows.submit_booking(
        booking=booking, customer=passenger, establishment=establishment,
        session=session if session is not None else workflows.active_session_for(passenger),
        transaction_type=SimulationTransaction.Type.FLIGHT,
        total_amount=workflows.money(total_amount),
        payload={'flight_number': flight.flight_number, 'seats': seats,
                 'trip_type': trip_type, 'fare_class': fare_class})

    notify(passenger, Notification.Type.FLIGHT_RESERVATION_SUBMITTED,
           f'Your booking on flight {flight.flight_number} was received. '
           f'Reference {trx.reference}.',
           transaction=trx, title='Flight reservation received')

    return booking, trx


def verify_reservation(trx, agent, *, remarks=''):
    """The reservation agent checks the flight and seat and confirms the booking."""
    trx = workflows.review_booking(trx, agent, remarks=remarks)
    seats = ', '.join((trx.payload or {}).get('seats') or []) or 'no seat selected'
    notify(trx.initiator, Notification.Type.FLIGHT_RESERVATION_APPROVED,
           f'Flight {trx.payload.get("flight_number")} is reserved for you ({seats}). '
           f'Booking {trx.subject.booking_reference}. Your ticket has not been '
           'issued yet.',
           transaction=trx, title='Flight reservation approved')
    return trx


def decline_reservation(trx, agent, *, remarks=''):
    """The flight is full, or the passenger does not meet the requirements."""
    trx = workflows.decline_booking(trx, agent, remarks=remarks)
    notify(trx.initiator, Notification.Type.FLIGHT_RESERVATION_REJECTED,
           f'{trx.establishment.name} could not reserve your flight.'
           + (f' {remarks}' if remarks else ''),
           transaction=trx, title='Flight reservation rejected')
    return trx


def cancel_reservation(trx, actor, *, remarks=''):
    """Cancel a booking, which gives the seats back to everyone else."""
    trx = workflows.cancel_booking(trx, actor, remarks=remarks)
    notify(trx.initiator, Notification.Type.FLIGHT_RESERVATION_REJECTED,
           f'Booking {trx.subject.booking_reference} was cancelled.'
           + (f' {remarks}' if remarks else ''),
           transaction=trx, title='Flight booking cancelled')
    return trx


#: Statuses where a passenger or staff may still cancel the booking.
CANCELABLE_STATUSES = (
    Booking.Status.PENDING,
    Booking.Status.ON_HOLD,
    Booking.Status.RESERVED,
    Booking.Status.CONFIRMED,
    Booking.Status.MODIFIED,
)


def cancellation_quote(booking):
    """Work out what a cancellation would refund under the fare rules."""
    from decimal import Decimal

    from atrue_core.services import bill_for_booking

    itinerary = booking.itinerary
    if itinerary is None and booking.flight_id:
        itinerary = booking.flight.itinerary

    if itinerary is not None:
        refundable = bool(itinerary.is_refundable)
        fee = Decimal(itinerary.cancellation_fee or 0)
    else:
        # Legacy direct bookings predate fare rules: refund the fare rather
        # than silently keeping money the passenger was never warned about.
        refundable = True
        fee = Decimal('0')

    bill = bill_for_booking(booking)
    paid = Decimal(bill.amount_paid or 0) if bill else Decimal('0')
    refund_due = max(Decimal('0'), paid - fee) if refundable else Decimal('0')
    return {
        'bill': bill,
        'has_fare_terms': itinerary is not None,
        'refundable': refundable,
        'cancellation_fee': fee,
        'paid': paid,
        'refund_due': refund_due,
    }


def latest_cancellation_request(booking):
    """The most recent cancellation request recorded for a booking."""
    from django.contrib.contenttypes.models import ContentType

    from transactions.models import Cancellation

    content_type = ContentType.objects.get_for_model(booking)
    return Cancellation.objects.filter(
        content_type=content_type, object_id=booking.pk,
    ).select_related('requested_by', 'processed_by').order_by('-requested_at').first()


def pending_cancellation_request(booking):
    from transactions.models import Cancellation

    latest = latest_cancellation_request(booking)
    return latest if latest is not None and latest.status == Cancellation.Status.REQUESTED else None


def _notify_billing_officers(booking, message, *, title='Flight cancellation request',
                             session_wide=False):
    """Tell the airline's Billing Officers that a request needs review."""
    from notifications.services import notify_many
    from simulation.completion import establishment_for_booking
    from simulation.models import (
        SimulationAssignmentTaskCompletion, SimulationRoleAssignment,
    )

    try:
        establishment = establishment_for_booking(booking)
    except Exception:
        establishment = None
    if establishment is None:
        return
    officers = SimulationRoleAssignment.objects.filter(
        role='AIRLINE_BILLING_OFFICER',
        status=SimulationRoleAssignment.AssignmentStatus.ACTIVE,
    ).select_related('student')
    if session_wide:
        passenger_session_id = (SimulationAssignmentTaskCompletion.objects.filter(
            booking_reference=booking.booking_reference,
            assignment__role='PASSENGER_AIRLINE',
        ).values_list('assignment__session_id', flat=True).first())
        if not passenger_session_id:
            passenger_session_id = (SimulationRoleAssignment.objects.filter(
                student_id=booking.passenger_id,
                role='PASSENGER_AIRLINE',
                status__in=(SimulationRoleAssignment.AssignmentStatus.ACTIVE,
                            SimulationRoleAssignment.AssignmentStatus.DONE),
            ).values_list('session_id', flat=True).first())
        if passenger_session_id:
            officers = officers.filter(session_id=passenger_session_id)
        else:
            officers = officers.filter(establishment=establishment)
    else:
        officers = officers.filter(establishment=establishment)
    notify_many(
        [row.student for row in officers],
        Notification.Type.GENERAL,
        message,
        establishment=establishment,
        related_object=booking,
        title=title,
    )


def request_cancellation_refund(booking, actor, *, reason, proof=None, proof_type=''):
    """Record a cancellation/refund request for Billing Officer review."""
    from transactions.models import Cancellation

    reason = (reason or '').strip()
    if not reason:
        raise AirlineWorkflowError(
            'Enter the reason for cancelling this booking.', code='reason_required')
    if booking.status == Booking.Status.CANCELLED:
        raise AirlineWorkflowError('This booking is already cancelled.',
                                   code='already_cancelled')
    if booking.status not in CANCELABLE_STATUSES:
        raise AirlineWorkflowError(
            'This booking can no longer be cancelled.', code='not_cancellable')
    if pending_cancellation_request(booking) is not None:
        raise AirlineWorkflowError(
            'A cancellation request is already waiting for Billing Officer review.',
            code='request_pending')

    proof_fields = {}
    if proof is not None:
        from transactions.cancellation import validate_proof
        if proof_type not in Cancellation.ProofType.values:
            raise AirlineWorkflowError(
                'Select the type of proof you are uploading.',
                code='proof_type')
        try:
            validate_proof(proof)
        except Exception as exc:
            raise AirlineWorkflowError(
                ' '.join(getattr(exc, 'messages', [str(exc)])),
                code='proof_required') from exc
        proof_fields = {'proof': proof, 'proof_type': proof_type}

    cancellation = Cancellation(
        requested_by=actor, status=Cancellation.Status.REQUESTED,
        reason=reason, **proof_fields)
    cancellation.link_to_booking(booking)
    cancellation.save()

    log_activity(actor, 'Cancellation request submitted',
                 f'{booking.booking_reference} - {reason}')
    if actor != booking.passenger:
        log_activity(booking.passenger, 'Cancellation request submitted',
                     booking.booking_reference)
    notify(
        booking.passenger, Notification.Type.GENERAL,
        f'Your cancellation request for booking {booking.booking_reference} was '
        'submitted. The Airline Billing Officer will review it and apply the fare '
        'and refund policy.',
        title='Cancellation request submitted',
    )
    _notify_billing_officers(
        booking,
        f'Cancellation request for booking {booking.booking_reference} is waiting '
        'for your review.')
    return cancellation


def _refund_cancellation_payments(booking, actor, amount):
    """Refund up to ``amount`` across the bill's paid payments."""
    from decimal import Decimal

    from atrue_core.services import refund_payment
    from transactions.models import Payment

    remaining = Decimal(amount or 0)
    refunded = Decimal('0')
    bill = cancellation_quote(booking)['bill']
    if remaining <= 0 or bill is None:
        return refunded
    payments = bill.payments.filter(
        status__in=[Payment.Status.PAID, Payment.Status.PARTIALLY_REFUNDED],
    ).order_by('paid_at', 'pk')
    for payment in payments:
        if remaining <= 0:
            break
        available = payment.remaining_refundable
        take = min(available, remaining)
        if take <= 0:
            continue
        refund_payment(
            payment=payment, user=actor, amount=take,
            description=(f'Refund for cancelled flight booking '
                         f'{booking.booking_reference}'))
        refunded += take
        remaining -= take
    return refunded


def process_cancellation_refund(cancellation, actor, *, approve, remarks=''):
    """Approve or reject a cancellation request as the Billing Officer.

    Approval cancels the booking and refunds what the fare rules allow. The
    cancellation fee is retained, so a refundable fare can still be a partial
    refund, and a non-refundable fare refunds nothing.
    """
    from decimal import Decimal

    from django.utils import timezone

    from atrue_core.services import bill_for_booking, cancel_booking
    from transactions.models import Cancellation

    review_remarks = (remarks or '').strip()

    with db_transaction.atomic():
        cancellation = Cancellation.objects.select_for_update().get(pk=cancellation.pk)
        if cancellation.status != Cancellation.Status.REQUESTED:
            raise AirlineWorkflowError(
                'This cancellation request has already been reviewed.',
                code='request_reviewed')
        booking = cancellation.booking
        if booking is None:
            raise AirlineWorkflowError(
                'The booking for this cancellation request no longer exists.',
                code='booking_missing')

        quote = cancellation_quote(booking)
        now = timezone.now()
        cancellation.processed_by = actor
        cancellation.processed_at = now
        cancellation.responded_at = now
        cancellation.review_remarks = review_remarks
        cancellation.cancellation_fee = quote['cancellation_fee']
        refunded = Decimal('0')

        if approve:
            if booking.status not in CANCELABLE_STATUSES:
                raise AirlineWorkflowError(
                    'This booking can no longer be cancelled.',
                    code='not_cancellable')
            refunded = _refund_cancellation_payments(
                booking, actor, quote['refund_due'])
            cancel_booking(
                booking, actor, reason=cancellation.reason,
                cancellation=cancellation)
            bill = bill_for_booking(booking)
            if bill is not None:
                booking.refresh_from_db()
                booking.amount_paid = bill.amount_paid
                booking.balance_due = bill.balance_due
                booking.save(update_fields=['amount_paid', 'balance_due'])
            cancellation.status = Cancellation.Status.APPROVED
            cancellation.refund_amount = refunded
        else:
            cancellation.status = Cancellation.Status.REJECTED
        cancellation.save(update_fields=[
            'status', 'refund_amount', 'cancellation_fee', 'review_remarks',
            'processed_by', 'processed_at', 'responded_at',
        ])

    booking.refresh_from_db()
    if not approve:
        notify(
            booking.passenger, Notification.Type.GENERAL,
            f'Your cancellation request for booking {booking.booking_reference} '
            'was rejected.'
            + (f' {review_remarks}' if review_remarks else ''),
            title='Cancellation request rejected',
        )
        log_activity(actor, 'Cancellation request rejected',
                     booking.booking_reference)
        return {'approved': False, 'refunded': refunded, 'quote': quote}

    if refunded > 0:
        message = (f'Your cancellation request for booking '
                   f'{booking.booking_reference} was approved. '
                   f'PHP {refunded:,.2f} was refunded.')
        if quote['cancellation_fee'] > 0:
            message += f' Cancellation fee retained: PHP {quote["cancellation_fee"]:,.2f}.'
        notification_type = Notification.Type.PAYMENT_REFUNDED
        title = 'Cancellation approved and refunded'
    elif not quote['refundable']:
        message = (f'Your cancellation request for booking '
                   f'{booking.booking_reference} was approved. This fare is '
                   'non-refundable, so no payment was returned.')
        notification_type = Notification.Type.FLIGHT_RESERVATION_REJECTED
        title = 'Cancellation approved'
    else:
        message = (f'Your cancellation request for booking '
                   f'{booking.booking_reference} was approved. There was no '
                   'paid amount to refund.')
        notification_type = Notification.Type.FLIGHT_RESERVATION_REJECTED
        title = 'Cancellation approved'
    notify(booking.passenger, notification_type, message, title=title)
    log_activity(actor, 'Cancellation request approved',
                 booking.booking_reference)
    return {'approved': True, 'refunded': refunded, 'quote': quote}


def issue_ticket(trx, ticketing_officer, *, remarks=''):
    """Issue the simulated ticket once the reservation is approved.

    Ticketing is a separate step rather than a flag on the booking so that
    "approved" and "ticketed" cannot be mistaken for one another.
    """
    trx = workflows.start_service(
        trx, ticketing_officer, remarks=remarks or 'Simulated ticket issued.',
        legacy_status=Booking.Status.CONFIRMED, action='ticket_issued')
    booking = trx.subject
    booking.status = Booking.Status.CONFIRMED
    booking.save(update_fields=['status'])

    notify(trx.initiator, Notification.Type.FLIGHT_TICKET_ISSUED,
           f'Your simulated ticket for flight {trx.payload.get("flight_number")} '
           f'is ready. Booking {booking.booking_reference}. This is a classroom '
           'artefact and is not a valid travel document.',
           transaction=trx, title='Ticket issued')
    return trx


def complete_flight(trx, actor, *, remarks=''):
    """The flight has been flown."""
    return workflows.start_service(trx, actor, remarks=remarks,
                                   legacy_status=Booking.Status.USED)


def send_to_billing(trx, actor, *, remarks=''):
    trx = workflows.send_to_billing(trx, actor, remarks=remarks)
    notify(trx.initiator, Notification.Type.BILLING_READY,
           f'Your flight on {trx.establishment.name} is ready for simulated billing.',
           transaction=trx, title='Ready for billing')
    return trx


def _as_airline(establishment):
    if establishment is None:
        raise AirlineWorkflowError('A flight booking needs an airline.',
                                   code='no_establishment')
    if establishment.type != Establishment.Type.AIRLINE:
        raise AirlineWorkflowError(
            f'{establishment.name} is a '
            f'{establishment.get_type_display().lower()}, not an airline.',
            code='wrong_establishment_type')
    return establishment


def _held_seat_query(flight, seat_number):
    """Booking rows still holding ``seat_number`` on ``flight``.

    ``Flight.itinerary_seat_entries`` is the reverse of ``BookingSeat.flight``, so
    this asks the bookings rather than the seat layout: a cancelled or declined
    booking no longer holds the seat.
    """
    return flight.itinerary_seat_entries.filter(seat_number=seat_number).exclude(
        booking__status__in=RELEASED_STATUSES)


def _ensure_seat_available(flight, seat_number, excluding_booking=None):
    """Refuse a seat somebody else already holds on this flight."""
    taken = _held_seat_query(flight, seat_number)
    if excluding_booking is not None:
        taken = taken.exclude(booking=excluding_booking)
    if taken.exists():
        raise AirlineWorkflowError(
            f'Seat {seat_number} on flight {flight.flight_number} is already taken.',
            code='seat_taken')


def _assign_seat(booking, flight, seat_number, passenger, fare_class, segment, order):
    """Record the seat under a lock, so two passengers cannot claim one.

    The check runs inside the same atomic block as the insert, which is what stops
    two simultaneous bookings from both seeing the seat as free.
    """
    with db_transaction.atomic():
        locked_flight = Flight.objects.select_for_update().get(pk=flight.pk)
        if _held_seat_query(locked_flight, seat_number).exists():
            raise AirlineWorkflowError(
                f'Seat {seat_number} was taken a moment ago.', code='seat_taken')
        booking.BookingSeat.objects.create(
            booking=booking, flight=locked_flight, seat_number=seat_number,
            segment=segment or locked_flight.flight_number,
            segment_order=order, fare_class=fare_class,
            passenger_name=passenger.get_full_name() or passenger.get_username())
